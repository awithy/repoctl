"""Generic structured extractor tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from repoctl.extractors import ExtractorError, extract_record_items
from repoctl.markdown import parse_markdown_corpus
from repoctl.models import DocumentRecord, ExtractorBinding, RepoConfig
from repoctl.util import path_to_doc_id


def _document(path: str) -> DocumentRecord:
    return DocumentRecord(
        doc_id=path_to_doc_id(path),
        path=path,
        title=None,
        doc_type="markdown_document",
        domain="repo",
        status="active",
        canonical=True,
        source_kind="markdown",
        extension=".md",
        mtime="2024-01-01T00:00:00Z",
    )


def _extract(root: Path, path: str, content: str, binding: ExtractorBinding):
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(content, encoding="utf-8")
    markdown_result = parse_markdown_corpus(root, [_document(path)])
    config = RepoConfig(version=1, special_extractors=(binding,))
    return extract_record_items(root, config, markdown_result)


def test_markdown_table_records_extracts_generic_items(tmp_path: Path) -> None:
    result = _extract(
        tmp_path,
        "decisions.md",
        """# Decisions

| ID | Title | Status | Owner | Target Date | Related |
| --- | --- | --- | --- | --- | --- |
| DEC-001 | Pick database | Open | Ada | 2024-03-01 | See DEC-002 |
| DEC-002 | Pick cache | Done | Lin | 2024-03-02 |  |
""",
        ExtractorBinding(path="decisions.md", extractor="markdown_table_records", item_kind="decision"),
    )

    assert [item.item_key for item in result.items] == ["DEC-001", "DEC-002"]
    assert result.items[0].title == "Pick database"
    assert result.items[0].status == "open"
    assert result.items[0].owner == "Ada"
    assert result.items[0].target_date == "2024-03-01T00:00:00Z"
    assert result.stats["total_items"] == 2
    assert result.stats["items_by_kind"] == {"decision": 2}
    assert result.reports == {}
    assert any(rel.relation == "references_item" for rel in result.relationships)


def test_section_records_extracts_generic_items(tmp_path: Path) -> None:
    result = _extract(
        tmp_path,
        "tasks.md",
        """# Tasks

## TASK-001

- Title: Write docs
- Status: In progress
- Assignee: Sam
- Due: 2024-05-01
- Depends On: TASK-002

## TASK-002

- Title: Review draft
- Status: Done
""",
        ExtractorBinding(path="tasks.md", extractor="section_records", item_kind="task"),
    )

    assert [item.item_key for item in result.items] == ["TASK-001", "TASK-002"]
    assert result.items[0].title == "Write docs"
    assert result.items[0].status == "in_progress"
    assert result.items[0].owner == "Sam"
    assert result.items[0].target_date == "2024-05-01T00:00:00Z"
    assert any(rel.relation == "depends_on_item" for rel in result.relationships)


def test_unsupported_extractor_name_is_clear(tmp_path: Path) -> None:
    (tmp_path / "notes.md").write_text("# Notes\n", encoding="utf-8")
    markdown_result = parse_markdown_corpus(tmp_path, [_document("notes.md")])
    config = RepoConfig(
        version=1,
        special_extractors=(ExtractorBinding(path="notes.md", extractor="unknown_records", item_kind="note"),),
    )

    with pytest.raises(ExtractorError, match="unsupported extractor.*Supported extractors"):
        extract_record_items(tmp_path, config, markdown_result)
