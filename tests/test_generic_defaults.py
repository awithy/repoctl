"""Generic default configuration tests."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from repoctl.classifier import classify_documents
from repoctl.cli import app
from repoctl.models import ClassificationRule, FileRecord, RepoConfig


def test_default_init_build_lists_generic_markdown_documents(tmp_path: Path, monkeypatch) -> None:
    runner = CliRunner()
    monkeypatch.chdir(tmp_path)
    (tmp_path / "README.md").write_text("# Hello\n\nRelease checklist.\n", encoding="utf-8")

    init_result = runner.invoke(app, ["init"])
    assert init_result.exit_code == 0, init_result.output

    build_result = runner.invoke(app, ["index", "build"])
    assert build_result.exit_code == 0, build_result.output

    list_result = runner.invoke(app, ["list", "--entity", "document", "--json"])
    assert list_result.exit_code == 0, list_result.output
    payload = json.loads(list_result.output)
    readme = next(document for document in payload["documents"] if document["path"] == "README.md")
    assert readme["doc_type"] == "markdown_document"
    assert readme["domain"] == "repo"
    assert readme["status"] == "active"
    assert readme["canonical"] is True

    search_result = runner.invoke(app, ["search", "Release"])
    assert search_result.exit_code == 0, search_result.output
    assert "README.md" in search_result.output

    show_result = runner.invoke(app, ["show", "README.md"])
    assert show_result.exit_code == 0, show_result.output
    assert "markdown_document" in show_result.output


def test_classification_fallback_is_domain_neutral_without_matching_rules() -> None:
    config = RepoConfig(version=1)
    files = (
        FileRecord(
            path="controls/example.md",
            extension=".md",
            size_bytes=10,
            mtime="2026-05-29T00:00:00Z",
            included=True,
            index_mode="full_text",
            reason="test",
            sha256="abc",
        ),
        FileRecord(
            path="risks/data.pdf",
            extension=".pdf",
            size_bytes=10,
            mtime="2026-05-29T00:00:00Z",
            included=True,
            index_mode="metadata_only",
            reason="test",
            sha256="def",
        ),
    )

    result = classify_documents(files, config)

    by_path = {record.path: record for record in result.records}
    assert by_path["controls/example.md"].doc_type == "markdown_document"
    assert by_path["controls/example.md"].domain == "repo"
    assert by_path["risks/data.pdf"].doc_type == "pdf_document"
    assert by_path["risks/data.pdf"].domain == "repo"


def test_classification_rules_accept_arbitrary_doc_type_and_domain() -> None:
    rule = ClassificationRule(
        path_glob="notes/**/*.md",
        doc_type="meeting_note",
        domain="team",
        canonical=True,
        status="active",
        source_kind="markdown",
    )

    assert rule.doc_type == "meeting_note"
    assert rule.domain == "team"
