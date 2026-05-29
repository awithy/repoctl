"""Structured extractor registry for repoctl."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Callable, Iterable, Mapping, Sequence

from repoctl.items import (
    ParentProvenance,
    coerce_scalar,
    build_parent_relationships,
    build_record_item,
    extract_related_item_keys,
    normalize_field_name,
)
from repoctl.markdown import MarkdownParseResult, ParsedMarkdownDocument, TableBlock
from repoctl.models import DocumentRecord, ExtractorBinding, RecordItem, RelationshipRecord, RepoConfig

_KEY_VALUE_BULLET_RE = re.compile(r"^\s*[-*]\s+(?P<key>[^:]+):\s*(?P<value>.*)$")
_NESTED_BULLET_RE = re.compile(r"^\s{2,}[-*]\s+(?P<value>.+?)\s*$")
_SEMANTIC_ID_RE = re.compile(r"\b([A-Z][A-Z0-9_]*-\d{1,4}[A-Z]?)\b")
_DATE_ENTRY_RE = re.compile(r"^\s*[-*]\s+Date:\s*(?P<date>\d{4}-\d{2}-\d{2})\s*$", re.IGNORECASE)
_POLICY_SNAPSHOT_RE = re.compile(
    r"^(?P<slug>[a-z0-9-]+)_v(?P<version>\d+(?:\.\d+)*)_approved_(?P<approval_date>\d{4}-\d{2}-\d{2})\.md$"
)
_POLICY_REGISTER_PATH = "program/policy-register.md"
_POLICY_APPROVAL_RECORDS_PATH = "program/records/policy-approval-records.md"
_POLICY_WORKING_PREFIX = "program/policies/"
_POLICY_SNAPSHOT_PREFIX = "program/approved/policies/"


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


@dataclass(frozen=True, slots=True)
class PolicySnapshotInfo:
    path: str
    doc_id: str
    slug: str
    version: str
    version_parts: tuple[int, ...]
    approval_date: str


@dataclass(frozen=True, slots=True)
class PolicyMismatch:
    category: str
    policy: str
    detail: str
    working_path: str | None = None
    snapshot_path: str | None = None


@dataclass(frozen=True, slots=True)
class _PolicyArtifacts:
    relationships: tuple[RelationshipRecord, ...]
    mismatches: tuple[PolicyMismatch, ...]
    stats: dict[str, Any]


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
            raise ExtractorError(f"unsupported extractor configured for {binding.path}: {binding.extractor}")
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
    policy_artifacts = _derive_policy_artifacts(markdown_result.documents, parsed_by_path, ordered_items)
    ordered_relationships = tuple(
        sorted(
            [
                *extractor_relationships,
                *parent_relationships,
                *item_reference_relationships,
                *policy_artifacts.relationships,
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
            "policy_relationships": policy_artifacts.stats["total_relationships"],
            "policy_mismatches": policy_artifacts.stats["mismatch_count"],
            "items_by_kind": {key: item_counter[key] for key in sorted(item_counter)},
            "items_by_extractor": {key: extractor_counter[key] for key in sorted(extractor_counter)},
            "duplicate_item_ids": sorted(duplicate_item_ids),
        },
        reports={
            "policy-register-mismatches.md": render_policy_register_mismatches_report(policy_artifacts),
        },
    )


def render_policy_register_mismatches_report(result: _PolicyArtifacts) -> str:
    """Render a stable diagnostics report for policy register and snapshot mismatches."""
    lines = [
        "# Policy register mismatch report",
        "",
        "Generated by `repoctl index build`.",
        "",
        f"- Working policy documents: {result.stats['working_policy_documents']}",
        f"- Approved policy snapshots: {result.stats['approved_policy_snapshots']}",
        f"- Policy register rows: {result.stats['policy_register_rows']}",
        f"- Policy approval table rows: {result.stats['policy_approval_rows']}",
        f"- Policy relationships emitted: {result.stats['total_relationships']}",
        f"- Mismatches: {result.stats['mismatch_count']}",
        "",
    ]
    if not result.mismatches:
        lines.append("No policy register mismatches detected.")
        lines.append("")
        return "\n".join(lines)

    grouped: dict[str, list[PolicyMismatch]] = defaultdict(list)
    for mismatch in sorted(result.mismatches, key=_policy_mismatch_sort_key):
        grouped[mismatch.category].append(mismatch)

    for category in sorted(grouped):
        lines.append(f"## {_humanize_category(category)}")
        lines.append("")
        for mismatch in grouped[category]:
            lines.append(f"- Policy: {mismatch.policy}")
            if mismatch.working_path is not None:
                lines.append(f"  - Working path: `{mismatch.working_path}`")
            if mismatch.snapshot_path is not None:
                lines.append(f"  - Snapshot path: `{mismatch.snapshot_path}`")
            lines.append(f"  - Detail: {mismatch.detail}")
        lines.append("")
    return "\n".join(lines)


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
            item_key = _derive_table_item_key(binding.item_kind, row)
            if item_key is None:
                continue
            fields_json = _build_table_fields_json(parsed, table, row_ordinal, headers, row)
            title = _derive_table_title(binding.item_kind, row)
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
                status=_select_scalar(row, "status"),
                owner=_select_scalar(row, "owner", "reviewer"),
                priority=_select_scalar(row, "priority", "severity_priority", "severity"),
                target_date=_select_scalar(
                    row,
                    "target",
                    "target_date",
                    "approval_date",
                    "effective_date",
                ),
                review_date=_select_scalar(
                    row,
                    "review_date",
                    "next_review_date",
                    "completion_date",
                ),
                fields_json=fields_json,
            )
            items.append(item)
    return _ExtractedItems(extractor_name=binding.extractor, items=tuple(items))


def _extract_policy_register_items(root: Path, binding: ExtractorBinding, parsed: ParsedMarkdownDocument) -> _ExtractedItems:
    if binding.item_kind is None:
        raise ExtractorError(f"policy register extractor requires item_kind for {parsed.document.path}")

    items: list[RecordItem] = []
    found_policy_table = False
    for table in sorted(parsed.tables, key=lambda entry: (entry.line_start, entry.ordinal)):
        parsed_table = _parse_markdown_table(table)
        if parsed_table is None:
            continue
        headers, rows = parsed_table
        if "working_file" not in headers or "latest_approved_snapshot" not in headers:
            continue
        found_policy_table = True
        anchor = _anchor_for_line(parsed, table.line_start)
        for row_ordinal, row in enumerate(rows):
            item_key = _derive_table_item_key(binding.item_kind, row)
            if item_key is None:
                continue
            fields_json = _build_policy_register_fields_json(parsed, table, row_ordinal, headers, row)
            item = build_record_item(
                item_kind=binding.item_kind,
                item_key=item_key,
                title=_derive_table_title(binding.item_kind, row),
                provenance=ParentProvenance(
                    parent_doc_id=parsed.document.doc_id,
                    parent_path=parsed.document.path,
                    anchor=anchor,
                    line_start=table.line_start + 2 + row_ordinal,
                    line_end=table.line_start + 2 + row_ordinal,
                ),
                status=_select_scalar(row, "status"),
                owner=_select_scalar(row, "owner"),
                priority=None,
                target_date=_select_scalar(row, "approval_date"),
                review_date=_select_scalar(row, "next_review_date"),
                fields_json=fields_json,
            )
            items.append(item)

    if not found_policy_table:
        raise ExtractorError(f"policy register table was not found in {parsed.document.path}")
    return _ExtractedItems(extractor_name=binding.extractor, items=tuple(items))


def _extract_policy_approval_records(root: Path, binding: ExtractorBinding, parsed: ParsedMarkdownDocument) -> _ExtractedItems:
    approval_rows = _load_policy_approval_rows(parsed)
    if not approval_rows:
        raise ExtractorError(f"policy approval record table was not found in {parsed.document.path}")
    return _ExtractedItems(extractor_name=binding.extractor, items=())


def _extract_section_items(root: Path, binding: ExtractorBinding, parsed: ParsedMarkdownDocument) -> _ExtractedItems:
    if binding.item_kind is None:
        return _ExtractedItems(extractor_name=binding.extractor, items=())

    lines = _read_lines(root / parsed.document.path)
    if binding.item_kind == "management_review":
        return _ExtractedItems(
            extractor_name=binding.extractor,
            items=tuple(_extract_management_review_entries(parsed, lines, binding.item_kind)),
        )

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
            title=_derive_section_title(binding.item_kind, heading.heading, field_map, item_key),
            provenance=ParentProvenance(
                parent_doc_id=parsed.document.doc_id,
                parent_path=parsed.document.path,
                anchor=heading.anchor,
                line_start=heading.line_start,
                line_end=heading.line_end,
            ),
            status=_select_scalar(field_map, "status"),
            owner=_select_scalar(field_map, "owner", "reviewer"),
            priority=_select_scalar(field_map, "priority", "severity", "severity_priority"),
            target_date=_select_scalar(
                field_map,
                "target_date",
                "target_resolution_revisit_date",
                "date_opened",
            ),
            review_date=_select_scalar(
                field_map,
                "review_date",
                "next_review_date",
                "completion_date",
                "closed_date",
            ),
            fields_json=_build_section_fields_json(parsed, heading.heading, field_map, item_key),
        )
        items.append(item)
    return _ExtractedItems(extractor_name=binding.extractor, items=tuple(items))


def _extract_management_review_entries(
    parsed: ParsedMarkdownDocument,
    lines: Sequence[str],
    item_kind: str,
) -> list[RecordItem]:
    items: list[RecordItem] = []
    start_line: int | None = None

    for line_number, line in enumerate(lines, start=1):
        if _DATE_ENTRY_RE.match(line) and not _line_in_template_section(parsed, line_number):
            if start_line is not None:
                items.append(_build_management_review_item(parsed, lines, start_line, line_number - 1, item_kind))
            start_line = line_number
    if start_line is not None:
        items.append(_build_management_review_item(parsed, lines, start_line, len(lines), item_kind))
    return items


def _build_management_review_item(
    parsed: ParsedMarkdownDocument,
    lines: Sequence[str],
    line_start: int,
    line_end: int,
    item_kind: str,
) -> RecordItem:
    block_lines = lines[line_start - 1 : line_end]
    field_map = _parse_section_fields(block_lines)
    date_value = _select_scalar(field_map, "date")
    if date_value is None:
        raise ExtractorError(f"management review entry is missing Date: {parsed.document.path}:{line_start}")
    anchor = _anchor_for_line(parsed, line_start)
    return build_record_item(
        item_kind=item_kind,
        item_key=date_value,
        title=f"Management review {date_value}",
        provenance=ParentProvenance(
            parent_doc_id=parsed.document.doc_id,
            parent_path=parsed.document.path,
            anchor=anchor,
            line_start=line_start,
            line_end=line_end,
        ),
        status=_select_scalar(field_map, "status"),
        owner=_select_scalar(field_map, "owner", "reviewer", "participants"),
        priority=None,
        target_date=_select_scalar(field_map, "date"),
        review_date=_select_scalar(field_map, "next_review_date"),
        fields_json=_build_section_fields_json(parsed, "management_review", field_map, date_value),
    )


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
                relation = _relation_for_item_reference(item, target_item, field_name)
                relationship = _build_item_reference_relationship(item, target_item, relation, field_name, text_value)
                if relationship.relationship_id in seen_relationship_ids:
                    continue
                seen_relationship_ids.add(relationship.relationship_id)
                relationships.append(relationship)
    return tuple(sorted(relationships, key=_relationship_sort_key))


def _derive_policy_artifacts(
    documents: Sequence[DocumentRecord],
    parsed_by_path: Mapping[str, ParsedMarkdownDocument],
    items: Sequence[RecordItem],
) -> _PolicyArtifacts:
    document_by_path = {document.path: document for document in documents}
    working_documents = {
        path: document
        for path, document in document_by_path.items()
        if path.startswith(_POLICY_WORKING_PREFIX) and document.extension == ".md"
    }
    snapshot_infos: list[PolicySnapshotInfo] = []
    mismatches: list[PolicyMismatch] = []

    for document in documents:
        if not document.path.startswith(_POLICY_SNAPSHOT_PREFIX) or document.extension != ".md":
            continue
        snapshot_info = _parse_policy_snapshot_info(document)
        if snapshot_info is None:
            mismatches.append(
                PolicyMismatch(
                    category="snapshot_filename_parse",
                    policy=document.path,
                    detail="Approved policy snapshot filename did not match the expected pattern `<slug>_v<version>_approved_<YYYY-MM-DD>.md`.",
                    snapshot_path=document.path,
                )
            )
            continue
        snapshot_infos.append(snapshot_info)

    snapshots_by_slug: dict[str, list[PolicySnapshotInfo]] = defaultdict(list)
    for snapshot_info in snapshot_infos:
        snapshots_by_slug[snapshot_info.slug].append(snapshot_info)

    register_items = [item for item in items if item.item_kind == "policy_register_row"]
    register_by_working_path: dict[str, RecordItem] = {}
    register_by_slug: dict[str, RecordItem] = {}

    for item in register_items:
        row = _raw_policy_row(item)
        policy_title = coerce_scalar(row.get("policy")) or item.title or item.item_key
        working_path = _clean_repo_value(row.get("working_file"))
        snapshot_path = _clean_repo_value(row.get("latest_approved_snapshot"))
        register_version = coerce_scalar(row.get("latest_approved_version"))
        register_approval_date = coerce_scalar(row.get("approval_date"))
        register_next_review_date = coerce_scalar(row.get("next_review_date"))
        register_owner = coerce_scalar(row.get("owner"))
        register_status = coerce_scalar(row.get("status"))
        slug = _policy_slug_from_working_path(working_path) or _policy_slug_from_snapshot_path(snapshot_path) or _policy_slug_from_title(policy_title)

        if working_path is None:
            mismatches.append(
                PolicyMismatch(
                    category="register_missing_working_path",
                    policy=policy_title,
                    detail="Policy register row is missing `Working file`.",
                    snapshot_path=snapshot_path,
                )
            )
        else:
            register_by_working_path[working_path] = item
            if slug is None:
                mismatches.append(
                    PolicyMismatch(
                        category="register_slug_parse",
                        policy=policy_title,
                        detail="Could not derive a stable policy slug from the working file path.",
                        working_path=working_path,
                        snapshot_path=snapshot_path,
                    )
                )
            else:
                register_by_slug[slug] = item

            working_document = document_by_path.get(working_path)
            if working_document is None:
                mismatches.append(
                    PolicyMismatch(
                        category="missing_working_document",
                        policy=policy_title,
                        detail="Policy register working file does not resolve to an indexed document.",
                        working_path=working_path,
                        snapshot_path=snapshot_path,
                    )
                )
            else:
                _compare_policy_metadata(
                    mismatches,
                    policy_title,
                    "working_metadata",
                    working_document,
                    {
                        "owner": register_owner,
                        "status": register_status,
                        "version": register_version,
                        "approval_date": register_approval_date,
                        "next_review_date": register_next_review_date,
                        "latest_approved_snapshot": snapshot_path,
                    },
                    working_path=working_path,
                    snapshot_path=snapshot_path,
                )

        snapshot_document = document_by_path.get(snapshot_path) if snapshot_path else None
        snapshot_info = _parse_policy_snapshot_path(snapshot_path) if snapshot_path else None
        if snapshot_path and snapshot_document is None:
            mismatches.append(
                PolicyMismatch(
                    category="missing_snapshot_document",
                    policy=policy_title,
                    detail="Policy register latest approved snapshot does not resolve to an indexed document.",
                    working_path=working_path,
                    snapshot_path=snapshot_path,
                )
            )
        if snapshot_path and snapshot_info is None:
            mismatches.append(
                PolicyMismatch(
                    category="snapshot_filename_parse",
                    policy=policy_title,
                    detail="Policy register latest approved snapshot path does not match the expected filename convention.",
                    working_path=working_path,
                    snapshot_path=snapshot_path,
                )
            )
        if snapshot_info is not None:
            if register_version and register_version != snapshot_info.version:
                mismatches.append(
                    PolicyMismatch(
                        category="register_vs_snapshot_filename",
                        policy=policy_title,
                        detail=(
                            f"Policy register `Latest approved version` is `{register_version}`, but the latest approved snapshot filename encodes version `{snapshot_info.version}`."
                        ),
                        working_path=working_path,
                        snapshot_path=snapshot_path,
                    )
                )
            if register_approval_date and register_approval_date != snapshot_info.approval_date:
                mismatches.append(
                    PolicyMismatch(
                        category="register_vs_snapshot_filename",
                        policy=policy_title,
                        detail=(
                            f"Policy register `Approval date` is `{register_approval_date}`, but the latest approved snapshot filename encodes approval date `{snapshot_info.approval_date}`."
                        ),
                        working_path=working_path,
                        snapshot_path=snapshot_path,
                    )
                )
        if snapshot_document is not None:
            _compare_policy_metadata(
                mismatches,
                policy_title,
                "snapshot_metadata",
                snapshot_document,
                {
                    "owner": register_owner,
                    "status": register_status,
                    "version": register_version,
                    "approval_date": register_approval_date,
                    "next_review_date": register_next_review_date,
                },
                working_path=working_path,
                snapshot_path=snapshot_path,
            )

        if snapshot_path is None and slug is not None and snapshots_by_slug.get(slug):
            mismatches.append(
                PolicyMismatch(
                    category="register_missing_snapshot_path",
                    policy=policy_title,
                    detail="Policy register latest approved snapshot is blank even though approved snapshot files exist for this policy slug.",
                    working_path=working_path,
                )
            )

    approval_rows = _load_policy_approval_rows(parsed_by_path.get(_POLICY_APPROVAL_RECORDS_PATH))
    approval_by_slug = {
        slug: row
        for slug, row in (
            (_policy_slug_from_title(coerce_scalar(row.get("document")) or ""), row) for row in approval_rows
        )
        if slug is not None and "policy" in (coerce_scalar(row.get("document")) or "").lower()
    }

    for slug, register_item in sorted(register_by_slug.items()):
        row = _raw_policy_row(register_item)
        policy_title = coerce_scalar(row.get("policy")) or register_item.title or slug
        working_path = _clean_repo_value(row.get("working_file"))
        snapshot_path = _clean_repo_value(row.get("latest_approved_snapshot"))
        approval_row = approval_by_slug.get(slug)
        if approval_row is None:
            mismatches.append(
                PolicyMismatch(
                    category="missing_policy_approval_row",
                    policy=policy_title,
                    detail="Policy register row was not found in the policy approval record table.",
                    working_path=working_path,
                    snapshot_path=snapshot_path,
                )
            )
            continue
        _compare_register_to_approval_row(
            mismatches,
            policy_title,
            row,
            approval_row,
            working_path=working_path,
            snapshot_path=snapshot_path,
        )

    for approval_slug, approval_row in sorted(approval_by_slug.items()):
        if approval_slug in register_by_slug:
            continue
        policy_title = coerce_scalar(approval_row.get("document")) or approval_slug
        mismatches.append(
            PolicyMismatch(
                category="approval_table_only",
                policy=policy_title,
                detail="Policy approval record table contains a policy row that is missing from the policy register.",
            )
        )

    relationships: list[RelationshipRecord] = []
    for slug, snapshot_group in sorted(snapshots_by_slug.items()):
        ordered_snapshots = sorted(snapshot_group, key=_policy_snapshot_sort_key, reverse=True)
        register_item = register_by_slug.get(slug)
        register_row = _raw_policy_row(register_item) if register_item is not None else {}
        register_snapshot_path = _clean_repo_value(register_row.get("latest_approved_snapshot"))
        working_path = _clean_repo_value(register_row.get("working_file")) or f"{_POLICY_WORKING_PREFIX}{slug}.md"
        working_document = working_documents.get(working_path)

        if working_document is None:
            mismatches.append(
                PolicyMismatch(
                    category="snapshot_missing_working_pair",
                    policy=coerce_scalar(register_row.get("policy")) or slug,
                    detail="Approved snapshot exists, but the matching working policy document could not be found.",
                    working_path=working_path,
                    snapshot_path=ordered_snapshots[0].path,
                )
            )
            continue

        latest_snapshot = ordered_snapshots[0]
        if register_snapshot_path is not None and latest_snapshot.path != register_snapshot_path:
            mismatches.append(
                PolicyMismatch(
                    category="register_vs_discovered_latest_snapshot",
                    policy=coerce_scalar(register_row.get("policy")) or working_document.title or slug,
                    detail=(
                        f"Policy register points to `{register_snapshot_path}`, but the newest discovered approved snapshot file is `{latest_snapshot.path}`. The register mapping remains authoritative."
                    ),
                    working_path=working_path,
                    snapshot_path=register_snapshot_path,
                )
            )

        effective_latest_snapshot = next(
            (snapshot for snapshot in ordered_snapshots if snapshot.path == register_snapshot_path),
            None,
        ) or latest_snapshot

        relationships.append(
            _build_document_relationship(
                from_id=working_document.doc_id,
                relation="working_version_of",
                to_id=effective_latest_snapshot.doc_id,
                evidence_json={
                    "kind": "policy_working_snapshot_mapping",
                    "working_path": working_document.path,
                    "snapshot_path": effective_latest_snapshot.path,
                    "policy_slug": slug,
                    "latest_approved": True,
                    "mapping_source": "policy_register" if register_snapshot_path is not None else "filename_order",
                },
            )
        )

        for snapshot in ordered_snapshots:
            relationships.append(
                _build_document_relationship(
                    from_id=snapshot.doc_id,
                    relation="approved_snapshot_of",
                    to_id=working_document.doc_id,
                    evidence_json={
                        "kind": "policy_snapshot_mapping",
                        "working_path": working_document.path,
                        "snapshot_path": snapshot.path,
                        "policy_slug": slug,
                        "latest_approved": snapshot.path == effective_latest_snapshot.path,
                        "mapping_source": "policy_register" if snapshot.path == register_snapshot_path else "filename_order",
                        "snapshot_version": snapshot.version,
                        "snapshot_approval_date": snapshot.approval_date,
                    },
                )
            )

        for newer, older in zip(ordered_snapshots, ordered_snapshots[1:]):
            relationships.append(
                _build_document_relationship(
                    from_id=newer.doc_id,
                    relation="supersedes_snapshot",
                    to_id=older.doc_id,
                    evidence_json={
                        "kind": "policy_snapshot_sequence",
                        "policy_slug": slug,
                        "newer_snapshot": newer.path,
                        "older_snapshot": older.path,
                        "newer_version": newer.version,
                        "older_version": older.version,
                    },
                )
            )

    for working_path, working_document in sorted(working_documents.items()):
        if working_path in register_by_working_path:
            continue
        mismatches.append(
            PolicyMismatch(
                category="missing_policy_register_row",
                policy=working_document.title or working_path,
                detail="Working policy document is missing from the policy register.",
                working_path=working_path,
            )
        )

    ordered_relationships = tuple(sorted(_dedupe_relationships(relationships), key=_relationship_sort_key))
    ordered_mismatches = tuple(sorted(mismatches, key=_policy_mismatch_sort_key))
    return _PolicyArtifacts(
        relationships=ordered_relationships,
        mismatches=ordered_mismatches,
        stats={
            "working_policy_documents": len(working_documents),
            "approved_policy_snapshots": len(snapshot_infos),
            "policy_register_rows": len(register_items),
            "policy_approval_rows": len(approval_rows),
            "total_relationships": len(ordered_relationships),
            "mismatch_count": len(ordered_mismatches),
        },
    )


def _compare_register_to_approval_row(
    mismatches: list[PolicyMismatch],
    policy_title: str,
    register_row: Mapping[str, Any],
    approval_row: Mapping[str, Any],
    *,
    working_path: str | None,
    snapshot_path: str | None,
) -> None:
    comparisons = (
        ("owner", "owner"),
        ("approval_date", "approval_date"),
        ("next_review_date", "next_review_date"),
        ("status", "status"),
    )
    for register_field, approval_field in comparisons:
        register_value = coerce_scalar(register_row.get(register_field))
        approval_value = coerce_scalar(approval_row.get(approval_field))
        if register_value is None or approval_value is None:
            continue
        if not _text_values_match(register_value, approval_value):
            mismatches.append(
                PolicyMismatch(
                    category="register_vs_policy_approval_table",
                    policy=policy_title,
                    detail=(
                        f"Policy register `{register_field}` is `{register_value}`, but policy approval records `{approval_field}` is `{approval_value}`."
                    ),
                    working_path=working_path,
                    snapshot_path=snapshot_path,
                )
            )


def _compare_policy_metadata(
    mismatches: list[PolicyMismatch],
    policy_title: str,
    category_prefix: str,
    document: DocumentRecord,
    expected_fields: Mapping[str, str | None],
    *,
    working_path: str | None,
    snapshot_path: str | None,
) -> None:
    metadata_fields = _document_markdown_metadata(document)
    for field_name, expected_value in expected_fields.items():
        if expected_value is None:
            continue
        observed_value = coerce_scalar(metadata_fields.get(field_name))
        if observed_value is None:
            continue
        if not _text_values_match(expected_value, observed_value):
            mismatches.append(
                PolicyMismatch(
                    category=f"register_vs_{category_prefix}",
                    policy=policy_title,
                    detail=(
                        f"Policy register `{field_name}` is `{expected_value}`, but `{document.path}` metadata has `{observed_value}`."
                    ),
                    working_path=working_path,
                    snapshot_path=snapshot_path,
                )
            )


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
    parsed: ParsedMarkdownDocument,
    table: TableBlock,
    row_ordinal: int,
    headers: Sequence[str],
    row: dict[str, str],
) -> dict[str, Any]:
    return {
        "extractor_type": "table_row",
        "table_ordinal": table.ordinal,
        "table_headers": list(headers),
        "row_ordinal": row_ordinal,
        "row_line": table.line_start + 2 + row_ordinal,
        "raw_row": dict(row),
        "related_item_keys": extract_related_item_keys(row, exclude=[_derive_table_item_key_guess(row)]),
    }


def _build_policy_register_fields_json(
    parsed: ParsedMarkdownDocument,
    table: TableBlock,
    row_ordinal: int,
    headers: Sequence[str],
    row: dict[str, str],
) -> dict[str, Any]:
    normalized_row = {key: _clean_repo_value(value) or "" for key, value in row.items()}
    working_path = _clean_repo_value(row.get("working_file"))
    snapshot_path = _clean_repo_value(row.get("latest_approved_snapshot"))
    snapshot_info = _parse_policy_snapshot_path(snapshot_path)
    return {
        "extractor_type": "policy_register_row",
        "table_ordinal": table.ordinal,
        "table_headers": list(headers),
        "row_ordinal": row_ordinal,
        "row_line": table.line_start + 2 + row_ordinal,
        "raw_row": normalized_row,
        "working_file": working_path,
        "latest_approved_snapshot": snapshot_path,
        "policy_slug": _policy_slug_from_working_path(working_path) or _policy_slug_from_snapshot_path(snapshot_path),
        "snapshot_filename_version": snapshot_info.version if snapshot_info is not None else None,
        "snapshot_filename_approval_date": snapshot_info.approval_date if snapshot_info is not None else None,
        "related_item_keys": [],
    }


def _build_section_fields_json(
    parsed: ParsedMarkdownDocument,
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


def _derive_table_item_key(item_kind: str, row: dict[str, str]) -> str | None:
    direct_keys = ["id", "control_id", "item_id"]
    if item_kind == "policy_register_row":
        direct_keys = ["working_file", "policy", "latest_approved_snapshot"]
    for key in direct_keys:
        value = coerce_scalar(row.get(key))
        if value:
            return value
    return None


def _derive_table_item_key_guess(row: dict[str, str]) -> str | None:
    for key in ("id", "control_id", "item_id", "working_file", "policy"):
        value = coerce_scalar(row.get(key))
        if value:
            return value
    return None


def _derive_table_title(item_kind: str, row: dict[str, str]) -> str | None:
    for key in _title_keys_for_item_kind(item_kind):
        value = coerce_scalar(row.get(key))
        if value:
            return value
    return _derive_table_item_key(item_kind, row)


def _derive_section_title(item_kind: str, heading_text: str, field_map: dict[str, Any], item_key: str) -> str | None:
    for key in _title_keys_for_item_kind(item_kind):
        value = _select_scalar(field_map, key)
        if value:
            return value
    cleaned_heading = heading_text.strip()
    if cleaned_heading.upper() == item_key.upper() or cleaned_heading.lower().startswith("entry:"):
        if item_kind == "corrective_action":
            return _select_scalar(field_map, "action") or item_key
        if item_kind == "management_review":
            return f"Management review {item_key}"
        return item_key
    return cleaned_heading


def _title_keys_for_item_kind(item_kind: str) -> tuple[str, ...]:
    mapping = {
        "control": ("control_name", "title", "control_statement"),
        "risk": ("risk", "title", "notes"),
        "concern": ("title", "why_it_matters", "current_focus"),
        "remediation": ("issue", "title", "resolution_notes"),
        "tracker_item": ("work_item", "title", "notes"),
        "initiative": ("initiative", "title", "why_it_matters"),
        "exception": ("title", "requirement", "scope"),
        "corrective_action": ("title", "action", "source"),
        "management_review": ("title", "date"),
        "policy_register_row": ("policy", "working_file", "latest_approved_snapshot"),
    }
    return mapping.get(item_kind, ("title",))


def _extract_section_item_key(heading_text: str, section_lines: Sequence[str]) -> str | None:
    match = _SEMANTIC_ID_RE.search(heading_text.upper())
    if match:
        return match.group(1)
    field_map = _parse_section_fields(section_lines[1:]) if len(section_lines) > 1 else {}
    return _select_scalar(field_map, "id", "date")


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


def _line_in_template_section(parsed: ParsedMarkdownDocument, line_number: int) -> bool:
    for heading in parsed.headings:
        if heading.line_start <= line_number <= heading.line_end:
            return "template" in heading.heading.lower()
    return False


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


def _relation_for_item_reference(source_item: RecordItem, target_item: RecordItem, field_name: str) -> str:
    lowered = field_name.lower()
    if "supersede" in lowered:
        return "supersedes_item"
    if source_item.item_kind == "remediation" and target_item.item_kind in {"risk", "concern"}:
        return "tracks_remediation_for"
    if "control" in lowered and target_item.item_kind == "control":
        return "related_to_control"
    if "risk" in lowered and target_item.item_kind == "risk":
        return "related_to_risk"
    if "exception" in lowered and target_item.item_kind == "exception":
        return "related_to_exception"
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


def _build_document_relationship(
    *,
    from_id: str,
    relation: str,
    to_id: str,
    evidence_json: dict[str, Any],
) -> RelationshipRecord:
    return RelationshipRecord(
        relationship_id=_build_relationship_id(
            from_id=from_id,
            from_kind="document",
            relation=relation,
            to_id=to_id,
            to_kind="document",
            to_path=None,
            source_type="rule",
            evidence_json=evidence_json,
        ),
        from_id=from_id,
        from_kind="document",
        relation=relation,
        to_id=to_id,
        to_kind="document",
        to_path=None,
        source_type="rule",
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


def _dedupe_relationships(relationships: Sequence[RelationshipRecord]) -> tuple[RelationshipRecord, ...]:
    deduped: dict[str, RelationshipRecord] = {}
    for relationship in relationships:
        deduped.setdefault(relationship.relationship_id, relationship)
    return tuple(deduped.values())


def _raw_policy_row(item: RecordItem | None) -> Mapping[str, Any]:
    if item is None:
        return {}
    raw_row = item.fields_json.get("raw_row")
    if isinstance(raw_row, Mapping):
        return raw_row
    return {}


def _load_policy_approval_rows(parsed: ParsedMarkdownDocument | None) -> tuple[dict[str, str], ...]:
    if parsed is None:
        return ()
    rows: list[dict[str, str]] = []
    for table in sorted(parsed.tables, key=lambda entry: (entry.line_start, entry.ordinal)):
        parsed_table = _parse_markdown_table(table)
        if parsed_table is None:
            continue
        headers, table_rows = parsed_table
        if "document" not in headers or "approval_date" not in headers:
            continue
        rows.extend(dict(row) for row in table_rows)
    return tuple(rows)


def _document_markdown_metadata(document: DocumentRecord) -> Mapping[str, Any]:
    metadata_json = document.metadata_json or {}
    markdown = metadata_json.get("markdown") if isinstance(metadata_json, Mapping) else None
    metadata_fields = markdown.get("metadata_fields") if isinstance(markdown, Mapping) else None
    return metadata_fields if isinstance(metadata_fields, Mapping) else {}


def _parse_policy_snapshot_info(document: DocumentRecord) -> PolicySnapshotInfo | None:
    snapshot_info = _parse_policy_snapshot_path(document.path)
    if snapshot_info is None:
        return None
    return PolicySnapshotInfo(
        path=document.path,
        doc_id=document.doc_id,
        slug=snapshot_info.slug,
        version=snapshot_info.version,
        version_parts=snapshot_info.version_parts,
        approval_date=snapshot_info.approval_date,
    )


def _parse_policy_snapshot_path(path: str | None) -> PolicySnapshotInfo | None:
    if path is None:
        return None
    cleaned_path = _clean_repo_value(path)
    if cleaned_path is None or not cleaned_path.startswith(_POLICY_SNAPSHOT_PREFIX):
        return None
    match = _POLICY_SNAPSHOT_RE.fullmatch(Path(cleaned_path).name)
    if match is None:
        return None
    version = match.group("version")
    return PolicySnapshotInfo(
        path=cleaned_path,
        doc_id=f"doc:{cleaned_path}",
        slug=match.group("slug"),
        version=version,
        version_parts=tuple(int(part) for part in version.split(".")),
        approval_date=match.group("approval_date"),
    )


def _policy_slug_from_working_path(path: str | None) -> str | None:
    cleaned_path = _clean_repo_value(path)
    if cleaned_path is None or not cleaned_path.startswith(_POLICY_WORKING_PREFIX):
        return None
    return Path(cleaned_path).stem


def _policy_slug_from_snapshot_path(path: str | None) -> str | None:
    snapshot_info = _parse_policy_snapshot_path(path)
    return snapshot_info.slug if snapshot_info is not None else None


def _policy_slug_from_title(title: str | None) -> str | None:
    cleaned_title = coerce_scalar(title)
    if cleaned_title is None:
        return None
    slug = cleaned_title.lower().replace("&", " and ")
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    slug = re.sub(r"-+", "-", slug).strip("-")
    return slug or None


def _policy_snapshot_sort_key(snapshot: PolicySnapshotInfo) -> tuple[tuple[int, ...], str, str]:
    return snapshot.version_parts, snapshot.approval_date, snapshot.path


def _policy_mismatch_sort_key(mismatch: PolicyMismatch) -> tuple[str, str, str, str, str]:
    return (
        mismatch.category,
        mismatch.policy,
        mismatch.working_path or "",
        mismatch.snapshot_path or "",
        mismatch.detail,
    )


def _text_values_match(left: str, right: str) -> bool:
    return _normalize_compare_value(left) == _normalize_compare_value(right)


def _normalize_compare_value(value: str) -> str:
    normalized = _clean_repo_value(value) or ""
    normalized = normalized.lower().replace("_", " ")
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized.strip()


def _humanize_category(category: str) -> str:
    return category.replace("_", " ").strip().title()


def _clean_repo_value(value: Any) -> str | None:
    text = coerce_scalar(value)
    if text is None:
        return None
    if len(text) >= 2 and text.startswith("`") and text.endswith("`"):
        return text[1:-1].strip() or None
    return text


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
    "control_catalog": _extract_table_items,
    "policy_register": _extract_policy_register_items,
    "policy_approval_records": _extract_policy_approval_records,
    "section_records": _extract_section_items,
}
