"""Markdown parsing helpers for repoctl."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any, Sequence

from repoctl.models import DocumentRecord, HeadingRecord, LinkRecord
from repoctl.util import normalize_anchor, normalize_repo_path

_HEADING_RE = re.compile(r"^(?P<marks>#{1,6})[ \t]+(?P<text>.*?)(?:[ \t]+#+[ \t]*)?$")
_FENCE_RE = re.compile(r"^\s*(?P<fence>`{3,}|~{3,})(?P<rest>.*)$")
_METADATA_BULLET_RE = re.compile(
    r"^\s*[-*]\s+(?P<key>[A-Za-z][A-Za-z0-9 /()'&.,+-]{0,60}?):\s*(?P<value>\S.*)?\s*$"
)
_METADATA_PLAIN_RE = re.compile(
    r"^\s*(?P<key>[A-Za-z][A-Za-z0-9 /()'&.,+-]{0,60}?):\s*(?P<value>\S.*)?\s*$"
)
_MARKDOWN_LINK_RE = re.compile(r"(?<!!)\[(?P<text>[^\]]+)\]\((?P<target>[^)\n]+)\)")
_BACKTICK_RE = re.compile(r"`([^`\n]+)`")
_TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$")
_SEMANTIC_ID_SCAN_RE = re.compile(r"\b([A-Z][A-Z0-9_]*-\d{1,4}[A-Z]?)\b")
_BARE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_@.-])"
    r"((?:~?/|\.{1,2}/)?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+(?:/[A-Za-z0-9_.-]+)?/?)"
    r"(?![A-Za-z0-9_./-])"
)
_FILENAME_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+\.(?:md|pdf|docx|png|jpe?g|gif|webp|csv|json|jsonl|py|toml|ya?ml|txt|html|sqlite))(?![A-Za-z0-9_./-])",
    re.IGNORECASE,
)
_URL_PREFIXES = ("http://", "https://", "mailto:")
_KNOWN_FILE_EXTENSIONS = {
    ".md",
    ".pdf",
    ".docx",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".csv",
    ".json",
    ".jsonl",
    ".py",
    ".toml",
    ".yaml",
    ".yml",
    ".txt",
    ".html",
    ".sqlite",
}
_REPO_TOP_LEVEL_PREFIXES = {
    "adrian-notes.md",
    "archive",
    "audits",
    "controls",
    "docs",
    "evidence",
    "index",
    "plans",
    "procedures",
    "program",
    "README.md",
    "references",
    "reports",
    "risks",
    "tasks",
    "templates",
    "tools",
    "vendors",
    "working",
}
_INTERNAL_ID_PREFIXES = {
    "BCDR",
    "CA",
    "CG",
    "DPP",
    "ENG",
    "EPS",
    "EX",
    "GOV",
    "I",
    "IAM",
    "ID",
    "IR",
    "IRT",
    "LOG",
    "PT",
    "R",
    "TPM",
    "TRN",
    "VM",
}


class MarkdownParseError(ValueError):
    """Raised when repoctl cannot parse a Markdown document deterministically."""


@dataclass(frozen=True, slots=True)
class TableBlock:
    """A raw Markdown table block captured with line provenance."""

    doc_id: str
    path: str
    ordinal: int
    line_start: int
    line_end: int
    raw_text: str


@dataclass(frozen=True, slots=True)
class SemanticIdMention:
    """A semantic ID mention with stable document provenance."""

    doc_id: str
    path: str
    semantic_id: str
    line_number: int
    from_anchor: str | None
    is_external: bool = False


@dataclass(frozen=True, slots=True)
class ParsedMarkdownDocument:
    """Parsed Markdown structures for one document."""

    document: DocumentRecord
    headings: tuple[HeadingRecord, ...]
    links: tuple[LinkRecord, ...]
    tables: tuple[TableBlock, ...]
    semantic_id_mentions: tuple[SemanticIdMention, ...]
    title: str | None
    metadata_fields: dict[str, Any]
    code_fence_count: int
    line_count: int


@dataclass(frozen=True, slots=True)
class MarkdownParseResult:
    """Markdown corpus parse output plus deterministic summary statistics."""

    documents: tuple[DocumentRecord, ...]
    parsed_documents: tuple[ParsedMarkdownDocument, ...]
    headings: tuple[HeadingRecord, ...]
    links: tuple[LinkRecord, ...]
    tables: tuple[TableBlock, ...]
    semantic_id_mentions: tuple[SemanticIdMention, ...]
    stats: dict[str, Any]

    @property
    def parsed_by_doc_id(self) -> dict[str, ParsedMarkdownDocument]:
        return {entry.document.doc_id: entry for entry in self.parsed_documents}


def parse_markdown_corpus(repo_root: str | Path, documents: Sequence[DocumentRecord]) -> MarkdownParseResult:
    """Parse the repository's Markdown corpus into deterministic intermediate structures."""
    root = Path(repo_root).resolve()
    parsed_documents: list[ParsedMarkdownDocument] = []
    enriched_documents: list[DocumentRecord] = []
    headings: list[HeadingRecord] = []
    links: list[LinkRecord] = []
    tables: list[TableBlock] = []
    semantic_mentions: list[SemanticIdMention] = []
    parsed_doc_ids: set[str] = set()

    for document in sorted(documents, key=lambda record: record.path):
        if document.source_kind != "markdown" or document.extension != ".md":
            enriched_documents.append(document)
            continue
        parsed = parse_markdown_document(root, document)
        parsed_documents.append(parsed)
        enriched_documents.append(parsed.document)
        parsed_doc_ids.add(document.doc_id)
        headings.extend(parsed.headings)
        links.extend(parsed.links)
        tables.extend(parsed.tables)
        semantic_mentions.extend(parsed.semantic_id_mentions)

    return MarkdownParseResult(
        documents=tuple(enriched_documents),
        parsed_documents=tuple(parsed_documents),
        headings=tuple(headings),
        links=tuple(links),
        tables=tuple(tables),
        semantic_id_mentions=tuple(semantic_mentions),
        stats=_build_parse_stats(
            documents=enriched_documents,
            parsed_documents=parsed_documents,
            headings=headings,
            links=links,
            tables=tables,
            semantic_mentions=semantic_mentions,
            parsed_doc_ids=parsed_doc_ids,
        ),
    )


def parse_markdown_document(repo_root: str | Path, document: DocumentRecord) -> ParsedMarkdownDocument:
    """Parse one Markdown document from disk."""
    root = Path(repo_root).resolve()
    source_path = root / document.path
    if not source_path.exists():
        raise MarkdownParseError(f"Markdown source does not exist: {document.path}")

    try:
        text = source_path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        text = source_path.read_text(encoding="utf-8", errors="replace")

    lines = text.splitlines()
    code_flags, code_fence_count = _scan_code_fences(lines)
    headings = _extract_headings(document.doc_id, lines, code_flags)
    line_to_anchor = _build_line_anchor_map(lines, headings)
    title = _extract_title(headings)
    metadata_fields = _extract_metadata_fields(lines, code_flags)
    links = _extract_links(document, lines, code_flags, line_to_anchor)
    tables = _extract_tables(document, lines, code_flags)
    semantic_mentions = _extract_semantic_mentions(document, lines, code_flags, line_to_anchor)
    enriched_document = _enrich_document(document, title, metadata_fields, code_fence_count, tables, semantic_mentions, headings, links)

    return ParsedMarkdownDocument(
        document=enriched_document,
        headings=tuple(headings),
        links=tuple(links),
        tables=tuple(tables),
        semantic_id_mentions=tuple(semantic_mentions),
        title=title,
        metadata_fields=metadata_fields,
        code_fence_count=code_fence_count,
        line_count=len(lines),
    )


def _scan_code_fences(lines: list[str]) -> tuple[list[bool], int]:
    code_flags = [False] * (len(lines) + 1)
    code_fence_count = 0
    in_fence = False
    fence_char = ""
    fence_length = 0

    for line_number, line in enumerate(lines, start=1):
        match = _FENCE_RE.match(line)
        if match:
            marker = match.group("fence")
            marker_char = marker[0]
            marker_length = len(marker)
            if not in_fence:
                in_fence = True
                fence_char = marker_char
                fence_length = marker_length
                code_fence_count += 1
                code_flags[line_number] = True
                continue
            if marker_char == fence_char and marker_length >= fence_length:
                code_flags[line_number] = True
                in_fence = False
                fence_char = ""
                fence_length = 0
                continue
        if in_fence:
            code_flags[line_number] = True
    return code_flags, code_fence_count


def _extract_headings(doc_id: str, lines: list[str], code_flags: list[bool]) -> list[HeadingRecord]:
    pending: list[tuple[int, int, str, str]] = []
    anchor_counts: dict[str, int] = {}

    for line_number, line in enumerate(lines, start=1):
        if code_flags[line_number]:
            continue
        match = _HEADING_RE.match(line.rstrip())
        if not match:
            continue
        level = len(match.group("marks"))
        heading_text = match.group("text").strip()
        if not heading_text:
            continue
        base_anchor = normalize_anchor(heading_text) or f"section-{len(pending) + 1}"
        anchor = _dedupe_anchor(base_anchor, anchor_counts)
        pending.append((level, line_number, heading_text, anchor))

    headings: list[HeadingRecord] = []
    for ordinal, (level, line_start, heading_text, anchor) in enumerate(pending):
        if ordinal + 1 < len(pending):
            line_end = pending[ordinal + 1][1] - 1
        else:
            line_end = max(line_start, len(lines))
        headings.append(
            HeadingRecord(
                doc_id=doc_id,
                ordinal=ordinal,
                level=level,
                heading=heading_text,
                anchor=anchor,
                line_start=line_start,
                line_end=line_end,
            )
        )
    return headings


def _build_line_anchor_map(lines: list[str], headings: Sequence[HeadingRecord]) -> list[str | None]:
    anchors = [None] * (len(lines) + 1)
    current_anchor: str | None = None
    heading_iter = iter(sorted(headings, key=lambda entry: entry.line_start))
    next_heading = next(heading_iter, None)

    for line_number in range(1, len(lines) + 1):
        while next_heading is not None and next_heading.line_start <= line_number:
            current_anchor = next_heading.anchor
            next_heading = next(heading_iter, None)
        anchors[line_number] = current_anchor
    return anchors


def _extract_title(headings: Sequence[HeadingRecord]) -> str | None:
    for heading in headings:
        if heading.level == 1:
            return heading.heading
    return None


def _extract_metadata_fields(lines: list[str], code_flags: list[bool], *, max_scan_lines: int = 40) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    scan_limit = min(len(lines), max_scan_lines)
    found_any = False
    for line_number in range(1, scan_limit + 1):
        if code_flags[line_number]:
            break
        line = lines[line_number - 1].rstrip()
        stripped = line.strip()
        if not stripped:
            if found_any:
                break
            continue
        if _HEADING_RE.match(stripped):
            if line_number == 1:
                continue
            break
        match = _METADATA_BULLET_RE.match(line) or _METADATA_PLAIN_RE.match(line)
        if not match:
            if found_any:
                break
            if line_number <= 3:
                continue
            break
        key = _normalize_metadata_key(match.group("key"))
        value = (match.group("value") or "").strip()
        if not key or not value:
            continue
        found_any = True
        _store_metadata_value(metadata, key, value)
    return metadata


def _extract_links(
    document: DocumentRecord,
    lines: list[str],
    code_flags: list[bool],
    line_to_anchor: list[str | None],
) -> list[LinkRecord]:
    links: list[LinkRecord] = []
    external_ref_keys: set[tuple[str | None, str, str]] = set()

    for line_number, line in enumerate(lines, start=1):
        if code_flags[line_number]:
            continue
        from_anchor = line_to_anchor[line_number]
        masked_line = line

        for match in _MARKDOWN_LINK_RE.finditer(line):
            link_text = match.group("text").strip()
            raw_target = _clean_markdown_target(match.group("target"))
            if not link_text or not raw_target:
                continue
            to_path, to_anchor = _derive_link_target_fields(raw_target)
            links.append(
                LinkRecord(
                    from_doc_id=document.doc_id,
                    from_anchor=from_anchor,
                    link_type="markdown_link",
                    link_text=link_text,
                    raw_target=raw_target,
                    to_doc_id=None,
                    to_path=to_path,
                    to_anchor=to_anchor,
                    resolved=False,
                )
            )
            masked_line = _mask_span(masked_line, match.start(), match.end())

        for match in _BACKTICK_RE.finditer(masked_line):
            candidate = match.group(1).strip()
            mention = _classify_path_or_filename_mention(candidate)
            if mention is None:
                continue
            raw_target, link_type, to_path = mention
            links.append(
                LinkRecord(
                    from_doc_id=document.doc_id,
                    from_anchor=from_anchor,
                    link_type=link_type,
                    link_text=candidate,
                    raw_target=raw_target,
                    to_doc_id=None,
                    to_path=to_path,
                    to_anchor=None,
                    resolved=False,
                )
            )
            masked_line = _mask_span(masked_line, match.start(), match.end())

        line_with_backticks_masked = re.sub(r"`[^`\n]+`", lambda token: " " * len(token.group(0)), masked_line)
        bare_seen: set[tuple[str, str, str | None]] = set()
        for match in _BARE_PATH_RE.finditer(line_with_backticks_masked):
            candidate = match.group(1).strip()
            mention = _classify_path_or_filename_mention(candidate)
            if mention is None:
                continue
            raw_target, link_type, to_path = mention
            key = (link_type, raw_target, to_path)
            if key in bare_seen:
                continue
            bare_seen.add(key)
            links.append(
                LinkRecord(
                    from_doc_id=document.doc_id,
                    from_anchor=from_anchor,
                    link_type=link_type,
                    link_text=candidate,
                    raw_target=raw_target,
                    to_doc_id=None,
                    to_path=to_path,
                    to_anchor=None,
                    resolved=False,
                )
            )

        for match in _FILENAME_RE.finditer(line_with_backticks_masked):
            candidate = match.group(1).strip()
            mention = _classify_path_or_filename_mention(candidate)
            if mention is None:
                continue
            raw_target, link_type, to_path = mention
            if link_type != "filename_mention":
                continue
            key = (link_type, raw_target, to_path)
            if key in bare_seen:
                continue
            bare_seen.add(key)
            links.append(
                LinkRecord(
                    from_doc_id=document.doc_id,
                    from_anchor=from_anchor,
                    link_type=link_type,
                    link_text=candidate,
                    raw_target=raw_target,
                    to_doc_id=None,
                    to_path=to_path,
                    to_anchor=None,
                    resolved=False,
                )
            )

        for external_id in _scan_external_ticket_refs(line):
            key = (from_anchor, external_id, "external_ref")
            if key in external_ref_keys:
                continue
            external_ref_keys.add(key)
            links.append(
                LinkRecord(
                    from_doc_id=document.doc_id,
                    from_anchor=from_anchor,
                    link_type="external_ref",
                    link_text=external_id,
                    raw_target=external_id,
                    to_doc_id=None,
                    to_path=None,
                    to_anchor=None,
                    resolved=False,
                )
            )
    return links


def _extract_tables(document: DocumentRecord, lines: list[str], code_flags: list[bool]) -> list[TableBlock]:
    tables: list[TableBlock] = []
    line_number = 1
    while line_number <= len(lines):
        if code_flags[line_number]:
            line_number += 1
            continue
        current = lines[line_number - 1].rstrip()
        if line_number >= len(lines):
            break
        next_line = lines[line_number].rstrip()
        if (
            current.strip()
            and "|" in current
            and not _TABLE_SEPARATOR_RE.match(current)
            and not code_flags[line_number + 1]
            and _TABLE_SEPARATOR_RE.match(next_line)
        ):
            start = line_number
            end = line_number + 1
            cursor = line_number + 2
            while cursor <= len(lines):
                if code_flags[cursor]:
                    break
                value = lines[cursor - 1].rstrip()
                if not value.strip() or "|" not in value:
                    break
                end = cursor
                cursor += 1
            tables.append(
                TableBlock(
                    doc_id=document.doc_id,
                    path=document.path,
                    ordinal=len(tables),
                    line_start=start,
                    line_end=end,
                    raw_text="\n".join(lines[start - 1 : end]),
                )
            )
            line_number = end + 1
            continue
        line_number += 1
    return tables


def _extract_semantic_mentions(
    document: DocumentRecord,
    lines: list[str],
    code_flags: list[bool],
    line_to_anchor: list[str | None],
) -> list[SemanticIdMention]:
    mentions: list[SemanticIdMention] = []
    seen: set[tuple[int, str]] = set()

    for line_number, line in enumerate(lines, start=1):
        if code_flags[line_number]:
            continue
        for match in _SEMANTIC_ID_SCAN_RE.finditer(line):
            semantic_id = match.group(1)
            key = (line_number, semantic_id)
            if key in seen:
                continue
            seen.add(key)
            mentions.append(
                SemanticIdMention(
                    doc_id=document.doc_id,
                    path=document.path,
                    semantic_id=semantic_id,
                    line_number=line_number,
                    from_anchor=line_to_anchor[line_number],
                    is_external=_semantic_id_prefix(semantic_id) not in _INTERNAL_ID_PREFIXES,
                )
            )
    return mentions


def _enrich_document(
    document: DocumentRecord,
    title: str | None,
    metadata_fields: dict[str, Any],
    code_fence_count: int,
    tables: Sequence[TableBlock],
    semantic_mentions: Sequence[SemanticIdMention],
    headings: Sequence[HeadingRecord],
    links: Sequence[LinkRecord],
) -> DocumentRecord:
    payload = document.to_dict()
    metadata_json = dict(document.metadata_json or {})
    metadata_json["markdown"] = {
        "metadata_fields": metadata_fields,
        "code_fence_count": code_fence_count,
        "table_block_count": len(tables),
        "semantic_id_mention_count": len(semantic_mentions),
        "path_mention_count": sum(
            1 for link in links if link.link_type in {"repo_path_mention", "filename_mention"}
        ),
        "external_ref_count": sum(1 for link in links if link.link_type == "external_ref"),
    }
    payload["metadata_json"] = metadata_json
    if not payload.get("title") and title:
        payload["title"] = title
    payload["heading_count"] = len(headings)
    return DocumentRecord(**payload)


def _build_parse_stats(
    *,
    documents: Sequence[DocumentRecord],
    parsed_documents: Sequence[ParsedMarkdownDocument],
    headings: Sequence[HeadingRecord],
    links: Sequence[LinkRecord],
    tables: Sequence[TableBlock],
    semantic_mentions: Sequence[SemanticIdMention],
    parsed_doc_ids: set[str],
) -> dict[str, Any]:
    by_link_type = Counter(link.link_type for link in links)
    docs_with_metadata = sum(1 for entry in parsed_documents if entry.metadata_fields)
    docs_with_tables = sum(1 for entry in parsed_documents if entry.tables)
    docs_with_semantic_ids = sum(1 for entry in parsed_documents if entry.semantic_id_mentions)
    docs_with_path_mentions = sum(
        1
        for entry in parsed_documents
        if any(link.link_type in {"repo_path_mention", "filename_mention"} for link in entry.links)
    )
    docs_with_titles = sum(1 for entry in parsed_documents if entry.title)
    internal_semantic_mentions = sum(1 for entry in semantic_mentions if not entry.is_external)
    external_semantic_mentions = len(semantic_mentions) - internal_semantic_mentions

    return {
        "parsed_markdown_documents": len(parsed_documents),
        "unparsed_documents": len(documents) - len(parsed_doc_ids),
        "documents_with_titles": docs_with_titles,
        "documents_with_metadata": docs_with_metadata,
        "documents_with_tables": docs_with_tables,
        "documents_with_semantic_ids": docs_with_semantic_ids,
        "documents_with_path_mentions": docs_with_path_mentions,
        "total_headings": len(headings),
        "total_links": len(links),
        "total_tables": len(tables),
        "total_semantic_id_mentions": len(semantic_mentions),
        "internal_semantic_id_mentions": internal_semantic_mentions,
        "external_semantic_id_mentions": external_semantic_mentions,
        "code_fence_blocks": sum(entry.code_fence_count for entry in parsed_documents),
        "by_link_type": dict(sorted(by_link_type.items())),
    }


def _dedupe_anchor(base_anchor: str, anchor_counts: dict[str, int]) -> str:
    count = anchor_counts.get(base_anchor, 0) + 1
    anchor_counts[base_anchor] = count
    if count == 1:
        return base_anchor
    return f"{base_anchor}-{count}"


def _normalize_metadata_key(value: str) -> str:
    key = value.strip().lower()
    key = key.replace("/", " ")
    key = re.sub(r"[^a-z0-9]+", "_", key)
    return key.strip("_")


def _store_metadata_value(metadata: dict[str, Any], key: str, value: str) -> None:
    existing = metadata.get(key)
    if existing is None:
        metadata[key] = value
        return
    if isinstance(existing, list):
        existing.append(value)
        return
    metadata[key] = [existing, value]


def _clean_markdown_target(value: str) -> str:
    target = value.strip()
    if target.startswith("<") and target.endswith(">"):
        target = target[1:-1].strip()
    if " " in target and not target.startswith(_URL_PREFIXES):
        candidate, remainder = target.split(" ", 1)
        if remainder.lstrip().startswith(('"', "'")):
            target = candidate
    return target.strip()


def _derive_link_target_fields(raw_target: str) -> tuple[str | None, str | None]:
    target = raw_target.strip()
    if not target:
        return None, None
    if target.startswith("#"):
        return None, normalize_anchor(target[1:])
    path_part, _, anchor_part = target.partition("#")
    to_anchor = normalize_anchor(anchor_part) if anchor_part else None
    if _is_repo_root_relative_path(path_part):
        try:
            return normalize_repo_path(path_part), to_anchor
        except ValueError:
            return None, to_anchor
    return None, to_anchor


def _classify_path_or_filename_mention(candidate: str) -> tuple[str, str, str | None] | None:
    raw_target = _clean_candidate(candidate)
    if not raw_target or raw_target.startswith("#") or raw_target.startswith(_URL_PREFIXES):
        return None

    if "/" in raw_target or raw_target.endswith("/"):
        if raw_target.startswith(("~/", "/")):
            return raw_target, "external_ref", None
        if raw_target.startswith(("./", "../")):
            return raw_target, "repo_path_mention", None
        if _looks_like_repo_rootish_reference(raw_target):
            to_path = None
            if _is_repo_root_relative_path(raw_target):
                try:
                    to_path = normalize_repo_path(raw_target.rstrip("/"))
                except ValueError:
                    to_path = None
            return raw_target, "repo_path_mention", to_path
        return None

    lower = raw_target.lower()
    if any(lower.endswith(extension) for extension in _KNOWN_FILE_EXTENSIONS):
        return raw_target, "filename_mention", None
    return None


def _clean_candidate(candidate: str) -> str:
    value = candidate.strip().strip("\"'()[]{}<>,.;:")
    if value.endswith("#"):
        value = value[:-1]
    return value.strip()


def _looks_like_repo_rootish_reference(value: str) -> bool:
    candidate = value.strip().rstrip("/")
    if not candidate or candidate.startswith(("./", "../", "~/", "/")):
        return False
    first_component = candidate.split("/", 1)[0]
    if first_component in _REPO_TOP_LEVEL_PREFIXES:
        return True
    last_component = candidate.rsplit("/", 1)[-1].lower()
    return any(last_component.endswith(extension) for extension in _KNOWN_FILE_EXTENSIONS)


def _is_repo_root_relative_path(value: str) -> bool:
    candidate = value.strip().rstrip("/")
    if not candidate or candidate.startswith(("./", "../", "~/", "/")):
        return False
    if any(marker in candidate for marker in ("*", "?", "[", "]")):
        return False
    first_component = candidate.split("/", 1)[0]
    return first_component in _REPO_TOP_LEVEL_PREFIXES


def _mask_span(text: str, start: int, end: int) -> str:
    return text[:start] + (" " * (end - start)) + text[end:]


def _semantic_id_prefix(value: str) -> str:
    return value.split("-", 1)[0]


def _scan_external_ticket_refs(line: str) -> list[str]:
    refs: list[str] = []
    for match in _SEMANTIC_ID_SCAN_RE.finditer(line):
        semantic_id = match.group(1)
        if _semantic_id_prefix(semantic_id) in _INTERNAL_ID_PREFIXES:
            continue
        refs.append(semantic_id)
    return refs
