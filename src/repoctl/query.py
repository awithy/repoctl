"""Query helpers for repoctl."""

from __future__ import annotations

import json
import sqlite3
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
import os
import re

from repoctl.knowledge import KnowledgeError, load_knowledge_records
from repoctl.storage import generated_path
from repoctl.util import is_semantic_id, normalize_item_key, normalize_repo_path, normalize_semantic_id

_JSON_COLUMNS = {"metadata_json", "fields_json", "evidence_json", "payload_json"}
_STALE_SKIP_DIRS = {".git", ".obsidian", ".agents", "__pycache__"}
_STALE_SKIP_FILES = {".DS_Store"}
_STALE_SKIP_SUFFIXES = {".pyc", ".pyo"}


class QueryError(RuntimeError):
    """Raised when query operations fail."""


class IndexNotBuiltError(QueryError):
    """Raised when the generated catalog or stats are missing."""


class TargetNotFoundError(QueryError):
    """Raised when a target cannot be resolved."""


class AmbiguousTargetError(QueryError):
    """Raised when a target resolves to multiple candidates."""

    def __init__(self, target: str, candidates: list[dict[str, Any]]) -> None:
        self.target = target
        self.candidates = candidates
        summary = ", ".join(
            candidate.get("id") or candidate.get("path") or candidate.get("item_key") or "unknown"
            for candidate in candidates[:5]
        )
        super().__init__(f"target {target!r} is ambiguous ({len(candidates)} candidates: {summary})")


@dataclass(frozen=True, slots=True)
class ResolvedTarget:
    kind: str
    id: str
    resolved_via: str
    record: dict[str, Any]


@dataclass(frozen=True, slots=True)
class StaleStatus:
    is_stale: bool
    build_timestamp: str
    latest_repo_timestamp: str
    latest_repo_path: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "is_stale": self.is_stale,
            "build_timestamp": self.build_timestamp,
            "latest_repo_timestamp": self.latest_repo_timestamp,
            "latest_repo_path": self.latest_repo_path,
        }



def connect_catalog(repo_root: str | Path) -> sqlite3.Connection:
    """Open the generated SQLite catalog."""
    root = Path(repo_root).resolve()
    catalog_path = generated_path(root, "catalog.sqlite")
    if not catalog_path.exists():
        raise IndexNotBuiltError(
            f"generated catalog not found at {catalog_path}; run `repoctl index build` first"
        )
    connection = sqlite3.connect(catalog_path)
    connection.row_factory = sqlite3.Row
    return connection



def load_stats(repo_root: str | Path) -> dict[str, Any]:
    """Load the generated stats.json payload."""
    path = generated_path(repo_root, "stats.json")
    if not path.exists():
        raise IndexNotBuiltError(f"generated stats not found at {path}; run `repoctl index build` first")
    return json.loads(path.read_text(encoding="utf-8"))



def metadata_map(connection: sqlite3.Connection) -> dict[str, str]:
    """Return build metadata as a simple mapping."""
    rows = connection.execute("SELECT key, value FROM build_metadata ORDER BY key").fetchall()
    return {str(row["key"]): str(row["value"]) for row in rows}



def get_stale_status(repo_root: str | Path, connection: sqlite3.Connection | None = None) -> StaleStatus:
    """Compare the latest repo mtime with the indexed build timestamp."""
    owns_connection = connection is None
    if connection is None:
        connection = connect_catalog(repo_root)
    try:
        metadata = metadata_map(connection)
        build_timestamp = metadata.get("as_of_timestamp", "1970-01-01T00:00:00Z")
    finally:
        if owns_connection:
            connection.close()

    latest_repo_timestamp, latest_repo_path = _latest_repo_timestamp(Path(repo_root).resolve())
    return StaleStatus(
        is_stale=_parse_timestamp(latest_repo_timestamp) > _parse_timestamp(build_timestamp),
        build_timestamp=build_timestamp,
        latest_repo_timestamp=latest_repo_timestamp,
        latest_repo_path=latest_repo_path,
    )



def get_index_stats(repo_root: str | Path) -> dict[str, Any]:
    """Return generated index statistics with a stale-status envelope."""
    connection = connect_catalog(repo_root)
    try:
        stats = load_stats(repo_root)
        stale = get_stale_status(repo_root, connection)
        return {
            "stats": stats,
            "build_metadata": metadata_map(connection),
            "stale": stale.to_dict(),
        }
    finally:
        connection.close()



def resolve_target(connection: sqlite3.Connection, target: str) -> ResolvedTarget:
    """Resolve a document or item target using deterministic alias and ID rules."""
    raw_target = str(target).strip()
    if not raw_target:
        raise QueryError("target must not be empty")

    if raw_target.startswith("item:"):
        row = _fetch_optional(connection, "SELECT * FROM record_items WHERE item_id = ?", (raw_target,))
        if row is None:
            raise TargetNotFoundError(f"item not found: {raw_target}")
        record = _row_to_dict(row)
        return ResolvedTarget(kind="item", id=record["item_id"], resolved_via="item_id", record=record)

    if raw_target.startswith("doc:"):
        row = _fetch_optional(connection, "SELECT * FROM documents WHERE doc_id = ?", (raw_target,))
        if row is None:
            raise TargetNotFoundError(f"document not found: {raw_target}")
        record = _row_to_dict(row)
        return ResolvedTarget(kind="document", id=record["doc_id"], resolved_via="doc_id", record=record)

    if is_semantic_id(raw_target):
        normalized_semantic_id = normalize_semantic_id(raw_target)
        assert normalized_semantic_id is not None
        rows = connection.execute(
            "SELECT * FROM record_items WHERE item_key = ? ORDER BY item_kind, item_id",
            (normalized_semantic_id,),
        ).fetchall()
        if len(rows) == 1:
            record = _row_to_dict(rows[0])
            return ResolvedTarget(
                kind="item",
                id=record["item_id"],
                resolved_via="semantic_item_key",
                record=record,
            )
        if len(rows) > 1:
            raise AmbiguousTargetError(raw_target, [_candidate_from_item_row(row, "semantic_item_key") for row in rows])

    normalized_path = _safe_normalize_path(raw_target)
    if normalized_path is not None:
        row = _fetch_optional(connection, "SELECT * FROM documents WHERE path = ?", (normalized_path,))
        if row is not None:
            record = _row_to_dict(row)
            return ResolvedTarget(kind="document", id=record["doc_id"], resolved_via="path", record=record)

    normalized_item_key = _safe_normalize_item_key(raw_target)
    if normalized_item_key is not None:
        rows = connection.execute(
            "SELECT * FROM record_items WHERE item_key = ? ORDER BY item_kind, item_id",
            (normalized_item_key,),
        ).fetchall()
        if len(rows) == 1:
            record = _row_to_dict(rows[0])
            return ResolvedTarget(kind="item", id=record["item_id"], resolved_via="item_key", record=record)
        if len(rows) > 1:
            raise AmbiguousTargetError(raw_target, [_candidate_from_item_row(row, "item_key") for row in rows])

    title_rows = connection.execute(
        "SELECT * FROM documents WHERE lower(title) = lower(?) ORDER BY path",
        (raw_target,),
    ).fetchall()
    if len(title_rows) == 1:
        record = _row_to_dict(title_rows[0])
        return ResolvedTarget(kind="document", id=record["doc_id"], resolved_via="title", record=record)
    if len(title_rows) > 1:
        raise AmbiguousTargetError(raw_target, [_candidate_from_document_row(row, "title") for row in title_rows])

    alias_row = _fetch_optional(
        connection,
        "SELECT * FROM aliases WHERE alias = ? AND resolved = 1",
        (raw_target,),
    )
    if alias_row is not None:
        alias = _row_to_dict(alias_row)
        target_kind = alias.get("target_kind")
        target_id = alias.get("target_id")
        target_path = alias.get("target_path")
        if target_kind == "item" and target_id:
            item_row = _fetch_optional(connection, "SELECT * FROM record_items WHERE item_id = ?", (target_id,))
            if item_row is not None:
                record = _row_to_dict(item_row)
                return ResolvedTarget(kind="item", id=record["item_id"], resolved_via="configured_alias", record=record)
        if target_id:
            doc_row = _fetch_optional(connection, "SELECT * FROM documents WHERE doc_id = ?", (target_id,))
            if doc_row is not None:
                record = _row_to_dict(doc_row)
                return ResolvedTarget(kind="document", id=record["doc_id"], resolved_via="configured_alias", record=record)
        if target_path:
            doc_row = _fetch_optional(connection, "SELECT * FROM documents WHERE path = ?", (target_path,))
            if doc_row is not None:
                record = _row_to_dict(doc_row)
                return ResolvedTarget(kind="document", id=record["doc_id"], resolved_via="configured_alias", record=record)

    raise TargetNotFoundError(f"target not found: {raw_target}")



def find_targets(
    repo_root: str | Path,
    query: str,
    *,
    doc_type: str | None = None,
    domain: str | None = None,
    status: str | None = None,
    canonical: bool | None = None,
    kind: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Find documents and items by title, path, aliases, and keys."""
    raw_query = str(query).strip()
    if not raw_query:
        raise QueryError("query must not be empty")

    connection = connect_catalog(repo_root)
    try:
        stale = get_stale_status(repo_root, connection)
        alias_rows = connection.execute(
            "SELECT alias, target_kind, target_id, target_path FROM aliases WHERE resolved = 1 ORDER BY alias"
        ).fetchall()
        alias_map = _alias_target_map(alias_rows)
        latest_snapshot_ids = _latest_snapshot_doc_ids(connection)
        results: list[dict[str, Any]] = []

        search_documents = kind is None
        if canonical is True or canonical is False or doc_type or domain:
            search_documents = kind is None
        search_items = doc_type is None and domain is None and canonical is None
        if kind is not None:
            search_items = True
            search_documents = False

        if search_documents:
            document_rows = connection.execute(
                "SELECT * FROM documents ORDER BY path"
            ).fetchall()
            for row in document_rows:
                record = _row_to_dict(row)
                if doc_type and record["doc_type"] != doc_type:
                    continue
                if domain and record["domain"] != domain:
                    continue
                if status and record["status"] != status:
                    continue
                if canonical is not None and bool(record["canonical"]) != canonical:
                    continue
                alias_values = alias_map.get(record["doc_id"], ()) + alias_map.get(record["path"], ())
                match = _document_find_match(record, raw_query, alias_values)
                if match is None:
                    continue
                results.append(
                    {
                        "kind": "document",
                        "id": record["doc_id"],
                        "path": record["path"],
                        "title": record.get("title"),
                        "doc_type": record["doc_type"],
                        "domain": record["domain"],
                        "status": record["status"],
                        "canonical": bool(record["canonical"]),
                        "match_reason": match["match_reason"],
                        "score": match["score"],
                        "latest_policy_snapshot": record["doc_id"] in latest_snapshot_ids,
                        "aliases": list(alias_values),
                    }
                )

        if search_items:
            item_rows = connection.execute(
                "SELECT * FROM record_items ORDER BY item_kind, item_key, item_id"
            ).fetchall()
            for row in item_rows:
                record = _row_to_dict(row)
                if kind and record["item_kind"] != kind:
                    continue
                if status and (record.get("status") or "") != status:
                    continue
                alias_values = alias_map.get(record["item_id"], ())
                match = _item_find_match(record, raw_query, alias_values)
                if match is None:
                    continue
                results.append(
                    {
                        "kind": "item",
                        "id": record["item_id"],
                        "item_kind": record["item_kind"],
                        "item_key": record["item_key"],
                        "title": record.get("title"),
                        "status": record.get("status"),
                        "owner": record.get("owner"),
                        "priority": record.get("priority"),
                        "target_date": record.get("target_date"),
                        "review_date": record.get("review_date"),
                        "parent_path": record["parent_path"],
                        "match_reason": match["match_reason"],
                        "score": match["score"],
                        "aliases": list(alias_values),
                    }
                )

        ranked_results = sorted(results, key=_find_sort_key)[: max(1, int(limit))]
        return {
            "query": raw_query,
            "filters": {
                "doc_type": doc_type,
                "domain": domain,
                "status": status,
                "canonical": canonical,
                "kind": kind,
                "limit": limit,
            },
            "count": len(ranked_results),
            "results": ranked_results,
            "stale": stale.to_dict(),
        }
    finally:
        connection.close()



def show_target(repo_root: str | Path, target: str, *, include_knowledge: bool = False) -> dict[str, Any]:
    """Show a resolved document or item with deterministic graph context."""
    connection = connect_catalog(repo_root)
    try:
        stale = get_stale_status(repo_root, connection)
        resolved = resolve_target(connection, target)
        knowledge_edges = _knowledge_relationships_for_target(repo_root, resolved.id) if include_knowledge else None
        if resolved.kind == "document":
            return _show_document(connection, resolved, stale, knowledge_edges=knowledge_edges, include_knowledge=include_knowledge)
        return _show_item(connection, resolved, stale, knowledge_edges=knowledge_edges, include_knowledge=include_knowledge)
    finally:
        connection.close()



def search_index(
    repo_root: str | Path,
    text: str,
    *,
    doc_type: str | None = None,
    domain: str | None = None,
    status: str | None = None,
    canonical: bool | None = None,
    kind: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Search documents, chunks, and record items using SQLite FTS."""
    raw_text = str(text).strip()
    if not raw_text:
        raise QueryError("search text must not be empty")
    fts_query = _make_fts_query(raw_text)

    connection = connect_catalog(repo_root)
    try:
        stale = get_stale_status(repo_root, connection)
        results: list[dict[str, Any]] = []

        if kind is None:
            results.extend(_search_documents(connection, fts_query, doc_type, domain, status, canonical))
            results.extend(_search_chunks(connection, fts_query, doc_type, domain, status, canonical))
        if doc_type is None and domain is None and canonical is None:
            results.extend(_search_items(connection, fts_query, kind, status))

        ranked_results = sorted(results, key=lambda entry: (entry["score"], entry["result_type"], entry["id"]))[ : max(1, int(limit)) ]
        return {
            "query": raw_text,
            "fts_query": fts_query,
            "filters": {
                "doc_type": doc_type,
                "domain": domain,
                "status": status,
                "canonical": canonical,
                "kind": kind,
                "limit": limit,
            },
            "count": len(ranked_results),
            "results": ranked_results,
            "stale": stale.to_dict(),
        }
    except sqlite3.OperationalError as exc:
        raise QueryError(f"SQLite full-text search failed: {exc}") from exc
    finally:
        connection.close()



def related_targets(
    repo_root: str | Path,
    target: str,
    *,
    relation: str | None = None,
    depth: int = 1,
    include_knowledge: bool = False,
) -> dict[str, Any]:
    """Traverse deterministic outbound relationships for a document or item target."""
    if depth < 1:
        raise QueryError("depth must be >= 1")
    relation_filter = _normalize_relation_filter(relation)

    connection = connect_catalog(repo_root)
    try:
        stale = get_stale_status(repo_root, connection)
        resolved = resolve_target(connection, target)
        relationships: list[dict[str, Any]] = []
        seen_relationship_ids: set[str] = set()
        queue: deque[tuple[str, int]] = deque([(resolved.id, 0)])
        visited_nodes: set[str] = {resolved.id}

        if resolved.kind == "item":
            parent_relationship = _build_parent_document_relationship(connection, resolved.record)
            if parent_relationship is not None and _include_relationship(parent_relationship, relation_filter):
                relationships.append(parent_relationship)
                seen_relationship_ids.add(parent_relationship["relationship_id"])
            parent_doc_id = resolved.record.get("parent_doc_id")
            if parent_doc_id and depth > 1 and parent_doc_id not in visited_nodes:
                visited_nodes.add(parent_doc_id)
                queue.append((str(parent_doc_id), 1))

        while queue:
            node_id, node_depth = queue.popleft()
            if node_depth >= depth:
                continue
            rows = connection.execute(
                """
                SELECT *
                FROM relationships
                WHERE from_id = ?
                ORDER BY relation, COALESCE(to_id, ''), COALESCE(to_path, ''), relationship_id
                """,
                (node_id,),
            ).fetchall()
            for row in rows:
                relationship = _row_to_dict(row)
                if not _include_relationship(relationship, relation_filter):
                    continue
                hydrated = _hydrate_relationship(connection, relationship, depth=node_depth + 1, direction="outbound")
                if hydrated["relationship_id"] not in seen_relationship_ids:
                    relationships.append(hydrated)
                    seen_relationship_ids.add(hydrated["relationship_id"])
                to_id = hydrated.get("to", {}).get("id")
                if to_id and node_depth + 1 < depth and to_id not in visited_nodes:
                    visited_nodes.add(to_id)
                    queue.append((str(to_id), node_depth + 1))

        knowledge_count = 0
        if include_knowledge:
            knowledge_relationships = [
                _hydrate_relationship(connection, relationship, depth=1, direction="outbound")
                for relationship in _knowledge_relationships_for_target(repo_root, resolved.id, direction="outbound")
                if _include_relationship(relationship, relation_filter)
            ]
            knowledge_count = len(knowledge_relationships)
            for relationship in knowledge_relationships:
                if relationship["relationship_id"] not in seen_relationship_ids:
                    relationships.append(relationship)
                    seen_relationship_ids.add(relationship["relationship_id"])

        ordered_relationships = sorted(
            relationships,
            key=lambda entry: (
                int(entry.get("depth", 0)),
                str(entry.get("relation") or ""),
                str(entry.get("source_type") or ""),
                str(entry.get("from", {}).get("label") or ""),
                str(entry.get("to", {}).get("label") or entry.get("to", {}).get("path") or ""),
                str(entry.get("relationship_id") or ""),
            ),
        )
        return {
            "kind": resolved.kind,
            "target": resolved.id,
            "resolved_via": resolved.resolved_via,
            "record": _entity_summary_from_record(resolved.record, resolved.kind),
            "relation": relation_filter,
            "depth": depth,
            "include_knowledge": include_knowledge,
            "knowledge_count": knowledge_count,
            "deterministic_count": len(ordered_relationships) - knowledge_count,
            "count": len(ordered_relationships),
            "relationships": ordered_relationships,
            "stale": stale.to_dict(),
        }
    finally:
        connection.close()



def backlinks_to_target(
    repo_root: str | Path,
    target: str,
    *,
    relation: str | None = None,
    include_knowledge: bool = False,
) -> dict[str, Any]:
    """Return deterministic inbound relationships for a document or item target."""
    relation_filter = _normalize_relation_filter(relation)

    connection = connect_catalog(repo_root)
    try:
        stale = get_stale_status(repo_root, connection)
        resolved = resolve_target(connection, target)
        rows = connection.execute(
            """
            SELECT *
            FROM relationships
            WHERE to_id = ?
            ORDER BY relation, from_id, relationship_id
            """,
            (resolved.id,),
        ).fetchall()
        relationships = [
            _hydrate_relationship(connection, _row_to_dict(row), depth=1, direction="inbound")
            for row in rows
            if _include_relationship(_row_to_dict(row), relation_filter)
        ]
        knowledge_count = 0
        if include_knowledge:
            knowledge_relationships = [
                _hydrate_relationship(connection, relationship, depth=1, direction="inbound")
                for relationship in _knowledge_relationships_for_target(repo_root, resolved.id, direction="inbound")
                if _include_relationship(relationship, relation_filter)
            ]
            relationships.extend(knowledge_relationships)
            knowledge_count = len(knowledge_relationships)
        ordered_relationships = sorted(
            relationships,
            key=lambda entry: (
                str(entry.get("relation") or ""),
                str(entry.get("source_type") or ""),
                str(entry.get("from", {}).get("label") or ""),
                str(entry.get("relationship_id") or ""),
            ),
        )
        return {
            "kind": resolved.kind,
            "target": resolved.id,
            "resolved_via": resolved.resolved_via,
            "record": _entity_summary_from_record(resolved.record, resolved.kind),
            "relation": relation_filter,
            "include_knowledge": include_knowledge,
            "knowledge_count": knowledge_count,
            "deterministic_count": len(ordered_relationships) - knowledge_count,
            "count": len(ordered_relationships),
            "relationships": ordered_relationships,
            "stale": stale.to_dict(),
        }
    finally:
        connection.close()



def list_records(
    repo_root: str | Path,
    *,
    entity: str = "auto",
    doc_type: str | None = None,
    domain: str | None = None,
    status: str | None = None,
    canonical: bool | None = None,
    kind: str | None = None,
    owner: str | None = None,
    due_before: str | None = None,
    due_after: str | None = None,
    due_within_days: int | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """List documents and/or items by deterministic filters instead of free-text search."""
    if limit < 1:
        raise QueryError("limit must be >= 1")
    if due_within_days is not None and due_within_days < 0:
        raise QueryError("due-within must be >= 0")

    resolved_entity = _resolve_list_entity(
        entity,
        doc_type=doc_type,
        domain=domain,
        canonical=canonical,
        kind=kind,
        owner=owner,
        due_before=due_before,
        due_after=due_after,
        due_within_days=due_within_days,
    )
    status_filter = _normalize_lookup_token(status)
    owner_filter = _normalize_lookup_token(owner)
    due_before_value = _normalize_date_filter(due_before)
    due_after_value = _normalize_date_filter(due_after)

    connection = connect_catalog(repo_root)
    try:
        stale = get_stale_status(repo_root, connection)
        metadata = metadata_map(connection)
        as_of_date = metadata.get("as_of_date")
        due_within_end = _date_plus_days(as_of_date, due_within_days) if due_within_days is not None and as_of_date else None
        latest_snapshots = {
            str(row["working_doc_id"]): _row_to_dict(row)
            for row in connection.execute(
                "SELECT * FROM latest_policy_snapshots ORDER BY working_path, snapshot_path"
            ).fetchall()
        }
        snapshot_working = {
            str(row["snapshot_doc_id"]): _row_to_dict(row)
            for row in connection.execute(
                "SELECT * FROM latest_policy_snapshots ORDER BY snapshot_path"
            ).fetchall()
        }
        item_backlink_counts = {
            str(row["item_id"]): int(row["backlink_count"])
            for row in connection.execute(
                "SELECT item_id, COUNT(*) AS backlink_count FROM item_backlinks GROUP BY item_id"
            ).fetchall()
        }

        documents: list[dict[str, Any]] = []
        items: list[dict[str, Any]] = []

        if resolved_entity in {"document", "all"}:
            for row in connection.execute("SELECT * FROM documents ORDER BY path").fetchall():
                document = _row_to_dict(row)
                if doc_type and _normalize_lookup_token(document.get("doc_type")) != _normalize_lookup_token(doc_type):
                    continue
                if domain and _normalize_lookup_token(document.get("domain")) != _normalize_lookup_token(domain):
                    continue
                if status_filter is not None and _normalize_lookup_token(document.get("status")) != status_filter:
                    continue
                if canonical is not None and bool(document.get("canonical")) != canonical:
                    continue
                documents.append(
                    _document_list_entry(
                        document,
                        latest_snapshots=latest_snapshots,
                        snapshot_working=snapshot_working,
                    )
                )
            documents.sort(key=lambda entry: (_document_sort_key(entry)))
            documents = documents[:limit]

        if resolved_entity in {"item", "all"}:
            for row in connection.execute(
                "SELECT * FROM record_items ORDER BY item_kind, item_key, item_id"
            ).fetchall():
                item = _row_to_dict(row)
                if kind and _normalize_lookup_token(item.get("item_kind")) != _normalize_lookup_token(kind):
                    continue
                if status_filter is not None and _normalize_lookup_token(item.get("status")) != status_filter:
                    continue
                if owner_filter is not None and _normalize_lookup_token(item.get("owner")) != owner_filter:
                    continue
                due_date = _item_due_date(item)
                if due_before_value is not None and (due_date is None or due_date > due_before_value):
                    continue
                if due_after_value is not None and (due_date is None or due_date < due_after_value):
                    continue
                if due_within_end is not None:
                    if due_date is None or due_date < (as_of_date or "") or due_date > due_within_end:
                        continue
                items.append(
                    _item_list_entry(
                        item,
                        due_date=due_date,
                        backlink_count=item_backlink_counts.get(str(item["item_id"]), 0),
                    )
                )
            items.sort(key=lambda entry: (_item_sort_key(entry)))
            items = items[:limit]

        return {
            "entity": resolved_entity,
            "filters": {
                "doc_type": doc_type,
                "domain": domain,
                "status": status,
                "canonical": canonical,
                "kind": kind,
                "owner": owner,
                "due_before": due_before_value,
                "due_after": due_after_value,
                "due_within_days": due_within_days,
                "as_of_date": as_of_date,
                "limit": limit,
            },
            "count": len(documents) + len(items),
            "documents": documents,
            "items": items,
            "stale": stale.to_dict(),
        }
    finally:
        connection.close()



def render_index_stats(payload: dict[str, Any]) -> str:
    """Render human-readable index statistics."""
    stats = payload["stats"]
    stale = payload["stale"]
    build = payload["build_metadata"]
    lines = [
        "Index statistics",
        f"- Build timestamp: {build.get('as_of_timestamp', 'unknown')}",
        f"- Stale: {'yes' if stale['is_stale'] else 'no'}",
    ]
    if stale.get("latest_repo_path"):
        lines.append(
            f"- Latest repo change: {stale['latest_repo_timestamp']} ({stale['latest_repo_path']})"
        )
    lines.extend(
        [
            "",
            "Files",
            f"- Total: {stats['files']['total_files']}",
            f"- Included: {stats['files']['included_files']}",
            f"- Metadata only: {stats['files']['by_index_mode'].get('metadata_only', 0)}",
            f"- By extension: {_format_count_map(stats['files']['by_extension'])}",
            "",
            "Documents",
            f"- Total: {stats['documents']['total_documents']}",
            f"- Canonical: {stats['documents']['canonical_documents']}",
            f"- Non-canonical: {stats['documents']['non_canonical_documents']}",
            f"- By type: {_format_count_map(stats['documents']['by_doc_type'])}",
            f"- By domain: {_format_count_map(stats['documents']['by_domain'])}",
            "",
            "Items",
            f"- Total: {stats['items']['total_items']}",
            f"- By kind: {_format_count_map(stats['items']['items_by_kind'])}",
            "",
            "Relationships and chunks",
            f"- Relationships: {stats['relationships']['combined_total_relationships']}",
            f"- Chunks: {stats['chunks']['total_chunks']}",
            f"- Catalog: {stats['catalog']['path']}",
        ]
    )
    return "\n".join(lines)



def render_find_results(payload: dict[str, Any]) -> str:
    """Render human-readable find results."""
    lines = [f"Find results for {payload['query']!r} ({payload['count']})"]
    stale = payload["stale"]
    if stale["is_stale"]:
        lines.append(
            f"WARNING: index is stale (build {stale['build_timestamp']}; latest repo change {stale['latest_repo_timestamp']})"
        )
    if not payload["results"]:
        lines.append("- No matches")
        return "\n".join(lines)
    for entry in payload["results"]:
        if entry["kind"] == "document":
            title = f" — {entry['title']}" if entry.get("title") else ""
            lines.append(
                f"- [document] {entry['path']} ({entry['doc_type']}, {entry['status']}, {'canonical' if entry['canonical'] else 'non-canonical'}){title} [{entry['match_reason']}]"
            )
        else:
            title = f" — {entry['title']}" if entry.get("title") else ""
            status = entry.get("status") or "unknown"
            lines.append(
                f"- [item:{entry['item_kind']}] {entry['item_key']} ({status}){title} — {entry['parent_path']} [{entry['match_reason']}]"
            )
    return "\n".join(lines)



def render_show_target(payload: dict[str, Any]) -> str:
    """Render a human-readable show payload."""
    lines: list[str] = []
    stale = payload["stale"]
    if stale["is_stale"]:
        lines.append(
            f"WARNING: index is stale (build {stale['build_timestamp']}; latest repo change {stale['latest_repo_timestamp']})"
        )
        lines.append("")

    if payload["kind"] == "document":
        document = payload["document"]
        lines.extend(
            [
                f"Document: {document.get('title') or document['path']}",
                f"- ID: {document['doc_id']}",
                f"- Path: {document['path']}",
                f"- Type/domain: {document['doc_type']} / {document['domain']}",
                f"- Status: {document['status']}",
                f"- Canonical: {'yes' if document['canonical'] else 'no'}",
                f"- Resolved via: {payload['resolved_via']}",
                f"- Headings: {len(payload['headings'])}",
                f"- Contained items: {len(payload['contained_items'])}",
                f"- Outbound relationships: {payload['relationship_counts']['outbound']}",
                f"- Inbound relationships: {payload['relationship_counts']['inbound']}",
            ]
        )
        if payload.get("include_knowledge"):
            lines.extend(
                [
                    f"- Knowledge outbound assertions: {payload['knowledge_counts']['outbound']}",
                    f"- Knowledge inbound assertions: {payload['knowledge_counts']['inbound']}",
                ]
            )
        policy_links = payload["policy_links"]
        if policy_links.get("latest_approved_snapshot"):
            snapshot = policy_links["latest_approved_snapshot"]
            lines.append(
                f"- Latest approved snapshot: {snapshot['snapshot_path']} (v{snapshot.get('snapshot_version') or '?'}, {snapshot.get('snapshot_approval_date') or 'unknown date'})"
            )
        if policy_links.get("working_document"):
            working = policy_links["working_document"]
            lines.append(f"- Working document: {working['path']}")
        metadata_fields = document.get("metadata_json", {}).get("markdown", {}).get("metadata_fields", {})
        if metadata_fields:
            lines.append(f"- Metadata fields: {_format_mapping(metadata_fields)}")
        if payload["contained_items"]:
            lines.append("")
            lines.append("Contained items")
            for item in payload["contained_items"][:20]:
                title = f" — {item['title']}" if item.get("title") else ""
                lines.append(f"- {item['item_key']} ({item['item_kind']}){title}")
            if len(payload["contained_items"]) > 20:
                lines.append(f"- … {len(payload['contained_items']) - 20} more")
        if payload["headings"]:
            lines.append("")
            lines.append("Headings")
            for heading in payload["headings"][:20]:
                lines.append(f"- {'#' * heading['level']} {heading['heading']} (#{heading['anchor']})")
            if len(payload["headings"]) > 20:
                lines.append(f"- … {len(payload['headings']) - 20} more")
        if payload["outbound_relationships"]:
            lines.append("")
            lines.append("Outbound relationships")
            for relation in payload["outbound_relationships"][:20]:
                lines.append(f"- {relation['relation']} -> {_relationship_target_label(relation)}")
            if len(payload["outbound_relationships"]) > 20:
                lines.append(f"- … {len(payload['outbound_relationships']) - 20} more")
        if payload["inbound_relationships"]:
            lines.append("")
            lines.append("Inbound relationships")
            for relation in payload["inbound_relationships"][:20]:
                lines.append(f"- {relation['from_id']} -> {relation['relation']}")
            if len(payload["inbound_relationships"]) > 20:
                lines.append(f"- … {len(payload['inbound_relationships']) - 20} more")
        if payload.get("include_knowledge") and (payload["knowledge_outbound_relationships"] or payload["knowledge_inbound_relationships"]):
            if payload["knowledge_outbound_relationships"]:
                lines.append("")
                lines.append("Knowledge overlay outbound assertions")
                for relation in payload["knowledge_outbound_relationships"][:20]:
                    lines.append(f"- {_render_relationship_text(relation)}")
                if len(payload["knowledge_outbound_relationships"]) > 20:
                    lines.append(f"- … {len(payload['knowledge_outbound_relationships']) - 20} more")
            if payload["knowledge_inbound_relationships"]:
                lines.append("")
                lines.append("Knowledge overlay inbound assertions")
                for relation in payload["knowledge_inbound_relationships"][:20]:
                    lines.append(f"- {_render_relationship_text(relation)}")
                if len(payload["knowledge_inbound_relationships"]) > 20:
                    lines.append(f"- … {len(payload['knowledge_inbound_relationships']) - 20} more")
        return "\n".join(lines)

    item = payload["item"]
    lines.extend(
        [
            f"Item: {item['item_key']} — {item.get('title') or item['item_kind']}",
            f"- ID: {item['item_id']}",
            f"- Kind: {item['item_kind']}",
            f"- Status: {item.get('status') or 'unknown'}",
            f"- Owner: {item.get('owner') or 'unknown'}",
            f"- Priority: {item.get('priority') or 'unknown'}",
            f"- Target date: {item.get('target_date') or 'n/a'}",
            f"- Review date: {item.get('review_date') or 'n/a'}",
            f"- Parent document: {payload['parent_document']['path']}",
            f"- Resolved via: {payload['resolved_via']}",
            f"- Outbound relationships: {payload['relationship_counts']['outbound']}",
            f"- Backlinks: {payload['relationship_counts']['inbound']}",
        ]
    )
    if payload.get("include_knowledge"):
        lines.extend(
            [
                f"- Knowledge outbound assertions: {payload['knowledge_counts']['outbound']}",
                f"- Knowledge inbound assertions: {payload['knowledge_counts']['inbound']}",
            ]
        )
    if payload["outbound_relationships"]:
        lines.append("")
        lines.append("Related")
        for relation in payload["outbound_relationships"][:20]:
            lines.append(f"- {relation['relation']} -> {_relationship_target_label(relation)}")
        if len(payload["outbound_relationships"]) > 20:
            lines.append(f"- … {len(payload['outbound_relationships']) - 20} more")
    if payload["backlinks"]:
        lines.append("")
        lines.append("Backlinks")
        for relation in payload["backlinks"][:20]:
            lines.append(f"- {relation['from_id']} -> {relation['relation']}")
        if len(payload["backlinks"]) > 20:
            lines.append(f"- … {len(payload['backlinks']) - 20} more")
    if payload.get("include_knowledge") and (payload["knowledge_outbound_relationships"] or payload["knowledge_backlinks"]):
        if payload["knowledge_outbound_relationships"]:
            lines.append("")
            lines.append("Knowledge overlay outbound assertions")
            for relation in payload["knowledge_outbound_relationships"][:20]:
                lines.append(f"- {_render_relationship_text(relation)}")
            if len(payload["knowledge_outbound_relationships"]) > 20:
                lines.append(f"- … {len(payload['knowledge_outbound_relationships']) - 20} more")
        if payload["knowledge_backlinks"]:
            lines.append("")
            lines.append("Knowledge overlay inbound assertions")
            for relation in payload["knowledge_backlinks"][:20]:
                lines.append(f"- {_render_relationship_text(relation)}")
            if len(payload["knowledge_backlinks"]) > 20:
                lines.append(f"- … {len(payload['knowledge_backlinks']) - 20} more")
    return "\n".join(lines)



def render_search_results(payload: dict[str, Any]) -> str:
    """Render human-readable full-text search results."""
    lines = [f"Search results for {payload['query']!r} ({payload['count']})"]
    stale = payload["stale"]
    if stale["is_stale"]:
        lines.append(
            f"WARNING: index is stale (build {stale['build_timestamp']}; latest repo change {stale['latest_repo_timestamp']})"
        )
    if not payload["results"]:
        lines.append("- No matches")
        return "\n".join(lines)
    for entry in payload["results"]:
        if entry["result_type"] == "document":
            title = f" — {entry['title']}" if entry.get("title") else ""
            lines.append(f"- [document] {entry['path']}{title}")
        elif entry["result_type"] == "chunk":
            heading = f"#{entry['anchor']}" if entry.get("anchor") else entry['path']
            lines.append(f"- [chunk] {entry['path']} ({heading}) — {entry.get('snippet') or ''}")
        else:
            title = f" — {entry['title']}" if entry.get("title") else ""
            lines.append(
                f"- [item:{entry['item_kind']}] {entry['item_key']}{title} — {entry['parent_path']} — {entry.get('snippet') or ''}"
            )
    return "\n".join(lines)



def render_related_results(payload: dict[str, Any]) -> str:
    """Render human-readable outbound relationship traversal results."""
    lines = [
        f"Related for {_summary_label(payload['record'])} ({payload['count']})",
        f"- Kind: {payload['kind']}",
        f"- Resolved via: {payload['resolved_via']}",
        f"- Depth: {payload['depth']}",
    ]
    if payload.get("relation"):
        lines.append(f"- Relation filter: {payload['relation']}")
    if payload.get("include_knowledge"):
        lines.append(
            f"- Knowledge overlay: included ({payload.get('knowledge_count', 0)} accepted assertions)"
        )
    stale = payload["stale"]
    if stale["is_stale"]:
        lines.append(
            f"WARNING: index is stale (build {stale['build_timestamp']}; latest repo change {stale['latest_repo_timestamp']})"
        )
    if not payload["relationships"]:
        lines.append("- No related relationships")
        return "\n".join(lines)
    for relationship in payload["relationships"]:
        lines.append(f"- {_render_relationship_text(relationship)}")
    return "\n".join(lines)



def render_backlinks_results(payload: dict[str, Any]) -> str:
    """Render human-readable inbound relationship results."""
    lines = [
        f"Backlinks for {_summary_label(payload['record'])} ({payload['count']})",
        f"- Kind: {payload['kind']}",
        f"- Resolved via: {payload['resolved_via']}",
    ]
    if payload.get("relation"):
        lines.append(f"- Relation filter: {payload['relation']}")
    if payload.get("include_knowledge"):
        lines.append(
            f"- Knowledge overlay: included ({payload.get('knowledge_count', 0)} accepted assertions)"
        )
    stale = payload["stale"]
    if stale["is_stale"]:
        lines.append(
            f"WARNING: index is stale (build {stale['build_timestamp']}; latest repo change {stale['latest_repo_timestamp']})"
        )
    if not payload["relationships"]:
        lines.append("- No inbound relationships")
        return "\n".join(lines)
    for relationship in payload["relationships"]:
        lines.append(f"- {_render_relationship_text(relationship)}")
    return "\n".join(lines)



def render_list_results(payload: dict[str, Any]) -> str:
    """Render human-readable document/item list results."""
    lines = [f"List results ({payload['count']})", f"- Entity: {payload['entity']}"]
    filters = payload["filters"]
    active_filters = {
        key: value
        for key, value in filters.items()
        if value not in (None, "", False)
    }
    if active_filters:
        lines.append(f"- Filters: {_format_mapping(active_filters)}")
    stale = payload["stale"]
    if stale["is_stale"]:
        lines.append(
            f"WARNING: index is stale (build {stale['build_timestamp']}; latest repo change {stale['latest_repo_timestamp']})"
        )
    if not payload["documents"] and not payload["items"]:
        lines.append("- No matches")
        return "\n".join(lines)
    if payload["documents"]:
        lines.append("")
        lines.append("Documents")
        for document in payload["documents"]:
            lines.append(f"- {_render_document_list_entry(document)}")
    if payload["items"]:
        lines.append("")
        lines.append("Items")
        for item in payload["items"]:
            lines.append(f"- {_render_item_list_entry(item)}")
    return "\n".join(lines)



def _show_document(
    connection: sqlite3.Connection,
    resolved: ResolvedTarget,
    stale: StaleStatus,
    *,
    knowledge_edges: dict[str, list[dict[str, Any]]] | None,
    include_knowledge: bool,
) -> dict[str, Any]:
    document = dict(resolved.record)
    doc_id = document["doc_id"]
    headings = [
        _row_to_dict(row)
        for row in connection.execute(
            "SELECT * FROM headings WHERE doc_id = ? ORDER BY ordinal",
            (doc_id,),
        ).fetchall()
    ]
    contained_items = [
        _row_to_dict(row)
        for row in connection.execute(
            "SELECT * FROM record_items WHERE parent_doc_id = ? ORDER BY item_kind, item_key, item_id",
            (doc_id,),
        ).fetchall()
    ]
    outbound_relationships = [
        _row_to_dict(row)
        for row in connection.execute(
            "SELECT * FROM relationships WHERE from_id = ? AND relation <> 'contained_in_domain' ORDER BY relation, COALESCE(to_id, ''), COALESCE(to_path, ''), relationship_id",
            (doc_id,),
        ).fetchall()
    ]
    inbound_relationships = [
        _row_to_dict(row)
        for row in connection.execute(
            "SELECT * FROM relationships WHERE to_id = ? ORDER BY relation, from_id, relationship_id",
            (doc_id,),
        ).fetchall()
    ]
    latest_snapshot_row = _fetch_optional(
        connection,
        "SELECT * FROM latest_policy_snapshots WHERE working_doc_id = ?",
        (doc_id,),
    )
    working_doc = _fetch_optional(
        connection,
        """
        SELECT d.*
        FROM relationships r
        JOIN documents d ON d.doc_id = r.to_id
        WHERE r.from_id = ? AND r.relation = 'approved_snapshot_of'
        ORDER BY d.path
        LIMIT 1
        """,
        (doc_id,),
    )
    knowledge_outbound = [
        _hydrate_relationship(connection, relationship, depth=1, direction="outbound")
        for relationship in (knowledge_edges or {}).get("outbound", [])
    ]
    knowledge_inbound = [
        _hydrate_relationship(connection, relationship, depth=1, direction="inbound")
        for relationship in (knowledge_edges or {}).get("inbound", [])
    ]
    return {
        "kind": "document",
        "target": document["doc_id"],
        "resolved_via": resolved.resolved_via,
        "include_knowledge": include_knowledge,
        "document": document,
        "headings": headings,
        "contained_items": contained_items,
        "relationship_counts": {
            "outbound": len(outbound_relationships),
            "inbound": len(inbound_relationships),
        },
        "knowledge_counts": {
            "outbound": len(knowledge_outbound),
            "inbound": len(knowledge_inbound),
        },
        "outbound_relationships": outbound_relationships,
        "inbound_relationships": inbound_relationships,
        "knowledge_outbound_relationships": knowledge_outbound,
        "knowledge_inbound_relationships": knowledge_inbound,
        "policy_links": {
            "latest_approved_snapshot": _row_to_dict(latest_snapshot_row) if latest_snapshot_row is not None else None,
            "working_document": _row_to_dict(working_doc) if working_doc is not None else None,
        },
        "stale": stale.to_dict(),
    }



def _show_item(
    connection: sqlite3.Connection,
    resolved: ResolvedTarget,
    stale: StaleStatus,
    *,
    knowledge_edges: dict[str, list[dict[str, Any]]] | None,
    include_knowledge: bool,
) -> dict[str, Any]:
    item = dict(resolved.record)
    item_id = item["item_id"]
    parent_document_row = _fetch_optional(
        connection,
        "SELECT * FROM documents WHERE doc_id = ?",
        (item["parent_doc_id"],),
    )
    if parent_document_row is None:
        raise QueryError(f"parent document missing for {item_id}: {item['parent_doc_id']}")
    outbound_relationships = [
        _row_to_dict(row)
        for row in connection.execute(
            "SELECT * FROM relationships WHERE from_id = ? ORDER BY relation, COALESCE(to_id, ''), COALESCE(to_path, ''), relationship_id",
            (item_id,),
        ).fetchall()
    ]
    backlinks = [
        _row_to_dict(row)
        for row in connection.execute(
            "SELECT * FROM relationships WHERE to_id = ? ORDER BY relation, from_id, relationship_id",
            (item_id,),
        ).fetchall()
    ]
    knowledge_outbound = [
        _hydrate_relationship(connection, relationship, depth=1, direction="outbound")
        for relationship in (knowledge_edges or {}).get("outbound", [])
    ]
    knowledge_backlinks = [
        _hydrate_relationship(connection, relationship, depth=1, direction="inbound")
        for relationship in (knowledge_edges or {}).get("inbound", [])
    ]
    return {
        "kind": "item",
        "target": item["item_id"],
        "resolved_via": resolved.resolved_via,
        "include_knowledge": include_knowledge,
        "item": item,
        "parent_document": _row_to_dict(parent_document_row),
        "relationship_counts": {
            "outbound": len(outbound_relationships),
            "inbound": len(backlinks),
        },
        "knowledge_counts": {
            "outbound": len(knowledge_outbound),
            "inbound": len(knowledge_backlinks),
        },
        "outbound_relationships": outbound_relationships,
        "backlinks": backlinks,
        "knowledge_outbound_relationships": knowledge_outbound,
        "knowledge_backlinks": knowledge_backlinks,
        "stale": stale.to_dict(),
    }



def _search_documents(
    connection: sqlite3.Connection,
    fts_query: str,
    doc_type: str | None,
    domain: str | None,
    status: str | None,
    canonical: bool | None,
) -> list[dict[str, Any]]:
    conditions = ["documents_fts MATCH ?"]
    parameters: list[Any] = [fts_query]
    if doc_type:
        conditions.append("d.doc_type = ?")
        parameters.append(doc_type)
    if domain:
        conditions.append("d.domain = ?")
        parameters.append(domain)
    if status:
        conditions.append("d.status = ?")
        parameters.append(status)
    if canonical is not None:
        conditions.append("d.canonical = ?")
        parameters.append(1 if canonical else 0)
    sql = f"""
        SELECT
          d.doc_id,
          d.path,
          d.title,
          d.doc_type,
          d.domain,
          d.status,
          d.canonical,
          bm25(documents_fts, 10.0, 6.0, 1.0) AS score
        FROM documents_fts
        JOIN documents d ON d.doc_id = documents_fts.doc_id
        WHERE {' AND '.join(conditions)}
        ORDER BY score, d.path
        LIMIT 100
    """
    return [
        {
            "result_type": "document",
            "kind": "document",
            "id": row["doc_id"],
            "doc_id": row["doc_id"],
            "path": row["path"],
            "title": row["title"],
            "doc_type": row["doc_type"],
            "domain": row["domain"],
            "status": row["status"],
            "canonical": bool(row["canonical"]),
            "score": float(row["score"]),
        }
        for row in connection.execute(sql, tuple(parameters)).fetchall()
    ]



def _search_chunks(
    connection: sqlite3.Connection,
    fts_query: str,
    doc_type: str | None,
    domain: str | None,
    status: str | None,
    canonical: bool | None,
) -> list[dict[str, Any]]:
    conditions = ["chunks_fts MATCH ?"]
    parameters: list[Any] = [fts_query]
    if doc_type:
        conditions.append("d.doc_type = ?")
        parameters.append(doc_type)
    if domain:
        conditions.append("d.domain = ?")
        parameters.append(domain)
    if status:
        conditions.append("d.status = ?")
        parameters.append(status)
    if canonical is not None:
        conditions.append("d.canonical = ?")
        parameters.append(1 if canonical else 0)
    sql = f"""
        SELECT
          c.chunk_id,
          c.doc_id,
          c.path,
          c.title,
          c.heading,
          c.anchor,
          c.ordinal,
          d.doc_type,
          d.domain,
          d.status,
          d.canonical,
          snippet(chunks_fts, 4, '[', ']', '…', 18) AS snippet,
          bm25(chunks_fts, 2.0, 3.0, 1.0) AS score
        FROM chunks_fts
        JOIN chunks c ON c.chunk_id = chunks_fts.chunk_id
        JOIN documents d ON d.doc_id = c.doc_id
        WHERE {' AND '.join(conditions)}
        ORDER BY score, c.path, c.ordinal
        LIMIT 100
    """
    return [
        {
            "result_type": "chunk",
            "kind": "document",
            "id": row["chunk_id"],
            "chunk_id": row["chunk_id"],
            "doc_id": row["doc_id"],
            "path": row["path"],
            "title": row["title"],
            "heading": row["heading"],
            "anchor": row["anchor"],
            "ordinal": int(row["ordinal"]),
            "doc_type": row["doc_type"],
            "domain": row["domain"],
            "status": row["status"],
            "canonical": bool(row["canonical"]),
            "snippet": row["snippet"],
            "score": float(row["score"]),
        }
        for row in connection.execute(sql, tuple(parameters)).fetchall()
    ]



def _search_items(
    connection: sqlite3.Connection,
    fts_query: str,
    kind: str | None,
    status: str | None,
) -> list[dict[str, Any]]:
    conditions = ["record_items_fts MATCH ?"]
    parameters: list[Any] = [fts_query]
    if kind:
        conditions.append("i.item_kind = ?")
        parameters.append(kind)
    if status:
        conditions.append("COALESCE(i.status, '') = ?")
        parameters.append(status)
    sql = f"""
        SELECT
          i.item_id,
          i.item_key,
          i.item_kind,
          i.title,
          i.parent_path,
          i.status,
          i.owner,
          snippet(record_items_fts, 4, '[', ']', '…', 18) AS snippet,
          bm25(record_items_fts, 10.0, 6.0, 2.0, 1.0) AS score
        FROM record_items_fts
        JOIN record_items i ON i.item_id = record_items_fts.item_id
        WHERE {' AND '.join(conditions)}
        ORDER BY score, i.item_kind, i.item_key
        LIMIT 100
    """
    return [
        {
            "result_type": "item",
            "kind": "item",
            "id": row["item_id"],
            "item_id": row["item_id"],
            "item_key": row["item_key"],
            "item_kind": row["item_kind"],
            "title": row["title"],
            "parent_path": row["parent_path"],
            "status": row["status"],
            "owner": row["owner"],
            "snippet": row["snippet"],
            "score": float(row["score"]),
        }
        for row in connection.execute(sql, tuple(parameters)).fetchall()
    ]



def _document_find_match(record: dict[str, Any], query: str, aliases: tuple[str, ...]) -> dict[str, Any] | None:
    query_lower = query.lower()
    title = str(record.get("title") or "")
    path = str(record["path"])
    doc_id = str(record["doc_id"])
    title_lower = title.lower()
    path_lower = path.lower()
    doc_id_lower = doc_id.lower()
    alias_lowers = tuple(alias.lower() for alias in aliases)

    if query_lower in alias_lowers:
        return {"match_reason": "configured_alias_exact", "score": 0}
    if query_lower == path_lower or query_lower == doc_id_lower:
        return {"match_reason": "exact_path_or_doc_id", "score": 1}
    if title and query_lower == title_lower:
        return {"match_reason": "exact_title", "score": 2}
    if any(alias.startswith(query_lower) for alias in alias_lowers):
        return {"match_reason": "configured_alias_prefix", "score": 3}
    if title and title_lower.startswith(query_lower):
        return {"match_reason": "title_prefix", "score": 4}
    if path_lower.startswith(query_lower):
        return {"match_reason": "path_prefix", "score": 5}
    if any(query_lower in alias for alias in alias_lowers):
        return {"match_reason": "configured_alias_contains", "score": 6}
    if title and query_lower in title_lower:
        return {"match_reason": "title_contains", "score": 7}
    if query_lower in path_lower or query_lower in doc_id_lower:
        return {"match_reason": "path_contains", "score": 8}
    return None



def _item_find_match(record: dict[str, Any], query: str, aliases: tuple[str, ...]) -> dict[str, Any] | None:
    query_lower = query.lower()
    item_id = str(record["item_id"])
    item_key = str(record["item_key"])
    title = str(record.get("title") or "")
    parent_path = str(record["parent_path"])
    item_id_lower = item_id.lower()
    item_key_lower = item_key.lower()
    title_lower = title.lower()
    parent_path_lower = parent_path.lower()
    alias_lowers = tuple(alias.lower() for alias in aliases)

    if query_lower in alias_lowers:
        return {"match_reason": "configured_alias_exact", "score": 0}
    if query_lower == item_key_lower or query_lower == item_id_lower:
        return {"match_reason": "exact_item_key", "score": 1}
    if title and query_lower == title_lower:
        return {"match_reason": "exact_title", "score": 2}
    if any(alias.startswith(query_lower) for alias in alias_lowers):
        return {"match_reason": "configured_alias_prefix", "score": 3}
    if item_key_lower.startswith(query_lower):
        return {"match_reason": "item_key_prefix", "score": 4}
    if title and title_lower.startswith(query_lower):
        return {"match_reason": "title_prefix", "score": 5}
    if any(query_lower in alias for alias in alias_lowers):
        return {"match_reason": "configured_alias_contains", "score": 6}
    if title and query_lower in title_lower:
        return {"match_reason": "title_contains", "score": 7}
    if query_lower in item_key_lower or query_lower in item_id_lower or query_lower in parent_path_lower:
        return {"match_reason": "key_or_parent_contains", "score": 8}
    return None



def _find_sort_key(entry: dict[str, Any]) -> tuple[Any, ...]:
    if entry["kind"] == "document":
        status_penalty = _status_penalty(entry.get("status"))
        snapshot_penalty = 0 if entry.get("latest_policy_snapshot") else 1
        canonical_penalty = 0 if entry.get("canonical") else 1
        return (
            int(entry["score"]),
            0,
            canonical_penalty,
            snapshot_penalty,
            status_penalty,
            str(entry.get("path") or ""),
            str(entry.get("id") or ""),
        )
    status_penalty = _status_penalty(entry.get("status"))
    return (
        int(entry["score"]),
        1,
        1,
        1,
        status_penalty,
        str(entry.get("item_kind") or ""),
        str(entry.get("item_key") or entry.get("id") or ""),
    )



def _status_penalty(status: str | None) -> int:
    ordering = {
        "approved": 0,
        "active": 1,
        "partially_implemented": 2,
        "open": 2,
        "in_progress": 2,
        "draft": 3,
        "archived": 4,
        "unknown": 5,
        None: 6,
    }
    return ordering.get(status, 6)



def _alias_target_map(rows: list[sqlite3.Row]) -> dict[str, tuple[str, ...]]:
    targets: dict[str, list[str]] = {}
    for row in rows:
        alias = str(row["alias"])
        for key in (row["target_id"], row["target_path"]):
            if key is None:
                continue
            targets.setdefault(str(key), []).append(alias)
    return {key: tuple(sorted(values)) for key, values in targets.items()}



def _latest_snapshot_doc_ids(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row["snapshot_doc_id"])
        for row in connection.execute("SELECT snapshot_doc_id FROM latest_policy_snapshots")
    }



def _candidate_from_document_row(row: sqlite3.Row, resolved_via: str) -> dict[str, Any]:
    record = _row_to_dict(row)
    return {
        "kind": "document",
        "id": record["doc_id"],
        "path": record["path"],
        "title": record.get("title"),
        "resolved_via": resolved_via,
    }



def _candidate_from_item_row(row: sqlite3.Row, resolved_via: str) -> dict[str, Any]:
    record = _row_to_dict(row)
    return {
        "kind": "item",
        "id": record["item_id"],
        "item_key": record["item_key"],
        "item_kind": record["item_kind"],
        "title": record.get("title"),
        "resolved_via": resolved_via,
    }



def _fetch_optional(connection: sqlite3.Connection, sql: str, parameters: tuple[Any, ...]) -> sqlite3.Row | None:
    row = connection.execute(sql, parameters).fetchone()
    return row if row is not None else None



def _row_to_dict(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    if isinstance(row, dict):
        source = row
    else:
        source = dict(row)
    result: dict[str, Any] = {}
    for key, value in source.items():
        if key in _JSON_COLUMNS and isinstance(value, str):
            try:
                result[key] = json.loads(value)
            except json.JSONDecodeError:
                result[key] = value
        elif key in {"canonical", "resolved", "included", "latest_approved"}:
            result[key] = bool(value)
        else:
            result[key] = value
    return result



def _safe_normalize_path(value: str) -> str | None:
    try:
        return normalize_repo_path(value)
    except ValueError:
        return None



def _safe_normalize_item_key(value: str) -> str | None:
    if "/" in value or value.startswith("doc:") or value.startswith("item:"):
        return None
    try:
        return normalize_item_key(value)
    except ValueError:
        return None



def _relationship_target_label(relationship: dict[str, Any]) -> str:
    target = relationship.get("to")
    if isinstance(target, dict):
        return _summary_label(target)
    return str(relationship.get("to_id") or relationship.get("to_path") or "unknown")



def _normalize_relation_filter(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    return normalized or None



def _normalize_lookup_token(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    return re.sub(r"[\s\-]+", "_", text)



def _normalize_date_filter(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
    except ValueError as exc:
        raise QueryError(f"invalid date value: {value!r}") from exc



def _date_plus_days(start_date: str | None, days: int | None) -> str | None:
    if start_date is None or days is None:
        return None
    base = datetime.fromisoformat(start_date).date()
    return (base + timedelta(days=days)).isoformat()



def _resolve_list_entity(
    entity: str | None,
    *,
    doc_type: str | None,
    domain: str | None,
    canonical: bool | None,
    kind: str | None,
    owner: str | None,
    due_before: str | None,
    due_after: str | None,
    due_within_days: int | None,
) -> str:
    resolved = (entity or "auto").strip().lower()
    if resolved not in {"auto", "document", "item", "all"}:
        raise QueryError("entity must be one of: auto, document, item, all")
    if resolved != "auto":
        return resolved
    has_doc_filters = any(value is not None for value in (doc_type, domain, canonical))
    has_item_filters = any(value is not None for value in (kind, owner, due_before, due_after, due_within_days))
    if has_doc_filters and not has_item_filters:
        return "document"
    if has_item_filters and not has_doc_filters:
        return "item"
    return "all"



def _include_relationship(relationship: dict[str, Any], relation_filter: str | None) -> bool:
    relation = str(relationship.get("relation") or "")
    if relation_filter is not None:
        return relation == relation_filter
    return relation != "contained_in_domain"



def _knowledge_relationships_for_target(
    repo_root: str | Path,
    entity_id: str,
    *,
    direction: str | None = None,
) -> dict[str, list[dict[str, Any]]] | list[dict[str, Any]]:
    relationships = _accepted_knowledge_relationships(repo_root)
    outbound = [relationship for relationship in relationships if relationship.get("from_id") == entity_id]
    inbound = [relationship for relationship in relationships if relationship.get("to_id") == entity_id]
    if direction == "outbound":
        return outbound
    if direction == "inbound":
        return inbound
    return {"outbound": outbound, "inbound": inbound}



def _accepted_knowledge_relationships(repo_root: str | Path) -> list[dict[str, Any]]:
    try:
        records = load_knowledge_records(repo_root, status="accepted")
    except KnowledgeError as exc:
        raise QueryError(str(exc)) from exc
    return [_knowledge_record_to_relationship(record) for record in records]



def _knowledge_record_to_relationship(record) -> dict[str, Any]:
    payload = dict(record.payload or {})
    evidence = {
        "knowledge_id": record.knowledge_id,
        "payload": payload,
        "evidence": [dict(entry) for entry in record.evidence],
        "created_at": record.created_at,
        "created_by": record.created_by,
        "reviewed_at": record.reviewed_at,
        "reviewed_by": record.reviewed_by,
    }
    return {
        "relationship_id": f"knowledge:{record.knowledge_id}",
        "from_id": record.from_id,
        "from_kind": _entity_kind_from_id(record.from_id),
        "relation": record.relation,
        "to_id": record.to_id,
        "to_kind": _entity_kind_from_id(record.to_id),
        "to_path": None,
        "source_type": record.source_type,
        "status": record.status,
        "confidence": record.confidence,
        "evidence_json": evidence,
    }



def _entity_kind_from_id(entity_id: str | None) -> str | None:
    if entity_id is None:
        return None
    if str(entity_id).startswith("doc:"):
        return "document"
    if str(entity_id).startswith("item:"):
        return "item"
    return None



def _build_parent_document_relationship(
    connection: sqlite3.Connection,
    item_record: dict[str, Any],
) -> dict[str, Any] | None:
    parent_doc_id = item_record.get("parent_doc_id")
    if not parent_doc_id:
        return None
    parent_row = _fetch_optional(connection, "SELECT * FROM documents WHERE doc_id = ?", (str(parent_doc_id),))
    parent_summary = _entity_summary_from_record(_row_to_dict(parent_row), "document") if parent_row is not None else {
        "kind": "document",
        "id": str(parent_doc_id),
        "label": str(parent_doc_id),
    }
    relationship = {
        "relationship_id": f"synthetic:parent_document:{item_record['item_id']}",
        "from_id": item_record["item_id"],
        "from_kind": "item",
        "relation": "parent_document",
        "to_id": str(parent_doc_id),
        "to_kind": "document",
        "to_path": parent_summary.get("path"),
        "source_type": "derived",
        "status": "active",
        "confidence": 1.0,
        "evidence_json": {
            "kind": "parent_document",
            "parent_doc_id": str(parent_doc_id),
            "parent_path": parent_summary.get("path"),
        },
    }
    return _hydrate_relationship(connection, relationship, depth=1, direction="outbound")



def _hydrate_relationship(
    connection: sqlite3.Connection,
    relationship: dict[str, Any],
    *,
    depth: int,
    direction: str,
) -> dict[str, Any]:
    from_summary = _entity_summary(connection, relationship.get("from_id"), fallback_kind=relationship.get("from_kind"))
    to_summary = _relationship_target_summary(
        connection,
        to_id=relationship.get("to_id"),
        to_path=relationship.get("to_path"),
        to_kind=relationship.get("to_kind"),
    )
    evidence = relationship.get("evidence_json") or {}
    return {
        "relationship_id": relationship.get("relationship_id"),
        "depth": depth,
        "direction": direction,
        "from_id": relationship.get("from_id"),
        "from_kind": relationship.get("from_kind"),
        "relation": relationship.get("relation"),
        "to_id": relationship.get("to_id"),
        "to_kind": relationship.get("to_kind"),
        "to_path": relationship.get("to_path"),
        "source_type": relationship.get("source_type"),
        "status": relationship.get("status"),
        "confidence": relationship.get("confidence"),
        "evidence": evidence,
        "evidence_summary": _summarize_relationship_evidence(relationship.get("relation"), evidence),
        "from": from_summary,
        "to": to_summary,
    }



def _relationship_target_summary(
    connection: sqlite3.Connection,
    *,
    to_id: str | None,
    to_path: str | None,
    to_kind: str | None,
) -> dict[str, Any]:
    if to_id:
        return _entity_summary(connection, to_id, fallback_kind=to_kind)
    if to_path:
        row = _fetch_optional(connection, "SELECT * FROM documents WHERE path = ?", (str(to_path),))
        if row is not None:
            return _entity_summary_from_record(_row_to_dict(row), "document")
        return {
            "kind": to_kind or "path",
            "id": None,
            "path": str(to_path),
            "label": str(to_path),
            "subtitle": None,
        }
    return {"kind": to_kind or "unknown", "id": None, "label": "unknown", "subtitle": None}



def _entity_summary(
    connection: sqlite3.Connection,
    entity_id: str | None,
    *,
    fallback_kind: str | None = None,
) -> dict[str, Any]:
    if entity_id is None:
        return {"kind": fallback_kind or "unknown", "id": None, "label": "unknown", "subtitle": None}
    if str(entity_id).startswith("doc:"):
        row = _fetch_optional(connection, "SELECT * FROM documents WHERE doc_id = ?", (str(entity_id),))
        if row is not None:
            return _entity_summary_from_record(_row_to_dict(row), "document")
        return {"kind": "document", "id": str(entity_id), "label": str(entity_id), "subtitle": None}
    if str(entity_id).startswith("item:"):
        row = _fetch_optional(connection, "SELECT * FROM record_items WHERE item_id = ?", (str(entity_id),))
        if row is not None:
            return _entity_summary_from_record(_row_to_dict(row), "item")
        return {"kind": "item", "id": str(entity_id), "label": str(entity_id), "subtitle": None}
    return {"kind": fallback_kind or "unknown", "id": str(entity_id), "label": str(entity_id), "subtitle": None}



def _entity_summary_from_record(record: dict[str, Any], kind: str) -> dict[str, Any]:
    if kind == "document":
        return {
            "kind": "document",
            "id": record.get("doc_id"),
            "path": record.get("path"),
            "title": record.get("title"),
            "label": record.get("path") or record.get("doc_id") or "unknown",
            "subtitle": record.get("title"),
            "doc_type": record.get("doc_type"),
            "domain": record.get("domain"),
            "status": record.get("status"),
            "canonical": bool(record.get("canonical")),
        }
    return {
        "kind": "item",
        "id": record.get("item_id"),
        "item_key": record.get("item_key"),
        "item_kind": record.get("item_kind"),
        "title": record.get("title"),
        "label": record.get("item_key") or record.get("item_id") or "unknown",
        "subtitle": record.get("title") or record.get("item_kind"),
        "parent_path": record.get("parent_path"),
        "status": record.get("status"),
        "owner": record.get("owner"),
    }



def _summarize_relationship_evidence(relation: Any, evidence: Any) -> str | None:
    if not isinstance(evidence, dict) or not evidence:
        return None
    parts: list[str] = []
    if evidence.get("mapping_source"):
        parts.append(f"source={evidence['mapping_source']}")
    if evidence.get("snapshot_version"):
        parts.append(f"v{evidence['snapshot_version']}")
    if evidence.get("snapshot_approval_date"):
        parts.append(str(evidence["snapshot_approval_date"])[:10])
    if evidence.get("latest_approved") is True:
        parts.append("latest")
    if evidence.get("from_anchor"):
        parts.append(f"anchor={evidence['from_anchor']}")
    line_numbers = evidence.get("line_numbers")
    if isinstance(line_numbers, list) and line_numbers:
        shown = ",".join(str(value) for value in line_numbers[:3])
        suffix = "…" if len(line_numbers) > 3 else ""
        parts.append(f"lines={shown}{suffix}")
    if evidence.get("mention_count"):
        parts.append(f"mentions={evidence['mention_count']}")
    if relation == "parent_document":
        parts.append("item container")
    return ", ".join(parts) or None



def _summary_label(summary: dict[str, Any]) -> str:
    label = str(summary.get("label") or summary.get("id") or "unknown")
    subtitle = summary.get("subtitle")
    return f"{label} — {subtitle}" if subtitle else label



def _render_relationship_text(relationship: dict[str, Any]) -> str:
    prefix = f"[d{relationship.get('depth', 1)}] "
    from_label = _summary_label(relationship.get("from") or {})
    to_label = _summary_label(relationship.get("to") or {})
    source_type = str(relationship.get("source_type") or "")
    source_suffix = f" {{{source_type}}}" if source_type in {"curated", "ai_suggested", "rejected"} else ""
    evidence_suffix = f" [{relationship['evidence_summary']}]" if relationship.get("evidence_summary") else ""
    return f"{prefix}{from_label} --{relationship.get('relation')}--> {to_label}{source_suffix}{evidence_suffix}"



def _document_list_entry(
    document: dict[str, Any],
    *,
    latest_snapshots: dict[str, dict[str, Any]],
    snapshot_working: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    pairing: dict[str, Any] | None = None
    working_snapshot = latest_snapshots.get(str(document["doc_id"]))
    if working_snapshot is not None:
        pairing = {
            "relation": "working_version_of",
            "paired_doc_id": working_snapshot.get("snapshot_doc_id"),
            "paired_path": working_snapshot.get("snapshot_path"),
            "paired_title": working_snapshot.get("snapshot_title"),
            "snapshot_version": working_snapshot.get("snapshot_version"),
            "snapshot_approval_date": working_snapshot.get("snapshot_approval_date"),
            "latest_approved": bool(working_snapshot.get("latest_approved")),
        }
    else:
        snapshot_pair = snapshot_working.get(str(document["doc_id"]))
        if snapshot_pair is not None:
            pairing = {
                "relation": "approved_snapshot_of",
                "paired_doc_id": snapshot_pair.get("working_doc_id"),
                "paired_path": snapshot_pair.get("working_path"),
                "paired_title": None,
                "snapshot_version": snapshot_pair.get("snapshot_version"),
                "snapshot_approval_date": snapshot_pair.get("snapshot_approval_date"),
                "latest_approved": bool(snapshot_pair.get("latest_approved")),
            }
    return {
        "kind": "document",
        "id": document["doc_id"],
        "path": document["path"],
        "title": document.get("title"),
        "doc_type": document.get("doc_type"),
        "domain": document.get("domain"),
        "status": document.get("status"),
        "canonical": bool(document.get("canonical")),
        "pairing": pairing,
    }



def _item_list_entry(item: dict[str, Any], *, due_date: str | None, backlink_count: int) -> dict[str, Any]:
    return {
        "kind": "item",
        "id": item["item_id"],
        "item_key": item.get("item_key"),
        "item_kind": item.get("item_kind"),
        "title": item.get("title"),
        "status": item.get("status"),
        "owner": item.get("owner"),
        "priority": item.get("priority"),
        "target_date": item.get("target_date"),
        "review_date": item.get("review_date"),
        "due_date": due_date,
        "parent_path": item.get("parent_path"),
        "backlink_count": int(backlink_count),
    }



def _item_due_date(item: dict[str, Any]) -> str | None:
    candidates = [
        str(value)[:10]
        for value in (item.get("target_date"), item.get("review_date"))
        if value
    ]
    return min(candidates) if candidates else None



def _document_sort_key(entry: dict[str, Any]) -> tuple[Any, ...]:
    canonical_penalty = 0 if entry.get("canonical") else 1
    return (
        canonical_penalty,
        _status_penalty(entry.get("status")),
        str(entry.get("path") or ""),
        str(entry.get("id") or ""),
    )



def _item_sort_key(entry: dict[str, Any]) -> tuple[Any, ...]:
    due_date = entry.get("due_date")
    return (
        0 if due_date else 1,
        str(due_date or "9999-12-31"),
        _status_penalty(entry.get("status")),
        str(entry.get("item_kind") or ""),
        str(entry.get("item_key") or entry.get("id") or ""),
    )



def _render_document_list_entry(document: dict[str, Any]) -> str:
    title = f" — {document['title']}" if document.get("title") else ""
    pairing = document.get("pairing")
    pairing_text = ""
    if isinstance(pairing, dict) and pairing.get("paired_path"):
        details: list[str] = [str(pairing["paired_path"])]
        if pairing.get("snapshot_version"):
            details.append(f"v{pairing['snapshot_version']}")
        if pairing.get("snapshot_approval_date"):
            details.append(str(pairing['snapshot_approval_date'])[:10])
        if pairing.get("latest_approved"):
            details.append("latest")
        pairing_text = f" [{pairing['relation']} -> {'; '.join(details)}]"
    return (
        f"{document['path']} ({document['doc_type']}, {document['domain']}, {document['status']}, "
        f"{'canonical' if document['canonical'] else 'non-canonical'}){title}{pairing_text}"
    )



def _render_item_list_entry(item: dict[str, Any]) -> str:
    title = f" — {item['title']}" if item.get("title") else ""
    details: list[str] = [str(item.get("item_kind") or "item"), str(item.get("status") or "unknown")]
    if item.get("owner"):
        details.append(f"owner={item['owner']}")
    if item.get("due_date"):
        details.append(f"due={item['due_date']}")
    if item.get("backlink_count") is not None:
        details.append(f"backlinks={item['backlink_count']}")
    return f"{item['item_key']} ({', '.join(details)}){title} — {item['parent_path']}"



def _make_fts_query(text: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_.:/-]+", text)
    if not tokens:
        escaped = text.replace('"', '""').strip()
        return f'"{escaped}"'
    return " AND ".join(f'"{token.replace(chr(34), chr(34) * 2)}"' for token in tokens)



def _format_count_map(values: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in sorted(values):
        label = key if str(key) else "(none)"
        parts.append(f"{label}={values[key]}")
    return ", ".join(parts)



def _format_mapping(values: dict[str, Any]) -> str:
    return ", ".join(f"{key}={values[key]}" for key in sorted(values))



def _parse_timestamp(value: str) -> datetime:
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    return datetime.fromisoformat(normalized).astimezone(timezone.utc)



def _latest_repo_timestamp(repo_root: Path) -> tuple[str, str | None]:
    latest_timestamp = "1970-01-01T00:00:00Z"
    latest_path: str | None = None
    for absolute_path, relative_path in _iter_repo_files(repo_root):
        try:
            timestamp = datetime.fromtimestamp(absolute_path.stat().st_mtime, tz=timezone.utc)
        except FileNotFoundError:
            continue
        normalized = timestamp.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        if _parse_timestamp(normalized) > _parse_timestamp(latest_timestamp):
            latest_timestamp = normalized
            latest_path = relative_path
    return latest_timestamp, latest_path



def _iter_repo_files(repo_root: Path):
    for dirpath, dirnames, filenames in os.walk(repo_root):
        current = Path(dirpath)
        relative_dir = current.relative_to(repo_root)
        relative_dir_text = "" if relative_dir.as_posix() == "." else relative_dir.as_posix()
        dirnames[:] = [
            name
            for name in sorted(dirnames)
            if not _should_skip_dir(relative_dir_text, name)
        ]
        for filename in sorted(filenames):
            if filename in _STALE_SKIP_FILES:
                continue
            if any(filename.endswith(suffix) for suffix in _STALE_SKIP_SUFFIXES):
                continue
            absolute_path = current / filename
            relative_path = absolute_path.relative_to(repo_root).as_posix()
            if _should_skip_path(relative_path):
                continue
            yield absolute_path, relative_path



def _should_skip_dir(relative_dir_text: str, name: str) -> bool:
    if name in _STALE_SKIP_DIRS:
        return True
    if relative_dir_text == "index" and name in {"generated", "reports"}:
        return True
    return False



def _should_skip_path(relative_path: str) -> bool:
    return relative_path.startswith("index/generated/") or relative_path.startswith("index/reports/")
