"""End-to-end CLI smoke tests."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from repoctl.cli import app

from tests.helpers import create_generic_markdown_repo, run_cli


def test_cli_help() -> None:
    result = CliRunner().invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "repoctl" in result.output


def test_init_build_and_query_commands_work_in_generic_repo(tmp_path: Path) -> None:
    init_result = run_cli(tmp_path, ["init"])
    assert init_result.exit_code == 0, init_result.output
    create_generic_markdown_repo(tmp_path)

    build_result = run_cli(tmp_path, ["index", "build", "--json"])
    assert build_result.exit_code == 0, build_result.output
    build_payload = json.loads(build_result.output)
    assert build_payload["documents"]["total_documents"] >= 3
    assert build_payload["items"]["total_items"] == 2
    assert (tmp_path / "index" / "generated" / "catalog.sqlite").exists()

    find_result = run_cli(tmp_path, ["find", "Guide", "--json"])
    assert find_result.exit_code == 0, find_result.output
    assert json.loads(find_result.output)["results"][0]["path"] == "docs/guide.md"

    show_result = run_cli(tmp_path, ["show", "README.md", "--json"])
    assert show_result.exit_code == 0, show_result.output
    show_payload = json.loads(show_result.output)
    assert show_payload["document"]["doc_type"] == "markdown_document"
    assert {relationship["relation"] for relationship in show_payload["outbound_relationships"]} == {
        "links_to",
        "mentions_item",
    }

    search_result = run_cli(tmp_path, ["search", "release checklist", "--json"])
    assert search_result.exit_code == 0, search_result.output
    assert any(result["path"] == "docs/guide.md" for result in json.loads(search_result.output)["results"])

    related_result = run_cli(tmp_path, ["related", "README.md", "--json"])
    assert related_result.exit_code == 0, related_result.output
    assert {relationship["relation"] for relationship in json.loads(related_result.output)["relationships"]} == {
        "links_to",
        "mentions_item",
    }

    backlinks_result = run_cli(tmp_path, ["backlinks", "docs/guide.md", "--json"])
    assert backlinks_result.exit_code == 0, backlinks_result.output
    assert json.loads(backlinks_result.output)["relationships"][0]["from_id"] == "doc:README.md"

    stats_result = run_cli(tmp_path, ["index", "stats", "--json"])
    assert stats_result.exit_code == 0, stats_result.output
    stats_payload = json.loads(stats_result.output)
    assert stats_payload["stats"]["catalog"]["tables"]["documents"] >= 3
    assert "latest_snapshots" not in json.dumps(stats_payload).lower()

    doctor_result = run_cli(tmp_path, ["index", "doctor", "--json"])
    assert doctor_result.exit_code == 0, doctor_result.output
    doctor_payload = json.loads(doctor_result.output)
    assert doctor_payload["healthy"] is True
    assert doctor_payload["counts"]["broken_links"] == 0
