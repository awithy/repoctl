"""Knowledge overlay loading, validation, and review workflow helpers."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from repoctl.models import KnowledgeRecord, RecordValidationError
from repoctl.storage import iter_jsonl, write_jsonl
from repoctl.util import normalize_timestamp

_KNOWLEDGE_FILE_ORDER = (
    "curated.jsonl",
    "ai-suggestions.jsonl",
    "rejected.jsonl",
)
_FILE_RULES = {
    "curated.jsonl": {"source_type": "curated", "status": "accepted", "id_prefix": "curated"},
    "ai-suggestions.jsonl": {"source_type": "ai_suggested", "status": "suggested", "id_prefix": "ai"},
    "rejected.jsonl": {"source_type": "rejected", "status": "rejected", "id_prefix": "rejected"},
}
_KNOWLEDGE_ID_RE = re.compile(r"^know:(curated|ai|rejected):(\d{4,})$")
_VALID_ENTITY_PREFIXES = ("doc:", "item:")


class KnowledgeError(RuntimeError):
    """Raised when knowledge overlay operations fail."""


class KnowledgeValidationError(KnowledgeError):
    """Raised when a knowledge record fails validation."""


class KnowledgeNotFoundError(KnowledgeError):
    """Raised when a requested knowledge record cannot be found."""


class KnowledgeConflictError(KnowledgeError):
    """Raised when a requested state transition is not allowed."""


@dataclass(frozen=True, slots=True)
class KnowledgeEntry:
    file_name: str
    line_number: int
    record: KnowledgeRecord

    def to_dict(self) -> dict[str, Any]:
        payload = self.record.to_dict()
        payload["file_name"] = self.file_name
        payload["line_number"] = self.line_number
        return payload



def knowledge_root(repo_root: str | Path) -> Path:
    """Return the overlay root under index/knowledge/."""
    return Path(repo_root).resolve() / "index" / "knowledge"



def schema_path(repo_root: str | Path) -> Path:
    """Return the tracked knowledge schema path."""
    return Path(repo_root).resolve() / "index" / "schema" / "knowledge.schema.json"



def load_knowledge_schema(repo_root: str | Path) -> dict[str, Any]:
    """Load the tracked JSON schema used for lightweight validation."""
    path = schema_path(repo_root)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise KnowledgeError(f"knowledge schema not found at {path}") from exc
    except json.JSONDecodeError as exc:
        raise KnowledgeError(f"invalid knowledge schema at {path}: {exc.msg}") from exc
    if not isinstance(payload, dict):
        raise KnowledgeError(f"knowledge schema at {path} must be a JSON object")
    return payload



def load_knowledge_entries(
    repo_root: str | Path,
    *,
    source_type: str | None = None,
    status: str | None = None,
) -> list[KnowledgeEntry]:
    """Load and validate knowledge overlay entries from all tracked overlay files."""
    root = Path(repo_root).resolve()
    schema = load_knowledge_schema(root)
    entries: list[KnowledgeEntry] = []
    for file_name in _KNOWLEDGE_FILE_ORDER:
        path = knowledge_root(root) / file_name
        if not path.exists():
            continue
        for line_number, payload in enumerate(iter_jsonl(path), start=1):
            record = validate_knowledge_payload(
                payload,
                schema=schema,
                file_name=file_name,
                file_path=path,
                line_number=line_number,
            )
            if source_type is not None and record.source_type != source_type:
                continue
            if status is not None and record.status != status:
                continue
            entries.append(KnowledgeEntry(file_name=file_name, line_number=line_number, record=record))
    entries.sort(key=lambda entry: (_KNOWLEDGE_FILE_ORDER.index(entry.file_name), entry.record.created_at, entry.record.knowledge_id))
    return entries



def load_knowledge_records(
    repo_root: str | Path,
    *,
    source_type: str | None = None,
    status: str | None = None,
) -> list[KnowledgeRecord]:
    """Return validated overlay records without file metadata."""
    return [entry.record for entry in load_knowledge_entries(repo_root, source_type=source_type, status=status)]



def validate_knowledge_payload(
    payload: Any,
    *,
    schema: dict[str, Any],
    file_name: str,
    file_path: Path,
    line_number: int,
) -> KnowledgeRecord:
    """Validate a JSONL payload against the tracked schema and semantic workflow rules."""
    if not isinstance(payload, dict):
        raise KnowledgeValidationError(f"{file_path}:{line_number}: knowledge entry must be a JSON object")

    properties = schema.get("properties", {})
    allowed_keys = set(properties) if isinstance(properties, dict) else set()
    required_keys = set(schema.get("required", ()))
    missing_keys = sorted(required_keys - payload.keys())
    extra_keys = sorted(payload.keys() - allowed_keys)
    if missing_keys:
        raise KnowledgeValidationError(
            f"{file_path}:{line_number}: missing required knowledge fields: {', '.join(missing_keys)}"
        )
    if extra_keys:
        raise KnowledgeValidationError(
            f"{file_path}:{line_number}: unknown knowledge fields: {', '.join(extra_keys)}"
        )

    try:
        record = KnowledgeRecord(**payload)
    except (TypeError, ValueError, RecordValidationError) as exc:
        raise KnowledgeValidationError(f"{file_path}:{line_number}: invalid knowledge entry: {exc}") from exc

    _validate_record_semantics(record, file_name=file_name, file_path=file_path, line_number=line_number)
    return record



def list_knowledge(
    repo_root: str | Path,
    *,
    source_type: str | None = None,
    status: str | None = None,
    relation: str | None = None,
    from_id: str | None = None,
    to_id: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """List validated knowledge overlay assertions using simple filters."""
    if limit < 1:
        raise KnowledgeError("limit must be >= 1")
    entries = load_knowledge_entries(repo_root, source_type=source_type, status=status)
    filtered: list[dict[str, Any]] = []
    for entry in entries:
        record = entry.record
        if relation is not None and record.relation != relation:
            continue
        if from_id is not None and record.from_id != from_id:
            continue
        if to_id is not None and record.to_id != to_id:
            continue
        filtered.append(entry.to_dict())
    return {
        "filters": {
            "source_type": source_type,
            "status": status,
            "relation": relation,
            "from_id": from_id,
            "to_id": to_id,
            "limit": limit,
        },
        "count": len(filtered[:limit]),
        "total_matches": len(filtered),
        "records": filtered[:limit],
    }



def review_knowledge(repo_root: str | Path, *, limit: int = 50) -> dict[str, Any]:
    """List pending AI suggestions awaiting review."""
    payload = list_knowledge(repo_root, source_type="ai_suggested", status="suggested", limit=limit)
    payload["mode"] = "review"
    return payload



def knowledge_fingerprint(record: KnowledgeRecord | Mapping[str, Any]) -> str:
    """Return a stable fingerprint for duplicate-detection across overlay states."""
    if isinstance(record, KnowledgeRecord):
        payload = {
            "from_id": record.from_id,
            "relation": record.relation,
            "to_id": record.to_id,
            "payload": dict(record.payload) if record.payload is not None else None,
        }
    else:
        payload = {
            "from_id": record.get("from_id"),
            "relation": record.get("relation"),
            "to_id": record.get("to_id"),
            "payload": dict(record.get("payload") or {}) if record.get("payload") is not None else None,
        }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))



def append_ai_suggestions(
    repo_root: str | Path,
    *,
    suggestions: Iterable[Mapping[str, Any]],
    created_by: str,
    created_at: str | None = None,
) -> list[KnowledgeRecord]:
    """Append pending AI suggestions to the review queue under index/knowledge/."""
    root = Path(repo_root).resolve()
    records_by_file = _records_by_file(load_knowledge_entries(root))
    default_timestamp = normalize_timestamp(created_at or datetime.now(timezone.utc))
    appended: list[KnowledgeRecord] = []
    for suggestion in suggestions:
        record = KnowledgeRecord(
            knowledge_id=_next_knowledge_id(records_by_file, prefix="ai"),
            from_id=str(suggestion.get("from_id") or "").strip(),
            relation=str(suggestion.get("relation") or "").strip(),
            to_id=str(suggestion.get("to_id")).strip() if suggestion.get("to_id") is not None else None,
            payload=dict(suggestion.get("payload") or {}) if suggestion.get("payload") is not None else None,
            source_type="ai_suggested",
            status="suggested",
            confidence=suggestion.get("confidence"),
            created_at=str(suggestion.get("created_at") or default_timestamp),
            created_by=str(suggestion.get("created_by") or created_by).strip(),
            reviewed_at=None,
            reviewed_by=None,
            evidence=[dict(entry) for entry in (suggestion.get("evidence") or [])],
        )
        _validate_record_semantics(
            record,
            file_name="ai-suggestions.jsonl",
            file_path=knowledge_root(root) / "ai-suggestions.jsonl",
            line_number=0,
        )
        records_by_file["ai-suggestions.jsonl"].append(record)
        appended.append(record)
    if appended:
        _write_records_by_file(root, records_by_file)
    return appended



def add_curated_knowledge(
    repo_root: str | Path,
    *,
    from_id: str,
    relation: str,
    to_id: str | None,
    payload: dict[str, Any] | None,
    evidence: list[dict[str, Any]] | None,
    created_by: str,
    confidence: float | None = None,
    created_at: str | None = None,
) -> KnowledgeRecord:
    """Append a manually curated, accepted knowledge assertion."""
    root = Path(repo_root).resolve()
    timestamp = normalize_timestamp(created_at or datetime.now(timezone.utc))
    records_by_file = _records_by_file(load_knowledge_entries(root))
    record = KnowledgeRecord(
        knowledge_id=_next_knowledge_id(records_by_file, prefix="curated"),
        from_id=from_id,
        relation=relation,
        to_id=to_id,
        payload=dict(payload) if payload is not None else None,
        source_type="curated",
        status="accepted",
        confidence=confidence,
        created_at=timestamp,
        created_by=str(created_by).strip(),
        reviewed_at=timestamp,
        reviewed_by=str(created_by).strip(),
        evidence=[dict(entry) for entry in (evidence or [])],
    )
    _validate_record_semantics(record, file_name="curated.jsonl", file_path=knowledge_root(root) / "curated.jsonl", line_number=0)
    records_by_file["curated.jsonl"].append(record)
    _write_records_by_file(root, records_by_file)
    return record



def accept_knowledge(
    repo_root: str | Path,
    knowledge_id: str,
    *,
    reviewed_by: str,
    reviewed_at: str | None = None,
) -> KnowledgeRecord:
    """Promote an AI suggestion into curated knowledge while preserving provenance."""
    root = Path(repo_root).resolve()
    timestamp = normalize_timestamp(reviewed_at or datetime.now(timezone.utc))
    records_by_file = _records_by_file(load_knowledge_entries(root))
    suggestion = _pop_record(records_by_file["ai-suggestions.jsonl"], knowledge_id)
    if suggestion is None:
        raise KnowledgeNotFoundError(f"knowledge suggestion not found: {knowledge_id}")
    payload = dict(suggestion.payload or {})
    payload["accepted_from"] = {
        "knowledge_id": suggestion.knowledge_id,
        "source_type": suggestion.source_type,
        "status": suggestion.status,
        "reviewed_at": timestamp,
        "reviewed_by": str(reviewed_by).strip(),
    }
    record = KnowledgeRecord(
        knowledge_id=_next_knowledge_id(records_by_file, prefix="curated"),
        from_id=suggestion.from_id,
        relation=suggestion.relation,
        to_id=suggestion.to_id,
        payload=payload,
        source_type="curated",
        status="accepted",
        confidence=suggestion.confidence,
        created_at=suggestion.created_at,
        created_by=suggestion.created_by,
        reviewed_at=timestamp,
        reviewed_by=str(reviewed_by).strip(),
        evidence=[dict(entry) for entry in suggestion.evidence],
    )
    _validate_record_semantics(record, file_name="curated.jsonl", file_path=knowledge_root(root) / "curated.jsonl", line_number=0)
    records_by_file["curated.jsonl"].append(record)
    _write_records_by_file(root, records_by_file)
    return record



def reject_knowledge(
    repo_root: str | Path,
    knowledge_id: str,
    *,
    reviewed_by: str,
    reviewed_at: str | None = None,
) -> KnowledgeRecord:
    """Move an AI suggestion into the durable rejected overlay store."""
    root = Path(repo_root).resolve()
    timestamp = normalize_timestamp(reviewed_at or datetime.now(timezone.utc))
    records_by_file = _records_by_file(load_knowledge_entries(root))
    suggestion = _pop_record(records_by_file["ai-suggestions.jsonl"], knowledge_id)
    if suggestion is None:
        raise KnowledgeNotFoundError(f"knowledge suggestion not found: {knowledge_id}")
    payload = dict(suggestion.payload or {})
    payload["rejected_from"] = {
        "knowledge_id": suggestion.knowledge_id,
        "source_type": suggestion.source_type,
        "status": suggestion.status,
        "reviewed_at": timestamp,
        "reviewed_by": str(reviewed_by).strip(),
    }
    record = KnowledgeRecord(
        knowledge_id=_next_knowledge_id(records_by_file, prefix="rejected"),
        from_id=suggestion.from_id,
        relation=suggestion.relation,
        to_id=suggestion.to_id,
        payload=payload,
        source_type="rejected",
        status="rejected",
        confidence=suggestion.confidence,
        created_at=suggestion.created_at,
        created_by=suggestion.created_by,
        reviewed_at=timestamp,
        reviewed_by=str(reviewed_by).strip(),
        evidence=[dict(entry) for entry in suggestion.evidence],
    )
    _validate_record_semantics(record, file_name="rejected.jsonl", file_path=knowledge_root(root) / "rejected.jsonl", line_number=0)
    records_by_file["rejected.jsonl"].append(record)
    _write_records_by_file(root, records_by_file)
    return record



def render_knowledge_list(payload: dict[str, Any]) -> str:
    """Render human-readable knowledge listing output."""
    lines = [f"Knowledge assertions ({payload['count']})"]
    filters = {
        key: value
        for key, value in payload.get("filters", {}).items()
        if value not in (None, "", False)
    }
    if payload.get("mode") == "review":
        lines.append("- Mode: pending AI review")
    if filters:
        lines.append("- Filters: " + ", ".join(f"{key}={value}" for key, value in filters.items()))
    if payload["total_matches"] > payload["count"]:
        lines.append(f"- Showing first {payload['count']} of {payload['total_matches']} matches")
    if not payload["records"]:
        lines.append("- No knowledge assertions")
        return "\n".join(lines)
    for record in payload["records"]:
        target = record.get("to_id") or "(annotation)"
        lines.append(
            f"- {record['knowledge_id']} [{record['source_type']}/{record['status']}] "
            f"{record['from_id']} --{record['relation']}--> {target} "
            f"({record['file_name']})"
        )
    return "\n".join(lines)



def render_knowledge_mutation(payload: dict[str, Any]) -> str:
    """Render a concise mutation result for add/accept/reject actions."""
    record = payload["record"]
    target = record.get("to_id") or "(annotation)"
    return (
        f"Knowledge {payload['action']}: {record['knowledge_id']} "
        f"[{record['source_type']}/{record['status']}] "
        f"{record['from_id']} --{record['relation']}--> {target}"
    )



def _validate_record_semantics(
    record: KnowledgeRecord,
    *,
    file_name: str,
    file_path: Path,
    line_number: int,
) -> None:
    file_rules = _FILE_RULES[file_name]
    location = f"{file_path}:{line_number}" if line_number else str(file_path)
    if not record.knowledge_id:
        raise KnowledgeValidationError(f"{location}: knowledge_id must not be empty")
    if not record.knowledge_id.startswith("know:"):
        raise KnowledgeValidationError(f"{location}: knowledge_id must start with 'know:'")
    if record.source_type != file_rules["source_type"]:
        raise KnowledgeValidationError(
            f"{location}: {file_name} requires source_type={file_rules['source_type']!r}; got {record.source_type!r}"
        )
    if record.status != file_rules["status"]:
        raise KnowledgeValidationError(
            f"{location}: {file_name} requires status={file_rules['status']!r}; got {record.status!r}"
        )
    if not record.from_id.startswith(_VALID_ENTITY_PREFIXES):
        raise KnowledgeValidationError(f"{location}: from_id must start with doc: or item:")
    if record.to_id is not None and not record.to_id.startswith(_VALID_ENTITY_PREFIXES):
        raise KnowledgeValidationError(f"{location}: to_id must start with doc: or item: when present")
    if record.to_id is None and record.payload is None:
        raise KnowledgeValidationError(f"{location}: knowledge assertions without to_id require a payload")
    if (record.reviewed_at is None) != (record.reviewed_by is None):
        raise KnowledgeValidationError(f"{location}: reviewed_at and reviewed_by must either both be set or both be null")
    if record.status == "suggested" and (record.reviewed_at is not None or record.reviewed_by is not None):
        raise KnowledgeValidationError(f"{location}: suggested knowledge must not already be reviewed")
    if record.status in {"accepted", "rejected"} and (record.reviewed_at is None or record.reviewed_by is None):
        raise KnowledgeValidationError(f"{location}: accepted/rejected knowledge must include reviewed_at and reviewed_by")
    if record.reviewed_at is not None and record.reviewed_at < record.created_at:
        raise KnowledgeValidationError(f"{location}: reviewed_at must not be earlier than created_at")
    if record.source_type == "ai_suggested" and not record.evidence:
        raise KnowledgeValidationError(f"{location}: ai_suggested knowledge must include at least one evidence entry")
    for index, evidence_entry in enumerate(record.evidence, start=1):
        if not evidence_entry:
            raise KnowledgeValidationError(f"{location}: evidence entry {index} must not be empty")
        if record.source_type == "ai_suggested" and not any(
            key in evidence_entry for key in ("doc_id", "item_id", "chunk_id", "relationship_id", "path", "quote")
        ):
            raise KnowledgeValidationError(
                f"{location}: ai_suggested evidence entry {index} must include at least one source reference field"
            )



def _records_by_file(entries: Iterable[KnowledgeEntry]) -> dict[str, list[KnowledgeRecord]]:
    records = {name: [] for name in _KNOWLEDGE_FILE_ORDER}
    for entry in entries:
        records[entry.file_name].append(entry.record)
    return records



def _next_knowledge_id(records_by_file: dict[str, list[KnowledgeRecord]], *, prefix: str) -> str:
    highest = 0
    for records in records_by_file.values():
        for record in records:
            match = _KNOWLEDGE_ID_RE.fullmatch(record.knowledge_id)
            if match is None or match.group(1) != prefix:
                continue
            highest = max(highest, int(match.group(2)))
    return f"know:{prefix}:{highest + 1:04d}"



def _pop_record(records: list[KnowledgeRecord], knowledge_id: str) -> KnowledgeRecord | None:
    for index, record in enumerate(records):
        if record.knowledge_id == knowledge_id:
            return records.pop(index)
    return None



def _write_records_by_file(repo_root: Path, records_by_file: dict[str, list[KnowledgeRecord]]) -> None:
    root = knowledge_root(repo_root)
    root.mkdir(parents=True, exist_ok=True)
    for file_name in _KNOWLEDGE_FILE_ORDER:
        records = sorted(
            records_by_file[file_name],
            key=lambda record: (record.created_at, record.knowledge_id),
        )
        write_jsonl(root / file_name, records)
