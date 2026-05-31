"""Generic diagnostics and due-date tests."""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from typer.testing import CliRunner

from repoctl.cli import _run_index_build, _run_init, app
from repoctl.doctor import due_records, run_doctor
from repoctl.stale import analyze_staleness

from tests.helpers import run_cli


@contextmanager
def _cwd(path: Path) -> Iterator[None]:
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


def _append_rules(root: Path, text: str) -> None:
    rules_path = root / "index" / "config" / "rules.yaml"
    rules_path.write_text(rules_path.read_text(encoding="utf-8") + "\n" + text, encoding="utf-8")


def test_due_records_are_field_driven_and_closed_statuses_are_excluded(tmp_path: Path) -> None:
    with _cwd(tmp_path):
        _run_init()
        _append_rules(
            tmp_path,
            """
special_extractors:
  - path: records.md
    extractor: markdown_table_records
    item_kind: note
""".strip(),
        )
        (tmp_path / "records.md").write_text(
            """# Records

| ID | Title | Status | Target Date | Review Date |
| --- | --- | --- | --- | --- |
| NOTE-001 | Review package | Open | 2099-02-01 | 2099-01-15 |
| NOTE-002 | Closed package | Done | 2099-02-01 | 2099-01-15 |
""",
            encoding="utf-8",
        )
        _run_index_build()

        payload = due_records(tmp_path, within_days=50000)

    assert payload["total_matches"] == 1
    assert payload["items"][0]["item_key"] == "NOTE-001"
    assert payload["items"][0]["due_basis"] == "review_date"
    assert payload["items"][0]["due_date"] == "2099-01-15"


def test_doctor_and_stale_report_draft_status_without_working_path(tmp_path: Path) -> None:
    with _cwd(tmp_path):
        _run_init()
        (tmp_path / "index" / "config" / "overrides.jsonl").write_text(
            '{"path":"draft.md","set":{"status":"draft"},"reason":"exercise generic draft diagnostics"}\n',
            encoding="utf-8",
        )
        (tmp_path / "draft.md").write_text("# Draft\n\nThis is a draft document.\n", encoding="utf-8")
        _run_index_build()

        stale_payload = analyze_staleness(tmp_path, working_days=0, canonical_days=99999, orphan_min_words=99999)
        doctor_payload = run_doctor(tmp_path, write_reports=False)

    assert [entry["path"] for entry in stale_payload["working_documents"]] == ["draft.md"]
    assert "old_draft_or_working_docs" in doctor_payload["counts"]


def test_due_command_returns_success_when_no_items_are_due(tmp_path: Path) -> None:
    with _cwd(tmp_path):
        _run_init()
        (tmp_path / "README.md").write_text("# Hello\n", encoding="utf-8")
        _run_index_build()
        result = CliRunner().invoke(app, ["due", "--within-days", "0"])

    assert result.exit_code == 0
    assert "No due items in scope." in result.output


def test_doctor_reports_broken_links_from_generic_markdown(tmp_path: Path) -> None:
    init_result = run_cli(tmp_path, ["init"])
    assert init_result.exit_code == 0, init_result.output
    (tmp_path / "README.md").write_text("# Hello\n\nSee [missing](missing.md).\n", encoding="utf-8")

    build_result = run_cli(tmp_path, ["index", "build"])
    assert build_result.exit_code == 0, build_result.output

    doctor_result = run_cli(tmp_path, ["index", "doctor", "--json"])
    assert doctor_result.exit_code == 0, doctor_result.output
    assert '"broken_links": 1' in doctor_result.output
    assert (tmp_path / "index" / "reports" / "broken-links.md").read_text(encoding="utf-8").count("missing.md") >= 1
