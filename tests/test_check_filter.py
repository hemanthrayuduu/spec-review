"""scripts/check_filter.py: the reading rule measured on real books, with no model call (2026-12-29)."""

import json
from pathlib import Path

from typer.testing import CliRunner

from scripts.check_filter import app, measure, problems
from spec_review.filter.relevance import decide, load_product_map
from spec_review.models import CrossRef, SegmentResult
from tests.block_fixtures import sec
from tests.pdf_fixtures import make_pdf

OWN = sec("46 21 00", "BAND SCREENS", ["A. Openings shall not exceed 6 mm."])
COAT = sec("09 90 00", "PAINTING", ["A. Coats shall be two."])
PUMPS = sec("43 23 13", "PUMPS", ["A. Seals shall be mechanical.", "B. The band screen drain shall be pumped."]
            + ["C. Pipe shall be ductile iron."] * 60)
PUMPS = PUMPS.model_copy(update={"blocks": [b.model_copy(update={"paragraph_path": f"1.01.{b.text[0]}"}) if b.text[1] == "." else b
                                            for b in PUMPS.blocks]})
SEG = SegmentResult(package_id="p", sections=[OWN, COAT, PUMPS], xrefs=[
    CrossRef(from_section_id=OWN.section_id, to_number="09 90 00", to_section_id=COAT.section_id, doc_id="specs", page=1,
             source_text="per Section 09 90 00")])


def test_a_book_is_counted_before_and_after() -> None:
    book = measure(SEG, decide(SEG.sections, SEG.xrefs, load_product_map()), load_product_map(), pages=9)
    assert (book.pages, book.sections, book.read_in_full, book.read_in_part, book.not_read) == (9, 3, 2, 1, 0)
    assert book.own_sections == ["46 21 00 BAND SCREENS"]
    assert (book.sentences_before, book.sentences_after) == (64, 3)
    assert book.problems == []


def test_the_check_fails_when_one_of_our_sections_is_limited() -> None:
    good = decide(SEG.sections, SEG.xrefs, load_product_map())
    limited = [d.model_copy(update={"mentions_only": True}) for d in good]
    assert problems(SEG, limited, load_product_map()) == ["46 21 00 BAND SCREENS is ours and is not read in full",
                                                          "09 90 00 PAINTING is named by one of ours and is not read in full"]
    dropped = [d.model_copy(update={"keep": False, "mentions_only": False}) for d in good]
    assert len(problems(SEG, dropped, load_product_map())) == 2


def test_the_command_writes_the_books_and_exits_cleanly(tmp_path: Path) -> None:
    make_pdf(tmp_path / "book/specs.pdf", ["<p>SECTION 46 21 00</p><p>BAND SCREENS</p><p>1.01 SCREENS</p>"
                                           "<p>A. Openings shall not exceed 6 mm.</p>"])
    out = tmp_path / "books.json"
    result = CliRunner().invoke(app, [str(tmp_path / "book"), "--out", str(out), "--cache-dir", str(tmp_path / "cache")])
    assert result.exit_code == 0, result.output
    assert json.loads(out.read_text())["book"]["read_in_full"] == 1


def test_a_folder_with_nothing_in_it_fails_the_check(tmp_path: Path) -> None:
    """2026-12-29: a mistyped folder name was measured as a book of 0 pages with no problems."""
    result = CliRunner().invoke(app, [str(tmp_path / "typo"), "--cache-dir", str(tmp_path / "cache")])
    assert result.exit_code == 1 and "no page was read" in result.output
