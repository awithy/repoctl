"""Generic knowledge overlay and enrichment tests."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from typer.testing import CliRunner

from repoctl.cli import _run_index_build, _run_init, app
from repoctl.knowledge import append_ai_suggestions, load_knowledge_records
from repoctl.query import show_target
from repoctl.util import path_to_doc_id


@contextmanager
def _cwd(path: Path) -> Iterator[None]:
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


def _build_two_doc_repo(root: Path) -> None:
    with _cwd(root):
        _run_init()
        (root / "README.md").write_text(
            "# Onboarding Guide\n\nRelease checklist onboarding notes describe setup workflow review.\n",
            encoding="utf-8",
        )
        (root / "docs").mkdir()
        (root / "docs" / "example.md").write_text(
            "# Release Checklist\n\nRelease checklist onboarding notes describe setup workflow review steps.\n",
            encoding="utf-8",
        )
        _run_index_build()


def test_knowledge_add_resolves_generic_document_targets_and_requires_include_flag(tmp_path: Path) -> None:
    _build_two_doc_repo(tmp_path)

    with _cwd(tmp_path):
        result = CliRunner().invoke(
            app,
            [
                "knowledge",
                "add",
                "--from",
                "README.md",
                "--relation",
                "related_to",
                "--to",
                "docs/example.md",
                "--json",
            ],
        )

    assert result.exit_code == 0, result.output
    record = json.loads(result.output)["record"]
    assert record["relation"] == "related_to"
    assert record["source_type"] == "curated"
    assert record["status"] == "accepted"
    assert record["from_id"] == path_to_doc_id("README.md")
    assert record["to_id"] == path_to_doc_id("docs/example.md")

    without_knowledge = show_target(tmp_path, "README.md")
    with_knowledge = show_target(tmp_path, "README.md", include_knowledge=True)
    assert without_knowledge["knowledge_counts"] == {"outbound": 0, "inbound": 0}
    assert with_knowledge["knowledge_counts"]["outbound"] == 1
    assert with_knowledge["knowledge_outbound_relationships"][0]["relation"] == "related_to"


def test_ai_suggestions_are_review_gated_accept_and_reject(tmp_path: Path) -> None:
    _build_two_doc_repo(tmp_path)
    first, second = append_ai_suggestions(
        tmp_path,
        suggestions=[
            {
                "from_id": path_to_doc_id("README.md"),
                "relation": "same_topic",
                "to_id": path_to_doc_id("docs/example.md"),
                "confidence": 0.7,
                "evidence": [{"doc_id": path_to_doc_id("README.md"), "path": "README.md"}],
            },
            {
                "from_id": path_to_doc_id("docs/example.md"),
                "relation": "has_note",
                "to_id": None,
                "payload": {"note": "Candidate note awaiting review."},
                "confidence": 0.65,
                "evidence": [{"doc_id": path_to_doc_id("docs/example.md"), "path": "docs/example.md"}],
            },
        ],
        created_by="test-enricher",
        created_at="2024-01-01T00:00:00Z",
    )

    assert show_target(tmp_path, "README.md", include_knowledge=True)["knowledge_counts"]["outbound"] == 0

    with _cwd(tmp_path):
        review = CliRunner().invoke(app, ["knowledge", "review", "--json"])
        accept = CliRunner().invoke(app, ["knowledge", "accept", first.knowledge_id, "--reviewed-by", "tester", "--json"])
        reject = CliRunner().invoke(app, ["knowledge", "reject", second.knowledge_id, "--reviewed-by", "tester", "--json"])

    assert review.exit_code == 0, review.output
    assert json.loads(review.output)["total_matches"] == 2
    assert accept.exit_code == 0, accept.output
    assert reject.exit_code == 0, reject.output

    accepted = load_knowledge_records(tmp_path, status="accepted")
    rejected = load_knowledge_records(tmp_path, status="rejected")
    assert [record.relation for record in accepted] == ["same_topic"]
    assert [record.relation for record in rejected] == ["has_note"]
    assert show_target(tmp_path, "README.md", include_knowledge=True)["knowledge_counts"]["outbound"] == 1


def test_enrich_suggest_dry_run_uses_only_generic_relations(tmp_path: Path) -> None:
    _build_two_doc_repo(tmp_path)

    with _cwd(tmp_path):
        result = CliRunner().invoke(
            app,
            ["enrich", "suggest", "--doc", "README.md", "--dry-run", "--json", "--min-confidence", "0"],
        )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    relations = {record["relation"] for record in payload["records"]}
    assert relations
    assert relations <= {"has_summary", "related_to", "same_topic", "has_alias", "has_note"}
    assert not any(relation.startswith("supports_") for relation in relations)
    assert payload["written_count"] == 0
    assert (tmp_path / "index" / "knowledge" / "ai-suggestions.jsonl").read_text(encoding="utf-8") == ""
