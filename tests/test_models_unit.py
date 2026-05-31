"""Generic model validation tests."""

from __future__ import annotations

import pytest

from repoctl.models import ExtractorBinding, RecordItem


def test_record_item_accepts_generic_item_kinds() -> None:
    item = RecordItem(
        item_id="item:decision:DEC-002",
        item_kind="Decision",
        item_key="DEC-002",
        title="Choose storage backend",
        parent_doc_id="doc:notes.md",
        parent_path="notes.md",
        anchor=None,
        status="open",
        owner=None,
        priority=None,
        target_date=None,
        review_date=None,
        fields_json={},
        line_start=1,
        line_end=3,
    )

    assert item.item_kind == "decision"
    assert item.item_key == "DEC-002"


def test_extractor_binding_accepts_generic_configured_item_kind() -> None:
    binding = ExtractorBinding(path="notes.md", extractor="markdown_table_records", item_kind="meeting_note")

    assert binding.item_kind == "meeting_note"


@pytest.mark.parametrize("item_kind", ["", "123task", "task kind", "../task"])
def test_item_kind_rejects_empty_or_unsafe_tokens(item_kind: str) -> None:
    with pytest.raises(ValueError):
        ExtractorBinding(path="notes.md", extractor="section_records", item_kind=item_kind)
