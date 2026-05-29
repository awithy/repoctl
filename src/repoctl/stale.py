"""Staleness and hygiene checks for repoctl."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from repoctl.query import connect_catalog, get_stale_status, metadata_map

DEFAULT_WORKING_DOC_DAYS = 14
DEFAULT_CANONICAL_DOC_DAYS = 180
DEFAULT_ORPHAN_MIN_WORDS = 75


class StaleError(RuntimeError):
    """Raised when staleness checks cannot be completed."""


def analyze_staleness(
    repo_root: str | Path,
    *,
    working_days: int = DEFAULT_WORKING_DOC_DAYS,
    canonical_days: int = DEFAULT_CANONICAL_DOC_DAYS,
    orphan_min_words: int = DEFAULT_ORPHAN_MIN_WORDS,
) -> dict[str, Any]:
    """Return deterministic stale-index and stale-document findings."""
    if working_days < 0:
        raise StaleError("working_days must be >= 0")
    if canonical_days < 0:
        raise StaleError("canonical_days must be >= 0")
    if orphan_min_words < 0:
        raise StaleError("orphan_min_words must be >= 0")

    connection = connect_catalog(repo_root)
    try:
        stale = get_stale_status(repo_root, connection)
        metadata = metadata_map(connection)
        as_of_date = metadata.get("as_of_date")
        if not as_of_date:
            raise StaleError("build metadata is missing as_of_date")
        return {
            "as_of_date": as_of_date,
            "thresholds": {
                "working_days": working_days,
                "canonical_days": canonical_days,
                "orphan_min_words": orphan_min_words,
            },
            "stale": stale.to_dict(),
            "stale_documents": _collect_stale_documents(connection, as_of_date, canonical_days=canonical_days),
            "working_documents": _collect_old_working_documents(connection, as_of_date, working_days=working_days),
            "likely_orphans": _collect_likely_orphans(connection, orphan_min_words=orphan_min_words),
        }
    finally:
        connection.close()



def render_stale_results(payload: dict[str, Any]) -> str:
    """Render human-readable stale findings."""
    stale = payload["stale"]
    thresholds = payload["thresholds"]
    lines = [
        "Stale index and document review",
        f"- Indexed as of: {payload['as_of_date']}",
        f"- Index stale: {'yes' if stale['is_stale'] else 'no'}",
        f"- Working-doc threshold: {thresholds['working_days']} days",
        f"- Canonical-doc threshold: {thresholds['canonical_days']} days",
    ]
    if stale.get("latest_repo_path"):
        lines.append(
            f"- Latest repo change: {stale['latest_repo_timestamp']} ({stale['latest_repo_path']})"
        )

    stale_documents = payload["stale_documents"]
    working_documents = payload["working_documents"]
    likely_orphans = payload["likely_orphans"]
    overdue_items = payload.get("overdue_items", [])
    overdue_count = int(payload.get("overdue_count", len(overdue_items)))

    lines.extend(
        [
            "",
            f"- Overdue items: {overdue_count}",
            f"- Stale canonical docs: {len(stale_documents)}",
            f"- Old working docs: {len(working_documents)}",
            f"- Likely orphan docs: {len(likely_orphans)}",
        ]
    )

    if not overdue_items and not stale_documents and not working_documents and not likely_orphans and not stale["is_stale"]:
        lines.append("")
        lines.append("No stale-index or stale-document findings.")
        return "\n".join(lines)

    if overdue_items:
        lines.append("")
        lines.append("Overdue items")
        for entry in overdue_items[:20]:
            title = f" — {entry['title']}" if entry.get("title") else ""
            lines.append(
                f"- {entry['item_key']} ({entry['item_kind']}, {entry.get('status') or 'unknown'}) due {entry['due_date']} via {entry['due_basis']}{title}"
            )
        if len(overdue_items) > 20:
            lines.append(f"- … {len(overdue_items) - 20} more")

    if stale_documents:
        lines.append("")
        lines.append("Canonical docs older than threshold")
        for entry in stale_documents[:20]:
            title = f" — {entry['title']}" if entry.get("title") else ""
            lines.append(f"- {entry['path']} ({entry['age_days']} days old){title}")
        if len(stale_documents) > 20:
            lines.append(f"- … {len(stale_documents) - 20} more")

    if working_documents:
        lines.append("")
        lines.append("Working docs older than threshold")
        for entry in working_documents[:20]:
            title = f" — {entry['title']}" if entry.get("title") else ""
            lines.append(f"- {entry['path']} ({entry['age_days']} days old){title}")
        if len(working_documents) > 20:
            lines.append(f"- … {len(working_documents) - 20} more")

    if likely_orphans:
        lines.append("")
        lines.append("Likely orphan docs")
        for entry in likely_orphans[:20]:
            title = f" — {entry['title']}" if entry.get("title") else ""
            lines.append(
                f"- {entry['path']} ({entry['doc_type']}, {entry['word_count']} words){title}"
            )
        if len(likely_orphans) > 20:
            lines.append(f"- … {len(likely_orphans) - 20} more")

    return "\n".join(lines)



def render_stale_index_report(payload: dict[str, Any]) -> str:
    """Render the required stale-index markdown report."""
    stale = payload["stale"]
    thresholds = payload["thresholds"]
    stale_documents = payload["stale_documents"]
    working_documents = payload["working_documents"]
    likely_orphans = payload["likely_orphans"]

    lines = [
        "# Stale index report",
        "",
        "Generated by `repoctl index doctor`.",
        "",
        f"- Indexed as of: {payload['as_of_date']}",
        f"- Build timestamp: {stale['build_timestamp']}",
        f"- Index stale: {'yes' if stale['is_stale'] else 'no'}",
        f"- Latest repo change: {stale['latest_repo_timestamp']}",
        f"- Latest repo path: `{stale['latest_repo_path'] or '(none)'}`",
        f"- Canonical stale-doc threshold: {thresholds['canonical_days']} days",
        f"- Working-doc threshold: {thresholds['working_days']} days",
        f"- Stale canonical docs: {len(stale_documents)}",
        f"- Old working docs: {len(working_documents)}",
        f"- Likely orphan docs: {len(likely_orphans)}",
        "",
    ]
    if not stale["is_stale"] and not stale_documents and not working_documents:
        lines.append("No stale-index findings detected.")
        lines.append("")
    else:
        if stale["is_stale"]:
            lines.append("## Index freshness")
            lines.append("")
            lines.append(
                "- The generated catalog appears older than the latest tracked repo change. Re-run `repoctl index build`."
            )
            lines.append("")
        if stale_documents:
            lines.append("## Canonical docs older than threshold")
            lines.append("")
            for entry in stale_documents:
                title = f" — {entry['title']}" if entry.get("title") else ""
                lines.append(
                    f"- `{entry['path']}` ({entry['doc_type']}, {entry['status']}, {entry['age_days']} days old){title}"
                )
            lines.append("")
        if working_documents:
            lines.append("## Working docs older than threshold")
            lines.append("")
            for entry in working_documents:
                title = f" — {entry['title']}" if entry.get("title") else ""
                lines.append(f"- `{entry['path']}` ({entry['age_days']} days old){title}")
            lines.append("")
    if likely_orphans:
        lines.append("## Likely orphan docs")
        lines.append("")
        lines.append(
            "These are substantive Markdown docs with no inbound or outbound relationships beyond their domain edge."
        )
        lines.append("")
        for entry in likely_orphans:
            title = f" — {entry['title']}" if entry.get("title") else ""
            lines.append(
                f"- `{entry['path']}` ({entry['doc_type']}, {entry['word_count']} words){title}"
            )
        lines.append("")
    return "\n".join(lines)



def _collect_stale_documents(connection, as_of_date: str, *, canonical_days: int) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT doc_id, path, title, doc_type, domain, status, canonical, mtime
        FROM documents
        WHERE canonical = 1
          AND extension = '.md'
          AND status IN ('active', 'draft')
        ORDER BY path
        """
    ).fetchall()
    entries: list[dict[str, Any]] = []
    for row in rows:
        age_days = _age_days(as_of_date, str(row["mtime"])[:10])
        if age_days < canonical_days:
            continue
        entries.append(
            {
                "doc_id": row["doc_id"],
                "path": row["path"],
                "title": row["title"],
                "doc_type": row["doc_type"],
                "domain": row["domain"],
                "status": row["status"],
                "canonical": bool(row["canonical"]),
                "mtime": row["mtime"],
                "age_days": age_days,
            }
        )
    return sorted(entries, key=lambda entry: (-entry["age_days"], entry["path"]))



def _collect_old_working_documents(connection, as_of_date: str, *, working_days: int) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT doc_id, path, title, doc_type, domain, status, canonical, mtime, word_count
        FROM documents
        WHERE path LIKE 'working/%'
          AND status IN ('active', 'draft', 'unknown')
        ORDER BY path
        """
    ).fetchall()
    entries: list[dict[str, Any]] = []
    for row in rows:
        age_days = _age_days(as_of_date, str(row["mtime"])[:10])
        if age_days < working_days:
            continue
        entries.append(
            {
                "doc_id": row["doc_id"],
                "path": row["path"],
                "title": row["title"],
                "doc_type": row["doc_type"],
                "domain": row["domain"],
                "status": row["status"],
                "canonical": bool(row["canonical"]),
                "mtime": row["mtime"],
                "word_count": row["word_count"],
                "age_days": age_days,
            }
        )
    return sorted(entries, key=lambda entry: (-entry["age_days"], entry["path"]))



def _collect_likely_orphans(connection, *, orphan_min_words: int) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT
          d.doc_id,
          d.path,
          d.title,
          d.doc_type,
          d.domain,
          d.status,
          d.canonical,
          d.word_count,
          d.heading_count
        FROM orphan_docs o
        JOIN documents d ON d.doc_id = o.doc_id
        WHERE d.extension = '.md'
          AND COALESCE(d.word_count, 0) >= ?
          AND d.path NOT LIKE '%/README.md'
          AND d.path <> 'README.md'
          AND d.domain NOT IN ('repo')
          AND d.doc_type NOT IN ('raw_evidence', 'audit_material', 'report', 'template')
        ORDER BY d.canonical DESC, COALESCE(d.word_count, 0) DESC, d.path
        """,
        (orphan_min_words,),
    ).fetchall()
    return [
        {
            "doc_id": row["doc_id"],
            "path": row["path"],
            "title": row["title"],
            "doc_type": row["doc_type"],
            "domain": row["domain"],
            "status": row["status"],
            "canonical": bool(row["canonical"]),
            "word_count": int(row["word_count"] or 0),
            "heading_count": int(row["heading_count"] or 0),
        }
        for row in rows
    ]



def _age_days(as_of_date: str, mtime_date: str) -> int:
    return (date.fromisoformat(as_of_date) - date.fromisoformat(mtime_date)).days
