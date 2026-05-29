"""Persistence helpers for repoctl."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Iterator


def generated_path(repo_root: str | Path, *parts: str) -> Path:
    """Return a path rooted under index/generated/."""
    return Path(repo_root).resolve() / "index" / "generated" / Path(*parts)


def report_path(repo_root: str | Path, *parts: str) -> Path:
    """Return a path rooted under index/reports/."""
    return Path(repo_root).resolve() / "index" / "reports" / Path(*parts)


def write_jsonl(path: str | Path, records: Iterable[Any]) -> Path:
    """Write deterministic JSONL output."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("w", encoding="utf-8") as handle:
        for record in records:
            payload = _to_serializable(record)
            handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True))
            handle.write("\n")
    return destination


def write_json(path: str | Path, payload: Any) -> Path:
    """Write deterministic JSON output."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("w", encoding="utf-8") as handle:
        json.dump(_to_serializable(payload), handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    return destination


def write_text(path: str | Path, content: str) -> Path:
    """Write deterministic UTF-8 text output."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(content, encoding="utf-8")
    return destination


def iter_jsonl(path: str | Path) -> Iterator[Any]:
    """Yield parsed JSON values from a UTF-8 JSONL file."""
    source = Path(path)
    if not source.exists():
        raise FileNotFoundError(source)
    with source.open("r", encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                yield json.loads(stripped)
            except json.JSONDecodeError as exc:  # pragma: no cover - defensive guard
                raise ValueError(f"invalid JSONL at {source}:{line_number}: {exc.msg}") from exc


def load_jsonl(path: str | Path) -> list[Any]:
    """Load an entire JSONL file into memory."""
    return list(iter_jsonl(path))


def _to_serializable(value: Any) -> Any:
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return value.to_dict()
    if isinstance(value, dict):
        return {key: _to_serializable(inner) for key, inner in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_serializable(item) for item in value]
    return value
