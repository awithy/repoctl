"""Generic item mention linker tests."""

from __future__ import annotations

from pathlib import Path

from repoctl.extractors import extract_record_items
from repoctl.linker import resolve_links_and_relationships
from repoctl.markdown import parse_markdown_corpus
from repoctl.models import DocumentRecord, ExtractorBinding, FileRecord, RepoConfig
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


def _file(path: str) -> FileRecord:
    return FileRecord(
        path=path,
        extension=".md",
        size_bytes=1,
        mtime="2024-01-01T00:00:00Z",
        included=True,
        index_mode="full_text",
        reason="test",
    )


def test_item_mentions_resolve_to_actual_extracted_item_keys(tmp_path: Path) -> None:
    (tmp_path / "tasks.md").write_text(
        """# Tasks

## TASK-001

- Title: Write docs
- Status: Open
""",
        encoding="utf-8",
    )
    (tmp_path / "decisions.md").write_text(
        """# Decisions

| ID | Title | Status |
| --- | --- | --- |
| decision-alpha | Pick database | Open |
""",
        encoding="utf-8",
    )
    (tmp_path / "notes.md").write_text(
        """# Notes

This mentions TASK-001 and `decision-alpha`.
""",
        encoding="utf-8",
    )
    documents = [_document("tasks.md"), _document("decisions.md"), _document("notes.md")]
    markdown_result = parse_markdown_corpus(tmp_path, documents)
    extraction_result = extract_record_items(
        tmp_path,
        RepoConfig(
            version=1,
            special_extractors=(
                ExtractorBinding(path="tasks.md", extractor="section_records", item_kind="task"),
                ExtractorBinding(path="decisions.md", extractor="markdown_table_records", item_kind="decision"),
            ),
        ),
        markdown_result,
    )

    result = resolve_links_and_relationships(
        tmp_path,
        [_file("tasks.md"), _file("decisions.md"), _file("notes.md")],
        markdown_result.documents,
        markdown_result.headings,
        markdown_result.links,
        markdown_result.semantic_id_mentions,
        extraction_result.items,
    )

    note_relationships = {
        relationship.to_id
        for relationship in result.relationships
        if relationship.from_id == "doc:notes.md" and relationship.relation == "mentions_item"
    }
    assert "item:task:TASK-001" in note_relationships
    assert "item:decision:decision-alpha" in note_relationships
    assert {
        relationship.to_id for relationship in result.relationships if relationship.relation == "mentions_item"
    } == {"item:task:TASK-001", "item:decision:decision-alpha"}


def test_unresolved_item_mentions_are_generic(tmp_path: Path) -> None:
    (tmp_path / "notes.md").write_text("# Notes\n\nSee TASK-999.\n", encoding="utf-8")
    documents = [_document("notes.md")]
    markdown_result = parse_markdown_corpus(tmp_path, documents)

    result = resolve_links_and_relationships(
        tmp_path,
        [_file("notes.md")],
        markdown_result.documents,
        markdown_result.headings,
        markdown_result.links,
        markdown_result.semantic_id_mentions,
        (),
    )

    assert [(entry.semantic_id, entry.reason) for entry in result.unresolved_item_ids] == [
        ("TASK-999", "item key did not match any extracted item")
    ]
