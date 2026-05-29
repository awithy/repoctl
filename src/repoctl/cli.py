"""Command-line entry point for repoctl."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from repoctl import __version__
from repoctl.catalog import CatalogError, build_catalog
from repoctl.chunker import build_chunks
from repoctl.classifier import ClassificationError, classify_documents, render_ambiguity_report
from repoctl.config import ConfigError, load_repo_config
from repoctl.doctor import DoctorError, due_records, render_doctor_results, render_due_results, run_doctor
from repoctl.enrich import EnrichError, render_enrichment_results, suggest_enrichment
from repoctl.extractors import ExtractorError, extract_record_items
from repoctl.knowledge import (
    KnowledgeConflictError,
    KnowledgeError,
    KnowledgeNotFoundError,
    add_curated_knowledge,
    accept_knowledge,
    list_knowledge,
    reject_knowledge,
    render_knowledge_list,
    render_knowledge_mutation,
    review_knowledge,
)
from repoctl.linker import (
    LinkerError,
    render_broken_links_report,
    render_unresolved_item_ids_report,
    resolve_links_and_relationships,
)
from repoctl.markdown import MarkdownParseError, parse_markdown_corpus
from repoctl.query import (
    AmbiguousTargetError,
    IndexNotBuiltError,
    QueryError,
    TargetNotFoundError,
    backlinks_to_target,
    connect_catalog,
    find_targets,
    get_index_stats,
    list_records,
    related_targets,
    render_backlinks_results,
    render_find_results,
    render_index_stats,
    render_list_results,
    render_related_results,
    render_search_results,
    render_show_target,
    resolve_target,
    search_index,
    show_target,
)
from repoctl.scanner import scan_repository
from repoctl.stale import StaleError, analyze_staleness, render_stale_results
from repoctl.storage import generated_path, report_path, write_json, write_jsonl, write_text
from repoctl.util import ensure_runtime_directories

try:
    import typer
except ModuleNotFoundError:  # pragma: no cover - local fallback when deps are not installed
    typer = None


def _version_text() -> str:
    return f"repoctl {__version__}"


def _template_index_root() -> Path:
    """Return the index scaffold template directory."""
    source_template = Path(__file__).resolve().parents[2] / "templates" / "index"
    if source_template.exists():
        return source_template
    return Path(__file__).resolve().parent / "_templates" / "index"


def _run_init(*, force: bool = False, dry_run: bool = False) -> dict[str, Any]:
    """Create the tracked index scaffold in the current repository."""
    repo_root = Path.cwd()
    template_root = _template_index_root()
    if not template_root.exists():
        raise ConfigError(f"repoctl template directory not found: {template_root}")

    records: list[dict[str, str]] = []
    for template_file in sorted(path for path in template_root.rglob("*") if path.is_file()):
        relative_path = template_file.relative_to(template_root)
        destination = repo_root / "index" / relative_path
        exists = destination.exists()
        if exists and not force:
            action = "skip"
        elif exists and force:
            action = "overwrite"
        else:
            action = "create"

        if not dry_run and action != "skip":
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(template_file.read_bytes())

        records.append(
            {
                "action": action,
                "path": destination.relative_to(repo_root).as_posix(),
            }
        )

    counts = {
        "create": sum(1 for record in records if record["action"] == "create"),
        "overwrite": sum(1 for record in records if record["action"] == "overwrite"),
        "skip": sum(1 for record in records if record["action"] == "skip"),
    }
    return {
        "dry_run": dry_run,
        "force": force,
        "template_root": template_root.as_posix(),
        "index_root": (repo_root / "index").as_posix(),
        "counts": counts,
        "files": records,
    }


def _render_init_summary(payload: dict[str, Any]) -> str:
    verb = "Would initialize" if payload["dry_run"] else "Initialized"
    lines = [
        f"{verb} repoctl scaffold at {payload['index_root']}",
        (
            "Files: "
            f"create={payload['counts']['create']}, "
            f"overwrite={payload['counts']['overwrite']}, "
            f"skip={payload['counts']['skip']}"
        ),
    ]
    for record in payload["files"]:
        lines.append(f"- {record['action']}: {record['path']}")
    if payload["counts"]["skip"] and not payload["force"]:
        lines.append("Existing files were left unchanged. Re-run with --force to overwrite scaffold files.")
    if payload["dry_run"]:
        lines.append("Dry run only; no files were written.")
    return "\n".join(lines)


def _run_index_build() -> tuple[dict[str, Path], dict[str, object]]:
    repo_root = Path.cwd()
    created = ensure_runtime_directories(repo_root)
    config = load_repo_config(repo_root)
    scan_result = scan_repository(repo_root, config)
    classification_result = classify_documents(scan_result.records, config)
    markdown_result = parse_markdown_corpus(repo_root, classification_result.records)
    chunk_result = build_chunks(repo_root, markdown_result)
    extraction_result = extract_record_items(repo_root, config, markdown_result)
    linker_result = resolve_links_and_relationships(
        repo_root,
        scan_result.records,
        chunk_result.documents,
        markdown_result.headings,
        markdown_result.links,
        markdown_result.semantic_id_mentions,
    )
    combined_relationships = tuple(
        sorted(
            [*linker_result.relationships, *extraction_result.relationships],
            key=lambda record: (
                record.from_id,
                record.relation,
                record.to_id or "",
                record.to_path or "",
                record.source_type,
                record.relationship_id,
            ),
        )
    )

    files_path = generated_path(repo_root, "files.jsonl")
    documents_path = generated_path(repo_root, "documents.jsonl")
    headings_path = generated_path(repo_root, "headings.jsonl")
    links_path = generated_path(repo_root, "links.jsonl")
    relationships_path = generated_path(repo_root, "relationships.jsonl")
    record_items_path = generated_path(repo_root, "record-items.jsonl")
    chunks_path = generated_path(repo_root, "chunks.jsonl")
    stats_path = generated_path(repo_root, "stats.json")
    parse_errors_report_path = report_path(repo_root, "parse-errors.md")
    ambiguity_report_path = report_path(repo_root, "ambiguous-classification.md")
    broken_links_report_path = report_path(repo_root, "broken-links.md")
    orphan_docs_report_path = report_path(repo_root, "orphan-docs.md")
    stale_index_report_path = report_path(repo_root, "stale-index.md")
    unresolved_item_ids_report_path = report_path(repo_root, "unresolved-item-ids.md")
    policy_mismatch_report_path = report_path(repo_root, "policy-register-mismatches.md")

    write_jsonl(files_path, scan_result.records)
    write_jsonl(documents_path, chunk_result.documents)
    write_jsonl(headings_path, markdown_result.headings)
    write_jsonl(links_path, linker_result.links)
    write_jsonl(relationships_path, combined_relationships)
    write_jsonl(record_items_path, extraction_result.items)
    write_jsonl(chunks_path, chunk_result.chunks)
    write_text(ambiguity_report_path, render_ambiguity_report(classification_result))
    write_text(broken_links_report_path, render_broken_links_report(linker_result))
    write_text(unresolved_item_ids_report_path, render_unresolved_item_ids_report(linker_result))
    write_text(
        policy_mismatch_report_path,
        extraction_result.reports.get(
            "policy-register-mismatches.md",
            "# Policy register mismatch report\n\nNo policy diagnostics generated.\n",
        ),
    )
    catalog_result = build_catalog(repo_root, aliases=config.aliases)
    stats_payload = {
        "files": scan_result.stats,
        "documents": classification_result.stats,
        "markdown": markdown_result.stats,
        "relationships": {
            **linker_result.stats,
            "item_parent_relationships": extraction_result.stats["total_relationships"],
            "combined_total_relationships": len(combined_relationships),
        },
        "items": extraction_result.stats,
        "chunks": chunk_result.stats,
        "catalog": {
            "path": catalog_result.catalog_path.as_posix(),
            "document_index_path": catalog_result.document_index_path.as_posix(),
            "relationship_summary_path": catalog_result.relationship_summary_path.as_posix(),
            "metadata": catalog_result.metadata,
            "tables": catalog_result.table_counts,
            "fts": catalog_result.fts_counts,
            "views": catalog_result.view_counts,
        },
        "reports": {
            "parse_errors": 0,
            "ambiguous_classification": classification_result.stats["ambiguous_documents"],
            "broken_links": linker_result.stats["unresolved_internal_references"],
            "orphan_docs": 0,
            "stale_index": 0,
            "unresolved_item_ids": linker_result.stats["unresolved_item_ids"],
            "policy_register_mismatches": extraction_result.stats["policy_mismatches"],
        },
    }
    write_json(stats_path, stats_payload)
    doctor_result = run_doctor(repo_root, parse_errors=(), write_reports=True)
    stats_payload["reports"].update(
        {
            "orphan_docs": doctor_result["counts"]["orphan_docs"],
            "stale_index": 1 if doctor_result["stale"]["is_stale"] else 0,
        }
    )
    stats_payload["doctor"] = {
        "healthy": doctor_result["healthy"],
        "counts": doctor_result["counts"],
    }
    write_json(stats_path, stats_payload)
    return created, {
        "config": config,
        "files_path": files_path,
        "documents_path": documents_path,
        "headings_path": headings_path,
        "links_path": links_path,
        "relationships_path": relationships_path,
        "record_items_path": record_items_path,
        "chunks_path": chunks_path,
        "stats_path": stats_path,
        "catalog_result": catalog_result,
        "parse_errors_report_path": parse_errors_report_path,
        "ambiguity_report_path": ambiguity_report_path,
        "broken_links_report_path": broken_links_report_path,
        "orphan_docs_report_path": orphan_docs_report_path,
        "stale_index_report_path": stale_index_report_path,
        "unresolved_item_ids_report_path": unresolved_item_ids_report_path,
        "policy_mismatch_report_path": policy_mismatch_report_path,
        "scan_result": scan_result,
        "classification_result": classification_result,
        "markdown_result": markdown_result,
        "chunk_result": chunk_result,
        "extraction_result": extraction_result,
        "linker_result": linker_result,
        "combined_relationships": combined_relationships,
        "doctor_result": doctor_result,
        "stats_payload": stats_payload,
    }



def _build_summary(created: dict[str, Path], result: dict[str, object]) -> dict[str, Any]:
    config = result["config"]
    scan_result = result["scan_result"]
    classification_result = result["classification_result"]
    markdown_result = result["markdown_result"]
    chunk_result = result["chunk_result"]
    extraction_result = result["extraction_result"]
    linker_result = result["linker_result"]
    catalog_result = result["catalog_result"]
    combined_relationships = result["combined_relationships"]
    doctor_result = result["doctor_result"]
    return {
        "runtime_directories": {key: value.as_posix() for key, value in created.items()},
        "config": {
            "classification_rules": len(config.classification_rules),
            "special_extractors": len(config.special_extractors),
            "combined_excludes": len(config.all_excludes),
        },
        "scan": dict(scan_result.stats),
        "documents": dict(classification_result.stats),
        "markdown": dict(markdown_result.stats),
        "items": dict(extraction_result.stats),
        "chunks": dict(chunk_result.stats),
        "relationships": {
            **dict(linker_result.stats),
            "combined_total_relationships": len(combined_relationships),
        },
        "catalog": {
            "path": catalog_result.catalog_path.as_posix(),
            "document_index_path": catalog_result.document_index_path.as_posix(),
            "relationship_summary_path": catalog_result.relationship_summary_path.as_posix(),
            "tables": dict(catalog_result.table_counts),
            "fts": dict(catalog_result.fts_counts),
            "views": dict(catalog_result.view_counts),
            "metadata": dict(catalog_result.metadata),
        },
        "doctor": {
            "healthy": doctor_result["healthy"],
            "counts": dict(doctor_result["counts"]),
        },
        "outputs": {
            "files": result["files_path"].as_posix(),
            "documents": result["documents_path"].as_posix(),
            "headings": result["headings_path"].as_posix(),
            "links": result["links_path"].as_posix(),
            "relationships": result["relationships_path"].as_posix(),
            "record_items": result["record_items_path"].as_posix(),
            "chunks": result["chunks_path"].as_posix(),
            "stats": result["stats_path"].as_posix(),
            "parse_errors_report": result["parse_errors_report_path"].as_posix(),
            "ambiguous_classification_report": result["ambiguity_report_path"].as_posix(),
            "broken_links_report": result["broken_links_report_path"].as_posix(),
            "orphan_docs_report": result["orphan_docs_report_path"].as_posix(),
            "stale_index_report": result["stale_index_report_path"].as_posix(),
            "unresolved_item_ids_report": result["unresolved_item_ids_report_path"].as_posix(),
            "policy_register_mismatch_report": result["policy_mismatch_report_path"].as_posix(),
        },
    }



def _render_build_summary(payload: dict[str, Any]) -> str:
    lines = [
        f"Prepared runtime directories: {payload['runtime_directories']['generated']} and {payload['runtime_directories']['reports']}",
        (
            "Validated config: "
            f"{payload['config']['classification_rules']} classification rules, "
            f"{payload['config']['special_extractors']} special extractors, "
            f"{payload['config']['combined_excludes']} combined excludes"
        ),
        (
            "Scanned files: "
            f"{payload['scan']['total_files']} total, "
            f"{payload['scan']['included_files']} included, "
            f"{payload['scan']['excluded_files']} excluded"
        ),
        f"Wrote file inventory: {payload['outputs']['files']}",
        (
            "Classified documents: "
            f"{payload['documents']['total_documents']} total, "
            f"{payload['documents']['canonical_documents']} canonical, "
            f"{payload['documents']['ambiguous_documents']} ambiguous"
        ),
        f"Wrote document inventory: {payload['outputs']['documents']}",
        (
            "Parsed Markdown: "
            f"{payload['markdown']['parsed_markdown_documents']} docs, "
            f"{payload['markdown']['total_headings']} headings, "
            f"{payload['markdown']['total_links']} links/mentions"
        ),
        f"Wrote heading inventory: {payload['outputs']['headings']}",
        f"Wrote link inventory: {payload['outputs']['links']}",
        (
            "Extracted record items: "
            f"{payload['items']['total_items']} total, "
            f"{payload['items']['total_relationships']} item-derived/policy relationships"
        ),
        f"Wrote record-item inventory: {payload['outputs']['record_items']}",
        (
            "Resolved relationships: "
            f"{payload['relationships']['combined_total_relationships']} total, "
            f"{payload['relationships']['resolved_links']} resolved links, "
            f"{payload['relationships']['unresolved_internal_references']} unresolved internal references"
        ),
        f"Wrote relationship inventory: {payload['outputs']['relationships']}",
        (
            "Built chunks: "
            f"{payload['chunks']['total_chunks']} total across "
            f"{payload['chunks']['chunked_documents']} Markdown documents"
        ),
        f"Wrote chunk inventory: {payload['outputs']['chunks']}",
        (
            "Built SQLite catalog: "
            f"{payload['catalog']['path']} "
            f"({payload['catalog']['tables']['documents']} documents, "
            f"{payload['catalog']['tables']['record_items']} items, "
            f"{payload['catalog']['tables']['relationships']} relationships)"
        ),
        f"Wrote document index: {payload['catalog']['document_index_path']}",
        f"Wrote relationship summary: {payload['catalog']['relationship_summary_path']}",
        (
            "Doctor checks: "
            f"healthy={'yes' if payload['doctor']['healthy'] else 'no'}, "
            f"broken_links={payload['doctor']['counts']['broken_links']}, "
            f"overdue_items={payload['doctor']['counts']['overdue_items']}, "
            f"likely_orphans={payload['doctor']['counts']['orphan_docs']}"
        ),
        f"Wrote parse-errors report: {payload['outputs']['parse_errors_report']}",
        f"Wrote classification report: {payload['outputs']['ambiguous_classification_report']}",
        f"Wrote broken-link report: {payload['outputs']['broken_links_report']}",
        f"Wrote orphan-docs report: {payload['outputs']['orphan_docs_report']}",
        f"Wrote stale-index report: {payload['outputs']['stale_index_report']}",
        f"Wrote unresolved-item report: {payload['outputs']['unresolved_item_ids_report']}",
        f"Wrote policy mismatch report: {payload['outputs']['policy_register_mismatch_report']}",
        f"Wrote stats: {payload['outputs']['stats']}",
    ]
    return "\n".join(lines)



def _safe_print(text: str) -> None:
    try:
        print(text)
    except BrokenPipeError as exc:  # pragma: no cover - depends on shell piping behavior
        raise SystemExit(0) from exc



def _emit(payload: dict[str, Any], *, as_json: bool, renderer) -> None:
    if as_json:
        _safe_print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return
    _safe_print(renderer(payload))



def _parse_optional_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized in {"true", "yes", "1", "y"}:
        return True
    if normalized in {"false", "no", "0", "n"}:
        return False
    raise QueryError("boolean option values must be one of: true, false, yes, no, 1, 0")



def _parse_json_argument(value: str | None, *, field_name: str, expect: type) -> Any:
    if value is None:
        return None
    try:
        payload = json.loads(value)
    except json.JSONDecodeError as exc:
        raise QueryError(f"{field_name} must be valid JSON: {exc.msg}") from exc
    if not isinstance(payload, expect):
        expected_name = "JSON object" if expect is dict else "JSON array"
        raise QueryError(f"{field_name} must be a {expected_name}")
    return payload



def _default_actor() -> str:
    import getpass

    return getpass.getuser() or "repoctl"



def _resolve_target_id(repo_root: Path, target: str | None) -> str | None:
    if target is None:
        return None
    raw_target = str(target).strip()
    if not raw_target:
        return None
    if raw_target.startswith(("doc:", "item:")):
        return raw_target
    connection = connect_catalog(repo_root)
    try:
        return resolve_target(connection, raw_target).id
    finally:
        connection.close()



def _handle_query_exception(exc: Exception) -> int:
    if typer is not None and isinstance(exc, typer.Exit):  # pragma: no cover - delegated exit handling
        return int(getattr(exc, "exit_code", 1))
    if isinstance(exc, BrokenPipeError):  # pragma: no cover - depends on shell piping behavior
        return 0
    if isinstance(exc, (TargetNotFoundError, IndexNotBuiltError, KnowledgeError, KnowledgeNotFoundError, KnowledgeConflictError, EnrichError)):
        _safe_print(f"repoctl error: {exc}")
        return 1
    if isinstance(exc, AmbiguousTargetError):
        _safe_print(f"repoctl error: {exc}")
        for candidate in exc.candidates:
            if candidate["kind"] == "document":
                _safe_print(f"- document {candidate['path']} ({candidate.get('title') or candidate['id']})")
            else:
                _safe_print(
                    f"- item {candidate['item_key']} ({candidate['item_kind']}) {candidate.get('title') or candidate['id']}"
                )
        return 1
    _safe_print(f"repoctl error: {exc}")
    return 2



def _handle_query_exception_typer(exc: Exception) -> None:
    if typer is not None and isinstance(exc, typer.Exit):  # pragma: no cover - delegated exit handling
        raise exc
    code = _handle_query_exception(exc)
    if typer is not None:
        raise typer.Exit(code=code) from exc
    raise SystemExit(code) from exc



def _run_build_command(as_json: bool) -> None:
    try:
        created, result = _run_index_build()
    except (
        ConfigError,
        ClassificationError,
        MarkdownParseError,
        ExtractorError,
        LinkerError,
        CatalogError,
        DoctorError,
        StaleError,
    ) as exc:
        message = f"repoctl build error: {exc}"
        if typer is not None:
            typer.echo(message, err=True)
            raise typer.Exit(code=2) from exc
        _safe_print(message)
        raise SystemExit(2) from exc
    payload = _build_summary(created, result)
    _emit(payload, as_json=as_json, renderer=_render_build_summary)


if typer is not None:
    app = typer.Typer(
        add_completion=False,
        help="Build and query a deterministic repository index for this repo.",
    )
    index_app = typer.Typer(help="Index lifecycle commands.")
    knowledge_app = typer.Typer(help="Manage curated and AI-added knowledge overlay records.")
    enrich_app = typer.Typer(help="Generate optional review-gated AI enrichment suggestions.")
    app.add_typer(index_app, name="index")
    app.add_typer(knowledge_app, name="knowledge")
    app.add_typer(enrich_app, name="enrich")

    @app.callback()
    def main() -> None:
        """repoctl CLI."""

    @app.command("version")
    def version() -> None:
        """Print the repoctl version."""
        typer.echo(_version_text())

    @app.command("init")
    def init_command(
        force: bool = typer.Option(False, "--force", help="Overwrite existing scaffold files."),
        dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be created without writing files."),
    ) -> None:
        """Create the tracked index/config/schema/knowledge scaffold in this directory."""
        try:
            payload = _run_init(force=force, dry_run=dry_run)
            _emit(payload, as_json=False, renderer=_render_init_summary)
        except Exception as exc:  # pragma: no cover - delegated to shared error handler
            _handle_query_exception_typer(exc)

    @index_app.command("build")
    def index_build(
        json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    ) -> None:
        """Build the deterministic repository index."""
        _run_build_command(json_output)

    @index_app.command("stats")
    def index_stats(
        json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    ) -> None:
        """Show index statistics."""
        try:
            payload = get_index_stats(Path.cwd())
        except Exception as exc:  # pragma: no cover - delegated to shared error handler
            _handle_query_exception_typer(exc)
            return
        _emit(payload, as_json=json_output, renderer=render_index_stats)

    @index_app.command("doctor")
    def index_doctor(
        json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
        strict: bool = typer.Option(False, "--strict", help="Return a non-zero exit code when findings exist."),
    ) -> None:
        """Run deterministic index diagnostics and refresh operational reports."""
        try:
            payload = run_doctor(Path.cwd(), write_reports=True)
            _emit(payload, as_json=json_output, renderer=render_doctor_results)
            if strict and not payload["healthy"]:
                raise typer.Exit(code=1)
        except Exception as exc:  # pragma: no cover - delegated to shared error handler
            _handle_query_exception_typer(exc)

    @app.command("stale")
    def stale_command(
        working_days: int = typer.Option(14, "--working-days", min=0, help="Flag working/ docs older than this many days."),
        canonical_days: int = typer.Option(180, "--canonical-days", min=0, help="Flag canonical Markdown docs older than this many days."),
        orphan_min_words: int = typer.Option(75, "--orphan-min-words", min=0, help="Minimum words for likely orphan-doc reporting."),
        json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
        strict: bool = typer.Option(False, "--strict", help="Return a non-zero exit code when findings exist or the index is stale."),
    ) -> None:
        """Show stale index, old working docs, stale canonical docs, and likely orphan docs."""
        try:
            payload = analyze_staleness(
                Path.cwd(),
                working_days=working_days,
                canonical_days=canonical_days,
                orphan_min_words=orphan_min_words,
            )
            overdue_payload = due_records(Path.cwd(), within_days=0, overdue_only=True, limit=50)
            payload["overdue_items"] = overdue_payload["items"]
            payload["overdue_count"] = overdue_payload["total_matches"]
            _emit(payload, as_json=json_output, renderer=render_stale_results)
            has_findings = payload["stale"]["is_stale"] or bool(
                payload["overdue_count"]
                or payload["stale_documents"]
                or payload["working_documents"]
                or payload["likely_orphans"]
            )
            if strict and has_findings:
                raise typer.Exit(code=1)
        except Exception as exc:  # pragma: no cover - delegated to shared error handler
            _handle_query_exception_typer(exc)

    @app.command("due")
    def due_command(
        within_days: int = typer.Option(30, "--within-days", min=0, help="Include items due within this many days of the indexed as-of date."),
        overdue_only: bool = typer.Option(False, "--overdue-only", help="Only show already overdue items."),
        kind: str | None = typer.Option(None, "--kind", help="Record item kind filter."),
        owner: str | None = typer.Option(None, "--owner", help="Record item owner filter."),
        status: str | None = typer.Option(None, "--status", help="Record item status filter."),
        limit: int = typer.Option(50, min=1, help="Maximum number of items to return."),
        json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
        strict: bool = typer.Option(False, "--strict", help="Return a non-zero exit code when overdue items exist or the index is stale."),
    ) -> None:
        """Show overdue and soon-due items from deterministic repo-backed date sources."""
        try:
            payload = due_records(
                Path.cwd(),
                within_days=within_days,
                overdue_only=overdue_only,
                kind=kind,
                owner=owner,
                status=status,
                limit=limit,
            )
            _emit(payload, as_json=json_output, renderer=render_due_results)
            if strict and (payload["stale"]["is_stale"] or payload["overdue_count"] > 0):
                raise typer.Exit(code=1)
            if not payload["items"]:
                raise typer.Exit(code=1)
        except Exception as exc:  # pragma: no cover - delegated to shared error handler
            _handle_query_exception_typer(exc)

    @app.command("find")
    def find_command(
        query: str,
        doc_type: str | None = typer.Option(None, "--type", help="Document type filter."),
        domain: str | None = typer.Option(None, "--domain", help="Document domain filter."),
        status: str | None = typer.Option(None, "--status", help="Document or item status filter."),
        canonical: str | None = typer.Option(None, "--canonical", help="Document canonicality filter (true/false)."),
        kind: str | None = typer.Option(None, "--kind", help="Record item kind filter."),
        limit: int = typer.Option(20, min=1, help="Maximum number of results."),
        json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    ) -> None:
        """Find documents and items by title, path, alias, or key."""
        try:
            payload = find_targets(
                Path.cwd(),
                query,
                doc_type=doc_type,
                domain=domain,
                status=status,
                canonical=_parse_optional_bool(canonical),
                kind=kind,
                limit=limit,
            )
            _emit(payload, as_json=json_output, renderer=render_find_results)
            if not payload["results"]:
                raise typer.Exit(code=1)
        except Exception as exc:  # pragma: no cover - delegated to shared error handler
            _handle_query_exception_typer(exc)

    @app.command("show")
    def show_command(
        target: str,
        include_knowledge: bool = typer.Option(False, "--include-knowledge", help="Include accepted curated knowledge overlay assertions."),
        json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    ) -> None:
        """Show a document or item by target, path, ID, title, or alias."""
        try:
            payload = show_target(Path.cwd(), target, include_knowledge=include_knowledge)
        except Exception as exc:  # pragma: no cover - delegated to shared error handler
            _handle_query_exception_typer(exc)
            return
        _emit(payload, as_json=json_output, renderer=render_show_target)

    @app.command("related")
    def related_command(
        target: str,
        relation: str | None = typer.Option(None, "--relation", help="Relationship name filter."),
        depth: int = typer.Option(1, "--depth", min=1, help="Traversal depth for outbound relationships."),
        include_knowledge: bool = typer.Option(False, "--include-knowledge", help="Include accepted curated knowledge overlay assertions."),
        json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    ) -> None:
        """Show outbound relationships for a document or item target."""
        try:
            payload = related_targets(Path.cwd(), target, relation=relation, depth=depth, include_knowledge=include_knowledge)
            _emit(payload, as_json=json_output, renderer=render_related_results)
            if not payload["relationships"]:
                raise typer.Exit(code=1)
        except Exception as exc:  # pragma: no cover - delegated to shared error handler
            _handle_query_exception_typer(exc)

    @app.command("backlinks")
    def backlinks_command(
        target: str,
        relation: str | None = typer.Option(None, "--relation", help="Relationship name filter."),
        include_knowledge: bool = typer.Option(False, "--include-knowledge", help="Include accepted curated knowledge overlay assertions."),
        json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    ) -> None:
        """Show inbound relationships for a document or item target."""
        try:
            payload = backlinks_to_target(Path.cwd(), target, relation=relation, include_knowledge=include_knowledge)
            _emit(payload, as_json=json_output, renderer=render_backlinks_results)
            if not payload["relationships"]:
                raise typer.Exit(code=1)
        except Exception as exc:  # pragma: no cover - delegated to shared error handler
            _handle_query_exception_typer(exc)

    @app.command("list")
    def list_command(
        entity: str = typer.Option("auto", "--entity", help="Entity class to list: auto, document, item, all."),
        doc_type: str | None = typer.Option(None, "--type", help="Document type filter."),
        domain: str | None = typer.Option(None, "--domain", help="Document domain filter."),
        status: str | None = typer.Option(None, "--status", help="Document or item status filter."),
        canonical: str | None = typer.Option(None, "--canonical", help="Document canonicality filter (true/false)."),
        kind: str | None = typer.Option(None, "--kind", help="Record item kind filter."),
        owner: str | None = typer.Option(None, "--owner", help="Record item owner filter."),
        due_before: str | None = typer.Option(None, "--due-before", help="Only include items due on/before this date."),
        due_after: str | None = typer.Option(None, "--due-after", help="Only include items due on/after this date."),
        due_within: int | None = typer.Option(None, "--due-within", min=0, help="Only include items due within N days of the indexed as-of date."),
        limit: int = typer.Option(50, min=1, help="Maximum number of results per entity group."),
        json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    ) -> None:
        """List documents and/or items by structured filters."""
        try:
            payload = list_records(
                Path.cwd(),
                entity=entity,
                doc_type=doc_type,
                domain=domain,
                status=status,
                canonical=_parse_optional_bool(canonical),
                kind=kind,
                owner=owner,
                due_before=due_before,
                due_after=due_after,
                due_within_days=due_within,
                limit=limit,
            )
            _emit(payload, as_json=json_output, renderer=render_list_results)
            if not payload["documents"] and not payload["items"]:
                raise typer.Exit(code=1)
        except Exception as exc:  # pragma: no cover - delegated to shared error handler
            _handle_query_exception_typer(exc)

    @app.command("search")
    def search_command(
        text: str,
        doc_type: str | None = typer.Option(None, "--type", help="Document type filter."),
        domain: str | None = typer.Option(None, "--domain", help="Document domain filter."),
        status: str | None = typer.Option(None, "--status", help="Document or item status filter."),
        canonical: str | None = typer.Option(None, "--canonical", help="Document canonicality filter (true/false)."),
        kind: str | None = typer.Option(None, "--kind", help="Record item kind filter."),
        limit: int = typer.Option(20, min=1, help="Maximum number of results."),
        json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    ) -> None:
        """Run SQLite full-text search over documents, chunks, and items."""
        try:
            payload = search_index(
                Path.cwd(),
                text,
                doc_type=doc_type,
                domain=domain,
                status=status,
                canonical=_parse_optional_bool(canonical),
                kind=kind,
                limit=limit,
            )
            _emit(payload, as_json=json_output, renderer=render_search_results)
            if not payload["results"]:
                raise typer.Exit(code=1)
        except Exception as exc:  # pragma: no cover - delegated to shared error handler
            _handle_query_exception_typer(exc)

    @knowledge_app.command("list")
    def knowledge_list_command(
        source_type: str | None = typer.Option(None, "--source", help="Knowledge source filter: curated, ai_suggested, rejected."),
        status: str | None = typer.Option(None, "--status", help="Knowledge status filter: suggested, accepted, rejected."),
        relation: str | None = typer.Option(None, "--relation", help="Knowledge relation filter."),
        from_target: str | None = typer.Option(None, "--from", help="Filter by source doc/item target."),
        to_target: str | None = typer.Option(None, "--to", help="Filter by destination doc/item target."),
        limit: int = typer.Option(50, min=1, help="Maximum number of records to return."),
        json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    ) -> None:
        """List knowledge overlay assertions."""
        try:
            repo_root = Path.cwd()
            payload = list_knowledge(
                repo_root,
                source_type=source_type,
                status=status,
                relation=relation,
                from_id=_resolve_target_id(repo_root, from_target),
                to_id=_resolve_target_id(repo_root, to_target),
                limit=limit,
            )
            _emit(payload, as_json=json_output, renderer=render_knowledge_list)
            if not payload["records"]:
                raise typer.Exit(code=1)
        except Exception as exc:  # pragma: no cover - delegated to shared error handler
            _handle_query_exception_typer(exc)

    @knowledge_app.command("review")
    def knowledge_review_command(
        limit: int = typer.Option(50, min=1, help="Maximum number of pending suggestions to return."),
        json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    ) -> None:
        """Show pending AI suggestions awaiting review."""
        try:
            payload = review_knowledge(Path.cwd(), limit=limit)
            _emit(payload, as_json=json_output, renderer=render_knowledge_list)
            if not payload["records"]:
                raise typer.Exit(code=1)
        except Exception as exc:  # pragma: no cover - delegated to shared error handler
            _handle_query_exception_typer(exc)

    @knowledge_app.command("add")
    def knowledge_add_command(
        from_target: str = typer.Option(..., "--from", help="Source document or item target."),
        relation: str = typer.Option(..., "--relation", help="Curated relationship name."),
        to_target: str | None = typer.Option(None, "--to", help="Destination document or item target."),
        payload_json: str | None = typer.Option(None, "--payload-json", help="Optional JSON object payload for annotations or notes."),
        evidence_json: str | None = typer.Option(None, "--evidence-json", help="Optional JSON array of evidence objects."),
        confidence: float | None = typer.Option(None, "--confidence", min=0.0, max=1.0, help="Optional confidence score."),
        created_by: str = typer.Option(_default_actor(), "--created-by", help="Actor recorded as the creator/reviewer."),
        json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    ) -> None:
        """Add a curated knowledge relationship or annotation."""
        try:
            repo_root = Path.cwd()
            payload = _parse_json_argument(payload_json, field_name="payload-json", expect=dict)
            evidence = _parse_json_argument(evidence_json, field_name="evidence-json", expect=list)
            if to_target is None and payload is None:
                raise QueryError("knowledge add requires --to or --payload-json")
            record = add_curated_knowledge(
                repo_root,
                from_id=_resolve_target_id(repo_root, from_target) or "",
                relation=relation,
                to_id=_resolve_target_id(repo_root, to_target),
                payload=payload,
                evidence=evidence,
                created_by=created_by,
                confidence=confidence,
            )
            _emit({"action": "added", "record": record.to_dict()}, as_json=json_output, renderer=render_knowledge_mutation)
        except Exception as exc:  # pragma: no cover - delegated to shared error handler
            _handle_query_exception_typer(exc)

    @knowledge_app.command("accept")
    def knowledge_accept_command(
        knowledge_id: str,
        reviewed_by: str = typer.Option(_default_actor(), "--reviewed-by", help="Actor recording the acceptance."),
        json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    ) -> None:
        """Promote an AI suggestion into curated knowledge."""
        try:
            record = accept_knowledge(Path.cwd(), knowledge_id, reviewed_by=reviewed_by)
            _emit({"action": "accepted", "record": record.to_dict()}, as_json=json_output, renderer=render_knowledge_mutation)
        except Exception as exc:  # pragma: no cover - delegated to shared error handler
            _handle_query_exception_typer(exc)

    @knowledge_app.command("reject")
    def knowledge_reject_command(
        knowledge_id: str,
        reviewed_by: str = typer.Option(_default_actor(), "--reviewed-by", help="Actor recording the rejection."),
        json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    ) -> None:
        """Move an AI suggestion into the rejected overlay store."""
        try:
            record = reject_knowledge(Path.cwd(), knowledge_id, reviewed_by=reviewed_by)
            _emit({"action": "rejected", "record": record.to_dict()}, as_json=json_output, renderer=render_knowledge_mutation)
        except Exception as exc:  # pragma: no cover - delegated to shared error handler
            _handle_query_exception_typer(exc)

    @enrich_app.command("suggest")
    def enrich_suggest_command(
        doc_targets: list[str] = typer.Option(None, "--doc", help="Document target to enrich. May be repeated."),
        item_targets: list[str] = typer.Option(None, "--item", help="Record item target to enrich. May be repeated."),
        all_targets: bool = typer.Option(False, "--all", help="Generate suggestions for all indexed documents and items."),
        limit: int = typer.Option(20, min=1, help="Maximum number of suggestions to emit."),
        min_confidence: float = typer.Option(0.6, min=0.0, max=1.0, help="Minimum confidence threshold for emitted suggestions."),
        dry_run: bool = typer.Option(False, "--dry-run", help="Preview suggestions without writing to index/knowledge/ai-suggestions.jsonl."),
        created_by: str = typer.Option("repoctl-enrich", "--created-by", help="Actor recorded as the AI suggestion generator."),
        json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    ) -> None:
        """Generate review-gated AI suggestions from indexed docs, chunks, items, and relationships."""
        try:
            payload = suggest_enrichment(
                Path.cwd(),
                doc_targets=doc_targets or (),
                item_targets=item_targets or (),
                all_targets=all_targets,
                limit=limit,
                min_confidence=min_confidence,
                dry_run=dry_run,
                created_by=created_by,
            )
            _emit(payload, as_json=json_output, renderer=render_enrichment_results)
            if not payload["records"]:
                raise typer.Exit(code=1)
        except Exception as exc:  # pragma: no cover - delegated to shared error handler
            _handle_query_exception_typer(exc)

else:

    def app() -> None:
        """Fallback CLI when Typer is unavailable in the local environment."""
        parser = argparse.ArgumentParser(
            prog="repoctl",
            description="Build and query a deterministic repository index for this repo.",
        )
        parser.add_argument("--version", action="store_true", help="print the repoctl version and exit")
        subparsers = parser.add_subparsers(dest="command")

        init_parser = subparsers.add_parser("init", help="Create the tracked repoctl index scaffold.")
        init_parser.add_argument("--force", action="store_true", help="overwrite existing scaffold files")
        init_parser.add_argument("--dry-run", dest="dry_run", action="store_true", help="show what would be created without writing files")

        index_parser = subparsers.add_parser("index", help="Index lifecycle commands.")
        index_subparsers = index_parser.add_subparsers(dest="index_command")
        index_build_parser = index_subparsers.add_parser("build", help="Build the deterministic repository index.")
        index_build_parser.add_argument("--json", action="store_true", help="emit machine-readable JSON output")
        index_stats_parser = index_subparsers.add_parser("stats", help="Show index statistics.")
        index_stats_parser.add_argument("--json", action="store_true", help="emit machine-readable JSON output")
        index_doctor_parser = index_subparsers.add_parser("doctor", help="Run deterministic diagnostics and refresh operational reports.")
        index_doctor_parser.add_argument("--json", action="store_true", help="emit machine-readable JSON output")
        index_doctor_parser.add_argument("--strict", action="store_true", help="exit non-zero when findings exist")

        stale_parser = subparsers.add_parser("stale", help="Show stale index, old working docs, stale canonical docs, and likely orphan docs.")
        stale_parser.add_argument("--working-days", dest="working_days", type=int, default=14)
        stale_parser.add_argument("--canonical-days", dest="canonical_days", type=int, default=180)
        stale_parser.add_argument("--orphan-min-words", dest="orphan_min_words", type=int, default=75)
        stale_parser.add_argument("--json", action="store_true")
        stale_parser.add_argument("--strict", action="store_true")

        due_parser = subparsers.add_parser("due", help="Show overdue and soon-due items from deterministic repo-backed date sources.")
        due_parser.add_argument("--within-days", dest="within_days", type=int, default=30)
        due_parser.add_argument("--overdue-only", dest="overdue_only", action="store_true")
        due_parser.add_argument("--kind")
        due_parser.add_argument("--owner")
        due_parser.add_argument("--status")
        due_parser.add_argument("--limit", type=int, default=50)
        due_parser.add_argument("--json", action="store_true")
        due_parser.add_argument("--strict", action="store_true")

        find_parser = subparsers.add_parser("find", help="Find documents and items by title, path, alias, or key.")
        find_parser.add_argument("query")
        find_parser.add_argument("--type", dest="doc_type")
        find_parser.add_argument("--domain")
        find_parser.add_argument("--status")
        find_parser.add_argument("--canonical")
        find_parser.add_argument("--kind")
        find_parser.add_argument("--limit", type=int, default=20)
        find_parser.add_argument("--json", action="store_true")

        show_parser = subparsers.add_parser("show", help="Show a document or item by target, path, ID, title, or alias.")
        show_parser.add_argument("target")
        show_parser.add_argument("--include-knowledge", dest="include_knowledge", action="store_true")
        show_parser.add_argument("--json", action="store_true")

        related_parser = subparsers.add_parser("related", help="Show outbound relationships for a document or item target.")
        related_parser.add_argument("target")
        related_parser.add_argument("--relation")
        related_parser.add_argument("--depth", type=int, default=1)
        related_parser.add_argument("--include-knowledge", dest="include_knowledge", action="store_true")
        related_parser.add_argument("--json", action="store_true")

        backlinks_parser = subparsers.add_parser("backlinks", help="Show inbound relationships for a document or item target.")
        backlinks_parser.add_argument("target")
        backlinks_parser.add_argument("--relation")
        backlinks_parser.add_argument("--include-knowledge", dest="include_knowledge", action="store_true")
        backlinks_parser.add_argument("--json", action="store_true")

        list_parser = subparsers.add_parser("list", help="List documents and/or items by structured filters.")
        list_parser.add_argument("--entity", default="auto")
        list_parser.add_argument("--type", dest="doc_type")
        list_parser.add_argument("--domain")
        list_parser.add_argument("--status")
        list_parser.add_argument("--canonical")
        list_parser.add_argument("--kind")
        list_parser.add_argument("--owner")
        list_parser.add_argument("--due-before", dest="due_before")
        list_parser.add_argument("--due-after", dest="due_after")
        list_parser.add_argument("--due-within", dest="due_within", type=int)
        list_parser.add_argument("--limit", type=int, default=50)
        list_parser.add_argument("--json", action="store_true")

        search_parser = subparsers.add_parser("search", help="Run SQLite full-text search over documents, chunks, and items.")
        search_parser.add_argument("text")
        search_parser.add_argument("--type", dest="doc_type")
        search_parser.add_argument("--domain")
        search_parser.add_argument("--status")
        search_parser.add_argument("--canonical")
        search_parser.add_argument("--kind")
        search_parser.add_argument("--limit", type=int, default=20)
        search_parser.add_argument("--json", action="store_true")

        knowledge_parser = subparsers.add_parser("knowledge", help="Manage curated and AI-added knowledge overlay records.")
        knowledge_subparsers = knowledge_parser.add_subparsers(dest="knowledge_command")
        knowledge_list_parser = knowledge_subparsers.add_parser("list", help="List knowledge overlay assertions.")
        knowledge_list_parser.add_argument("--source", dest="source_type")
        knowledge_list_parser.add_argument("--status")
        knowledge_list_parser.add_argument("--relation")
        knowledge_list_parser.add_argument("--from", dest="from_target")
        knowledge_list_parser.add_argument("--to", dest="to_target")
        knowledge_list_parser.add_argument("--limit", type=int, default=50)
        knowledge_list_parser.add_argument("--json", action="store_true")
        knowledge_review_parser = knowledge_subparsers.add_parser("review", help="Show pending AI suggestions awaiting review.")
        knowledge_review_parser.add_argument("--limit", type=int, default=50)
        knowledge_review_parser.add_argument("--json", action="store_true")
        knowledge_add_parser = knowledge_subparsers.add_parser("add", help="Add a curated knowledge relationship or annotation.")
        knowledge_add_parser.add_argument("--from", dest="from_target", required=True)
        knowledge_add_parser.add_argument("--relation", required=True)
        knowledge_add_parser.add_argument("--to", dest="to_target")
        knowledge_add_parser.add_argument("--payload-json", dest="payload_json")
        knowledge_add_parser.add_argument("--evidence-json", dest="evidence_json")
        knowledge_add_parser.add_argument("--confidence", type=float)
        knowledge_add_parser.add_argument("--created-by", dest="created_by", default=_default_actor())
        knowledge_add_parser.add_argument("--json", action="store_true")
        knowledge_accept_parser = knowledge_subparsers.add_parser("accept", help="Promote an AI suggestion into curated knowledge.")
        knowledge_accept_parser.add_argument("knowledge_id")
        knowledge_accept_parser.add_argument("--reviewed-by", dest="reviewed_by", default=_default_actor())
        knowledge_accept_parser.add_argument("--json", action="store_true")
        knowledge_reject_parser = knowledge_subparsers.add_parser("reject", help="Move an AI suggestion into the rejected overlay store.")
        knowledge_reject_parser.add_argument("knowledge_id")
        knowledge_reject_parser.add_argument("--reviewed-by", dest="reviewed_by", default=_default_actor())
        knowledge_reject_parser.add_argument("--json", action="store_true")

        enrich_parser = subparsers.add_parser("enrich", help="Generate optional review-gated AI enrichment suggestions.")
        enrich_subparsers = enrich_parser.add_subparsers(dest="enrich_command")
        enrich_suggest_parser = enrich_subparsers.add_parser("suggest", help="Generate AI suggestions for summaries and semantic relationships.")
        enrich_suggest_parser.add_argument("--doc", dest="doc_targets", action="append", default=[])
        enrich_suggest_parser.add_argument("--item", dest="item_targets", action="append", default=[])
        enrich_suggest_parser.add_argument("--all", dest="all_targets", action="store_true")
        enrich_suggest_parser.add_argument("--limit", type=int, default=20)
        enrich_suggest_parser.add_argument("--min-confidence", dest="min_confidence", type=float, default=0.6)
        enrich_suggest_parser.add_argument("--dry-run", dest="dry_run", action="store_true")
        enrich_suggest_parser.add_argument("--created-by", dest="created_by", default="repoctl-enrich")
        enrich_suggest_parser.add_argument("--json", action="store_true")

        args = parser.parse_args()
        if args.version:
            print(_version_text())
            return

        if args.command == "init":
            try:
                payload = _run_init(force=args.force, dry_run=args.dry_run)
                _emit(payload, as_json=False, renderer=_render_init_summary)
                return
            except Exception as exc:
                raise SystemExit(_handle_query_exception(exc)) from exc

        if args.command == "index" and args.index_command == "build":
            try:
                _run_build_command(args.json)
            except SystemExit as exc:
                raise exc
            return

        if args.command == "index" and args.index_command == "stats":
            try:
                payload = get_index_stats(Path.cwd())
                _emit(payload, as_json=args.json, renderer=render_index_stats)
            except Exception as exc:
                raise SystemExit(_handle_query_exception(exc)) from exc
            return

        if args.command == "index" and args.index_command == "doctor":
            try:
                payload = run_doctor(Path.cwd(), write_reports=True)
                _emit(payload, as_json=args.json, renderer=render_doctor_results)
                raise SystemExit(1 if args.strict and not payload["healthy"] else 0)
            except Exception as exc:
                raise SystemExit(_handle_query_exception(exc)) from exc

        if args.command == "stale":
            try:
                payload = analyze_staleness(
                    Path.cwd(),
                    working_days=args.working_days,
                    canonical_days=args.canonical_days,
                    orphan_min_words=args.orphan_min_words,
                )
                overdue_payload = due_records(Path.cwd(), within_days=0, overdue_only=True, limit=50)
                payload["overdue_items"] = overdue_payload["items"]
                payload["overdue_count"] = overdue_payload["total_matches"]
                _emit(payload, as_json=args.json, renderer=render_stale_results)
                has_findings = payload["stale"]["is_stale"] or bool(
                    payload["overdue_count"]
                    or payload["stale_documents"]
                    or payload["working_documents"]
                    or payload["likely_orphans"]
                )
                raise SystemExit(1 if args.strict and has_findings else 0)
            except Exception as exc:
                raise SystemExit(_handle_query_exception(exc)) from exc

        if args.command == "due":
            try:
                payload = due_records(
                    Path.cwd(),
                    within_days=args.within_days,
                    overdue_only=args.overdue_only,
                    kind=args.kind,
                    owner=args.owner,
                    status=args.status,
                    limit=args.limit,
                )
                _emit(payload, as_json=args.json, renderer=render_due_results)
                if args.strict and (payload["stale"]["is_stale"] or payload["overdue_count"] > 0):
                    raise SystemExit(1)
                raise SystemExit(0 if payload["items"] else 1)
            except Exception as exc:
                raise SystemExit(_handle_query_exception(exc)) from exc

        if args.command == "find":
            try:
                payload = find_targets(
                    Path.cwd(),
                    args.query,
                    doc_type=args.doc_type,
                    domain=args.domain,
                    status=args.status,
                    canonical=_parse_optional_bool(args.canonical),
                    kind=args.kind,
                    limit=args.limit,
                )
                _emit(payload, as_json=args.json, renderer=render_find_results)
                raise SystemExit(0 if payload["results"] else 1)
            except Exception as exc:
                raise SystemExit(_handle_query_exception(exc)) from exc

        if args.command == "show":
            try:
                payload = show_target(Path.cwd(), args.target, include_knowledge=args.include_knowledge)
                _emit(payload, as_json=args.json, renderer=render_show_target)
                return
            except Exception as exc:
                raise SystemExit(_handle_query_exception(exc)) from exc

        if args.command == "related":
            try:
                payload = related_targets(
                    Path.cwd(),
                    args.target,
                    relation=args.relation,
                    depth=args.depth,
                    include_knowledge=args.include_knowledge,
                )
                _emit(payload, as_json=args.json, renderer=render_related_results)
                raise SystemExit(0 if payload["relationships"] else 1)
            except Exception as exc:
                raise SystemExit(_handle_query_exception(exc)) from exc

        if args.command == "backlinks":
            try:
                payload = backlinks_to_target(
                    Path.cwd(),
                    args.target,
                    relation=args.relation,
                    include_knowledge=args.include_knowledge,
                )
                _emit(payload, as_json=args.json, renderer=render_backlinks_results)
                raise SystemExit(0 if payload["relationships"] else 1)
            except Exception as exc:
                raise SystemExit(_handle_query_exception(exc)) from exc

        if args.command == "list":
            try:
                payload = list_records(
                    Path.cwd(),
                    entity=args.entity,
                    doc_type=args.doc_type,
                    domain=args.domain,
                    status=args.status,
                    canonical=_parse_optional_bool(args.canonical),
                    kind=args.kind,
                    owner=args.owner,
                    due_before=args.due_before,
                    due_after=args.due_after,
                    due_within_days=args.due_within,
                    limit=args.limit,
                )
                _emit(payload, as_json=args.json, renderer=render_list_results)
                raise SystemExit(0 if payload["documents"] or payload["items"] else 1)
            except Exception as exc:
                raise SystemExit(_handle_query_exception(exc)) from exc

        if args.command == "search":
            try:
                payload = search_index(
                    Path.cwd(),
                    args.text,
                    doc_type=args.doc_type,
                    domain=args.domain,
                    status=args.status,
                    canonical=_parse_optional_bool(args.canonical),
                    kind=args.kind,
                    limit=args.limit,
                )
                _emit(payload, as_json=args.json, renderer=render_search_results)
                raise SystemExit(0 if payload["results"] else 1)
            except Exception as exc:
                raise SystemExit(_handle_query_exception(exc)) from exc

        if args.command == "knowledge" and args.knowledge_command == "list":
            try:
                repo_root = Path.cwd()
                payload = list_knowledge(
                    repo_root,
                    source_type=args.source_type,
                    status=args.status,
                    relation=args.relation,
                    from_id=_resolve_target_id(repo_root, args.from_target),
                    to_id=_resolve_target_id(repo_root, args.to_target),
                    limit=args.limit,
                )
                _emit(payload, as_json=args.json, renderer=render_knowledge_list)
                raise SystemExit(0 if payload["records"] else 1)
            except Exception as exc:
                raise SystemExit(_handle_query_exception(exc)) from exc

        if args.command == "knowledge" and args.knowledge_command == "review":
            try:
                payload = review_knowledge(Path.cwd(), limit=args.limit)
                _emit(payload, as_json=args.json, renderer=render_knowledge_list)
                raise SystemExit(0 if payload["records"] else 1)
            except Exception as exc:
                raise SystemExit(_handle_query_exception(exc)) from exc

        if args.command == "knowledge" and args.knowledge_command == "add":
            try:
                repo_root = Path.cwd()
                payload_json = _parse_json_argument(args.payload_json, field_name="payload-json", expect=dict)
                evidence_json = _parse_json_argument(args.evidence_json, field_name="evidence-json", expect=list)
                if args.to_target is None and payload_json is None:
                    raise QueryError("knowledge add requires --to or --payload-json")
                record = add_curated_knowledge(
                    repo_root,
                    from_id=_resolve_target_id(repo_root, args.from_target) or "",
                    relation=args.relation,
                    to_id=_resolve_target_id(repo_root, args.to_target),
                    payload=payload_json,
                    evidence=evidence_json,
                    created_by=args.created_by,
                    confidence=args.confidence,
                )
                _emit({"action": "added", "record": record.to_dict()}, as_json=args.json, renderer=render_knowledge_mutation)
                raise SystemExit(0)
            except Exception as exc:
                raise SystemExit(_handle_query_exception(exc)) from exc

        if args.command == "knowledge" and args.knowledge_command == "accept":
            try:
                record = accept_knowledge(Path.cwd(), args.knowledge_id, reviewed_by=args.reviewed_by)
                _emit({"action": "accepted", "record": record.to_dict()}, as_json=args.json, renderer=render_knowledge_mutation)
                raise SystemExit(0)
            except Exception as exc:
                raise SystemExit(_handle_query_exception(exc)) from exc

        if args.command == "knowledge" and args.knowledge_command == "reject":
            try:
                record = reject_knowledge(Path.cwd(), args.knowledge_id, reviewed_by=args.reviewed_by)
                _emit({"action": "rejected", "record": record.to_dict()}, as_json=args.json, renderer=render_knowledge_mutation)
                raise SystemExit(0)
            except Exception as exc:
                raise SystemExit(_handle_query_exception(exc)) from exc

        if args.command == "enrich" and args.enrich_command == "suggest":
            try:
                payload = suggest_enrichment(
                    Path.cwd(),
                    doc_targets=args.doc_targets,
                    item_targets=args.item_targets,
                    all_targets=args.all_targets,
                    limit=args.limit,
                    min_confidence=args.min_confidence,
                    dry_run=args.dry_run,
                    created_by=args.created_by,
                )
                _emit(payload, as_json=args.json, renderer=render_enrichment_results)
                raise SystemExit(0 if payload["records"] else 1)
            except Exception as exc:
                raise SystemExit(_handle_query_exception(exc)) from exc

        parser.print_help()


if __name__ == "__main__":
    app()
