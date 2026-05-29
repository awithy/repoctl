"""Filesystem scanning for repoctl."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path, PurePosixPath
from typing import Any

from repoctl.models import FileRecord, RepoConfig
from repoctl.util import match_repo_glob, normalize_repo_path, normalize_timestamp

HARD_EXCLUDE_GLOBS: tuple[str, ...] = (
    ".git/**",
    ".obsidian/**",
    ".agents/**",
    ".tmp/**",
    ".pytest_cache/**",
    ".mypy_cache/**",
    "**/__pycache__/**",
    "**/*.pyc",
    "**/*.pyo",
    "index/generated/**",
    "index/reports/**",
)

SAFE_PRUNE_DIR_NAMES = frozenset(
    {
        ".git",
        ".obsidian",
        ".agents",
        ".tmp",
        ".pytest_cache",
        ".mypy_cache",
        "__pycache__",
    }
)
SAFE_PRUNE_PATHS = frozenset({"index/generated", "index/reports"})
FULL_TEXT_EXTENSIONS = frozenset(
    {
        ".md",
        ".txt",
        ".py",
        ".toml",
        ".yaml",
        ".yml",
        ".html",
        ".htm",
        ".jsonl",
        ".sh",
    }
)
SMALL_FILE_HASH_BYTES = 1_048_576


@dataclass(frozen=True, slots=True)
class ScanResult:
    """Deterministic filesystem inventory and summary statistics."""

    records: tuple[FileRecord, ...]
    stats: dict[str, Any]


def scan_repository(repo_root: str | Path, config: RepoConfig) -> ScanResult:
    """Scan the repository and build the deterministic file inventory."""
    root = Path(repo_root).resolve()
    exclude_patterns = _merge_patterns(HARD_EXCLUDE_GLOBS, config.all_excludes)
    metadata_patterns = tuple(config.metadata_only)

    records: list[FileRecord] = []
    for current_root, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current_root)
        rel_dir = _relative_directory(current_path, root)
        dirnames[:] = [
            name
            for name in sorted(dirnames)
            if not _should_prune_directory(_join_rel_path(rel_dir, name), exclude_patterns)
        ]
        for filename in sorted(filenames):
            file_path = current_path / filename
            if not file_path.is_file():
                continue
            rel_path = normalize_repo_path(file_path, repo_root=root)
            records.append(_build_file_record(file_path, rel_path, exclude_patterns, metadata_patterns))

    return ScanResult(records=tuple(records), stats=_build_scan_stats(records))


def _build_file_record(
    file_path: Path,
    rel_path: str,
    exclude_patterns: tuple[str, ...],
    metadata_patterns: tuple[str, ...],
) -> FileRecord:
    stat_result = file_path.stat()
    extension = file_path.suffix.lower()
    excluded_pattern = _first_matching_pattern(rel_path, exclude_patterns)
    metadata_pattern = _first_matching_pattern(rel_path, metadata_patterns)

    if excluded_pattern is not None:
        index_mode = "excluded"
        included = False
        reason = f"excluded by rule: {excluded_pattern}"
    elif metadata_pattern is not None:
        index_mode = "metadata_only"
        included = True
        reason = f"metadata_only by rule: {metadata_pattern}"
    elif extension in FULL_TEXT_EXTENSIONS:
        index_mode = "full_text"
        included = True
        reason = f"full_text by supported extension: {extension or '<none>'}"
    else:
        index_mode = "metadata_only"
        included = True
        reason = f"metadata_only by default for extension: {extension or '<none>'}"

    sha256 = None
    if _should_hash(index_mode=index_mode, extension=extension, size_bytes=stat_result.st_size):
        sha256 = _compute_sha256(file_path)

    return FileRecord(
        path=rel_path,
        extension=extension,
        size_bytes=stat_result.st_size,
        mtime=normalize_timestamp(stat_result.st_mtime),
        included=included,
        index_mode=index_mode,
        reason=reason,
        sha256=sha256,
    )


def _build_scan_stats(records: list[FileRecord]) -> dict[str, Any]:
    by_extension: dict[str, int] = {}
    by_index_mode = {"full_text": 0, "metadata_only": 0, "excluded": 0}
    latest_mtime: str | None = None
    hashed_files = 0
    included_files = 0
    total_size_bytes = 0

    for record in records:
        by_extension[record.extension] = by_extension.get(record.extension, 0) + 1
        by_index_mode[record.index_mode] += 1
        total_size_bytes += record.size_bytes
        if record.included:
            included_files += 1
        if record.sha256 is not None:
            hashed_files += 1
        if latest_mtime is None or record.mtime > latest_mtime:
            latest_mtime = record.mtime

    return {
        "total_files": len(records),
        "included_files": included_files,
        "excluded_files": len(records) - included_files,
        "hashed_files": hashed_files,
        "total_size_bytes": total_size_bytes,
        "latest_mtime": latest_mtime,
        "by_index_mode": by_index_mode,
        "by_extension": {key: by_extension[key] for key in sorted(by_extension)},
    }


def _relative_directory(current_path: Path, repo_root: Path) -> str:
    relative = current_path.relative_to(repo_root)
    if relative == Path("."):
        return ""
    return normalize_repo_path(relative)


def _join_rel_path(parent: str, child: str) -> str:
    if not parent:
        return normalize_repo_path(child)
    return normalize_repo_path(PurePosixPath(parent) / child)


def _merge_patterns(*pattern_groups: tuple[str, ...]) -> tuple[str, ...]:
    seen: set[str] = set()
    merged: list[str] = []
    for group in pattern_groups:
        for pattern in group:
            if pattern not in seen:
                seen.add(pattern)
                merged.append(pattern)
    return tuple(merged)


def _should_prune_directory(path: str, exclude_patterns: tuple[str, ...]) -> bool:
    pure_path = PurePosixPath(path)
    if any(part in SAFE_PRUNE_DIR_NAMES for part in pure_path.parts):
        return True
    if path in SAFE_PRUNE_PATHS:
        return True
    for pattern in exclude_patterns:
        if _pattern_prunes_directory(path, pattern):
            return True
    return False


def _pattern_prunes_directory(path: str, pattern: str) -> bool:
    if pattern.endswith("/**"):
        prefix = pattern[:-3].rstrip("/")
        return path == prefix or path.startswith(prefix + "/")
    if "*" not in pattern and "?" not in pattern:
        return path == pattern
    return False


def _first_matching_pattern(path: str, patterns: tuple[str, ...]) -> str | None:
    for pattern in patterns:
        if match_repo_glob(path, pattern):
            return pattern
    return None


def _should_hash(*, index_mode: str, extension: str, size_bytes: int) -> bool:
    if index_mode == "excluded":
        return False
    if extension == ".md":
        return True
    return index_mode == "metadata_only" and size_bytes <= SMALL_FILE_HASH_BYTES


def _compute_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()
