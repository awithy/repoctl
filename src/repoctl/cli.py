"""Command-line entry point for repoctl."""

from __future__ import annotations

import typer

from repoctl import __version__

app = typer.Typer(
    name="repoctl",
    help="Index, search, and navigate local repositories with deterministic generated metadata.",
    no_args_is_help=True,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"repoctl {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show the repoctl version and exit.",
    ),
) -> None:
    """Repo-agnostic indexing and query CLI."""


if __name__ == "__main__":
    app()
