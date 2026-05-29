"""Chunk generation and document enrichment for repoctl."""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import re
from typing import Any, Sequence

from repoctl.markdown import MarkdownParseResult
from repoctl.models import ChunkRecord, DocumentRecord, HeadingRecord

_WORD_RE = re.compile(r"\b[\w'-]+\b", re.UNICODE)


@dataclass(frozen=True, slots=True)
class ChunkBuildResult:
    """Deterministic chunk output plus enriched document records."""

    documents: tuple[DocumentRecord, ...]
    chunks: tuple[ChunkRecord, ...]
    stats: dict[str, Any]


def build_chunks(repo_root: str | Path, markdown_result: MarkdownParseResult) -> ChunkBuildResult:
    """Build section-level chunks for parsed Markdown documents."""
    root = Path(repo_root).resolve()
    parsed_by_doc_id = markdown_result.parsed_by_doc_id
    documents: list[DocumentRecord] = []
    chunks: list[ChunkRecord] = []
    docs_with_intro_chunk = 0
    docs_without_headings = 0

    for document in sorted(markdown_result.documents, key=lambda record: record.path):
        parsed = parsed_by_doc_id.get(document.doc_id)
        if parsed is None:
            documents.append(document)
            continue

        lines = _read_markdown_lines(root / document.path)
        document_chunks, has_intro_chunk = build_document_chunks(document, parsed.headings, lines)
        if has_intro_chunk:
            docs_with_intro_chunk += 1
        if not parsed.headings:
            docs_without_headings += 1

        chunks.extend(document_chunks)
        documents.append(
            _enrich_document(
                document,
                word_count=_count_words("\n".join(lines)),
                heading_count=len(parsed.headings),
                chunk_count=len(document_chunks),
                line_count=len(lines),
                has_intro_chunk=has_intro_chunk,
            )
        )

    return ChunkBuildResult(
        documents=tuple(documents),
        chunks=tuple(chunks),
        stats=_build_chunk_stats(
            markdown_result=markdown_result,
            chunks=chunks,
            documents=documents,
            docs_with_intro_chunk=docs_with_intro_chunk,
            docs_without_headings=docs_without_headings,
        ),
    )


def build_document_chunks(
    document: DocumentRecord,
    headings: Sequence[HeadingRecord],
    lines: Sequence[str],
) -> tuple[tuple[ChunkRecord, ...], bool]:
    """Build deterministic chunks for one parsed Markdown document."""
    title = _chunk_title(document)
    ordered_headings = tuple(sorted(headings, key=lambda entry: (entry.line_start, entry.ordinal)))
    chunks: list[ChunkRecord] = []
    ordinal = 0
    has_intro_chunk = False

    if not ordered_headings:
        text = _normalize_chunk_text("\n".join(lines)) or title
        chunks.append(
            ChunkRecord(
                chunk_id=_chunk_id(document.path, "document"),
                doc_id=document.doc_id,
                path=document.path,
                title=title,
                heading=None,
                heading_level=None,
                anchor=None,
                ordinal=ordinal,
                text=text,
                token_estimate=_estimate_token_count(text),
            )
        )
        return tuple(chunks), has_intro_chunk

    first_heading = ordered_headings[0]
    intro_text = _normalize_chunk_text("\n".join(lines[: first_heading.line_start - 1]))
    if intro_text:
        chunks.append(
            ChunkRecord(
                chunk_id=_chunk_id(document.path, "intro"),
                doc_id=document.doc_id,
                path=document.path,
                title=title,
                heading=None,
                heading_level=None,
                anchor=None,
                ordinal=ordinal,
                text=intro_text,
                token_estimate=_estimate_token_count(intro_text),
            )
        )
        ordinal += 1
        has_intro_chunk = True

    for heading in ordered_headings:
        raw_text = "\n".join(lines[heading.line_start - 1 : heading.line_end])
        section_text = _normalize_chunk_text(raw_text) or f"{'#' * heading.level} {heading.heading}"
        chunks.append(
            ChunkRecord(
                chunk_id=_chunk_id(document.path, f"section:{heading.anchor}"),
                doc_id=document.doc_id,
                path=document.path,
                title=title,
                heading=heading.heading,
                heading_level=heading.level,
                anchor=heading.anchor,
                ordinal=ordinal,
                text=section_text,
                token_estimate=_estimate_token_count(section_text),
            )
        )
        ordinal += 1

    return tuple(chunks), has_intro_chunk


def _enrich_document(
    document: DocumentRecord,
    *,
    word_count: int,
    heading_count: int,
    chunk_count: int,
    line_count: int,
    has_intro_chunk: bool,
) -> DocumentRecord:
    payload = document.to_dict()
    metadata_json = dict(document.metadata_json or {})
    markdown_metadata = dict(metadata_json.get("markdown") or {})
    markdown_metadata["chunk_count"] = chunk_count
    markdown_metadata["line_count"] = line_count
    markdown_metadata["has_intro_chunk"] = has_intro_chunk
    metadata_json["markdown"] = markdown_metadata
    payload["metadata_json"] = metadata_json
    payload["word_count"] = word_count
    payload["heading_count"] = heading_count
    return DocumentRecord(**payload)


def _build_chunk_stats(
    *,
    markdown_result: MarkdownParseResult,
    chunks: Sequence[ChunkRecord],
    documents: Sequence[DocumentRecord],
    docs_with_intro_chunk: int,
    docs_without_headings: int,
) -> dict[str, Any]:
    chunked_documents = sum(1 for document in documents if document.word_count is not None)
    total_chunk_tokens = sum(chunk.token_estimate for chunk in chunks)
    max_chunk_tokens = max((chunk.token_estimate for chunk in chunks), default=0)
    total_word_count = sum(document.word_count or 0 for document in documents)

    return {
        "chunked_documents": chunked_documents,
        "parsed_markdown_documents": markdown_result.stats["parsed_markdown_documents"],
        "documents_with_intro_chunk": docs_with_intro_chunk,
        "documents_without_headings": docs_without_headings,
        "total_chunks": len(chunks),
        "total_chunk_tokens": total_chunk_tokens,
        "max_chunk_tokens": max_chunk_tokens,
        "total_word_count": total_word_count,
        "average_chunks_per_document": round(len(chunks) / chunked_documents, 2) if chunked_documents else 0.0,
    }


def _read_markdown_lines(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        text = path.read_text(encoding="utf-8", errors="replace")
    return text.splitlines()


def _chunk_title(document: DocumentRecord) -> str:
    if document.title:
        return document.title
    return Path(document.path).stem or document.path


def _chunk_id(path: str, suffix: str) -> str:
    return f"chunk:{path}#{suffix}"


def _normalize_chunk_text(text: str) -> str:
    return text.strip()


def _count_words(text: str) -> int:
    return len(_WORD_RE.findall(text))


def _estimate_token_count(text: str) -> int:
    if not text:
        return 0
    word_count = _count_words(text)
    return max(1, math.ceil(max(word_count * 1.25, len(text) / 5)))
