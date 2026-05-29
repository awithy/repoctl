"""End-to-end CLI smoke tests."""

from __future__ import annotations

from typer.testing import CliRunner

from repoctl.cli import app


def test_cli_help() -> None:
    result = CliRunner().invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "repoctl" in result.output
