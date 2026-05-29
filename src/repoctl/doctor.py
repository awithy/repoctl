"""Diagnostics, due-date queries, and report helpers for repoctl."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable

from repoctl.query import connect_catalog, get_stale_status, load_stats, metadata_map
from repoctl.stale import analyze_staleness, render_stale_index_report
from repoctl.storage import report_path, write_text

_ACTIVE_LIKE_STATUSES = {
    "",
    "active",
    "approved",
    "draft",
    "in_progress",
    "in progress",
    "open",
    "planned",
    "pending",
}
_CLOSED_STATUSES = {
    "archived",
    "cancelled",
    "canceled",
    "closed",
    "complete",
    "completed",
    "done",
    "resolved",
}
_DUE_ELIGIBLE_KINDS = {
    "corrective_action",
    "exception",
    "management_review",
    "policy_register_row",
    "remediation",
    "tracker_item",
}


class DoctorError(RuntimeError):
    """Raised when diagnostics or due checks cannot be completed."""



def run_doctor(
    repo_root: str | Path,
    *,
    parse_errors: Iterable[str] | None = None,
    write_reports: bool = True,
) -> dict[str, Any]:
    """Run deterministic repo diagnostics and optionally refresh report files."""
    parse_error_list = sorted(str(entry) for entry in (parse_errors or ()))
    root = Path(repo_root).resolve()
    connection = connect_catalog(root)
    try:
        stale_payload = analyze_staleness(root)
        stale = get_stale_status(root, connection)
        metadata = metadata_map(connection)
        stats = _safe_load_stats(root)

        broken_links_count = _extract_nested_int(stats, "relationships", "unresolved_internal_references")
        orphan_docs_total = _count_view(connection, "orphan_docs")
        alias_collisions = _collect_alias_collisions(connection)
        duplicate_titles = _collect_duplicate_titles(connection)
        duplicate_item_keys = _collect_duplicate_item_keys(connection)
        overdue_due = due_records(root, connection=connection, within_days=0, overdue_only=True, limit=500)

        reports = {
            "parse_errors": report_path(root, "parse-errors.md"),
            "broken_links": report_path(root, "broken-links.md"),
            "ambiguous_classification": report_path(root, "ambiguous-classification.md"),
            "orphan_docs": report_path(root, "orphan-docs.md"),
            "stale_index": report_path(root, "stale-index.md"),
            "unresolved_item_ids": report_path(root, "unresolved-item-ids.md"),
            "policy_register_mismatches": report_path(root, "policy-register-mismatches.md"),
        }

        if write_reports:
            write_text(reports["parse_errors"], render_parse_errors_report(parse_error_list))
            _write_or_preserve_broken_links_report(connection, reports["broken_links"])
            _write_or_preserve_count_report(
                reports["ambiguous_classification"],
                heading="Ambiguous classification report",
                generated_by="repoctl index doctor",
                summary_key="Ambiguity entries",
                count=_extract_nested_int(stats, "documents", "ambiguous_documents"),
                empty_message="No ambiguous classification conflicts detected.",
            )
            write_text(reports["orphan_docs"], render_orphan_docs_report(stale_payload, orphan_docs_total=orphan_docs_total))
            write_text(reports["stale_index"], render_stale_index_report(stale_payload))
            _write_or_preserve_count_report(
                reports["unresolved_item_ids"],
                heading="Unresolved internal semantic ID report",
                generated_by="repoctl index doctor",
                summary_key="Unresolved internal semantic IDs",
                count=_extract_nested_int(stats, "relationships", "unresolved_item_ids"),
                empty_message="No unresolved internal semantic IDs detected.",
            )
            _write_or_preserve_count_report(
                reports["policy_register_mismatches"],
                heading="Policy register mismatch report",
                generated_by="repoctl index doctor",
                summary_key="Mismatches",
                count=_extract_nested_int(stats, "items", "policy_mismatches"),
                empty_message="No policy register mismatches detected.",
            )

        payload = {
            "as_of_date": metadata.get("as_of_date"),
            "stale": stale.to_dict(),
            "counts": {
                "parse_errors": len(parse_error_list),
                "broken_links": broken_links_count,
                "ambiguous_classification": _extract_nested_int(stats, "documents", "ambiguous_documents"),
                "orphan_docs": len(stale_payload["likely_orphans"]),
                "orphan_docs_total": orphan_docs_total,
                "stale_canonical_docs": len(stale_payload["stale_documents"]),
                "old_working_docs": len(stale_payload["working_documents"]),
                "unresolved_item_ids": _extract_nested_int(stats, "relationships", "unresolved_item_ids"),
                "policy_register_mismatches": _extract_nested_int(stats, "items", "policy_mismatches"),
                "alias_collisions": len(alias_collisions),
                "duplicate_title_candidates": len(duplicate_titles),
                "duplicate_item_keys": len(duplicate_item_keys),
                "overdue_items": overdue_due["count"],
            },
            "alias_collisions": alias_collisions,
            "duplicate_titles": duplicate_titles,
            "duplicate_item_keys": duplicate_item_keys,
            "overdue_items": overdue_due["items"],
            "reports": {key: value.as_posix() for key, value in reports.items()},
            "stale_analysis": stale_payload,
        }
        payload["healthy"] = _doctor_is_healthy(payload)
        return payload
    finally:
        connection.close()



def render_doctor_results(payload: dict[str, Any]) -> str:
    """Render a concise human-readable doctor summary."""
    stale = payload["stale"]
    counts = payload["counts"]
    lines = [
        "Index doctor",
        f"- Indexed as of: {payload.get('as_of_date') or 'unknown'}",
        f"- Healthy: {'yes' if payload['healthy'] else 'no'}",
        f"- Stale index: {'yes' if stale['is_stale'] else 'no'}",
        f"- Broken links: {counts['broken_links']}",
        f"- Unresolved item IDs: {counts['unresolved_item_ids']}",
        f"- Policy mismatches: {counts['policy_register_mismatches']}",
        f"- Likely orphan docs: {counts['orphan_docs']} substantive / {counts['orphan_docs_total']} total",
        f"- Old working docs: {counts['old_working_docs']}",
        f"- Stale canonical docs: {counts['stale_canonical_docs']}",
        f"- Overdue items: {counts['overdue_items']}",
        f"- Alias collisions: {counts['alias_collisions']}",
        f"- Duplicate titles: {counts['duplicate_title_candidates']}",
        f"- Duplicate item keys: {counts['duplicate_item_keys']}",
    ]
    if stale.get("latest_repo_path"):
        lines.append(
            f"- Latest repo change: {stale['latest_repo_timestamp']} ({stale['latest_repo_path']})"
        )
    if payload["healthy"]:
        lines.append("")
        lines.append("No actionable doctor findings.")
    else:
        if payload["overdue_items"]:
            lines.append("")
            lines.append("Overdue items")
            for entry in payload["overdue_items"][:10]:
                lines.append(
                    f"- {entry['item_key']} ({entry['item_kind']}, {entry.get('status') or 'unknown'}) due {entry['due_date']} — {entry['parent_path']}"
                )
            if len(payload["overdue_items"]) > 10:
                lines.append(f"- … {len(payload['overdue_items']) - 10} more")
        if payload["duplicate_titles"]:
            lines.append("")
            lines.append("Duplicate unique-title candidates")
            for entry in payload["duplicate_titles"][:10]:
                lines.append(f"- {entry['title']}: {', '.join(entry['paths'])}")
            if len(payload["duplicate_titles"]) > 10:
                lines.append(f"- … {len(payload['duplicate_titles']) - 10} more")
        if payload["alias_collisions"]:
            lines.append("")
            lines.append("Alias collisions")
            for entry in payload["alias_collisions"][:10]:
                lines.append(f"- {entry['alias']}: {', '.join(entry['targets'])}")
            if len(payload["alias_collisions"]) > 10:
                lines.append(f"- … {len(payload['alias_collisions']) - 10} more")
    lines.append("")
    lines.append("Reports")
    for key in sorted(payload["reports"]):
        lines.append(f"- {key}: {payload['reports'][key]}")
    return "\n".join(lines)



def due_records(
    repo_root: str | Path,
    *,
    within_days: int = 30,
    overdue_only: bool = False,
    kind: str | None = None,
    owner: str | None = None,
    status: str | None = None,
    limit: int = 50,
    connection=None,
) -> dict[str, Any]:
    """Return deterministic due and soon-due items from structured repo sources."""
    if within_days < 0:
        raise DoctorError("within_days must be >= 0")
    if limit < 1:
        raise DoctorError("limit must be >= 1")

    owns_connection = connection is None
    if connection is None:
        connection = connect_catalog(repo_root)
    try:
        stale = get_stale_status(repo_root, connection)
        metadata = metadata_map(connection)
        as_of_date = metadata.get("as_of_date")
        if not as_of_date:
            raise DoctorError("build metadata is missing as_of_date")
        as_of = date.fromisoformat(as_of_date)
        due_cutoff = as_of + timedelta(days=within_days)

        rows = connection.execute(
            """
            SELECT item_id, item_kind, item_key, title, status, owner, parent_doc_id, parent_path, target_date, review_date
            FROM record_items
            WHERE item_kind IN ('corrective_action', 'exception', 'management_review', 'policy_register_row', 'remediation', 'tracker_item')
            ORDER BY item_kind, item_key, item_id
            """
        ).fetchall()
        entries: list[dict[str, Any]] = []
        kind_filter = _normalize_token(kind)
        owner_filter = _normalize_token(owner)
        status_filter = _normalize_token(status)
        for row in rows:
            item = {key: row[key] for key in row.keys()}
            if kind_filter is not None and _normalize_token(item.get("item_kind")) != kind_filter:
                continue
            if owner_filter is not None and owner_filter not in _normalize_token(item.get("owner") or ""):
                continue
            if status_filter is not None and _normalize_token(item.get("status")) != status_filter:
                continue
            if not _is_due_eligible(item):
                continue
            due = _item_due_details(item)
            if due is None:
                continue
            due_date = date.fromisoformat(due["due_date"])
            if overdue_only:
                if due_date >= as_of:
                    continue
                state = "overdue"
            else:
                if due_date < as_of:
                    state = "overdue"
                elif due_date == as_of:
                    state = "due_today"
                elif due_date <= due_cutoff:
                    state = "due_soon"
                else:
                    continue
            entries.append(
                {
                    **item,
                    **due,
                    "days_until_due": (due_date - as_of).days,
                    "state": state,
                }
            )

        ordered = sorted(
            entries,
            key=lambda entry: (
                _due_state_rank(entry["state"]),
                entry["due_date"],
                entry["item_kind"],
                entry["item_key"],
                entry["item_id"],
            ),
        )
        limited = ordered[:limit]
        return {
            "as_of_date": as_of_date,
            "within_days": within_days,
            "overdue_only": overdue_only,
            "filters": {
                "kind": kind,
                "owner": owner,
                "status": status,
                "limit": limit,
            },
            "count": len(limited),
            "total_matches": len(ordered),
            "overdue_count": sum(1 for entry in ordered if entry["state"] == "overdue"),
            "due_today_count": sum(1 for entry in ordered if entry["state"] == "due_today"),
            "due_soon_count": sum(1 for entry in ordered if entry["state"] == "due_soon"),
            "items": limited,
            "stale": stale.to_dict(),
        }
    finally:
        if owns_connection:
            connection.close()



def render_due_results(payload: dict[str, Any]) -> str:
    """Render a human-readable due/soon summary."""
    stale = payload["stale"]
    lines = [
        "Due items",
        f"- Indexed as of: {payload['as_of_date']}",
        f"- Overdue: {payload['overdue_count']}",
        f"- Due today: {payload['due_today_count']}",
        f"- Due soon: {payload['due_soon_count']}",
        f"- Returned: {payload['count']} of {payload['total_matches']}",
    ]
    if payload["overdue_only"]:
        lines.append("- Mode: overdue only")
    else:
        lines.append(f"- Window: next {payload['within_days']} days")
    if stale["is_stale"]:
        lines.append(
            f"WARNING: index is stale (build {stale['build_timestamp']}; latest repo change {stale['latest_repo_timestamp']})"
        )
    if not payload["items"]:
        lines.append("")
        lines.append("No due items in scope.")
        return "\n".join(lines)
    lines.append("")
    for entry in payload["items"]:
        title = f" — {entry['title']}" if entry.get("title") else ""
        lines.append(
            f"- [{entry['state']}] {entry['item_key']} ({entry['item_kind']}, {entry.get('status') or 'unknown'}) due {entry['due_date']} via {entry['due_basis']}{title} — {entry['parent_path']}"
        )
    return "\n".join(lines)



def render_parse_errors_report(parse_errors: list[str]) -> str:
    """Render the required parse-errors markdown report."""
    lines = [
        "# Parse errors report",
        "",
        "Generated by `repoctl index doctor`.",
        "",
        f"- Parse errors: {len(parse_errors)}",
        "",
    ]
    if not parse_errors:
        lines.append("No parse errors detected.")
        lines.append("")
        lines.append(
            "Note: the v1 Markdown parser is fail-fast; a hard parse failure will usually stop `repoctl index build` before this report is written."
        )
        lines.append("")
        return "\n".join(lines)
    for entry in parse_errors:
        lines.append(f"- {entry}")
    lines.append("")
    return "\n".join(lines)



def render_orphan_docs_report(payload: dict[str, Any], *, orphan_docs_total: int) -> str:
    """Render the required orphan-docs markdown report."""
    likely_orphans = payload["likely_orphans"]
    lines = [
        "# Orphan docs report",
        "",
        "Generated by `repoctl index doctor`.",
        "",
        f"- Total orphan docs in catalog view: {orphan_docs_total}",
        f"- Likely orphan docs after substantive Markdown filtering: {len(likely_orphans)}",
        f"- Minimum word-count threshold: {payload['thresholds']['orphan_min_words']}",
        "",
    ]
    if not likely_orphans:
        lines.append("No likely orphan docs detected.")
        lines.append("")
        return "\n".join(lines)
    lines.append(
        "These entries are substantive Markdown documents with no inbound or outbound relationships beyond the domain edge."
    )
    lines.append("")
    for entry in likely_orphans:
        title = f" — {entry['title']}" if entry.get("title") else ""
        lines.append(
            f"- `{entry['path']}` ({entry['doc_type']}, {entry['status']}, {entry['word_count']} words){title}"
        )
    lines.append("")
    return "\n".join(lines)



def _doctor_is_healthy(payload: dict[str, Any]) -> bool:
    counts = payload["counts"]
    if payload["stale"]["is_stale"]:
        return False
    return all(
        counts[key] == 0
        for key in (
            "parse_errors",
            "broken_links",
            "ambiguous_classification",
            "orphan_docs",
            "stale_canonical_docs",
            "old_working_docs",
            "unresolved_item_ids",
            "policy_register_mismatches",
            "alias_collisions",
            "duplicate_title_candidates",
            "duplicate_item_keys",
            "overdue_items",
        )
    )



def _collect_alias_collisions(connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT lower(alias) AS alias_key, COUNT(*) AS alias_count
        FROM aliases
        GROUP BY lower(alias)
        HAVING COUNT(*) > 1
        ORDER BY lower(alias)
        """
    ).fetchall()
    collisions: list[dict[str, Any]] = []
    for row in rows:
        targets = connection.execute(
            """
            SELECT COALESCE(target_id, target_path, target, '') AS resolved_target
            FROM aliases
            WHERE lower(alias) = ?
            ORDER BY resolved_target
            """,
            (row["alias_key"],),
        ).fetchall()
        collisions.append(
            {
                "alias": row["alias_key"],
                "count": int(row["alias_count"]),
                "targets": [str(target["resolved_target"]) for target in targets],
            }
        )
    return collisions



def _collect_duplicate_titles(connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT lower(trim(title)) AS normalized_title, COUNT(*) AS title_count
        FROM documents
        WHERE canonical = 1
          AND title IS NOT NULL
          AND trim(title) <> ''
          AND doc_type NOT IN ('policy_snapshot', 'policy_working')
        GROUP BY lower(trim(title))
        HAVING COUNT(*) > 1
        ORDER BY lower(trim(title))
        """
    ).fetchall()
    duplicates: list[dict[str, Any]] = []
    for row in rows:
        title_rows = connection.execute(
            """
            SELECT path
            FROM documents
            WHERE lower(trim(title)) = ?
              AND canonical = 1
              AND doc_type NOT IN ('policy_snapshot', 'policy_working')
            ORDER BY path
            """,
            (row["normalized_title"],),
        ).fetchall()
        duplicates.append(
            {
                "title": row["normalized_title"],
                "count": int(row["title_count"]),
                "paths": [str(item["path"]) for item in title_rows],
            }
        )
    return duplicates



def _collect_duplicate_item_keys(connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT item_key, COUNT(*) AS item_count
        FROM record_items
        GROUP BY item_key
        HAVING COUNT(*) > 1
        ORDER BY item_key
        """
    ).fetchall()
    duplicates: list[dict[str, Any]] = []
    for row in rows:
        item_rows = connection.execute(
            """
            SELECT item_kind, parent_path, COALESCE(status, '') AS status
            FROM record_items
            WHERE item_key = ?
            ORDER BY item_kind, parent_path
            """,
            (row["item_key"],),
        ).fetchall()
        duplicates.append(
            {
                "item_key": row["item_key"],
                "count": int(row["item_count"]),
                "references": [
                    f"{item['item_kind']}:{item['parent_path']}:{item['status'] or 'unknown'}"
                    for item in item_rows
                ],
            }
        )
    return duplicates



def _item_due_details(item: dict[str, Any]) -> dict[str, str] | None:
    item_kind = str(item.get("item_kind") or "")
    if item_kind not in _DUE_ELIGIBLE_KINDS:
        return None
    target_date = _iso_date(item.get("target_date"))
    review_date = _iso_date(item.get("review_date"))
    if item_kind == "policy_register_row":
        if review_date is None:
            return None
        return {"due_basis": "review_date", "due_date": review_date}
    if item_kind == "management_review":
        if review_date is None:
            return None
        return {"due_basis": "review_date", "due_date": review_date}
    if item_kind in {"remediation", "tracker_item", "corrective_action"}:
        if target_date is None:
            return None
        return {"due_basis": "target_date", "due_date": target_date}
    if item_kind == "exception":
        if target_date and review_date:
            if review_date <= target_date:
                return {"due_basis": "review_date", "due_date": review_date}
            return {"due_basis": "target_date", "due_date": target_date}
        if review_date:
            return {"due_basis": "review_date", "due_date": review_date}
        if target_date:
            return {"due_basis": "target_date", "due_date": target_date}
    return None



def _is_due_eligible(item: dict[str, Any]) -> bool:
    status = _normalize_token(item.get("status")) or ""
    item_kind = str(item.get("item_kind") or "")
    if status in _CLOSED_STATUSES:
        return False
    if item_kind == "policy_register_row":
        return status in _ACTIVE_LIKE_STATUSES
    if item_kind == "management_review":
        return True
    if item_kind == "exception":
        return status not in _CLOSED_STATUSES
    return status in _ACTIVE_LIKE_STATUSES or status not in _CLOSED_STATUSES



def _due_state_rank(state: str) -> int:
    return {"overdue": 0, "due_today": 1, "due_soon": 2}.get(state, 9)



def _iso_date(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:10]



def _normalize_token(value: Any) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip().lower()
    return normalized or None



def _safe_load_stats(repo_root: Path) -> dict[str, Any]:
    try:
        return load_stats(repo_root)
    except Exception:
        return {}



def _extract_nested_int(payload: dict[str, Any], *keys: str) -> int:
    current: Any = payload
    for key in keys:
        if not isinstance(current, dict) or key not in current:
            return 0
        current = current[key]
    try:
        return int(current)
    except (TypeError, ValueError):
        return 0



def _count_view(connection, view_name: str) -> int:
    return int(connection.execute(f"SELECT COUNT(*) FROM {view_name}").fetchone()[0])



def _write_or_preserve_broken_links_report(connection, path: Path) -> None:
    if path.exists():
        return
    rows = connection.execute(
        """
        SELECT from_path, from_anchor, link_type, link_text, raw_target, to_path
        FROM broken_links
        ORDER BY from_path, from_anchor, link_type, raw_target
        """
    ).fetchall()
    lines = [
        "# Broken internal reference report",
        "",
        "Generated by `repoctl index doctor`.",
        "",
        f"- Broken references: {len(rows)}",
        "",
    ]
    if not rows:
        lines.append("No broken internal references detected.")
        lines.append("")
    else:
        current_path: str | None = None
        for row in rows:
            if row["from_path"] != current_path:
                current_path = str(row["from_path"])
                lines.append(f"## `{current_path}`")
                lines.append("")
            lines.append(f"- Type: `{row['link_type']}`")
            if row["from_anchor"]:
                lines.append(f"- From anchor: `#{row['from_anchor']}`")
            if row["link_text"]:
                lines.append(f"- Link text: `{row['link_text']}`")
            lines.append(f"- Target: `{row['raw_target']}`")
            if row["to_path"]:
                lines.append(f"- Candidate path: `{row['to_path']}`")
            lines.append("")
    write_text(path, "\n".join(lines))



def _write_or_preserve_count_report(
    path: Path,
    *,
    heading: str,
    generated_by: str,
    summary_key: str,
    count: int,
    empty_message: str,
) -> None:
    if path.exists():
        return
    lines = [
        f"# {heading}",
        "",
        f"Generated by `{generated_by}`.",
        "",
        f"- {summary_key}: {count}",
        "",
    ]
    if count == 0:
        lines.append(empty_message)
        lines.append("")
    else:
        lines.append("Detailed per-record output is produced during `repoctl index build`.")
        lines.append("")
    write_text(path, "\n".join(lines))
