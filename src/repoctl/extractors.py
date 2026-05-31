"""Structured extractor registry for repoctl."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Callable, Iterable, Mapping, Sequence

from repoctl.items import (
    ParentProvenance,
    build_parent_relationships,
    build_record_item,
    coerce_scalar,
    extract_related_item_keys,
    normalize_field_name,
)
from repoctl.markdown import MarkdownParseResult, ParsedMarkdownDocument, TableBlock
from repoctl.models import ExtractorBinding, RecordItem, RelationshipRecord, RepoConfig

_KEY_VALUE_BULLET_RE = re.compile(r"^\s*[-*]\s+(?P<key>[^:]+):\s*(?P<value>.*)$")
_NESTED_BULLET_RE = re.compile(r"^\s{2,}[-*]\s+(?P<value>.+?)\s*$")
_SEMANTIC_ID_RE = re.compile(r"\b([A-Z][A-Z0-9_]*-\d{1,4}[A-Z]?)\b")


class ExtractorError(ValueError):
    """Raised when a configured special extractor cannot run deterministically."""


@dataclass(frozen=True, slots=True)
class ExtractionResult:
    """Record-item extraction output for the current repository build."""

    items: tuple[RecordItem, ...]
    relationships: tuple[RelationshipRecord, ...]
    stats: dict[str, Any]
    reports: dict[str, str]


@dataclass(frozen=True, slots=True)
class _ExtractedItems:
    extractor_name: str
    items: tuple[RecordItem, ...]
    relationships: tuple[RelationshipRecord, ...] = ()


def extract_record_items(
    repo_root: str | Path,
    config: RepoConfig,
    markdown_result: MarkdownParseResult,
) -> ExtractionResult:
    """Run configured record-item extractors over parsed Markdown documents."""
    root = Path(repo_root).resolve()
    parsed_by_path = {parsed.document.path: parsed for parsed in markdown_result.parsed_documents}
    extractor_items: list[RecordItem] = []
    parent_relationships: list[RelationshipRecord] = []
    extractor_relationships: list[RelationshipRecord] = []
    duplicate_item_ids: set[str] = set()
    seen_item_ids: set[str] = set()
    item_counter: Counter[str] = Counter()
    extractor_counter: Counter[str] = Counter()
    bindings_run = 0
    bindings_skipped = 0

    for binding in sorted(config.special_extractors, key=lambda entry: (entry.path, entry.extractor, entry.item_kind or "")):
        parsed = parsed_by_path.get(binding.path)
        if parsed is None:
            bindings_skipped += 1
            continue
        extractor = _EXTRACTOR_REGISTRY.get(binding.extractor)
        if extractor is None:
            supported = ", ".join(sorted(_EXTRACTOR_REGISTRY))
            raise ExtractorError(
                f"unsupported extractor configured for {binding.path}: {binding.extractor}. Supported extractors: {supported}"
            )
        bindings_run += 1
        extracted = extractor(root, binding, parsed)
        extractor_counter[extracted.extractor_name] += len(extracted.items)
        extractor_relationships.extend(extracted.relationships)
        for item in extracted.items:
            if item.item_id in seen_item_ids:
                duplicate_item_ids.add(item.item_id)
                continue
            seen_item_ids.add(item.item_id)
            extractor_items.append(item)
            item_counter[item.item_kind] += 1
            parent_relationships.append(build_parent_relationships(item, relation="contains_item", extractor=extracted.extractor_name))
            parent_relationships.append(build_parent_relationships(item, relation="defines_item", extractor=extracted.extractor_name))

    ordered_items = tuple(sorted(extractor_items, key=_item_sort_key))
    item_reference_relationships = _derive_explicit_item_relationships(ordered_items)
    ordered_relationships = tuple(
        sorted(
            [
                *extractor_relationships,
                *parent_relationships,
                *item_reference_relationships,
            ],
            key=_relationship_sort_key,
        )
    )
    return ExtractionResult(
        items=ordered_items,
        relationships=ordered_relationships,
        stats={
            "bindings_configured": len(config.special_extractors),
            "bindings_run": bindings_run,
            "bindings_skipped": bindings_skipped,
            "total_items": len(ordered_items),
            "total_relationships": len(ordered_relationships),
            "parent_relationships": len(parent_relationships),
            "extractor_relationships": len(extractor_relationships),
            "item_reference_relationships": len(item_reference_relationships),
            "items_by_kind": {key: item_counter[key] for key in sorted(item_counter)},
            "items_by_extractor": {key: extractor_counter[key] for key in sorted(extractor_counter)},
            "duplicate_item_ids": sorted(duplicate_item_ids),
        },
        reports={},
    )


def _extract_table_items(root: Path, binding: ExtractorBinding, parsed: ParsedMarkdownDocument) -> _ExtractedItems:
    if binding.item_kind is None:
        return _ExtractedItems(extractor_name=binding.extractor, items=())

    items: list[RecordItem] = []
    for table in sorted(parsed.tables, key=lambda entry: (entry.line_start, entry.ordinal)):
        parsed_table = _parse_markdown_table(table)
        if parsed_table is None:
            continue
        headers, rows = parsed_table
        anchor = _anchor_for_line(parsed, table.line_start)
        for row_ordinal, row in enumerate(rows):
            item_key = _derive_table_item_key(row)
            if item_key is None:
                continue
            fields_json = _build_table_fields_json(table, row_ordinal, headers, row)
            title = _derive_table_title(row, item_key)
            item = build_record_item(
                item_kind=binding.item_kind,
                item_key=item_key,
                title=title,
                provenance=ParentProvenance(
                    parent_doc_id=parsed.document.doc_id,
                    parent_path=parsed.document.path,
                    anchor=anchor,
                    line_start=table.line_start + 2 + row_ordinal,
                    line_end=table.line_start + 2 + row_ordinal,
                ),
                status=_select_scalar(row, "status", "state"),
                owner=_select_scalar(row, "owner", "assignee", "reviewer"),
                priority=_select_scalar(row, "priority", "severity"),
                target_date=_select_scalar(row, "target", "target_date", "due", "due_date"),
                review_date=_select_scalar(row, "review_date", "next_review_date", "completion_date"),
                fields_json=fields_json,
            )
            items.append(item)
    return _ExtractedItems(extractor_name=binding.extractor, items=tuple(items))


def _extract_section_items(root: Path, binding: ExtractorBinding, parsed: ParsedMarkdownDocument) -> _ExtractedItems:
    if binding.item_kind is None:
        return _ExtractedItems(extractor_name=binding.extractor, items=())

    lines = _read_lines(root / parsed.document.path)
    items: list[RecordItem] = []
    for heading in sorted(parsed.headings, key=lambda entry: (entry.line_start, entry.ordinal)):
        if heading.level < 2:
            continue
        section_lines = lines[heading.line_start - 1 : heading.line_end]
        item_key = _extract_section_item_key(heading.heading, section_lines)
        if item_key is None:
            continue
        field_map = _parse_section_fields(section_lines[1:])
        item = build_record_item(
            item_kind=binding.item_kind,
            item_key=item_key,
            title=_derive_section_title(heading.heading, field_map, item_key),
            provenance=ParentProvenance(
                parent_doc_id=parsed.document.doc_id,
                parent_path=parsed.document.path,
                anchor=heading.anchor,
                line_start=heading.line_start,
                line_end=heading.line_end,
            ),
            status=_select_scalar(field_map, "status", "state"),
            owner=_select_scalar(field_map, "owner", "assignee", "reviewer"),
            priority=_select_scalar(field_map, "priority", "severity"),
            target_date=_select_scalar(field_map, "target_date", "due", "due_date"),
            review_date=_select_scalar(field_map, "review_date", "next_review_date", "completion_date"),
            fields_json=_build_section_fields_json(heading.heading, field_map, item_key),
        )
        items.append(item)
    return _ExtractedItems(extractor_name=binding.extractor, items=tuple(items))


def _derive_explicit_item_relationships(items: Sequence[RecordItem]) -> tuple[RelationshipRecord, ...]:
    item_by_semantic_key = {
        item.item_key.upper(): item
        for item in items
        if _SEMANTIC_ID_RE.fullmatch(item.item_key.upper())
    }
    relationships: list[RelationshipRecord] = []
    seen_relationship_ids: set[str] = set()

    for item in sorted(items, key=_item_sort_key):
        for field_name, text_value in _iter_item_reference_fields(item.fields_json):
            for semantic_id in _semantic_ids_in_text(text_value):
                if semantic_id == item.item_key.upper():
                    continue
                target_item = item_by_semantic_key.get(semantic_id)
                if target_item is None:
                    continue
                relation = _relation_for_item_reference(field_name)
                relationship = _build_item_reference_relationship(item, target_item, relation, field_name, text_value)
                if relationship.relationship_id in seen_relationship_ids:
                    continue
                seen_relationship_ids.add(relationship.relationship_id)
                relationships.append(relationship)
    return tuple(sorted(relationships, key=_relationship_sort_key))


def _parse_markdown_table(table: TableBlock) -> tuple[tuple[str, ...], tuple[dict[str, str], ...]] | None:
    lines = [line.strip() for line in table.raw_text.splitlines() if line.strip()]
    if len(lines) < 3:
        return None
    headers = tuple(normalize_field_name(cell) for cell in _split_table_row(lines[0]))
    if not headers or not any(headers):
        return None
    rows: list[dict[str, str]] = []
    for line in lines[2:]:
        values = _split_table_row(line)
        if not values:
            continue
        if len(values) < len(headers):
            values.extend([""] * (len(headers) - len(values)))
        if len(values) > len(headers):
            values = values[: len(headers) - 1] + [" | ".join(values[len(headers) - 1 :])]
        row = {headers[index]: values[index].strip() for index in range(len(headers)) if headers[index]}
        if any(value for value in row.values()):
            rows.append(row)
    if not rows:
        return None
    return headers, tuple(rows)


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _build_table_fields_json(
    table: TableBlock,
    row_ordinal: int,
    headers: Sequence[str],
    row: dict[str, str],
) -> dict[str, Any]:
    item_key = _derive_table_item_key(row)
    return {
        "extractor_type": "table_row",
        "table_ordinal": table.ordinal,
        "table_headers": list(headers),
        "row_ordinal": row_ordinal,
        "row_line": table.line_start + 2 + row_ordinal,
        "raw_row": dict(row),
        "related_item_keys": extract_related_item_keys(row, exclude=[item_key] if item_key else []),
    }


def _build_section_fields_json(
    heading_text: str,
    field_map: dict[str, Any],
    item_key: str,
) -> dict[str, Any]:
    return {
        "extractor_type": "section_entry",
        "section_heading": heading_text,
        "raw_fields": dict(field_map),
        "related_item_keys": extract_related_item_keys(field_map, exclude=[item_key]),
    }


def _parse_section_fields(lines: Sequence[str]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    current_key: str | None = None
    for line in lines:
        bullet_match = _KEY_VALUE_BULLET_RE.match(line)
        if bullet_match:
            current_key = normalize_field_name(bullet_match.group("key"))
            value = bullet_match.group("value").strip()
            if value:
                fields[current_key] = value
            else:
                fields[current_key] = []
            continue
        nested_match = _NESTED_BULLET_RE.match(line)
        if nested_match and current_key is not None:
            current_value = fields.get(current_key)
            nested_value = nested_match.group("value").strip()
            if isinstance(current_value, list):
                current_value.append(nested_value)
            elif current_value:
                fields[current_key] = [str(current_value), nested_value]
            else:
                fields[current_key] = [nested_value]
            continue
        if current_key is None:
            continue
        continuation = line.strip()
        if not continuation:
            continue
        current_value = fields.get(current_key)
        if isinstance(current_value, list):
            if current_value:
                current_value[-1] = f"{current_value[-1]} {continuation}".strip()
            else:
                current_value.append(continuation)
        elif current_value:
            fields[current_key] = f"{current_value} {continuation}".strip()
        else:
            fields[current_key] = continuation
    return fields


def _derive_table_item_key(row: dict[str, str]) -> str | None:
    for key in ("id", "item_id", "key", "item_key", "slug", "name"):
        value = coerce_scalar(row.get(key))
        if value:
            return value
    return None


def _derive_table_title(row: dict[str, str], item_key: str) -> str | None:
    for key in ("title", "name", "summary", "description", "notes"):
        value = coerce_scalar(row.get(key))
        if value:
            return value
    return item_key


def _derive_section_title(heading_text: str, field_map: dict[str, Any], item_key: str) -> str | None:
    for key in ("title", "name", "summary", "description", "notes"):
        value = _select_scalar(field_map, key)
        if value:
            return value
    cleaned_heading = heading_text.strip()
    if cleaned_heading.upper() == item_key.upper() or cleaned_heading.lower().startswith("entry:"):
        return item_key
    return cleaned_heading


def _extract_section_item_key(heading_text: str, section_lines: Sequence[str]) -> str | None:
    match = _SEMANTIC_ID_RE.search(heading_text.upper())
    if match:
        return match.group(1)
    field_map = _parse_section_fields(section_lines[1:]) if len(section_lines) > 1 else {}
    return _select_scalar(field_map, "id", "item_id", "key", "item_key", "date")


def _select_scalar(mapping: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        if key not in mapping:
            continue
        value = coerce_scalar(mapping[key])
        if value:
            return value
    return None


def _anchor_for_line(parsed: ParsedMarkdownDocument, line_number: int) -> str | None:
    anchor: str | None = None
    for heading in sorted(parsed.headings, key=lambda entry: (entry.line_start, entry.ordinal)):
        if heading.line_start <= line_number <= heading.line_end:
            anchor = heading.anchor
    return anchor


def _read_lines(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        text = path.read_text(encoding="utf-8", errors="replace")
    return text.splitlines()


def _iter_item_reference_fields(fields_json: Mapping[str, Any]) -> Iterable[tuple[str, str]]:
    yielded_structured_fields = False
    raw_row = fields_json.get("raw_row")
    if isinstance(raw_row, Mapping):
        yielded_structured_fields = True
        for key, value in raw_row.items():
            for text_value in _flatten_strings(value):
                yield str(key), text_value
    raw_fields = fields_json.get("raw_fields")
    if isinstance(raw_fields, Mapping):
        yielded_structured_fields = True
        for key, value in raw_fields.items():
            for text_value in _flatten_strings(value):
                yield str(key), text_value
    if yielded_structured_fields:
        return
    for text_value in _flatten_strings(fields_json.get("related_item_keys")):
        yield "related_item_keys", text_value


def _flatten_strings(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, Mapping):
        items: list[str] = []
        for inner in value.values():
            items.extend(_flatten_strings(inner))
        return items
    if isinstance(value, (list, tuple, set)):
        items = []
        for inner in value:
            items.extend(_flatten_strings(inner))
        return items
    text = str(value).strip()
    return [text] if text else []


def _semantic_ids_in_text(text: str) -> tuple[str, ...]:
    return tuple(match.group(1).upper() for match in _SEMANTIC_ID_RE.finditer(text.upper()))


def _relation_for_item_reference(field_name: str) -> str:
    lowered = field_name.lower()
    if "supersede" in lowered or "replaces" in lowered:
        return "supersedes_item"
    if "block" in lowered:
        return "blocks_item"
    if "depend" in lowered:
        return "depends_on_item"
    return "references_item"


def _build_item_reference_relationship(
    source_item: RecordItem,
    target_item: RecordItem,
    relation: str,
    field_name: str,
    text_value: str,
) -> RelationshipRecord:
    evidence_json = {
        "kind": "item_field_reference",
        "from_item_id": source_item.item_id,
        "from_item_kind": source_item.item_kind,
        "from_item_key": source_item.item_key,
        "to_item_id": target_item.item_id,
        "to_item_kind": target_item.item_kind,
        "to_item_key": target_item.item_key,
        "field": field_name,
        "text": text_value,
        "parent_path": source_item.parent_path,
        "anchor": source_item.anchor,
        "line_start": source_item.line_start,
        "line_end": source_item.line_end,
    }
    return RelationshipRecord(
        relationship_id=_build_relationship_id(
            from_id=source_item.item_id,
            from_kind="item",
            relation=relation,
            to_id=target_item.item_id,
            to_kind="item",
            to_path=None,
            source_type="extracted",
            evidence_json=evidence_json,
        ),
        from_id=source_item.item_id,
        from_kind="item",
        relation=relation,
        to_id=target_item.item_id,
        to_kind="item",
        to_path=None,
        source_type="extracted",
        evidence_json=evidence_json,
        confidence=1.0,
    )


def _build_relationship_id(
    *,
    from_id: str,
    from_kind: str,
    relation: str,
    to_id: str | None,
    to_kind: str | None,
    to_path: str | None,
    source_type: str,
    evidence_json: dict[str, Any],
) -> str:
    payload = {
        "evidence_json": evidence_json,
        "from_id": from_id,
        "from_kind": from_kind,
        "relation": relation,
        "source_type": source_type,
        "to_id": to_id,
        "to_kind": to_kind,
        "to_path": to_path,
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return f"rel:{digest[:16]}"


def _item_sort_key(item: RecordItem) -> tuple[str, str, str, str, int, int]:
    return (
        item.parent_path,
        item.item_kind,
        item.item_key,
        item.anchor or "",
        item.line_start or 0,
        item.line_end or 0,
    )


def _relationship_sort_key(relationship: RelationshipRecord) -> tuple[str, str, str, str, str, str]:
    return (
        relationship.from_id,
        relationship.relation,
        relationship.to_id or "",
        relationship.to_path or "",
        relationship.source_type,
        relationship.relationship_id,
    )


_EXTRACTOR_REGISTRY: dict[str, Callable[[Path, ExtractorBinding, ParsedMarkdownDocument], _ExtractedItems]] = {
    "markdown_table_records": _extract_table_items,
    "section_records": _extract_section_items,
}
