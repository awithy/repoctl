"""SQLite catalog support for repoctl."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from repoctl.knowledge import KnowledgeError, load_knowledge_records
from repoctl.models import KnowledgeRecord
from repoctl.storage import generated_path, load_jsonl, write_text

_BUILD_METADATA_KEYS = ("as_of_timestamp", "as_of_date")
_CORE_TABLES = (
    "build_metadata",
    "files",
    "documents",
    "headings",
    "links",
    "chunks",
    "relationships",
    "record_items",
    "aliases",
    "knowledge",
)
_FTS_TABLES = ("documents_fts", "chunks_fts", "record_items_fts")
_VIEWS = (
    "latest_policy_snapshots",
    "due_items",
    "stale_docs",
    "broken_links",
    "orphan_docs",
    "item_backlinks",
    "merged_relationships",
)
class CatalogError(RuntimeError):
    """Raised when catalog creation or loading fails."""


@dataclass(frozen=True, slots=True)
class CatalogBuildResult:
    """Summary of a generated SQLite catalog."""

    catalog_path: Path
    document_index_path: Path
    relationship_summary_path: Path
    table_counts: dict[str, int]
    fts_counts: dict[str, int]
    view_counts: dict[str, int]
    metadata: dict[str, str]


def build_catalog(repo_root: str | Path, *, aliases: dict[str, str] | None = None) -> CatalogBuildResult:
    """Build the SQLite catalog from generated JSONL outputs."""
    root = Path(repo_root).resolve()
    jsonl_paths = {
        "files": generated_path(root, "files.jsonl"),
        "documents": generated_path(root, "documents.jsonl"),
        "headings": generated_path(root, "headings.jsonl"),
        "links": generated_path(root, "links.jsonl"),
        "chunks": generated_path(root, "chunks.jsonl"),
        "relationships": generated_path(root, "relationships.jsonl"),
        "record_items": generated_path(root, "record-items.jsonl"),
    }
    datasets = {name: load_jsonl(path) for name, path in jsonl_paths.items()}
    metadata = _build_metadata(datasets["files"])
    alias_rows = _build_alias_rows(aliases or {}, datasets["documents"], datasets["record_items"])
    try:
        knowledge_records = load_knowledge_records(root)
    except KnowledgeError as exc:
        raise CatalogError(str(exc)) from exc

    catalog_path = generated_path(root, "catalog.sqlite")
    document_index_path = generated_path(root, "document-index.md")
    relationship_summary_path = generated_path(root, "relationship-summary.md")
    if catalog_path.exists():
        catalog_path.unlink()

    try:
        with sqlite3.connect(catalog_path) as connection:
            connection.row_factory = sqlite3.Row
            _configure_connection(connection)
            _create_schema(connection)
            _insert_build_metadata(connection, metadata)
            _insert_files(connection, datasets["files"])
            _insert_documents(connection, datasets["documents"])
            _insert_headings(connection, datasets["headings"])
            _insert_links(connection, datasets["links"])
            _insert_chunks(connection, datasets["chunks"])
            _insert_relationships(connection, datasets["relationships"])
            _insert_record_items(connection, datasets["record_items"])
            _insert_aliases(connection, alias_rows)
            _insert_knowledge(connection, knowledge_records)
            _populate_fts(connection, datasets["documents"], datasets["chunks"], datasets["record_items"])
            _create_views(connection)
            connection.commit()
            table_counts = _count_objects(connection, _CORE_TABLES)
            fts_counts = _count_objects(connection, _FTS_TABLES)
            view_counts = _count_objects(connection, _VIEWS)
            document_index_text = render_document_index(connection)
            relationship_summary_text = render_relationship_summary(connection)
    except sqlite3.Error as exc:  # pragma: no cover - sqlite failures are environment-specific
        raise CatalogError(f"failed to build SQLite catalog at {catalog_path}: {exc}") from exc

    write_text(document_index_path, document_index_text)
    write_text(relationship_summary_path, relationship_summary_text)
    return CatalogBuildResult(
        catalog_path=catalog_path,
        document_index_path=document_index_path,
        relationship_summary_path=relationship_summary_path,
        table_counts=table_counts,
        fts_counts=fts_counts,
        view_counts=view_counts,
        metadata=metadata,
    )


def render_document_index(connection: sqlite3.Connection) -> str:
    """Render a deterministic Markdown summary of indexed documents."""
    total_documents = _scalar(connection, "SELECT COUNT(*) FROM documents")
    canonical_documents = _scalar(connection, "SELECT COUNT(*) FROM documents WHERE canonical = 1")
    as_of_date = _metadata_value(connection, "as_of_date")
    lines = [
        "# Document index",
        "",
        f"- As of: {as_of_date}",
        f"- Total documents: {total_documents}",
        f"- Canonical documents: {canonical_documents}",
        f"- Non-canonical documents: {total_documents - canonical_documents}",
        "",
        "## Documents by domain and type",
        "",
    ]

    domain_rows = connection.execute(
        "SELECT domain, COUNT(*) AS document_count FROM documents GROUP BY domain ORDER BY domain"
    ).fetchall()
    for domain_row in domain_rows:
        domain = domain_row["domain"]
        lines.append(f"### {domain} ({domain_row['document_count']})")
        lines.append("")
        type_rows = connection.execute(
            "SELECT doc_type, COUNT(*) AS document_count FROM documents WHERE domain = ? GROUP BY doc_type ORDER BY doc_type",
            (domain,),
        ).fetchall()
        for type_row in type_rows:
            doc_type = type_row["doc_type"]
            lines.append(f"#### {doc_type} ({type_row['document_count']})")
            doc_rows = connection.execute(
                """
                SELECT path, title, status, canonical
                FROM documents
                WHERE domain = ? AND doc_type = ?
                ORDER BY path
                """,
                (domain, doc_type),
            ).fetchall()
            for doc_row in doc_rows:
                title_suffix = f" — {doc_row['title']}" if doc_row["title"] else ""
                canonical_text = "canonical" if doc_row["canonical"] else "non-canonical"
                lines.append(
                    f"- `{doc_row['path']}` [{doc_row['status']}; {canonical_text}]{title_suffix}"
                )
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_relationship_summary(connection: sqlite3.Connection) -> str:
    """Render a deterministic Markdown summary of relationships and graph diagnostics."""
    total_relationships = _scalar(connection, "SELECT COUNT(*) FROM relationships")
    broken_links = _scalar(connection, "SELECT COUNT(*) FROM broken_links")
    item_backlinks = _scalar(connection, "SELECT COUNT(*) FROM item_backlinks")
    as_of_date = _metadata_value(connection, "as_of_date")

    lines = [
        "# Relationship summary",
        "",
        f"- As of: {as_of_date}",
        f"- Total deterministic relationships: {total_relationships}",
        f"- Broken internal links or path mentions: {broken_links}",
        f"- Item backlinks: {item_backlinks}",
        "",
        "## Relationships by type",
        "",
        "| Relation | Count |",
        "| --- | ---: |",
    ]
    for row in connection.execute(
        "SELECT relation, COUNT(*) AS relationship_count FROM relationships GROUP BY relation ORDER BY relationship_count DESC, relation"
    ):
        lines.append(f"| {row['relation']} | {row['relationship_count']} |")

    lines.extend(["", "## Top outbound nodes", "", "| Node | Kind | Outbound |", "| --- | --- | ---: |"])
    for row in connection.execute(
        """
        SELECT from_id, from_kind, COUNT(*) AS relationship_count
        FROM relationships
        GROUP BY from_id, from_kind
        ORDER BY relationship_count DESC, from_id
        LIMIT 20
        """
    ):
        lines.append(f"| `{row['from_id']}` | {row['from_kind']} | {row['relationship_count']} |")

    lines.extend(["", "## Top inbound nodes", "", "| Node | Inbound |", "| --- | ---: |"])
    for row in connection.execute(
        """
        SELECT to_id, COUNT(*) AS relationship_count
        FROM relationships
        WHERE to_id IS NOT NULL
        GROUP BY to_id
        ORDER BY relationship_count DESC, to_id
        LIMIT 20
        """
    ):
        lines.append(f"| `{row['to_id']}` | {row['relationship_count']} |")

    lines.extend(["", "## Latest policy snapshots", "", "| Working policy | Latest approved snapshot | Approval date | Version |", "| --- | --- | --- | --- |"])
    for row in connection.execute(
        """
        SELECT working_path, snapshot_path, snapshot_approval_date, snapshot_version
        FROM latest_policy_snapshots
        ORDER BY working_path
        """
    ):
        approval_date = row["snapshot_approval_date"] or ""
        snapshot_version = row["snapshot_version"] or ""
        lines.append(
            f"| `{row['working_path']}` | `{row['snapshot_path']}` | {approval_date} | {snapshot_version} |"
        )

    return "\n".join(lines).rstrip() + "\n"


def _configure_connection(connection: sqlite3.Connection) -> None:
    connection.execute("PRAGMA foreign_keys = OFF")
    connection.execute("PRAGMA journal_mode = DELETE")
    connection.execute("PRAGMA synchronous = NORMAL")
    connection.execute("PRAGMA temp_store = MEMORY")


def _create_schema(connection: sqlite3.Connection) -> None:
    try:
        connection.executescript(
            """
            PRAGMA user_version = 1;

            CREATE TABLE build_metadata (
              key TEXT PRIMARY KEY,
              value TEXT NOT NULL
            );

            CREATE TABLE files (
              path TEXT PRIMARY KEY,
              extension TEXT NOT NULL,
              size_bytes INTEGER NOT NULL,
              mtime TEXT NOT NULL,
              sha256 TEXT,
              included INTEGER NOT NULL,
              index_mode TEXT NOT NULL,
              reason TEXT NOT NULL
            );
            CREATE INDEX idx_files_extension ON files(extension);
            CREATE INDEX idx_files_index_mode ON files(index_mode);
            CREATE INDEX idx_files_included ON files(included);

            CREATE TABLE documents (
              doc_id TEXT PRIMARY KEY,
              path TEXT NOT NULL UNIQUE,
              title TEXT,
              doc_type TEXT NOT NULL,
              domain TEXT NOT NULL,
              status TEXT NOT NULL,
              canonical INTEGER NOT NULL,
              source_kind TEXT NOT NULL,
              extension TEXT NOT NULL,
              mtime TEXT NOT NULL,
              sha256 TEXT,
              word_count INTEGER,
              heading_count INTEGER,
              metadata_json TEXT NOT NULL,
              summary TEXT
            );
            CREATE INDEX idx_documents_path ON documents(path);
            CREATE INDEX idx_documents_doc_type ON documents(doc_type);
            CREATE INDEX idx_documents_domain ON documents(domain);
            CREATE INDEX idx_documents_status ON documents(status);
            CREATE INDEX idx_documents_canonical ON documents(canonical);
            CREATE INDEX idx_documents_source_kind ON documents(source_kind);

            CREATE TABLE headings (
              doc_id TEXT NOT NULL,
              ordinal INTEGER NOT NULL,
              level INTEGER NOT NULL,
              heading TEXT NOT NULL,
              anchor TEXT NOT NULL,
              line_start INTEGER NOT NULL,
              line_end INTEGER NOT NULL,
              PRIMARY KEY (doc_id, ordinal)
            );
            CREATE INDEX idx_headings_doc_anchor ON headings(doc_id, anchor);
            CREATE INDEX idx_headings_anchor ON headings(anchor);

            CREATE TABLE links (
              link_id INTEGER PRIMARY KEY AUTOINCREMENT,
              from_doc_id TEXT NOT NULL,
              from_anchor TEXT,
              link_type TEXT NOT NULL,
              link_text TEXT NOT NULL,
              raw_target TEXT NOT NULL,
              to_doc_id TEXT,
              to_path TEXT,
              to_anchor TEXT,
              resolved INTEGER NOT NULL
            );
            CREATE INDEX idx_links_from_doc_id ON links(from_doc_id);
            CREATE INDEX idx_links_to_doc_id ON links(to_doc_id);
            CREATE INDEX idx_links_to_path ON links(to_path);
            CREATE INDEX idx_links_resolved ON links(resolved);
            CREATE INDEX idx_links_link_type ON links(link_type);

            CREATE TABLE chunks (
              chunk_id TEXT PRIMARY KEY,
              doc_id TEXT NOT NULL,
              path TEXT NOT NULL,
              title TEXT NOT NULL,
              heading TEXT,
              heading_level INTEGER,
              anchor TEXT,
              ordinal INTEGER NOT NULL,
              text TEXT NOT NULL,
              token_estimate INTEGER NOT NULL
            );
            CREATE INDEX idx_chunks_doc_id ON chunks(doc_id);
            CREATE INDEX idx_chunks_path ON chunks(path);

            CREATE TABLE relationships (
              relationship_id TEXT PRIMARY KEY,
              from_id TEXT NOT NULL,
              from_kind TEXT NOT NULL,
              relation TEXT NOT NULL,
              to_id TEXT,
              to_kind TEXT,
              to_path TEXT,
              source_type TEXT NOT NULL,
              evidence_json TEXT NOT NULL,
              confidence REAL,
              status TEXT,
              evidence_latest_approved INTEGER,
              evidence_snapshot_version TEXT,
              evidence_snapshot_approval_date TEXT
            );
            CREATE INDEX idx_relationships_from_id ON relationships(from_id);
            CREATE INDEX idx_relationships_to_id ON relationships(to_id);
            CREATE INDEX idx_relationships_to_path ON relationships(to_path);
            CREATE INDEX idx_relationships_relation ON relationships(relation);
            CREATE INDEX idx_relationships_source_type ON relationships(source_type);

            CREATE TABLE record_items (
              item_id TEXT PRIMARY KEY,
              item_kind TEXT NOT NULL,
              item_key TEXT NOT NULL,
              title TEXT,
              parent_doc_id TEXT NOT NULL,
              parent_path TEXT NOT NULL,
              anchor TEXT,
              status TEXT,
              owner TEXT,
              priority TEXT,
              target_date TEXT,
              review_date TEXT,
              fields_json TEXT NOT NULL,
              line_start INTEGER,
              line_end INTEGER
            );
            CREATE INDEX idx_record_items_kind ON record_items(item_kind);
            CREATE INDEX idx_record_items_key ON record_items(item_key);
            CREATE INDEX idx_record_items_parent_doc_id ON record_items(parent_doc_id);
            CREATE INDEX idx_record_items_status ON record_items(status);
            CREATE INDEX idx_record_items_owner ON record_items(owner);
            CREATE INDEX idx_record_items_target_date ON record_items(target_date);
            CREATE INDEX idx_record_items_review_date ON record_items(review_date);

            CREATE TABLE aliases (
              alias TEXT PRIMARY KEY,
              target TEXT NOT NULL,
              target_kind TEXT,
              target_id TEXT,
              target_path TEXT,
              resolved INTEGER NOT NULL
            );
            CREATE INDEX idx_aliases_target_id ON aliases(target_id);
            CREATE INDEX idx_aliases_target_path ON aliases(target_path);

            CREATE TABLE knowledge (
              knowledge_id TEXT PRIMARY KEY,
              from_id TEXT NOT NULL,
              relation TEXT NOT NULL,
              to_id TEXT,
              payload_json TEXT,
              source_type TEXT NOT NULL,
              status TEXT NOT NULL,
              confidence REAL,
              created_at TEXT NOT NULL,
              created_by TEXT NOT NULL,
              reviewed_at TEXT,
              reviewed_by TEXT,
              evidence_json TEXT NOT NULL
            );
            CREATE INDEX idx_knowledge_from_id ON knowledge(from_id);
            CREATE INDEX idx_knowledge_to_id ON knowledge(to_id);
            CREATE INDEX idx_knowledge_status ON knowledge(status);
            CREATE INDEX idx_knowledge_source_type ON knowledge(source_type);
            """
        )
        connection.execute(
            """
            CREATE VIRTUAL TABLE documents_fts USING fts5(
              doc_id UNINDEXED,
              title,
              path,
              summary,
              tokenize = 'unicode61'
            )
            """
        )
        connection.execute(
            """
            CREATE VIRTUAL TABLE chunks_fts USING fts5(
              chunk_id UNINDEXED,
              doc_id UNINDEXED,
              path,
              heading,
              text,
              tokenize = 'unicode61'
            )
            """
        )
        connection.execute(
            """
            CREATE VIRTUAL TABLE record_items_fts USING fts5(
              item_id UNINDEXED,
              item_key,
              title,
              parent_path,
              fields_text,
              tokenize = 'unicode61'
            )
            """
        )
    except sqlite3.OperationalError as exc:  # pragma: no cover - depends on SQLite build
        raise CatalogError(
            "SQLite catalog creation failed. Ensure the local sqlite3 build includes FTS5 support."
        ) from exc


def _insert_build_metadata(connection: sqlite3.Connection, metadata: dict[str, str]) -> None:
    connection.executemany(
        "INSERT INTO build_metadata (key, value) VALUES (?, ?)",
        [(key, value) for key, value in metadata.items()],
    )


def _insert_files(connection: sqlite3.Connection, records: list[dict[str, Any]]) -> None:
    connection.executemany(
        """
        INSERT INTO files (path, extension, size_bytes, mtime, sha256, included, index_mode, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                record["path"],
                record.get("extension") or "",
                int(record["size_bytes"]),
                record["mtime"],
                record.get("sha256"),
                _bool_to_int(record["included"]),
                record["index_mode"],
                record["reason"],
            )
            for record in records
        ],
    )


def _insert_documents(connection: sqlite3.Connection, records: list[dict[str, Any]]) -> None:
    connection.executemany(
        """
        INSERT INTO documents (
          doc_id, path, title, doc_type, domain, status, canonical, source_kind,
          extension, mtime, sha256, word_count, heading_count, metadata_json, summary
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                record["doc_id"],
                record["path"],
                record.get("title"),
                record["doc_type"],
                record["domain"],
                record["status"],
                _bool_to_int(record["canonical"]),
                record["source_kind"],
                record.get("extension") or "",
                record["mtime"],
                record.get("sha256"),
                record.get("word_count"),
                record.get("heading_count"),
                _json_text(record.get("metadata_json", {})),
                record.get("summary"),
            )
            for record in records
        ],
    )


def _insert_headings(connection: sqlite3.Connection, records: list[dict[str, Any]]) -> None:
    connection.executemany(
        """
        INSERT INTO headings (doc_id, ordinal, level, heading, anchor, line_start, line_end)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                record["doc_id"],
                int(record["ordinal"]),
                int(record["level"]),
                record["heading"],
                record["anchor"],
                int(record["line_start"]),
                int(record["line_end"]),
            )
            for record in records
        ],
    )


def _insert_links(connection: sqlite3.Connection, records: list[dict[str, Any]]) -> None:
    connection.executemany(
        """
        INSERT INTO links (
          from_doc_id, from_anchor, link_type, link_text, raw_target,
          to_doc_id, to_path, to_anchor, resolved
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                record["from_doc_id"],
                record.get("from_anchor"),
                record["link_type"],
                record["link_text"],
                record["raw_target"],
                record.get("to_doc_id"),
                record.get("to_path"),
                record.get("to_anchor"),
                _bool_to_int(record["resolved"]),
            )
            for record in records
        ],
    )


def _insert_chunks(connection: sqlite3.Connection, records: list[dict[str, Any]]) -> None:
    connection.executemany(
        """
        INSERT INTO chunks (
          chunk_id, doc_id, path, title, heading, heading_level, anchor, ordinal, text, token_estimate
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                record["chunk_id"],
                record["doc_id"],
                record["path"],
                record["title"],
                record.get("heading"),
                record.get("heading_level"),
                record.get("anchor"),
                int(record["ordinal"]),
                record["text"],
                int(record["token_estimate"]),
            )
            for record in records
        ],
    )


def _insert_relationships(connection: sqlite3.Connection, records: list[dict[str, Any]]) -> None:
    connection.executemany(
        """
        INSERT INTO relationships (
          relationship_id, from_id, from_kind, relation, to_id, to_kind, to_path,
          source_type, evidence_json, confidence, status,
          evidence_latest_approved, evidence_snapshot_version, evidence_snapshot_approval_date
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                record["relationship_id"],
                record["from_id"],
                record["from_kind"],
                record["relation"],
                record.get("to_id"),
                record.get("to_kind"),
                record.get("to_path"),
                record["source_type"],
                _json_text(record.get("evidence_json", {})),
                record.get("confidence"),
                record.get("status"),
                _evidence_latest_approved(record),
                _evidence_snapshot_version(record),
                _evidence_snapshot_approval_date(record),
            )
            for record in records
        ],
    )


def _insert_record_items(connection: sqlite3.Connection, records: list[dict[str, Any]]) -> None:
    connection.executemany(
        """
        INSERT INTO record_items (
          item_id, item_kind, item_key, title, parent_doc_id, parent_path, anchor,
          status, owner, priority, target_date, review_date, fields_json, line_start, line_end
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                record["item_id"],
                record["item_kind"],
                record["item_key"],
                record.get("title"),
                record["parent_doc_id"],
                record["parent_path"],
                record.get("anchor"),
                record.get("status"),
                record.get("owner"),
                record.get("priority"),
                record.get("target_date"),
                record.get("review_date"),
                _json_text(record.get("fields_json", {})),
                record.get("line_start"),
                record.get("line_end"),
            )
            for record in records
        ],
    )


def _insert_aliases(connection: sqlite3.Connection, rows: list[tuple[Any, ...]]) -> None:
    if not rows:
        return
    connection.executemany(
        "INSERT INTO aliases (alias, target, target_kind, target_id, target_path, resolved) VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )


def _insert_knowledge(connection: sqlite3.Connection, records: list[KnowledgeRecord]) -> None:
    if not records:
        return
    connection.executemany(
        """
        INSERT INTO knowledge (
          knowledge_id, from_id, relation, to_id, payload_json, source_type, status,
          confidence, created_at, created_by, reviewed_at, reviewed_by, evidence_json
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                record.knowledge_id,
                record.from_id,
                record.relation,
                record.to_id,
                _json_text(record.payload) if record.payload is not None else None,
                record.source_type,
                record.status,
                record.confidence,
                record.created_at,
                record.created_by,
                record.reviewed_at,
                record.reviewed_by,
                _json_text(record.evidence),
            )
            for record in records
        ],
    )


def _populate_fts(
    connection: sqlite3.Connection,
    documents: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
    record_items: list[dict[str, Any]],
) -> None:
    connection.executemany(
        "INSERT INTO documents_fts (doc_id, title, path, summary) VALUES (?, ?, ?, ?)",
        [
            (
                record["doc_id"],
                record.get("title") or "",
                record["path"],
                record.get("summary") or "",
            )
            for record in documents
        ],
    )
    connection.executemany(
        "INSERT INTO chunks_fts (chunk_id, doc_id, path, heading, text) VALUES (?, ?, ?, ?, ?)",
        [
            (
                record["chunk_id"],
                record["doc_id"],
                record["path"],
                record.get("heading") or "",
                record["text"],
            )
            for record in chunks
        ],
    )
    connection.executemany(
        "INSERT INTO record_items_fts (item_id, item_key, title, parent_path, fields_text) VALUES (?, ?, ?, ?, ?)",
        [
            (
                record["item_id"],
                record["item_key"],
                record.get("title") or "",
                record["parent_path"],
                _flatten_text(record.get("fields_json", {})),
            )
            for record in record_items
        ],
    )


def _create_views(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE VIEW latest_policy_snapshots AS
        WITH ranked_snapshots AS (
          SELECT
            r.to_id AS working_doc_id,
            wd.path AS working_path,
            r.from_id AS snapshot_doc_id,
            sd.path AS snapshot_path,
            sd.title AS snapshot_title,
            r.evidence_snapshot_approval_date AS snapshot_approval_date,
            r.evidence_snapshot_version AS snapshot_version,
            COALESCE(r.evidence_latest_approved, 0) AS latest_approved,
            ROW_NUMBER() OVER (
              PARTITION BY r.to_id
              ORDER BY COALESCE(r.evidence_latest_approved, 0) DESC,
                       COALESCE(r.evidence_snapshot_approval_date, '') DESC,
                       COALESCE(r.evidence_snapshot_version, '') DESC,
                       sd.path DESC
            ) AS row_number
          FROM relationships r
          LEFT JOIN documents sd ON sd.doc_id = r.from_id
          LEFT JOIN documents wd ON wd.doc_id = r.to_id
          WHERE r.relation = 'approved_snapshot_of'
        )
        SELECT
          working_doc_id,
          working_path,
          snapshot_doc_id,
          snapshot_path,
          snapshot_title,
          snapshot_approval_date,
          snapshot_version,
          latest_approved
        FROM ranked_snapshots
        WHERE row_number = 1;

        CREATE VIEW due_items AS
        WITH cutoff AS (
          SELECT value AS as_of_date FROM build_metadata WHERE key = 'as_of_date'
        )
        SELECT
          item_id,
          item_kind,
          item_key,
          title,
          status,
          owner,
          parent_doc_id,
          parent_path,
          target_date,
          review_date,
          CASE
            WHEN target_date IS NOT NULL AND substr(target_date, 1, 10) <= (SELECT as_of_date FROM cutoff) THEN 'target_date'
            WHEN review_date IS NOT NULL AND substr(review_date, 1, 10) <= (SELECT as_of_date FROM cutoff) THEN 'review_date'
            ELSE NULL
          END AS due_basis,
          CASE
            WHEN target_date IS NOT NULL AND review_date IS NOT NULL THEN MIN(substr(target_date, 1, 10), substr(review_date, 1, 10))
            WHEN target_date IS NOT NULL THEN substr(target_date, 1, 10)
            ELSE substr(review_date, 1, 10)
          END AS due_date
        FROM record_items
        WHERE (
          (target_date IS NOT NULL AND substr(target_date, 1, 10) <= (SELECT as_of_date FROM cutoff))
          OR (review_date IS NOT NULL AND substr(review_date, 1, 10) <= (SELECT as_of_date FROM cutoff))
        )
        AND lower(COALESCE(status, '')) NOT IN (
          'done', 'closed', 'complete', 'completed', 'approved', 'archived', 'resolved', 'cancelled', 'canceled'
        );

        CREATE VIEW stale_docs AS
        WITH cutoff AS (
          SELECT value AS as_of_date FROM build_metadata WHERE key = 'as_of_date'
        )
        SELECT
          doc_id,
          path,
          title,
          doc_type,
          domain,
          status,
          canonical,
          mtime,
          CAST(julianday((SELECT as_of_date FROM cutoff)) - julianday(substr(mtime, 1, 10)) AS INTEGER) AS age_days
        FROM documents
        WHERE canonical = 1
          AND extension = '.md'
          AND status IN ('active', 'draft')
          AND CAST(julianday((SELECT as_of_date FROM cutoff)) - julianday(substr(mtime, 1, 10)) AS INTEGER) >= 180;

        CREATE VIEW broken_links AS
        SELECT
          l.link_id,
          l.from_doc_id,
          d.path AS from_path,
          l.from_anchor,
          l.link_type,
          l.link_text,
          l.raw_target,
          l.to_doc_id,
          l.to_path,
          l.to_anchor
        FROM links l
        LEFT JOIN documents d ON d.doc_id = l.from_doc_id
        WHERE l.resolved = 0
          AND l.link_type IN ('markdown_link', 'repo_path_mention', 'filename_mention');

        CREATE VIEW orphan_docs AS
        SELECT
          d.doc_id,
          d.path,
          d.title,
          d.doc_type,
          d.domain,
          d.status,
          d.canonical
        FROM documents d
        WHERE NOT EXISTS (
          SELECT 1
          FROM relationships r
          WHERE (r.from_id = d.doc_id OR r.to_id = d.doc_id)
            AND r.relation <> 'contained_in_domain'
        );

        CREATE VIEW item_backlinks AS
        SELECT
          r.relationship_id,
          r.from_id,
          r.from_kind,
          r.relation,
          r.to_id AS item_id,
          r.source_type,
          r.status,
          r.confidence,
          r.evidence_json,
          i.item_kind,
          i.item_key,
          i.title,
          i.parent_path
        FROM relationships r
        JOIN record_items i ON i.item_id = r.to_id;

        CREATE VIEW merged_relationships AS
        SELECT
          relationship_id,
          from_id,
          relation,
          to_id,
          to_path,
          source_type,
          status,
          confidence,
          evidence_json
        FROM relationships
        UNION ALL
        SELECT
          'knowledge:' || knowledge_id AS relationship_id,
          from_id,
          relation,
          to_id,
          NULL AS to_path,
          source_type,
          status,
          confidence,
          COALESCE(payload_json, evidence_json) AS evidence_json
        FROM knowledge
        WHERE status = 'accepted';
        """
    )


def _build_metadata(files: list[dict[str, Any]]) -> dict[str, str]:
    latest_mtime = max((record["mtime"] for record in files), default="1970-01-01T00:00:00Z")
    return {
        "as_of_timestamp": latest_mtime,
        "as_of_date": latest_mtime[:10],
    }


def _build_alias_rows(
    aliases: dict[str, str],
    documents: list[dict[str, Any]],
    record_items: list[dict[str, Any]],
) -> list[tuple[Any, ...]]:
    if not aliases:
        return []
    documents_by_id = {record["doc_id"]: record for record in documents}
    documents_by_path = {record["path"]: record for record in documents}
    items_by_id = {record["item_id"]: record for record in record_items}
    rows: list[tuple[Any, ...]] = []
    for alias, target in sorted(aliases.items()):
        target_kind: str | None = None
        target_id: str | None = None
        target_path: str | None = None
        resolved = False
        if target.startswith("doc:"):
            target_kind = "document"
            target_id = target
            target_path = documents_by_id.get(target, {}).get("path")
            resolved = target in documents_by_id
        elif target.startswith("item:"):
            target_kind = "item"
            target_id = target
            target_path = items_by_id.get(target, {}).get("parent_path")
            resolved = target in items_by_id
        else:
            target_path = target
            doc = documents_by_path.get(target)
            if doc is not None:
                target_kind = "document"
                target_id = doc["doc_id"]
                resolved = True
        rows.append((alias, target, target_kind, target_id, target_path, _bool_to_int(resolved)))
    return rows


def _count_objects(connection: sqlite3.Connection, names: tuple[str, ...]) -> dict[str, int]:
    return {name: _scalar(connection, f"SELECT COUNT(*) FROM {name}") for name in names}


def _metadata_value(connection: sqlite3.Connection, key: str) -> str:
    return str(
        connection.execute("SELECT value FROM build_metadata WHERE key = ?", (key,)).fetchone()[0]
    )


def _scalar(connection: sqlite3.Connection, sql: str, parameters: tuple[Any, ...] = ()) -> int:
    row = connection.execute(sql, parameters).fetchone()
    return int(row[0]) if row is not None and row[0] is not None else 0


def _bool_to_int(value: Any) -> int:
    return 1 if bool(value) else 0


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _flatten_text(value: Any) -> str:
    parts: list[str] = []

    def walk(node: Any) -> None:
        if node is None:
            return
        if isinstance(node, dict):
            for key in sorted(node):
                parts.append(str(key))
                walk(node[key])
            return
        if isinstance(node, (list, tuple, set)):
            for item in node:
                walk(item)
            return
        parts.append(str(node))

    walk(value)
    return " ".join(part for part in parts if part).strip()


def _evidence(record: dict[str, Any]) -> dict[str, Any]:
    evidence = record.get("evidence_json") or {}
    return evidence if isinstance(evidence, dict) else {}


def _evidence_latest_approved(record: dict[str, Any]) -> int | None:
    evidence = _evidence(record)
    if "latest_approved" not in evidence:
        return None
    return _bool_to_int(evidence.get("latest_approved"))


def _evidence_snapshot_version(record: dict[str, Any]) -> str | None:
    evidence = _evidence(record)
    value = evidence.get("snapshot_version")
    return str(value) if value is not None else None


def _evidence_snapshot_approval_date(record: dict[str, Any]) -> str | None:
    evidence = _evidence(record)
    value = evidence.get("snapshot_approval_date")
    return str(value) if value is not None else None
