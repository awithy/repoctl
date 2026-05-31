"""Record-item extraction helpers for repoctl."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Iterable, Mapping, Sequence

from repoctl.models import RecordItem, RelationshipRecord
from repoctl.util import normalize_item_kind

_SEMANTIC_ID_SCAN_RE = re.compile(r"\b([A-Z][A-Z0-9_]*-\d{1,4}[A-Z]?)\b")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_STATUS_ALIASES = {
    "in progress": "in_progress",
    "in-progress": "in_progress",
    "not started": "open",
    "to do": "open",
    "todo": "open",
    "done at baseline / now operational": "done",
}

_PRIORITY_ALIASES = {
    "critical": "critical",
    "high": "high",
    "medium": "medium",
    "low": "low",
    "planned": "planned",
    "parked": "parked",
}


class ItemExtractionError(ValueError):
    """Raised when deterministic record-item extraction cannot proceed."""


@dataclass(frozen=True, slots=True)
class ParentProvenance:
    """Stable parent-document provenance for an extracted item."""

    parent_doc_id: str
    parent_path: str
    anchor: str | None
    line_start: int | None
    line_end: int | None


def build_item_id(item_kind: str, item_key: str) -> str:
    """Build a deterministic item ID from item kind and key."""
    normalized_kind = normalize_item_kind(item_kind)
    normalized_key = normalize_item_key(item_key)
    return f"item:{normalized_kind}:{normalized_key}"


def normalize_item_key(value: str | None) -> str:
    """Normalize an item key for deterministic item IDs."""
    if value is None:
        raise ItemExtractionError("item key must not be null")
    text = str(value).strip().replace("–", "-").replace("—", "-")
    text = _strip_wrapping_code_quotes(text)
    if not text:
        raise ItemExtractionError("item key must not be empty")
    if _SEMANTIC_ID_SCAN_RE.fullmatch(text.upper()):
        return text.upper()
    slug = text.lower().replace("/", "-")
    slug = re.sub(r"\s+", "-", slug)
    slug = re.sub(r"[^a-z0-9._-]", "-", slug)
    slug = re.sub(r"-+", "-", slug).strip("-.")
    if not slug:
        raise ItemExtractionError(f"item key did not normalize to a usable value: {value!r}")
    return slug


def normalize_item_status(value: str | None) -> str | None:
    """Normalize a free-form item status into a stable lowercase token."""
    if value is None:
        return None
    text = _clean_inline_value(value)
    if not text:
        return None
    lowered = re.sub(r"\s+", " ", text.lower())
    normalized = _STATUS_ALIASES.get(lowered, lowered)
    normalized = re.sub(r"[^a-z0-9]+", "_", normalized).strip("_")
    return normalized or None


def normalize_item_priority(value: str | None) -> str | None:
    """Normalize a free-form priority/severity label into a stable token."""
    if value is None:
        return None
    text = _clean_inline_value(value)
    if not text:
        return None
    lowered = re.sub(r"\s+", " ", text.lower())
    normalized = _PRIORITY_ALIASES.get(lowered, lowered)
    normalized = re.sub(r"[^a-z0-9]+", "_", normalized).strip("_")
    return normalized or None


def normalize_item_owner(value: str | None) -> str | None:
    """Normalize owner/reviewer text while preserving original casing semantics."""
    if value is None:
        return None
    text = _clean_inline_value(value)
    if not text:
        return None
    return re.sub(r"\s+", " ", text)


def normalize_date_value(value: str | None) -> str | None:
    """Normalize a date-only value into the repoctl timestamp shape when possible."""
    if value is None:
        return None
    text = _clean_inline_value(value)
    if not text:
        return None
    if not _DATE_RE.fullmatch(text):
        return None
    return f"{text}T00:00:00Z"


def extract_related_item_keys(values: Mapping[str, Any] | Sequence[Any], *, exclude: Iterable[str] = ()) -> list[str]:
    """Extract semantic IDs mentioned in a row/section field mapping."""
    excluded = {normalize_item_key(value) for value in exclude if value}
    found: list[str] = []
    seen: set[str] = set()
    for text in _flatten_strings(values):
        for match in _SEMANTIC_ID_SCAN_RE.finditer(text.upper()):
            item_key = normalize_item_key(match.group(1))
            if item_key in excluded or item_key in seen:
                continue
            seen.add(item_key)
            found.append(item_key)
    return found


def build_record_item(
    *,
    item_kind: str,
    item_key: str,
    title: str | None,
    provenance: ParentProvenance,
    status: str | None,
    owner: str | None,
    priority: str | None,
    target_date: str | None,
    review_date: str | None,
    fields_json: Mapping[str, Any] | None = None,
) -> RecordItem:
    """Create a validated RecordItem with deterministic normalization applied."""
    normalized_kind = normalize_item_kind(item_kind)
    normalized_key = normalize_item_key(item_key)
    return RecordItem(
        item_id=build_item_id(normalized_kind, normalized_key),
        item_kind=normalized_kind,
        item_key=normalized_key,
        title=_clean_inline_value(title) if title is not None else None,
        parent_doc_id=provenance.parent_doc_id,
        parent_path=provenance.parent_path,
        anchor=provenance.anchor,
        status=normalize_item_status(status),
        owner=normalize_item_owner(owner),
        priority=normalize_item_priority(priority),
        target_date=normalize_date_value(target_date),
        review_date=normalize_date_value(review_date),
        fields_json=dict(fields_json or {}),
        line_start=provenance.line_start,
        line_end=provenance.line_end,
    )


def build_parent_relationships(
    item: RecordItem,
    *,
    relation: str,
    extractor: str,
) -> RelationshipRecord:
    """Build a deterministic parent-document relationship for an extracted item."""
    evidence = {
        "kind": "record_item",
        "extractor": extractor,
        "item_id": item.item_id,
        "item_kind": item.item_kind,
        "item_key": item.item_key,
        "from_path": item.parent_path,
        "anchor": item.anchor,
        "line_start": item.line_start,
        "line_end": item.line_end,
    }
    return RelationshipRecord(
        relationship_id=_build_relationship_id(
            from_id=item.parent_doc_id,
            from_kind="document",
            relation=relation,
            to_id=item.item_id,
            to_kind="item",
            to_path=None,
            source_type="extracted",
        ),
        from_id=item.parent_doc_id,
        from_kind="document",
        relation=relation,
        to_id=item.item_id,
        to_kind="item",
        to_path=None,
        source_type="extracted",
        evidence_json=evidence,
        confidence=1.0,
    )


def coerce_scalar(value: Any) -> str | None:
    """Return a deterministic scalar string when a field can be flattened safely."""
    if value is None:
        return None
    if isinstance(value, str):
        return _clean_inline_value(value) or None
    if isinstance(value, (list, tuple)):
        parts = [_clean_inline_value(str(entry)) for entry in value if _clean_inline_value(str(entry))]
        return "; ".join(parts) if parts else None
    return _clean_inline_value(str(value)) or None


def normalize_field_name(value: str) -> str:
    """Normalize a human-readable row/section field label into a stable key."""
    text = _clean_inline_value(value).lower()
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", "_", text)
    text = re.sub(r"_+", "_", text).strip("_")
    return text


def _flatten_strings(value: Mapping[str, Any] | Sequence[Any] | Any) -> list[str]:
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
    if value is None:
        return []
    return [str(value)]


def _clean_inline_value(value: str | None) -> str:
    text = str(value or "").strip()
    text = text.replace("\u00a0", " ")
    return re.sub(r"\s+", " ", text).strip()


def _strip_wrapping_code_quotes(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text.startswith("`") and text.endswith("`"):
        return text[1:-1].strip()
    return text


def _build_relationship_id(
    *,
    from_id: str,
    from_kind: str,
    relation: str,
    to_id: str | None,
    to_kind: str | None,
    to_path: str | None,
    source_type: str,
) -> str:
    payload = {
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
