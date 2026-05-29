"""Typed models for repoctl records."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Mapping

from repoctl.util import (
    DOC_STATUSES,
    ENTITY_KINDS,
    INDEX_MODES,
    ITEM_KINDS,
    KNOWLEDGE_SOURCE_TYPES,
    KNOWLEDGE_STATUSES,
    LINK_TYPES,
    RELATION_SOURCE_TYPES,
    SOURCE_KINDS,
    normalize_anchor,
    normalize_extension,
    normalize_glob,
    normalize_item_key,
    normalize_repo_path,
    normalize_status,
    normalize_timestamp,
    path_to_doc_id,
)


class RecordValidationError(ValueError):
    """Raised when a repoctl record fails model validation."""


@dataclass(frozen=True, slots=True)
class RecordMixin:
    """Small serialization helper shared by repoctl record models."""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class FileRecord(RecordMixin):
    path: str
    extension: str
    size_bytes: int
    mtime: str
    included: bool
    index_mode: str
    reason: str
    sha256: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", normalize_repo_path(self.path))
        object.__setattr__(self, "extension", normalize_extension(self.extension))
        object.__setattr__(self, "mtime", normalize_timestamp(self.mtime))
        object.__setattr__(self, "reason", str(self.reason).strip())
        if self.index_mode not in INDEX_MODES:
            raise RecordValidationError(f"invalid index_mode for FileRecord: {self.index_mode!r}")
        if self.size_bytes < 0:
            raise RecordValidationError("size_bytes must be >= 0")
        if not self.reason:
            raise RecordValidationError("reason must not be empty")


@dataclass(frozen=True, slots=True)
class DocumentRecord(RecordMixin):
    doc_id: str
    path: str
    title: str | None
    doc_type: str
    domain: str
    status: str
    canonical: bool
    source_kind: str
    extension: str
    mtime: str
    sha256: str | None = None
    word_count: int | None = None
    heading_count: int | None = None
    metadata_json: dict[str, Any] = field(default_factory=dict)
    summary: str | None = None

    def __post_init__(self) -> None:
        normalized_path = normalize_repo_path(self.path)
        object.__setattr__(self, "path", normalized_path)
        object.__setattr__(self, "doc_id", self.doc_id.strip())
        object.__setattr__(self, "doc_type", str(self.doc_type).strip())
        object.__setattr__(self, "domain", str(self.domain).strip())
        object.__setattr__(self, "status", normalize_status(self.status, allowed_values=DOC_STATUSES))
        object.__setattr__(self, "extension", normalize_extension(self.extension))
        object.__setattr__(self, "mtime", normalize_timestamp(self.mtime))
        object.__setattr__(self, "metadata_json", dict(self.metadata_json or {}))
        if self.title is not None:
            object.__setattr__(self, "title", str(self.title).strip() or None)
        if self.summary is not None:
            object.__setattr__(self, "summary", str(self.summary).strip() or None)
        if self.doc_id != path_to_doc_id(normalized_path):
            raise RecordValidationError(f"doc_id must match path: {self.doc_id!r} != {path_to_doc_id(normalized_path)!r}")
        if self.source_kind not in SOURCE_KINDS:
            raise RecordValidationError(f"invalid source_kind for DocumentRecord: {self.source_kind!r}")
        if not self.doc_type:
            raise RecordValidationError("doc_type must not be empty")
        if not self.domain:
            raise RecordValidationError("domain must not be empty")
        if self.word_count is not None and self.word_count < 0:
            raise RecordValidationError("word_count must be >= 0")
        if self.heading_count is not None and self.heading_count < 0:
            raise RecordValidationError("heading_count must be >= 0")


@dataclass(frozen=True, slots=True)
class HeadingRecord(RecordMixin):
    doc_id: str
    ordinal: int
    level: int
    heading: str
    anchor: str
    line_start: int
    line_end: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "doc_id", self.doc_id.strip())
        object.__setattr__(self, "heading", str(self.heading).strip())
        normalized_anchor = normalize_anchor(self.anchor)
        if normalized_anchor is None:
            raise RecordValidationError("anchor must not be empty")
        object.__setattr__(self, "anchor", normalized_anchor)
        if self.ordinal < 0:
            raise RecordValidationError("ordinal must be >= 0")
        if self.level < 1 or self.level > 6:
            raise RecordValidationError("level must be between 1 and 6")
        if self.line_start < 1 or self.line_end < self.line_start:
            raise RecordValidationError("invalid heading line range")
        if not self.heading:
            raise RecordValidationError("heading must not be empty")


@dataclass(frozen=True, slots=True)
class LinkRecord(RecordMixin):
    from_doc_id: str
    from_anchor: str | None
    link_type: str
    link_text: str
    raw_target: str
    to_doc_id: str | None = None
    to_path: str | None = None
    to_anchor: str | None = None
    resolved: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "from_doc_id", self.from_doc_id.strip())
        object.__setattr__(self, "link_text", str(self.link_text).strip())
        object.__setattr__(self, "raw_target", str(self.raw_target).strip())
        if self.from_anchor is not None:
            object.__setattr__(self, "from_anchor", normalize_anchor(self.from_anchor))
        if self.to_path is not None:
            object.__setattr__(self, "to_path", normalize_repo_path(self.to_path))
        if self.to_anchor is not None:
            object.__setattr__(self, "to_anchor", normalize_anchor(self.to_anchor))
        if self.to_doc_id is not None:
            object.__setattr__(self, "to_doc_id", self.to_doc_id.strip())
        if self.link_type not in LINK_TYPES:
            raise RecordValidationError(f"invalid link_type for LinkRecord: {self.link_type!r}")
        if not self.link_text:
            raise RecordValidationError("link_text must not be empty")
        if not self.raw_target:
            raise RecordValidationError("raw_target must not be empty")


@dataclass(frozen=True, slots=True)
class ChunkRecord(RecordMixin):
    chunk_id: str
    doc_id: str
    path: str
    title: str
    heading: str | None
    heading_level: int | None
    anchor: str | None
    ordinal: int
    text: str
    token_estimate: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "chunk_id", self.chunk_id.strip())
        object.__setattr__(self, "doc_id", self.doc_id.strip())
        object.__setattr__(self, "path", normalize_repo_path(self.path))
        object.__setattr__(self, "title", str(self.title).strip())
        object.__setattr__(self, "text", str(self.text).strip())
        if self.heading is not None:
            object.__setattr__(self, "heading", str(self.heading).strip() or None)
        if self.anchor is not None:
            object.__setattr__(self, "anchor", normalize_anchor(self.anchor))
        if self.heading_level is not None and not (1 <= self.heading_level <= 6):
            raise RecordValidationError("heading_level must be between 1 and 6 when present")
        if self.ordinal < 0:
            raise RecordValidationError("ordinal must be >= 0")
        if self.token_estimate < 0:
            raise RecordValidationError("token_estimate must be >= 0")
        if not self.chunk_id:
            raise RecordValidationError("chunk_id must not be empty")
        if not self.title:
            raise RecordValidationError("title must not be empty")
        if not self.text:
            raise RecordValidationError("text must not be empty")


@dataclass(frozen=True, slots=True)
class RelationshipRecord(RecordMixin):
    relationship_id: str
    from_id: str
    from_kind: str
    relation: str
    to_id: str | None
    to_kind: str | None
    to_path: str | None
    source_type: str
    evidence_json: dict[str, Any] = field(default_factory=dict)
    confidence: float | None = None
    status: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "relationship_id", self.relationship_id.strip())
        object.__setattr__(self, "from_id", self.from_id.strip())
        object.__setattr__(self, "relation", str(self.relation).strip())
        object.__setattr__(self, "source_type", str(self.source_type).strip())
        object.__setattr__(self, "evidence_json", dict(self.evidence_json or {}))
        if self.to_id is not None:
            object.__setattr__(self, "to_id", self.to_id.strip())
        if self.to_path is not None:
            object.__setattr__(self, "to_path", normalize_repo_path(self.to_path))
        if self.status is not None:
            object.__setattr__(self, "status", str(self.status).strip() or None)
        if self.from_kind not in ENTITY_KINDS:
            raise RecordValidationError(f"invalid from_kind for RelationshipRecord: {self.from_kind!r}")
        if self.to_kind is not None and self.to_kind not in ENTITY_KINDS:
            raise RecordValidationError(f"invalid to_kind for RelationshipRecord: {self.to_kind!r}")
        if self.source_type not in RELATION_SOURCE_TYPES:
            raise RecordValidationError(f"invalid source_type for RelationshipRecord: {self.source_type!r}")
        if not self.relation:
            raise RecordValidationError("relation must not be empty")
        if self.confidence is not None and not (0.0 <= self.confidence <= 1.0):
            raise RecordValidationError("confidence must be between 0.0 and 1.0")
        if self.to_id is None and self.to_path is None:
            raise RecordValidationError("RelationshipRecord requires to_id or to_path")


@dataclass(frozen=True, slots=True)
class RecordItem(RecordMixin):
    item_id: str
    item_kind: str
    item_key: str
    title: str | None
    parent_doc_id: str
    parent_path: str
    anchor: str | None
    status: str | None
    owner: str | None
    priority: str | None
    target_date: str | None
    review_date: str | None
    fields_json: dict[str, Any] = field(default_factory=dict)
    line_start: int | None = None
    line_end: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "item_id", self.item_id.strip())
        object.__setattr__(self, "parent_doc_id", self.parent_doc_id.strip())
        object.__setattr__(self, "parent_path", normalize_repo_path(self.parent_path))
        object.__setattr__(self, "fields_json", dict(self.fields_json or {}))
        object.__setattr__(self, "item_key", normalize_item_key(self.item_key))
        if self.title is not None:
            object.__setattr__(self, "title", str(self.title).strip() or None)
        if self.anchor is not None:
            object.__setattr__(self, "anchor", normalize_anchor(self.anchor))
        if self.status is not None:
            object.__setattr__(self, "status", str(self.status).strip() or None)
        if self.owner is not None:
            object.__setattr__(self, "owner", str(self.owner).strip() or None)
        if self.priority is not None:
            object.__setattr__(self, "priority", str(self.priority).strip() or None)
        if self.target_date is not None:
            object.__setattr__(self, "target_date", normalize_timestamp(self.target_date))
        if self.review_date is not None:
            object.__setattr__(self, "review_date", normalize_timestamp(self.review_date))
        if self.item_kind not in ITEM_KINDS:
            raise RecordValidationError(f"invalid item_kind for RecordItem: {self.item_kind!r}")
        expected_prefix = f"item:{self.item_kind}:{self.item_key}"
        if self.item_id != expected_prefix:
            raise RecordValidationError(f"item_id must match kind/key: {self.item_id!r} != {expected_prefix!r}")
        if self.line_start is not None and self.line_start < 1:
            raise RecordValidationError("line_start must be >= 1 when present")
        if self.line_end is not None and self.line_start is not None and self.line_end < self.line_start:
            raise RecordValidationError("line_end must be >= line_start when present")


@dataclass(frozen=True, slots=True)
class KnowledgeRecord(RecordMixin):
    knowledge_id: str
    from_id: str
    relation: str
    to_id: str | None
    payload: dict[str, Any] | None
    source_type: str
    status: str
    confidence: float | None
    created_at: str
    created_by: str
    reviewed_at: str | None = None
    reviewed_by: str | None = None
    evidence: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        object.__setattr__(self, "knowledge_id", self.knowledge_id.strip())
        object.__setattr__(self, "from_id", self.from_id.strip())
        object.__setattr__(self, "relation", str(self.relation).strip())
        object.__setattr__(self, "source_type", str(self.source_type).strip())
        object.__setattr__(self, "status", str(self.status).strip())
        object.__setattr__(self, "created_at", normalize_timestamp(self.created_at))
        object.__setattr__(self, "created_by", str(self.created_by).strip())
        object.__setattr__(self, "payload", dict(self.payload) if self.payload is not None else None)
        object.__setattr__(self, "evidence", [dict(entry) for entry in self.evidence])
        if self.to_id is not None:
            object.__setattr__(self, "to_id", str(self.to_id).strip() or None)
        if self.reviewed_at is not None:
            object.__setattr__(self, "reviewed_at", normalize_timestamp(self.reviewed_at))
        if self.reviewed_by is not None:
            object.__setattr__(self, "reviewed_by", str(self.reviewed_by).strip() or None)
        if self.source_type not in KNOWLEDGE_SOURCE_TYPES:
            raise RecordValidationError(f"invalid source_type for KnowledgeRecord: {self.source_type!r}")
        if self.status not in KNOWLEDGE_STATUSES:
            raise RecordValidationError(f"invalid status for KnowledgeRecord: {self.status!r}")
        if self.confidence is not None and not (0.0 <= self.confidence <= 1.0):
            raise RecordValidationError("confidence must be between 0.0 and 1.0")
        if not self.knowledge_id:
            raise RecordValidationError("knowledge_id must not be empty")
        if not self.from_id:
            raise RecordValidationError("from_id must not be empty")
        if not self.created_by:
            raise RecordValidationError("created_by must not be empty")
        if not self.relation:
            raise RecordValidationError("relation must not be empty")
        if (self.reviewed_at is None) != (self.reviewed_by is None):
            raise RecordValidationError("reviewed_at and reviewed_by must both be set or both be null")


@dataclass(frozen=True, slots=True)
class ClassificationRule(RecordMixin):
    path_glob: str
    doc_type: str
    domain: str
    canonical: bool | None = None
    status: str | None = None
    source_kind: str | None = None
    index_mode: str = "full_text"
    note: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "path_glob", normalize_glob(self.path_glob))
        object.__setattr__(self, "doc_type", str(self.doc_type).strip())
        object.__setattr__(self, "domain", str(self.domain).strip())
        if self.status is not None:
            object.__setattr__(self, "status", normalize_status(self.status, allowed_values=DOC_STATUSES))
        if self.source_kind is not None:
            object.__setattr__(self, "source_kind", str(self.source_kind).strip())
        if self.note is not None:
            object.__setattr__(self, "note", str(self.note).strip() or None)
        if not self.doc_type:
            raise RecordValidationError("classification doc_type must not be empty")
        if not self.domain:
            raise RecordValidationError("classification domain must not be empty")
        if self.source_kind is not None and self.source_kind not in SOURCE_KINDS:
            raise RecordValidationError(f"invalid source_kind for ClassificationRule: {self.source_kind!r}")
        if self.index_mode not in INDEX_MODES:
            raise RecordValidationError(f"invalid index_mode for ClassificationRule: {self.index_mode!r}")


@dataclass(frozen=True, slots=True)
class CanonicalityRule(RecordMixin):
    path_glob: str
    canonical: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "path_glob", normalize_glob(self.path_glob))


@dataclass(frozen=True, slots=True)
class StatusRule(RecordMixin):
    path_glob: str
    status: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "path_glob", normalize_glob(self.path_glob))
        object.__setattr__(self, "status", normalize_status(self.status, allowed_values=DOC_STATUSES))


@dataclass(frozen=True, slots=True)
class ExtractorBinding(RecordMixin):
    path: str
    extractor: str
    item_kind: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", normalize_repo_path(self.path))
        object.__setattr__(self, "extractor", str(self.extractor).strip())
        if self.item_kind is not None:
            object.__setattr__(self, "item_kind", str(self.item_kind).strip())
        if not self.extractor:
            raise RecordValidationError("extractor must not be empty")
        if self.item_kind is not None and self.item_kind not in ITEM_KINDS:
            raise RecordValidationError(f"invalid item_kind for ExtractorBinding: {self.item_kind!r}")


@dataclass(frozen=True, slots=True)
class OverrideRecord(RecordMixin):
    path: str | None = None
    doc_id: str | None = None
    item_id: str | None = None
    set_fields: dict[str, Any] = field(default_factory=dict)
    reason: str = ""

    def __post_init__(self) -> None:
        target_count = sum(1 for value in (self.path, self.doc_id, self.item_id) if value)
        if target_count != 1:
            raise RecordValidationError("OverrideRecord requires exactly one of path, doc_id, or item_id")
        if self.path is not None:
            object.__setattr__(self, "path", normalize_repo_path(self.path))
        if self.doc_id is not None:
            object.__setattr__(self, "doc_id", self.doc_id.strip())
            if not self.doc_id.startswith("doc:"):
                raise RecordValidationError("override doc_id must start with 'doc:'")
        if self.item_id is not None:
            object.__setattr__(self, "item_id", self.item_id.strip())
            if not self.item_id.startswith("item:"):
                raise RecordValidationError("override item_id must start with 'item:'")
        normalized_set_fields = dict(self.set_fields or {})
        if not normalized_set_fields:
            raise RecordValidationError("override set_fields must not be empty")
        if "status" in normalized_set_fields:
            normalized_set_fields["status"] = normalize_status(
                normalized_set_fields["status"],
                allowed_values=DOC_STATUSES,
            )
        if "canonical" in normalized_set_fields and not isinstance(normalized_set_fields["canonical"], bool):
            raise RecordValidationError("override canonical value must be a boolean")
        object.__setattr__(self, "set_fields", normalized_set_fields)
        object.__setattr__(self, "reason", str(self.reason).strip())
        if not self.reason:
            raise RecordValidationError("override reason must not be empty")


@dataclass(frozen=True, slots=True)
class RepoConfig(RecordMixin):
    version: int
    exclude: tuple[str, ...] = ()
    metadata_only: tuple[str, ...] = ()
    classification_rules: tuple[ClassificationRule, ...] = ()
    canonicality_rules: tuple[CanonicalityRule, ...] = ()
    status_rules: tuple[StatusRule, ...] = ()
    special_extractors: tuple[ExtractorBinding, ...] = ()
    ignore_globs: tuple[str, ...] = ()
    aliases: dict[str, str] = field(default_factory=dict)
    overrides: tuple[OverrideRecord, ...] = ()

    def __post_init__(self) -> None:
        if self.version != 1:
            raise RecordValidationError(f"unsupported config version: {self.version!r}")
        object.__setattr__(self, "exclude", tuple(self.exclude))
        object.__setattr__(self, "metadata_only", tuple(self.metadata_only))
        object.__setattr__(self, "classification_rules", tuple(self.classification_rules))
        object.__setattr__(self, "canonicality_rules", tuple(self.canonicality_rules))
        object.__setattr__(self, "status_rules", tuple(self.status_rules))
        object.__setattr__(self, "special_extractors", tuple(self.special_extractors))
        object.__setattr__(self, "ignore_globs", tuple(self.ignore_globs))
        object.__setattr__(self, "aliases", dict(self.aliases or {}))
        for group_name in ("exclude", "metadata_only", "ignore_globs"):
            values = getattr(self, group_name)
            normalized = tuple(normalize_glob(value) for value in values)
            object.__setattr__(self, group_name, normalized)

    @property
    def all_excludes(self) -> tuple[str, ...]:
        seen: set[str] = set()
        ordered: list[str] = []
        for value in (*self.exclude, *self.ignore_globs):
            if value not in seen:
                seen.add(value)
                ordered.append(value)
        return tuple(ordered)


ConfigTypes = (
    FileRecord,
    DocumentRecord,
    HeadingRecord,
    LinkRecord,
    ChunkRecord,
    RelationshipRecord,
    RecordItem,
    KnowledgeRecord,
    ClassificationRule,
    CanonicalityRule,
    StatusRule,
    ExtractorBinding,
    OverrideRecord,
    RepoConfig,
)
