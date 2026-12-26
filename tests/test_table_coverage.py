"""The table check compares token counts, not word sets (review 2026-12-02, item 22).

A cost table repeats numbers ("12,000" in four cells). With sets, dropping three of the four went unnoticed, and the
rows replaced the page's text lines although they had lost cells (seen on a Sandy addendum cost table).
"""

import logging

import pytest

from spec_review.ingest import _covered_regions, _Document
from spec_review.ingest.pdf_local import RawLine
from spec_review.ingest.tables import TableExtraction
from spec_review.models import Block, PageInfo

REGION = (0.0, 0.0, 600.0, 400.0)


def _doc(line_text: str, row_text: str) -> _Document:
    line = RawLine("d", 1, (10.0, 10.0, 500.0, 24.0), line_text, 10.0, False, "text")
    row = Block(doc_id="d", page=1, bbox=(10.0, 10.0, 500.0, 24.0), text=row_text, kind="table_row")
    return _Document([PageInfo(doc_id="d", page=1, status="text", char_count=len(line_text))], [line], {},
                     TableExtraction([row], {1: [REGION]}))


def test_rows_that_keep_every_token_use_the_region() -> None:
    text = " ".join(["Unit Cost 12,000"] * 4 + [f"item{i}" for i in range(20)])
    assert _covered_regions(_doc(text, text)) == {1: [REGION]}


def test_a_repeated_number_dropped_from_the_rows_keeps_the_text_lines(caplog: pytest.LogCaptureFixture) -> None:
    items = " ".join(f"item{i}" for i in range(40))
    text = f"{items} " + " ".join(["12,000"] * 8)
    rows = f"{items} 12,000"  # the same word set, but seven of the eight values are gone
    with caplog.at_level(logging.INFO, logger="spec_review.ingest"):
        assert _covered_regions(_doc(text, rows)) == {}
    assert "12" in caplog.text and "7" in caplog.text  # what is missing is logged
