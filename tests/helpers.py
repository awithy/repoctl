"""Shared test helpers for repoctl."""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Sequence

from typer.testing import CliRunner

from repoctl.cli import app


@contextmanager
def cwd(path: Path) -> Iterator[None]:
    """Temporarily run code with *path* as the current working directory."""
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


def run_cli(root: Path, args: Sequence[str]):
    """Invoke the Typer CLI from a repository root."""
    with cwd(root):
        return CliRunner().invoke(app, list(args))


def append_rules(root: Path, text: str) -> None:
    """Append YAML text to the generated repoctl rules file."""
    rules_path = root / "index" / "config" / "rules.yaml"
    rules_path.write_text(rules_path.read_text(encoding="utf-8") + "\n" + text.strip() + "\n", encoding="utf-8")


def create_generic_markdown_repo(root: Path, *, with_extracted_items: bool = True) -> None:
    """Create a small generic documentation repo used by CLI/e2e tests."""
    (root / "README.md").write_text(
        "# Project Handbook\n\nStart with the [Guide](docs/guide.md). Mention TASK-001 for follow-up.\n",
        encoding="utf-8",
    )
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "guide.md").write_text(
        "# Guide\n\nThis release checklist links back to the [handbook](../README.md).\n",
        encoding="utf-8",
    )
    if with_extracted_items:
        (root / "docs" / "tasks.md").write_text(
            """# Tasks

| ID | Title | Status | Owner | Target Date |
| --- | --- | --- | --- | --- |
| TASK-001 | Write docs | Open | Ada | 2090-01-01 |
| TASK-002 | Close docs | Done | Ada | 2090-01-02 |
""",
            encoding="utf-8",
        )
        append_rules(
            root,
            """
special_extractors:
  - path: docs/tasks.md
    extractor: markdown_table_records
    item_kind: task
""",
        )
