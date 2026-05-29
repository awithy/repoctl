"""Configuration loading for repoctl."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from repoctl.models import (
    CanonicalityRule,
    ClassificationRule,
    ExtractorBinding,
    OverrideRecord,
    RepoConfig,
    StatusRule,
)
from repoctl.util import normalize_glob, normalize_repo_path


class ConfigError(ValueError):
    """Raised when repoctl configuration files are missing or invalid."""


_ALLOWED_RULES_KEYS = {
    "version",
    "exclude",
    "metadata_only",
    "classification_rules",
    "canonicality_rules",
    "status_rules",
    "special_extractors",
}


def load_repo_config(repo_root: str | Path) -> RepoConfig:
    """Load and validate the repoctl config bundle under index/config/."""
    root = Path(repo_root).resolve()
    config_root = root / "index" / "config"
    rules_path = config_root / "rules.yaml"
    ignore_path = config_root / "ignore-globs.txt"
    aliases_path = config_root / "aliases.json"
    overrides_path = config_root / "overrides.jsonl"

    rules_data = _load_rules_yaml(rules_path)
    ignore_globs = _load_ignore_globs(ignore_path)
    aliases = _load_aliases(aliases_path)
    overrides = _load_overrides(overrides_path)

    return RepoConfig(
        version=_require_int(rules_data.get("version"), "rules.yaml:version"),
        exclude=tuple(_read_glob_list(rules_data, "exclude", "rules.yaml:exclude")),
        metadata_only=tuple(_read_glob_list(rules_data, "metadata_only", "rules.yaml:metadata_only")),
        classification_rules=tuple(_load_classification_rules(rules_data)),
        canonicality_rules=tuple(_load_canonicality_rules(rules_data)),
        status_rules=tuple(_load_status_rules(rules_data)),
        special_extractors=tuple(_load_special_extractors(rules_data)),
        ignore_globs=tuple(ignore_globs),
        aliases=aliases,
        overrides=tuple(overrides),
    )


def _load_rules_yaml(path: Path) -> dict[str, Any]:
    data = _load_yaml(path)
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a YAML mapping at the top level")
    unknown = sorted(set(data) - _ALLOWED_RULES_KEYS)
    if unknown:
        raise ConfigError(f"{path}: unknown top-level keys: {', '.join(unknown)}")
    if "version" not in data:
        raise ConfigError(f"{path}: missing required key 'version'")
    return data


def _load_ignore_globs(path: Path) -> list[str]:
    if not path.exists():
        raise ConfigError(f"missing config file: {path}")
    globs: list[str] = []
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            globs.append(normalize_glob(stripped))
        except ValueError as exc:
            raise ConfigError(f"{path}:{line_number}: {exc}") from exc
    return globs


def _load_aliases(path: Path) -> dict[str, str]:
    data = _load_json(path)
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a JSON object mapping aliases to targets")
    aliases: dict[str, str] = {}
    for raw_alias, raw_target in data.items():
        if not isinstance(raw_alias, str):
            raise ConfigError(f"{path}: alias keys must be strings")
        alias = raw_alias.strip()
        if not alias:
            raise ConfigError(f"{path}: alias keys must not be empty")
        if not isinstance(raw_target, str):
            raise ConfigError(f"{path}: alias target for {alias!r} must be a string")
        target = raw_target.strip()
        if not target:
            raise ConfigError(f"{path}: alias target for {alias!r} must not be empty")
        if target.startswith(("doc:", "item:")):
            aliases[alias] = target
        else:
            try:
                aliases[alias] = normalize_repo_path(target)
            except ValueError as exc:
                raise ConfigError(f"{path}: alias target for {alias!r}: {exc}") from exc
    return aliases


def _load_overrides(path: Path) -> list[OverrideRecord]:
    if not path.exists():
        raise ConfigError(f"missing config file: {path}")
    overrides: list[OverrideRecord] = []
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{path}:{line_number}: invalid JSON: {exc.msg}") from exc
        if not isinstance(payload, dict):
            raise ConfigError(f"{path}:{line_number}: override entry must be a JSON object")
        target_keys = [key for key in ("path", "doc_id", "item_id") if key in payload and payload.get(key)]
        if len(target_keys) != 1:
            raise ConfigError(f"{path}:{line_number}: override requires exactly one of path, doc_id, or item_id")
        if "set" not in payload:
            raise ConfigError(f"{path}:{line_number}: override is missing required 'set' object")
        if not isinstance(payload["set"], dict) or not payload["set"]:
            raise ConfigError(f"{path}:{line_number}: override 'set' must be a non-empty object")
        reason = payload.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ConfigError(f"{path}:{line_number}: override requires a non-empty string 'reason'")
        try:
            overrides.append(
                OverrideRecord(
                    path=payload.get("path"),
                    doc_id=payload.get("doc_id"),
                    item_id=payload.get("item_id"),
                    set_fields=payload["set"],
                    reason=reason,
                )
            )
        except ValueError as exc:
            raise ConfigError(f"{path}:{line_number}: {exc}") from exc
    return overrides


def _load_classification_rules(rules_data: dict[str, Any]) -> list[ClassificationRule]:
    entries = _require_list(rules_data.get("classification_rules", []), "rules.yaml:classification_rules")
    rules: list[ClassificationRule] = []
    for index, entry in enumerate(entries):
        location = f"rules.yaml:classification_rules[{index}]"
        mapping = _require_mapping(entry, location)
        try:
            rules.append(
                ClassificationRule(
                    path_glob=_require_string(mapping.get("path_glob"), f"{location}.path_glob"),
                    doc_type=_require_string(mapping.get("doc_type"), f"{location}.doc_type"),
                    domain=_require_string(mapping.get("domain"), f"{location}.domain"),
                    canonical=_optional_bool(mapping.get("canonical"), f"{location}.canonical"),
                    status=_optional_string(mapping.get("status"), f"{location}.status"),
                    source_kind=_optional_string(mapping.get("source_kind"), f"{location}.source_kind"),
                    index_mode=_optional_string(mapping.get("index_mode"), f"{location}.index_mode") or "full_text",
                    note=_optional_string(mapping.get("note"), f"{location}.note"),
                )
            )
        except ValueError as exc:
            raise ConfigError(f"{location}: {exc}") from exc
    return rules


def _load_canonicality_rules(rules_data: dict[str, Any]) -> list[CanonicalityRule]:
    entries = _require_list(rules_data.get("canonicality_rules", []), "rules.yaml:canonicality_rules")
    rules: list[CanonicalityRule] = []
    for index, entry in enumerate(entries):
        location = f"rules.yaml:canonicality_rules[{index}]"
        mapping = _require_mapping(entry, location)
        try:
            rules.append(
                CanonicalityRule(
                    path_glob=_require_string(mapping.get("path_glob"), f"{location}.path_glob"),
                    canonical=_require_bool(mapping.get("canonical"), f"{location}.canonical"),
                )
            )
        except ValueError as exc:
            raise ConfigError(f"{location}: {exc}") from exc
    return rules


def _load_status_rules(rules_data: dict[str, Any]) -> list[StatusRule]:
    entries = _require_list(rules_data.get("status_rules", []), "rules.yaml:status_rules")
    rules: list[StatusRule] = []
    for index, entry in enumerate(entries):
        location = f"rules.yaml:status_rules[{index}]"
        mapping = _require_mapping(entry, location)
        try:
            rules.append(
                StatusRule(
                    path_glob=_require_string(mapping.get("path_glob"), f"{location}.path_glob"),
                    status=_require_string(mapping.get("status"), f"{location}.status"),
                )
            )
        except ValueError as exc:
            raise ConfigError(f"{location}: {exc}") from exc
    return rules


def _load_special_extractors(rules_data: dict[str, Any]) -> list[ExtractorBinding]:
    entries = _require_list(rules_data.get("special_extractors", []), "rules.yaml:special_extractors")
    bindings: list[ExtractorBinding] = []
    for index, entry in enumerate(entries):
        location = f"rules.yaml:special_extractors[{index}]"
        mapping = _require_mapping(entry, location)
        try:
            bindings.append(
                ExtractorBinding(
                    path=_require_string(mapping.get("path"), f"{location}.path"),
                    extractor=_require_string(mapping.get("extractor"), f"{location}.extractor"),
                    item_kind=_optional_string(mapping.get("item_kind"), f"{location}.item_kind"),
                )
            )
        except ValueError as exc:
            raise ConfigError(f"{location}: {exc}") from exc
    return bindings


def _read_glob_list(data: dict[str, Any], key: str, location: str) -> list[str]:
    entries = _require_list(data.get(key, []), location)
    globs: list[str] = []
    for index, entry in enumerate(entries):
        item_location = f"{location}[{index}]"
        text = _require_string(entry, item_location)
        try:
            globs.append(normalize_glob(text))
        except ValueError as exc:
            raise ConfigError(f"{item_location}: {exc}") from exc
    return globs


def _load_yaml(path: Path) -> Any:
    if not path.exists():
        message = f"missing config file: {path}"
        if path.name == "rules.yaml" and path.parent.name == "config":
            message += ". Run `repoctl init` from the repository root to create the default scaffold."
        raise ConfigError(message)
    try:
        with path.open("r", encoding="utf-8") as handle:
            return yaml.safe_load(handle) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML: {exc}") from exc


def _load_json(path: Path) -> Any:
    if not path.exists():
        raise ConfigError(f"missing config file: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8") or "{}")
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path}: invalid JSON: {exc.msg}") from exc


def _require_mapping(value: Any, location: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(f"{location}: expected an object")
    return value


def _require_list(value: Any, location: str) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ConfigError(f"{location}: expected a list")
    return value


def _require_string(value: Any, location: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{location}: expected a non-empty string")
    return value.strip()


def _optional_string(value: Any, location: str) -> str | None:
    if value is None:
        return None
    return _require_string(value, location)


def _require_bool(value: Any, location: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{location}: expected a boolean")
    return value


def _optional_bool(value: Any, location: str) -> bool | None:
    if value is None:
        return None
    return _require_bool(value, location)


def _require_int(value: Any, location: str) -> int:
    if not isinstance(value, int):
        raise ConfigError(f"{location}: expected an integer")
    return value
