"""Optional AI-style enrichment suggestion workflow helpers."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from repoctl.knowledge import append_ai_suggestions, knowledge_fingerprint, load_knowledge_records
from repoctl.query import QueryError, connect_catalog, get_stale_status, resolve_target

_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "into",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "their",
        "this",
        "to",
        "with",
        "will",
        "must",
        "may",
        "can",
        "should",
        "within",
        "under",
        "via",
        "using",
        "use",
        "used",
        "than",
        "then",
        "not",
        "no",
        "your",
        "our",
        "repo",
        "document",
        "documents",
        "record",
        "records",
    }
)
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{2,}")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_POLICY_HINT_RE = re.compile(r"\bpolicy\b", re.IGNORECASE)
_PROCEDURE_HINT_RE = re.compile(r"\b(procedure|process|runbook|playbook|workflow)\b", re.IGNORECASE)
_SUMMARY_RELATION = "has_summary"
_DEFAULT_CREATED_BY = "repoctl-enrich"


class EnrichError(RuntimeError):
    """Raised when optional enrichment operations fail."""


@dataclass(frozen=True, slots=True)
class DocumentContext:
    record: dict[str, Any]
    chunk_ids: tuple[str, ...]
    quote: str
    tokens: frozenset[str]
    neighbor_ids: frozenset[str]
    relationship_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ItemContext:
    record: dict[str, Any]
    relationship_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SuggestionDraft:
    from_id: str
    relation: str
    to_id: str | None
    payload: dict[str, Any] | None
    confidence: float | None
    evidence: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_id": self.from_id,
            "relation": self.relation,
            "to_id": self.to_id,
            "payload": dict(self.payload) if self.payload is not None else None,
            "confidence": self.confidence,
            "evidence": [dict(entry) for entry in self.evidence],
        }

    def fingerprint(self) -> str:
        return knowledge_fingerprint(self.to_dict())



def suggest_enrichment(
    repo_root: str | Path,
    *,
    doc_targets: Iterable[str] = (),
    item_targets: Iterable[str] = (),
    all_targets: bool = False,
    limit: int = 20,
    min_confidence: float = 0.6,
    dry_run: bool = False,
    created_by: str = _DEFAULT_CREATED_BY,
) -> dict[str, Any]:
    """Generate review-gated AI-style suggestions from indexed repo data."""
    if limit < 1:
        raise EnrichError("limit must be >= 1")
    if not (0.0 <= min_confidence <= 1.0):
        raise EnrichError("min_confidence must be between 0.0 and 1.0")
    requested_doc_targets = tuple(str(target).strip() for target in doc_targets if str(target).strip())
    requested_item_targets = tuple(str(target).strip() for target in item_targets if str(target).strip())
    if not all_targets and not requested_doc_targets and not requested_item_targets:
        raise EnrichError("enrich suggest requires --doc, --item, or --all")

    connection = connect_catalog(repo_root)
    try:
        stale = get_stale_status(repo_root, connection)
        selected_doc_ids, selected_item_ids = _resolve_scope(
            connection,
            doc_targets=requested_doc_targets,
            item_targets=requested_item_targets,
            all_targets=all_targets,
        )
        document_contexts = _load_document_contexts(connection)
        item_contexts = _load_item_contexts(connection)
        relationship_triplets = _load_relationship_triplets(connection)
    finally:
        connection.close()

    existing_records = load_knowledge_records(repo_root)
    existing_fingerprints = {knowledge_fingerprint(record) for record in existing_records}
    existing_fingerprints.update(
        _triplet_fingerprint(record.from_id, record.relation, record.to_id)
        for record in existing_records
        if record.to_id is not None
    )
    existing_fingerprints.update(
        _triplet_fingerprint(from_id, relation, to_id)
        for from_id, relation, to_id in relationship_triplets
        if to_id is not None
    )

    generated: list[SuggestionDraft] = []
    skipped_existing = 0
    skipped_low_confidence = 0
    selected_documents = [document_contexts[doc_id] for doc_id in selected_doc_ids if doc_id in document_contexts]
    selected_items = [item_contexts[item_id] for item_id in selected_item_ids if item_id in item_contexts]

    for context in selected_documents:
        summary_draft = _build_document_summary(context)
        if summary_draft.confidence is not None and summary_draft.confidence < min_confidence:
            skipped_low_confidence += 1
        elif _seen_fingerprint(summary_draft, existing_fingerprints, generated):
            skipped_existing += 1
        else:
            generated.append(summary_draft)
        for relationship_draft in _build_document_relationship_suggestions(context, document_contexts.values()):
            if relationship_draft.confidence is not None and relationship_draft.confidence < min_confidence:
                skipped_low_confidence += 1
                continue
            if _seen_fingerprint(relationship_draft, existing_fingerprints, generated):
                skipped_existing += 1
                continue
            generated.append(relationship_draft)

    for context in selected_items:
        summary_draft = _build_item_summary(context)
        if summary_draft.confidence is not None and summary_draft.confidence < min_confidence:
            skipped_low_confidence += 1
        elif _seen_fingerprint(summary_draft, existing_fingerprints, generated):
            skipped_existing += 1
        else:
            generated.append(summary_draft)

    ordered_drafts = sorted(
        generated,
        key=lambda draft: (
            -(draft.confidence or 0.0),
            draft.from_id,
            draft.relation,
            draft.to_id or "",
            json.dumps(draft.payload or {}, sort_keys=True),
        ),
    )[:limit]

    records: list[dict[str, Any]]
    written_count = 0
    if dry_run or not ordered_drafts:
        records = [draft.to_dict() for draft in ordered_drafts]
    else:
        written = append_ai_suggestions(
            repo_root,
            suggestions=[draft.to_dict() for draft in ordered_drafts],
            created_by=created_by or _DEFAULT_CREATED_BY,
        )
        records = [record.to_dict() for record in written]
        written_count = len(written)

    return {
        "mode": "suggest",
        "scope": {
            "all": all_targets,
            "doc_targets": list(requested_doc_targets),
            "item_targets": list(requested_item_targets),
            "selected_documents": len(selected_documents),
            "selected_items": len(selected_items),
        },
        "stale": stale.to_dict(),
        "min_confidence": min_confidence,
        "limit": limit,
        "dry_run": dry_run,
        "created_by": created_by or _DEFAULT_CREATED_BY,
        "generated_count": len(ordered_drafts),
        "written_count": written_count,
        "skipped_existing": skipped_existing,
        "skipped_low_confidence": skipped_low_confidence,
        "records": records,
    }



def render_enrichment_results(payload: dict[str, Any]) -> str:
    """Render human-readable enrichment suggestion output."""
    lines = [
        f"AI enrichment suggestions ({payload['generated_count']})",
        (
            f"- Scope: documents={payload['scope']['selected_documents']}, "
            f"items={payload['scope']['selected_items']}, all={payload['scope']['all']}"
        ),
        f"- Min confidence: {payload['min_confidence']:.2f}",
        f"- Dry run: {'yes' if payload['dry_run'] else 'no'}",
        f"- Skipped existing: {payload['skipped_existing']}",
        f"- Skipped low confidence: {payload['skipped_low_confidence']}",
    ]
    if payload.get("stale", {}).get("is_stale"):
        lines.append(
            f"- Warning: index is stale vs {payload['stale'].get('latest_repo_path') or 'repo state'}"
        )
    if not payload["records"]:
        lines.append("- No suggestions generated")
        return "\n".join(lines)
    if not payload["dry_run"]:
        lines.append(f"- Wrote suggestions: {payload['written_count']}")
    for record in payload["records"]:
        target = record.get("to_id") or "(annotation)"
        confidence = record.get("confidence")
        confidence_text = f"{confidence:.2f}" if isinstance(confidence, (int, float)) else "n/a"
        identifier = record.get("knowledge_id") or "(draft)"
        lines.append(
            f"- {identifier} {record['from_id']} --{record['relation']}--> {target} (confidence={confidence_text})"
        )
    return "\n".join(lines)



def _resolve_scope(
    connection,
    *,
    doc_targets: tuple[str, ...],
    item_targets: tuple[str, ...],
    all_targets: bool,
) -> tuple[list[str], list[str]]:
    document_ids: list[str] = []
    item_ids: list[str] = []
    seen_documents: set[str] = set()
    seen_items: set[str] = set()

    if all_targets:
        for row in connection.execute("SELECT doc_id FROM documents ORDER BY path").fetchall():
            doc_id = str(row[0])
            if doc_id not in seen_documents:
                seen_documents.add(doc_id)
                document_ids.append(doc_id)
        for row in connection.execute("SELECT item_id FROM record_items ORDER BY item_kind, item_key, item_id").fetchall():
            item_id = str(row[0])
            if item_id not in seen_items:
                seen_items.add(item_id)
                item_ids.append(item_id)

    for target in doc_targets:
        resolved = resolve_target(connection, target)
        if resolved.kind != "document":
            raise QueryError(f"--doc target must resolve to a document: {target}")
        if resolved.id not in seen_documents:
            seen_documents.add(resolved.id)
            document_ids.append(resolved.id)

    for target in item_targets:
        resolved = resolve_target(connection, target)
        if resolved.kind != "item":
            raise QueryError(f"--item target must resolve to a record item: {target}")
        if resolved.id not in seen_items:
            seen_items.add(resolved.id)
            item_ids.append(resolved.id)

    return document_ids, item_ids



def _load_document_contexts(connection) -> dict[str, DocumentContext]:
    documents = {
        str(row["doc_id"]): dict(row)
        for row in connection.execute(
            "SELECT doc_id, path, title, doc_type, domain, status, canonical, summary FROM documents ORDER BY path"
        ).fetchall()
    }
    chunks_by_doc: dict[str, list[dict[str, Any]]] = {}
    for row in connection.execute(
        "SELECT chunk_id, doc_id, heading, text, ordinal FROM chunks ORDER BY path, ordinal"
    ).fetchall():
        record = dict(row)
        chunks_by_doc.setdefault(str(row["doc_id"]), []).append(record)

    neighbor_ids_by_doc: dict[str, set[str]] = {doc_id: set() for doc_id in documents}
    relationship_ids_by_doc: dict[str, list[str]] = {doc_id: [] for doc_id in documents}
    for row in connection.execute(
        "SELECT relationship_id, from_id, to_id FROM relationships ORDER BY relationship_id"
    ).fetchall():
        relationship_id = str(row["relationship_id"])
        from_id = str(row["from_id"])
        to_id = str(row["to_id"]) if row["to_id"] is not None else None
        if from_id in relationship_ids_by_doc:
            relationship_ids_by_doc[from_id].append(relationship_id)
            if to_id is not None:
                neighbor_ids_by_doc[from_id].add(to_id)
        if to_id in relationship_ids_by_doc:
            relationship_ids_by_doc[to_id].append(relationship_id)
            neighbor_ids_by_doc[to_id].add(from_id)

    contexts: dict[str, DocumentContext] = {}
    for doc_id, record in documents.items():
        chunk_rows = chunks_by_doc.get(doc_id, [])
        chunk_ids = tuple(str(row["chunk_id"]) for row in chunk_rows[:4])
        text_for_tokens = "\n".join(str(row.get("text") or "") for row in chunk_rows[:2])
        quote = _best_quote(text_for_tokens or str(record.get("title") or record["path"]))
        title = str(record.get("title") or record["path"])
        contexts[doc_id] = DocumentContext(
            record=record,
            chunk_ids=chunk_ids,
            quote=quote,
            tokens=frozenset(_tokenize(f"{title}\n{text_for_tokens}")),
            neighbor_ids=frozenset(neighbor_ids_by_doc.get(doc_id, set())),
            relationship_ids=tuple(relationship_ids_by_doc.get(doc_id, [])[:10]),
        )
    return contexts



def _load_item_contexts(connection) -> dict[str, ItemContext]:
    items = {
        str(row["item_id"]): dict(row)
        for row in connection.execute(
            "SELECT item_id, item_kind, item_key, title, parent_doc_id, parent_path, status, owner, priority, target_date, review_date FROM record_items ORDER BY item_kind, item_key, item_id"
        ).fetchall()
    }
    relationship_ids_by_item: dict[str, list[str]] = {item_id: [] for item_id in items}
    for row in connection.execute(
        "SELECT relationship_id, from_id, to_id FROM relationships ORDER BY relationship_id"
    ).fetchall():
        relationship_id = str(row["relationship_id"])
        from_id = str(row["from_id"])
        to_id = str(row["to_id"]) if row["to_id"] is not None else None
        if from_id in relationship_ids_by_item:
            relationship_ids_by_item[from_id].append(relationship_id)
        if to_id in relationship_ids_by_item:
            relationship_ids_by_item[to_id].append(relationship_id)

    return {
        item_id: ItemContext(
            record=record,
            relationship_ids=tuple(relationship_ids_by_item.get(item_id, [])[:10]),
        )
        for item_id, record in items.items()
    }



def _load_relationship_triplets(connection) -> set[tuple[str, str, str | None]]:
    return {
        (str(row["from_id"]), str(row["relation"]), str(row["to_id"]) if row["to_id"] is not None else None)
        for row in connection.execute("SELECT from_id, relation, to_id FROM relationships").fetchall()
    }



def _build_document_summary(context: DocumentContext) -> SuggestionDraft:
    record = context.record
    title = str(record.get("title") or record["path"])
    summary = _compose_document_summary(title, context.quote, record)
    payload = {
        "suggestion_kind": "summary",
        "summary": summary,
        "input_refs": {
            "doc_id": record["doc_id"],
            "chunk_ids": list(context.chunk_ids),
            "relationship_ids": list(context.relationship_ids),
        },
        "rationale": "Generated from the document title plus the first indexed chunk excerpt.",
    }
    evidence = (
        {
            "doc_id": record["doc_id"],
            "path": record["path"],
            "chunk_id": context.chunk_ids[0] if context.chunk_ids else None,
            "quote": context.quote,
        },
    )
    return SuggestionDraft(
        from_id=str(record["doc_id"]),
        relation=_SUMMARY_RELATION,
        to_id=None,
        payload=payload,
        confidence=0.68,
        evidence=evidence,
    )



def _build_item_summary(context: ItemContext) -> SuggestionDraft:
    record = context.record
    title = str(record.get("title") or record["item_key"])
    state_bits = [f"{title} is a {record['item_kind'].replace('_', ' ')}"]
    if record.get("status"):
        state_bits.append(f"with status {record['status']}")
    if record.get("owner"):
        state_bits.append(f"owned by {record['owner']}")
    if record.get("target_date"):
        state_bits.append(f"targeting {str(record['target_date'])[:10]}")
    elif record.get("review_date"):
        state_bits.append(f"reviewing by {str(record['review_date'])[:10]}")
    state_bits.append(f"tracked in {record['parent_path']}")
    summary = " ".join(state_bits) + "."
    payload = {
        "suggestion_kind": "summary",
        "summary": summary,
        "input_refs": {
            "item_id": record["item_id"],
            "parent_doc_id": record["parent_doc_id"],
            "relationship_ids": list(context.relationship_ids),
        },
        "rationale": "Generated from normalized item fields and the parent document reference.",
    }
    evidence = (
        {
            "item_id": record["item_id"],
            "parent_doc_id": record["parent_doc_id"],
            "path": record["parent_path"],
            "title": record.get("title"),
            "status": record.get("status"),
            "owner": record.get("owner"),
        },
    )
    return SuggestionDraft(
        from_id=str(record["item_id"]),
        relation=_SUMMARY_RELATION,
        to_id=None,
        payload=payload,
        confidence=0.62,
        evidence=evidence,
    )



def _build_document_relationship_suggestions(
    source: DocumentContext,
    candidates: Iterable[DocumentContext],
) -> list[SuggestionDraft]:
    source_record = source.record
    if _looks_like_policy(source_record):
        return []

    suggestions: list[SuggestionDraft] = []
    for candidate in candidates:
        target_record = candidate.record
        if target_record["doc_id"] == source_record["doc_id"]:
            continue
        shared_terms = sorted(source.tokens & candidate.tokens)
        if not shared_terms:
            continue
        shared_neighbors = sorted(source.neighbor_ids & candidate.neighbor_ids)
        confidence = _relationship_confidence(source, candidate, shared_terms, shared_neighbors)
        if _looks_like_policy(target_record) and len(shared_terms) >= 2:
            relation = "supports_policy"
        elif len(shared_terms) >= 4 or shared_neighbors:
            relation = "related_topic"
        else:
            continue
        payload = {
            "suggestion_kind": "relationship",
            "shared_terms": shared_terms[:8],
            "input_refs": {
                "source_chunk_ids": list(source.chunk_ids),
                "target_chunk_ids": list(candidate.chunk_ids),
                "source_relationship_ids": list(source.relationship_ids),
                "target_relationship_ids": list(candidate.relationship_ids),
                "shared_related_ids": shared_neighbors[:8],
            },
            "rationale": _relationship_rationale(source_record, target_record, shared_terms, shared_neighbors, relation),
        }
        evidence = (
            {
                "doc_id": source_record["doc_id"],
                "path": source_record["path"],
                "chunk_id": source.chunk_ids[0] if source.chunk_ids else None,
                "quote": source.quote,
            },
            {
                "doc_id": target_record["doc_id"],
                "path": target_record["path"],
                "chunk_id": candidate.chunk_ids[0] if candidate.chunk_ids else None,
                "quote": candidate.quote,
            },
        )
        suggestions.append(
            SuggestionDraft(
                from_id=str(source_record["doc_id"]),
                relation=relation,
                to_id=str(target_record["doc_id"]),
                payload=payload,
                confidence=confidence,
                evidence=evidence,
            )
        )

    if not suggestions:
        return []
    suggestions.sort(
        key=lambda draft: (
            -(draft.confidence or 0.0),
            str(draft.to_id or ""),
            draft.relation,
        )
    )
    return suggestions[:1]



def _compose_document_summary(title: str, quote: str, record: dict[str, Any]) -> str:
    title_bits = [title]
    if record.get("doc_type"):
        title_bits.append(f"is a {record['doc_type'].replace('_', ' ')}")
    if record.get("status"):
        title_bits.append(f"in {record['status']} status")
    lead = " ".join(title_bits) + "."
    if not quote:
        return lead
    trimmed_quote = quote.rstrip(".")
    return f"{lead} Key excerpt: {trimmed_quote}."



def _relationship_confidence(
    source: DocumentContext,
    target: DocumentContext,
    shared_terms: list[str],
    shared_neighbors: list[str],
) -> float:
    confidence = 0.38
    confidence += min(len(shared_terms), 5) * 0.08
    if _looks_like_policy(target.record):
        confidence += 0.12
    if _looks_like_procedure(source.record):
        confidence += 0.06
    if shared_neighbors:
        confidence += 0.08
    return min(confidence, 0.93)



def _relationship_rationale(
    source_record: dict[str, Any],
    target_record: dict[str, Any],
    shared_terms: list[str],
    shared_neighbors: list[str],
    relation: str,
) -> str:
    if relation == "supports_policy":
        return (
            f"The source document shares the terms {', '.join(shared_terms[:5])} with the candidate policy "
            f"{target_record.get('path') or target_record.get('doc_id')}"
            + (
                f" and both also connect to {len(shared_neighbors)} deterministic related records."
                if shared_neighbors
                else "."
            )
        )
    return (
        f"The documents share the terms {', '.join(shared_terms[:5])}"
        + (
            f" and {len(shared_neighbors)} deterministic related records." if shared_neighbors else "."
        )
    )



def _looks_like_policy(record: dict[str, Any]) -> bool:
    text = " ".join(
        str(record.get(field) or "")
        for field in ("path", "title", "doc_type")
    )
    return bool(_POLICY_HINT_RE.search(text))



def _looks_like_procedure(record: dict[str, Any]) -> bool:
    text = " ".join(
        str(record.get(field) or "")
        for field in ("path", "title", "doc_type")
    )
    return bool(_PROCEDURE_HINT_RE.search(text))



def _tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for match in _TOKEN_RE.finditer(text.lower()):
        token = match.group(0).strip("_-")
        if len(token) < 3 or token in _STOPWORDS or token.isdigit():
            continue
        tokens.append(token)
    return tokens



def _best_quote(text: str, *, max_length: int = 220) -> str:
    stripped = " ".join(str(text).split())
    if not stripped:
        return ""
    for sentence in _SENTENCE_SPLIT_RE.split(stripped):
        normalized = sentence.strip()
        if len(normalized.split()) >= 6:
            return normalized[:max_length].rstrip()
    return stripped[:max_length].rstrip()



def _triplet_fingerprint(from_id: str, relation: str, to_id: str | None) -> str:
    return json.dumps(
        {
            "from_id": from_id,
            "relation": relation,
            "to_id": to_id,
            "payload": None,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )



def _seen_fingerprint(
    draft: SuggestionDraft,
    existing_fingerprints: set[str],
    generated: list[SuggestionDraft],
) -> bool:
    fingerprint = draft.fingerprint()
    if fingerprint in existing_fingerprints:
        return True
    return any(existing.fingerprint() == fingerprint for existing in generated)
