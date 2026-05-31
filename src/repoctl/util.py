"""Shared helpers for repoctl."""

from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path, PurePosixPath
import re
import unicodedata

RUNTIME_DIRECTORIES = ("generated", "reports")

INDEX_MODES = frozenset({"full_text", "metadata_only", "excluded"})
DOC_STATUSES = frozenset({"approved", "active", "draft", "archived", "unknown"})
SOURCE_KINDS = frozenset({"markdown", "pdf", "docx", "image", "other"})
LINK_TYPES = frozenset({"markdown_link", "repo_path_mention", "external_ref", "filename_mention"})
ENTITY_KINDS = frozenset({"document", "item"})
RELATION_SOURCE_TYPES = frozenset({"extracted", "rule", "curated", "ai_suggested"})
_ITEM_KIND_RE = re.compile(r"^[a-z][a-z0-9_.-]*$")
KNOWLEDGE_SOURCE_TYPES = frozenset({"curated", "ai_suggested", "rejected"})
KNOWLEDGE_STATUSES = frozenset({"suggested", "accepted", "rejected"})

_DOC_STATUS_ALIASES = {
    "approve": "approved",
    "approved_snapshot": "approved",
    "current": "active",
    "in_force": "active",
    "live": "active",
    "wip": "draft",
    "working": "draft",
    "archive": "archived",
    "inactive": "archived",
    "n_a": "unknown",
    "na": "unknown",
}

_SEMANTIC_ID_RE = re.compile(r"^[A-Z][A-Z0-9_]*-\d{1,4}[A-Z]?$")


def ensure_runtime_directories(repo_root: Path) -> dict[str, Path]:
    """Create disposable runtime directories under index/."""
    index_root = repo_root / "index"
    paths = {name: index_root / name for name in RUNTIME_DIRECTORIES}
    for path in paths.values():
        path.mkdir(parents=True, exist_ok=True)
    return paths


def normalize_glob(pattern: str) -> str:
    """Normalize a repo-relative glob pattern to stable POSIX form."""
    value = str(pattern).strip().replace("\\", "/")
    if not value:
        raise ValueError("glob pattern must not be empty")
    while value.startswith("./"):
        value = value[2:]
    if ".." in PurePosixPath(value).parts:
        raise ValueError(f"glob pattern must not traverse upward: {pattern!r}")
    return value


def normalize_repo_path(path: str | Path, repo_root: str | Path | None = None) -> str:
    """Normalize a repo path to a relative POSIX path."""
    candidate = Path(path)
    if candidate.is_absolute():
        if repo_root is None:
            raise ValueError(f"absolute path requires repo_root: {path!r}")
        repo_root_path = Path(repo_root).resolve()
        try:
            candidate = candidate.resolve().relative_to(repo_root_path)
        except ValueError as exc:
            raise ValueError(f"path is outside repo root {repo_root_path}: {path!r}") from exc
    value = candidate.as_posix().strip()
    while value.startswith("./"):
        value = value[2:]
    if not value or value == ".":
        raise ValueError("repo path must not be empty")
    pure = PurePosixPath(value)
    if pure.is_absolute() or ".." in pure.parts:
        raise ValueError(f"repo path must stay within the repository: {path!r}")
    return pure.as_posix()


def normalize_extension(extension: str | None) -> str:
    """Normalize an extension to lowercase, including the leading dot when present."""
    if not extension:
        return ""
    value = str(extension).strip().lower()
    if not value:
        return ""
    if not value.startswith("."):
        value = f".{value}"
    return value


def normalize_timestamp(value: datetime | int | float | str) -> str:
    """Normalize timestamps to UTC RFC 3339 format with a trailing Z."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)):
        dt = datetime.fromtimestamp(value, tz=timezone.utc)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("timestamp string must not be empty")
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    else:
        raise ValueError(f"unsupported timestamp value: {value!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_anchor(text: str | None) -> str | None:
    """Normalize a heading anchor to a stable slug-like value."""
    if text is None:
        return None
    value = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode("ascii")
    value = value.strip().lower().replace("_", " ")
    value = re.sub(r"[^a-z0-9\-\s]", "", value)
    value = re.sub(r"\s+", "-", value)
    value = re.sub(r"-+", "-", value).strip("-")
    return value or None


def normalize_semantic_id(value: str | None) -> str | None:
    """Normalize generic semantic IDs such as TASK-001 or DEC-002."""
    if value is None:
        return None
    text = str(value).strip().upper().replace("–", "-").replace("—", "-")
    text = re.sub(r"\s+", "", text)
    if not text:
        return None
    if not _SEMANTIC_ID_RE.fullmatch(text):
        raise ValueError(f"invalid semantic ID format: {value!r}")
    return text


def normalize_item_kind(value: str | None) -> str:
    """Normalize and validate a generic extracted item kind token."""
    if value is None:
        raise ValueError("item kind must not be null")
    text = str(value).strip().lower()
    if not text:
        raise ValueError("item kind must not be empty")
    if not _ITEM_KIND_RE.fullmatch(text):
        raise ValueError(
            "item kind must start with a letter and contain only lowercase letters, "
            "digits, dots, underscores, or hyphens"
        )
    return text


def normalize_item_key(value: str | None) -> str:
    """Normalize a deterministic item key.

    Semantic IDs remain uppercase. Other stable keys are normalized to a lowercase
    slug so extractor-specific deterministic IDs can coexist with semantic IDs.
    """
    if value is None:
        raise ValueError("item key must not be null")
    text = str(value).strip().replace("–", "-").replace("—", "-")
    if not text:
        raise ValueError("item key must not be empty")
    if is_semantic_id(text):
        normalized = normalize_semantic_id(text)
        assert normalized is not None
        return normalized
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    ascii_text = ascii_text.strip().lower().replace("/", "-")
    ascii_text = re.sub(r"\s+", "-", ascii_text)
    ascii_text = re.sub(r"[^a-z0-9._-]", "-", ascii_text)
    ascii_text = re.sub(r"-+", "-", ascii_text).strip("-.")
    if not ascii_text:
        raise ValueError(f"item key did not normalize to a usable value: {value!r}")
    return ascii_text


def is_semantic_id(value: str | None) -> bool:
    """Return True when a value looks like a supported semantic ID."""
    if value is None:
        return False
    text = str(value).strip().upper().replace("–", "-").replace("—", "-")
    text = re.sub(r"\s+", "", text)
    return bool(_SEMANTIC_ID_RE.fullmatch(text))


def normalize_status(
    value: str | None,
    *,
    allowed_values: frozenset[str] | set[str] | tuple[str, ...] = DOC_STATUSES,
    aliases: dict[str, str] | None = None,
    default: str | None = None,
) -> str:
    """Normalize a status string into a stable lowercase enum value."""
    if value is None:
        if default is not None:
            return default
        raise ValueError("status value must not be null")
    text = str(value).strip().lower()
    if not text:
        if default is not None:
            return default
        raise ValueError("status value must not be empty")
    normalized = re.sub(r"[\s\-/]+", "_", text)
    alias_map = dict(_DOC_STATUS_ALIASES)
    if aliases:
        alias_map.update({k.strip().lower(): v for k, v in aliases.items()})
    normalized = alias_map.get(normalized, normalized)
    allowed = set(allowed_values)
    if normalized not in allowed:
        choices = ", ".join(sorted(allowed))
        raise ValueError(f"status must be one of: {choices}; got {value!r}")
    return normalized


def path_to_doc_id(path: str | Path, repo_root: str | Path | None = None) -> str:
    """Build a deterministic document ID from a repo-relative path."""
    return f"doc:{normalize_repo_path(path, repo_root=repo_root)}"


def match_repo_glob(path: str | Path, pattern: str) -> bool:
    """Return True when a repo-relative path matches a normalized repo glob."""
    normalized_path = normalize_repo_path(path)
    normalized_pattern = normalize_glob(pattern)
    return bool(_glob_regex(normalized_pattern).fullmatch(normalized_path))


@lru_cache(maxsize=512)
def _glob_regex(pattern: str) -> re.Pattern[str]:
    regex_parts: list[str] = ["^"]
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if index + 1 < len(pattern) and pattern[index + 1] == "*":
                index += 2
                if index < len(pattern) and pattern[index] == "/":
                    index += 1
                    regex_parts.append("(?:.*/)?")
                else:
                    regex_parts.append(".*")
                continue
            regex_parts.append("[^/]*")
            index += 1
            continue
        if char == "?":
            regex_parts.append("[^/]")
            index += 1
            continue
        regex_parts.append(re.escape(char))
        index += 1
    regex_parts.append("$")
    return re.compile("".join(regex_parts))
