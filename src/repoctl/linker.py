"""Link resolution and relationship derivation for repoctl."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from typing import Any, Iterable, Sequence

from repoctl.markdown import SemanticIdMention
from repoctl.models import DocumentRecord, FileRecord, HeadingRecord, LinkRecord, RelationshipRecord
from repoctl.util import normalize_anchor, normalize_repo_path

_URL_PREFIXES = ("http://", "https://", "mailto:")
_CONTROL_ID_PREFIXES = frozenset({"BCDR", "DPP", "ENG", "EPS", "GOV", "IAM", "ID", "IR", "LOG", "TPM", "TRN", "VM"})

_REPO_ITEM_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^(?:" + "|".join(sorted(_CONTROL_ID_PREFIXES)) + r")-\d{2}$"), "control"),
    (re.compile(r"^R-\d{3}$"), "risk"),
    (re.compile(r"^CG-\d{3}$"), "concern"),
    (re.compile(r"^IRT-\d{3}$"), "remediation"),
    (re.compile(r"^PT-\d{3}[A-Z]?$"), "tracker_item"),
    (re.compile(r"^I-\d{3}$"), "initiative"),
    (re.compile(r"^EX-\d{3}$"), "exception"),
    (re.compile(r"^CA-\d{3}$"), "corrective_action"),
)


class LinkerError(ValueError):
    """Raised when deterministic link resolution cannot proceed."""


@dataclass(frozen=True, slots=True)
class BrokenReference:
    """An unresolved internal reference retained for diagnostics."""

    from_doc_id: str
    from_path: str
    from_anchor: str | None
    link_type: str
    raw_target: str
    reason: str
    candidate_path: str | None = None
    candidate_anchor: str | None = None


@dataclass(frozen=True, slots=True)
class UnresolvedItemId:
    """An internal semantic ID mention that could not be promoted deterministically."""

    from_doc_id: str
    from_path: str
    from_anchor: str | None
    semantic_id: str
    line_number: int
    reason: str


@dataclass(frozen=True, slots=True)
class LinkerResult:
    """Resolved links, deterministic relationships, and diagnostic findings."""

    links: tuple[LinkRecord, ...]
    relationships: tuple[RelationshipRecord, ...]
    broken_references: tuple[BrokenReference, ...]
    unresolved_item_ids: tuple[UnresolvedItemId, ...]
    stats: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _ResolvedLink:
    record: LinkRecord
    relation: str | None
    broken: BrokenReference | None = None


@dataclass(frozen=True, slots=True)
class _RelationshipSeed:
    from_id: str
    from_kind: str
    relation: str
    to_id: str | None
    to_kind: str | None
    to_path: str | None
    source_type: str
    evidence_json: dict[str, Any]
    confidence: float | None = None
    status: str | None = None


def resolve_links_and_relationships(
    repo_root: str | Path,
    file_records: Sequence[FileRecord],
    documents: Sequence[DocumentRecord],
    headings: Sequence[HeadingRecord],
    links: Sequence[LinkRecord],
    semantic_id_mentions: Sequence[SemanticIdMention],
) -> LinkerResult:
    """Resolve internal references and derive deterministic relationship records."""
    root = Path(repo_root).resolve()
    document_by_id = {document.doc_id: document for document in documents}
    document_by_path = {document.path: document for document in documents}
    heading_anchors_by_doc_id = _build_heading_anchor_index(headings)
    filename_index = _build_filename_index(file_records)

    resolved_links: list[LinkRecord] = []
    broken_references: list[BrokenReference] = []
    relationship_seeds: list[_RelationshipSeed] = []

    ordered_links = sorted(
        links,
        key=lambda entry: (
            entry.from_doc_id,
            entry.from_anchor or "",
            entry.link_type,
            entry.raw_target,
            entry.link_text,
            entry.to_path or "",
            entry.to_anchor or "",
        ),
    )

    for link in ordered_links:
        source_document = document_by_id.get(link.from_doc_id)
        if source_document is None:
            raise LinkerError(f"link source document not found: {link.from_doc_id}")
        resolved = _resolve_link(
            root=root,
            link=link,
            source_document=source_document,
            document_by_path=document_by_path,
            heading_anchors_by_doc_id=heading_anchors_by_doc_id,
            filename_index=filename_index,
        )
        resolved_links.append(resolved.record)
        if resolved.broken is not None:
            broken_references.append(resolved.broken)
            continue
        if resolved.relation is None:
            continue
        relationship_seeds.append(
            _relationship_seed_from_link(source_document=source_document, link=resolved.record, relation=resolved.relation)
        )

    unresolved_item_ids: list[UnresolvedItemId] = []
    for mention in sorted(
        semantic_id_mentions,
        key=lambda entry: (entry.doc_id, entry.line_number, entry.semantic_id),
    ):
        if mention.is_external:
            continue
        item_kind = semantic_id_to_item_kind(mention.semantic_id)
        if item_kind is None:
            if not is_repo_item_semantic_id(mention.semantic_id):
                continue
            unresolved_item_ids.append(
                UnresolvedItemId(
                    from_doc_id=mention.doc_id,
                    from_path=mention.path,
                    from_anchor=mention.from_anchor,
                    semantic_id=mention.semantic_id,
                    line_number=mention.line_number,
                    reason="semantic ID matches repo-native item shape but is not mapped to a deterministic item kind",
                )
            )
            continue
        relationship_seeds.append(
            _RelationshipSeed(
                from_id=mention.doc_id,
                from_kind="document",
                relation="mentions_item",
                to_id=f"item:{item_kind}:{mention.semantic_id}",
                to_kind="item",
                to_path=None,
                source_type="extracted",
                evidence_json={
                    "kind": "semantic_id_mention",
                    "from_path": mention.path,
                    "from_anchor": mention.from_anchor,
                    "semantic_id": mention.semantic_id,
                    "line_numbers": [mention.line_number],
                    "mention_count": 1,
                },
                confidence=1.0,
            )
        )

    for document in sorted(documents, key=lambda entry: entry.path):
        relationship_seeds.append(
            _RelationshipSeed(
                from_id=document.doc_id,
                from_kind="document",
                relation="contained_in_domain",
                to_id=f"domain:{document.domain}",
                to_kind=None,
                to_path=None,
                source_type="rule",
                evidence_json={
                    "kind": "document_classification",
                    "from_path": document.path,
                    "domain": document.domain,
                },
                confidence=1.0,
            )
        )

    relationships = _collapse_relationships(relationship_seeds)
    return LinkerResult(
        links=tuple(resolved_links),
        relationships=relationships,
        broken_references=tuple(broken_references),
        unresolved_item_ids=tuple(unresolved_item_ids),
        stats=_build_linker_stats(resolved_links, relationships, broken_references, unresolved_item_ids),
    )


def render_broken_links_report(result: LinkerResult) -> str:
    """Render a stable report of unresolved internal references."""
    lines = [
        "# Broken internal reference report",
        "",
        "Generated by `repoctl index build`.",
        "",
        f"- Broken references: {len(result.broken_references)}",
        f"- Resolved links: {result.stats['resolved_links']}",
        f"- Unresolved internal links/mentions: {result.stats['unresolved_internal_references']}",
        "",
    ]
    if not result.broken_references:
        lines.append("No broken internal references detected.")
        lines.append("")
        return "\n".join(lines)

    current_path: str | None = None
    for entry in result.broken_references:
        if entry.from_path != current_path:
            if current_path is not None:
                lines.append("")
            lines.append(f"## `{entry.from_path}`")
            lines.append("")
            current_path = entry.from_path
        lines.append(f"- Type: `{entry.link_type}`")
        if entry.from_anchor is not None:
            lines.append(f"- From anchor: `#{entry.from_anchor}`")
        lines.append(f"- Target: `{entry.raw_target}`")
        if entry.candidate_path is not None:
            lines.append(f"- Candidate path: `{entry.candidate_path}`")
        if entry.candidate_anchor is not None:
            lines.append(f"- Candidate anchor: `#{entry.candidate_anchor}`")
        lines.append(f"- Reason: {entry.reason}")
    lines.append("")
    return "\n".join(lines)


def render_unresolved_item_ids_report(result: LinkerResult) -> str:
    """Render a stable report for semantic IDs that could not be promoted to item targets."""
    lines = [
        "# Unresolved internal semantic ID report",
        "",
        "Generated by `repoctl index build`.",
        "",
        f"- Unresolved internal semantic IDs: {len(result.unresolved_item_ids)}",
        f"- Document-to-item relationships: {result.stats['document_to_item_relationships']}",
        "",
    ]
    if not result.unresolved_item_ids:
        lines.append("No unresolved internal semantic IDs detected.")
        lines.append("")
        return "\n".join(lines)

    current_path: str | None = None
    for entry in result.unresolved_item_ids:
        if entry.from_path != current_path:
            if current_path is not None:
                lines.append("")
            lines.append(f"## `{entry.from_path}`")
            lines.append("")
            current_path = entry.from_path
        if entry.from_anchor is not None:
            lines.append(f"- Anchor: `#{entry.from_anchor}`")
        lines.append(f"- Semantic ID: `{entry.semantic_id}`")
        lines.append(f"- Line: {entry.line_number}")
        lines.append(f"- Reason: {entry.reason}")
    lines.append("")
    return "\n".join(lines)


def semantic_id_to_item_kind(semantic_id: str) -> str | None:
    """Map a repo-native semantic ID to an item kind when the shape is known."""
    normalized = semantic_id.strip().upper()
    for pattern, item_kind in _REPO_ITEM_PATTERNS:
        if pattern.fullmatch(normalized):
            return item_kind
    return None


def is_repo_item_semantic_id(semantic_id: str) -> bool:
    """Return True when a semantic ID matches a repo-native item identifier pattern."""
    return semantic_id_to_item_kind(semantic_id) is not None


def _resolve_link(
    *,
    root: Path,
    link: LinkRecord,
    source_document: DocumentRecord,
    document_by_path: dict[str, DocumentRecord],
    heading_anchors_by_doc_id: dict[str, frozenset[str]],
    filename_index: dict[str, tuple[str, ...]],
) -> _ResolvedLink:
    if link.link_type == "markdown_link":
        return _resolve_markdown_link(
            root=root,
            link=link,
            source_document=source_document,
            document_by_path=document_by_path,
            heading_anchors_by_doc_id=heading_anchors_by_doc_id,
        )
    if link.link_type == "repo_path_mention":
        return _resolve_repo_path_mention(
            root=root,
            link=link,
            source_document=source_document,
            document_by_path=document_by_path,
            heading_anchors_by_doc_id=heading_anchors_by_doc_id,
        )
    if link.link_type == "filename_mention":
        return _resolve_filename_mention(
            root=root,
            link=link,
            source_document=source_document,
            document_by_path=document_by_path,
            filename_index=filename_index,
        )
    return _ResolvedLink(record=link, relation=None, broken=None)


def _resolve_markdown_link(
    *,
    root: Path,
    link: LinkRecord,
    source_document: DocumentRecord,
    document_by_path: dict[str, DocumentRecord],
    heading_anchors_by_doc_id: dict[str, frozenset[str]],
) -> _ResolvedLink:
    raw_target = link.raw_target.strip()
    if not raw_target:
        return _broken_link(link, source_document, "empty markdown link target")
    if _looks_external_target(raw_target):
        return _ResolvedLink(record=link, relation=None, broken=None)

    path_part, anchor_part = _split_target(raw_target)
    if not path_part:
        candidate_path = source_document.path
    else:
        candidate_path = _resolve_markdown_relative_target(root, source_document.path, path_part)
        if candidate_path is None:
            return _broken_link(
                link,
                source_document,
                "target path does not resolve within the repository",
                candidate_path=path_part,
                candidate_anchor=anchor_part,
            )

    target = _resolve_existing_target(root, candidate_path)
    if target is None:
        return _broken_link(
            link,
            source_document,
            "target path does not exist",
            candidate_path=candidate_path,
            candidate_anchor=anchor_part,
        )

    target_path, _ = target
    target_document = document_by_path.get(target_path)
    to_doc_id = target_document.doc_id if target_document is not None else None
    to_anchor = normalize_anchor(anchor_part) if anchor_part else None

    if to_anchor is not None:
        if to_doc_id is None:
            return _broken_link(
                link,
                source_document,
                "anchor target is not an indexed Markdown document",
                candidate_path=target_path,
                candidate_anchor=to_anchor,
            )
        known_anchors = heading_anchors_by_doc_id.get(to_doc_id, frozenset())
        if to_anchor not in known_anchors:
            return _broken_link(
                link,
                source_document,
                "target anchor was not found in the destination document",
                candidate_path=target_path,
                candidate_anchor=to_anchor,
            )

    resolved_link = LinkRecord(
        from_doc_id=link.from_doc_id,
        from_anchor=link.from_anchor,
        link_type=link.link_type,
        link_text=link.link_text,
        raw_target=link.raw_target,
        to_doc_id=to_doc_id,
        to_path=target_path,
        to_anchor=to_anchor,
        resolved=True,
    )
    return _ResolvedLink(record=resolved_link, relation="links_to", broken=None)


def _resolve_repo_path_mention(
    *,
    root: Path,
    link: LinkRecord,
    source_document: DocumentRecord,
    document_by_path: dict[str, DocumentRecord],
    heading_anchors_by_doc_id: dict[str, frozenset[str]],
) -> _ResolvedLink:
    raw_target = link.raw_target.strip()
    if not raw_target:
        return _broken_link(link, source_document, "empty repo path mention")

    path_part, anchor_part = _split_target(raw_target)
    if _is_low_confidence_repo_path_reference(path_part):
        return _ResolvedLink(record=link, relation=None, broken=None)
    candidate_path = link.to_path
    if candidate_path is None:
        candidate_path = _resolve_repo_path_candidate(root, source_document.path, path_part)
    if candidate_path is None:
        return _broken_link(
            link,
            source_document,
            "path mention does not resolve within the repository",
            candidate_path=path_part or raw_target,
            candidate_anchor=anchor_part,
        )

    target = _resolve_existing_target(root, candidate_path)
    if target is None:
        return _broken_link(
            link,
            source_document,
            "mentioned path does not exist",
            candidate_path=candidate_path,
            candidate_anchor=anchor_part,
        )

    target_path, _ = target
    target_document = document_by_path.get(target_path)
    to_doc_id = target_document.doc_id if target_document is not None else None
    to_anchor = normalize_anchor(anchor_part) if anchor_part else None
    if to_anchor is not None:
        if to_doc_id is None:
            return _broken_link(
                link,
                source_document,
                "mentioned anchor target is not an indexed Markdown document",
                candidate_path=target_path,
                candidate_anchor=to_anchor,
            )
        known_anchors = heading_anchors_by_doc_id.get(to_doc_id, frozenset())
        if to_anchor not in known_anchors:
            return _broken_link(
                link,
                source_document,
                "mentioned anchor was not found in the destination document",
                candidate_path=target_path,
                candidate_anchor=to_anchor,
            )

    resolved_link = LinkRecord(
        from_doc_id=link.from_doc_id,
        from_anchor=link.from_anchor,
        link_type=link.link_type,
        link_text=link.link_text,
        raw_target=link.raw_target,
        to_doc_id=to_doc_id,
        to_path=target_path,
        to_anchor=to_anchor,
        resolved=True,
    )
    return _ResolvedLink(record=resolved_link, relation="references_path", broken=None)


def _resolve_filename_mention(
    *,
    root: Path,
    link: LinkRecord,
    source_document: DocumentRecord,
    document_by_path: dict[str, DocumentRecord],
    filename_index: dict[str, tuple[str, ...]],
) -> _ResolvedLink:
    raw_target = link.raw_target.strip()
    if not raw_target:
        return _broken_link(link, source_document, "empty filename mention")

    same_directory_candidate = _same_directory_candidate(source_document.path, raw_target)
    matches: list[str] = []
    if same_directory_candidate is not None and (root / same_directory_candidate).exists():
        matches.append(same_directory_candidate)

    global_matches = list(filename_index.get(raw_target.lower(), ()))
    for match in global_matches:
        if match not in matches:
            matches.append(match)

    if not matches:
        return _broken_link(link, source_document, "filename mention did not match any repo file")
    if len(matches) > 1:
        preview = ", ".join(f"`{value}`" for value in matches[:5])
        if len(matches) > 5:
            preview += f", and {len(matches) - 5} more"
        return _broken_link(link, source_document, f"filename mention is ambiguous across multiple repo files: {preview}")

    target_path = matches[0]
    target_document = document_by_path.get(target_path)
    resolved_link = LinkRecord(
        from_doc_id=link.from_doc_id,
        from_anchor=link.from_anchor,
        link_type=link.link_type,
        link_text=link.link_text,
        raw_target=link.raw_target,
        to_doc_id=target_document.doc_id if target_document is not None else None,
        to_path=target_path,
        to_anchor=None,
        resolved=True,
    )
    return _ResolvedLink(record=resolved_link, relation="mentions_filename", broken=None)


def _relationship_seed_from_link(*, source_document: DocumentRecord, link: LinkRecord, relation: str) -> _RelationshipSeed:
    return _RelationshipSeed(
        from_id=source_document.doc_id,
        from_kind="document",
        relation=relation,
        to_id=link.to_doc_id,
        to_kind="document" if link.to_doc_id is not None else None,
        to_path=link.to_path,
        source_type="extracted",
        evidence_json={
            "kind": "link",
            "from_path": source_document.path,
            "from_anchor": link.from_anchor,
            "link_type": link.link_type,
            "raw_target": link.raw_target,
            "to_anchor": link.to_anchor,
            "mention_count": 1,
        },
        confidence=1.0,
    )


def _collapse_relationships(seeds: Iterable[_RelationshipSeed]) -> tuple[RelationshipRecord, ...]:
    grouped: dict[tuple[str, str, str, str | None, str | None, str | None, str], list[_RelationshipSeed]] = defaultdict(list)
    for seed in seeds:
        grouped[
            (
                seed.from_id,
                seed.from_kind,
                seed.relation,
                seed.to_id,
                seed.to_kind,
                seed.to_path,
                seed.source_type,
            )
        ].append(seed)

    relationships: list[RelationshipRecord] = []
    for key in sorted(
        grouped,
        key=lambda entry: tuple("" if value is None else str(value) for value in entry),
    ):
        entries = grouped[key]
        merged_evidence = _merge_evidence(entry.evidence_json for entry in entries)
        merged_confidence = min(
            (entry.confidence for entry in entries if entry.confidence is not None),
            default=None,
        )
        merged_status = next((entry.status for entry in entries if entry.status is not None), None)
        from_id, from_kind, relation, to_id, to_kind, to_path, source_type = key
        relationship_id = _build_relationship_id(
            from_id=from_id,
            from_kind=from_kind,
            relation=relation,
            to_id=to_id,
            to_kind=to_kind,
            to_path=to_path,
            source_type=source_type,
        )
        relationships.append(
            RelationshipRecord(
                relationship_id=relationship_id,
                from_id=from_id,
                from_kind=from_kind,
                relation=relation,
                to_id=to_id,
                to_kind=to_kind,
                to_path=to_path,
                source_type=source_type,
                evidence_json=merged_evidence,
                confidence=merged_confidence,
                status=merged_status,
            )
        )
    return tuple(relationships)


def _merge_evidence(entries: Iterable[dict[str, Any]]) -> dict[str, Any]:
    evidence_list = [dict(entry) for entry in entries]
    if not evidence_list:
        return {}
    kind = evidence_list[0].get("kind")
    if kind == "link":
        from_path = evidence_list[0].get("from_path")
        link_type = evidence_list[0].get("link_type")
        from_anchors = sorted(
            {entry.get("from_anchor") for entry in evidence_list if entry.get("from_anchor") is not None}
        )
        raw_targets = sorted({entry.get("raw_target") for entry in evidence_list if entry.get("raw_target")})
        to_anchors = sorted({entry.get("to_anchor") for entry in evidence_list if entry.get("to_anchor") is not None})
        return {
            "kind": "link",
            "from_path": from_path,
            "link_type": link_type,
            "from_anchors": from_anchors,
            "raw_targets": raw_targets,
            "to_anchors": to_anchors,
            "mention_count": sum(int(entry.get("mention_count", 1)) for entry in evidence_list),
        }
    if kind == "semantic_id_mention":
        from_path = evidence_list[0].get("from_path")
        semantic_id = evidence_list[0].get("semantic_id")
        from_anchors = sorted(
            {entry.get("from_anchor") for entry in evidence_list if entry.get("from_anchor") is not None}
        )
        line_numbers: list[int] = []
        for entry in evidence_list:
            for line_number in entry.get("line_numbers", []):
                if line_number not in line_numbers:
                    line_numbers.append(int(line_number))
        return {
            "kind": "semantic_id_mention",
            "from_path": from_path,
            "semantic_id": semantic_id,
            "from_anchors": from_anchors,
            "line_numbers": sorted(line_numbers),
            "mention_count": sum(int(entry.get("mention_count", 1)) for entry in evidence_list),
        }
    if kind == "document_classification":
        return dict(evidence_list[0])
    merged: dict[str, Any] = {"entries": evidence_list, "entry_count": len(evidence_list)}
    if kind is not None:
        merged["kind"] = kind
    return merged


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


def _build_heading_anchor_index(headings: Sequence[HeadingRecord]) -> dict[str, frozenset[str]]:
    grouped: dict[str, set[str]] = defaultdict(set)
    for heading in headings:
        grouped[heading.doc_id].add(heading.anchor)
    return {doc_id: frozenset(sorted(anchors)) for doc_id, anchors in grouped.items()}


def _build_filename_index(file_records: Sequence[FileRecord]) -> dict[str, tuple[str, ...]]:
    grouped: dict[str, list[str]] = defaultdict(list)
    for record in sorted(file_records, key=lambda entry: entry.path):
        if not record.included or record.index_mode == "excluded":
            continue
        filename = PurePosixPath(record.path).name.lower()
        grouped[filename].append(record.path)
    return {name: tuple(paths) for name, paths in grouped.items()}


def _split_target(raw_target: str) -> tuple[str, str | None]:
    path_part, separator, anchor_part = raw_target.partition("#")
    if not separator:
        return raw_target.strip(), None
    return path_part.strip(), anchor_part.strip() or None


def _resolve_markdown_relative_target(root: Path, source_path: str, target_path: str) -> str | None:
    candidate = target_path.strip()
    if not candidate:
        return None
    source_dir = (root / source_path).parent
    attempts: list[Path] = [(source_dir / candidate)]
    if not candidate.startswith(("./", "../")):
        attempts.append(root / candidate)

    normalized_attempts: list[str] = []
    for attempt in attempts:
        try:
            normalized = normalize_repo_path(attempt.resolve(), repo_root=root)
        except ValueError:
            continue
        if normalized not in normalized_attempts:
            normalized_attempts.append(normalized)
        if (root / normalized).exists():
            return normalized
    return normalized_attempts[0] if normalized_attempts else None


def _resolve_repo_path_candidate(root: Path, source_path: str, target_path: str) -> str | None:
    candidate = target_path.strip().rstrip("/")
    if not candidate:
        return None
    if candidate.startswith(("~/", "/")):
        return None
    if candidate.startswith(("./", "../")):
        source_dir = (root / source_path).parent
        try:
            return normalize_repo_path((source_dir / candidate).resolve(), repo_root=root)
        except ValueError:
            return None
    try:
        normalized = normalize_repo_path(candidate)
    except ValueError:
        return None
    return normalized


def _resolve_existing_target(root: Path, candidate_path: str) -> tuple[str, bool] | None:
    candidate = (root / candidate_path).resolve()
    try:
        normalized = normalize_repo_path(candidate, repo_root=root)
    except ValueError:
        return None
    if candidate.is_file() or candidate.is_dir():
        return normalized, candidate.is_dir()
    return None


def _same_directory_candidate(source_path: str, filename: str) -> str | None:
    try:
        candidate = normalize_repo_path(PurePosixPath(source_path).parent / filename)
    except ValueError:
        return None
    return candidate


def _looks_external_target(raw_target: str) -> bool:
    target = raw_target.strip()
    if not target:
        return False
    return target.startswith(_URL_PREFIXES) or target.startswith(("~/", "/"))


def _is_low_confidence_repo_path_reference(raw_target: str) -> bool:
    target = raw_target.strip()
    if not target:
        return True
    if any(marker in target for marker in ("*", "?", "[", "]", "{", "}", "<", ">")):
        return True
    if re.search(r"\b(?:YYYY|MM|DD)\b", target):
        return True
    stripped = target.rstrip("/")
    if not stripped:
        return True
    if target.endswith("/"):
        return False
    last_component = stripped.rsplit("/", 1)[-1]
    return "." not in last_component


def _broken_link(
    link: LinkRecord,
    source_document: DocumentRecord,
    reason: str,
    *,
    candidate_path: str | None = None,
    candidate_anchor: str | None = None,
) -> _ResolvedLink:
    return _ResolvedLink(
        record=LinkRecord(
            from_doc_id=link.from_doc_id,
            from_anchor=link.from_anchor,
            link_type=link.link_type,
            link_text=link.link_text,
            raw_target=link.raw_target,
            to_doc_id=link.to_doc_id,
            to_path=link.to_path,
            to_anchor=link.to_anchor,
            resolved=False,
        ),
        relation=None,
        broken=BrokenReference(
            from_doc_id=source_document.doc_id,
            from_path=source_document.path,
            from_anchor=link.from_anchor,
            link_type=link.link_type,
            raw_target=link.raw_target,
            reason=reason,
            candidate_path=candidate_path,
            candidate_anchor=candidate_anchor,
        ),
    )


def _build_linker_stats(
    links: Sequence[LinkRecord],
    relationships: Sequence[RelationshipRecord],
    broken_references: Sequence[BrokenReference],
    unresolved_item_ids: Sequence[UnresolvedItemId],
) -> dict[str, Any]:
    relation_counts = Counter(relationship.relation for relationship in relationships)
    link_type_counts = Counter(link.link_type for link in links)
    resolved_type_counts = Counter(link.link_type for link in links if link.resolved)
    broken_type_counts = Counter(entry.link_type for entry in broken_references)
    document_to_item_relationships = sum(
        1
        for relationship in relationships
        if relationship.from_kind == "document" and relationship.to_kind == "item"
    )
    document_to_document_relationships = sum(
        1
        for relationship in relationships
        if relationship.from_kind == "document" and relationship.to_kind == "document"
    )
    return {
        "total_links": len(links),
        "resolved_links": sum(1 for link in links if link.resolved),
        "unresolved_internal_references": len(broken_references),
        "broken_by_type": dict(sorted(broken_type_counts.items())),
        "links_by_type": dict(sorted(link_type_counts.items())),
        "resolved_links_by_type": dict(sorted(resolved_type_counts.items())),
        "total_relationships": len(relationships),
        "relationships_by_type": dict(sorted(relation_counts.items())),
        "document_to_document_relationships": document_to_document_relationships,
        "document_to_item_relationships": document_to_item_relationships,
        "contained_in_domain_relationships": relation_counts.get("contained_in_domain", 0),
        "unresolved_item_ids": len(unresolved_item_ids),
    }
