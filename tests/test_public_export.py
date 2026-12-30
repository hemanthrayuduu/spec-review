"""What a finished review says about its own gaps (open upload, 2026-12-25). A visitor sees no logs, so whatever the
review could not cover has to be on the page (CLAUDE.md rule 9)."""

import json
from pathlib import Path

import pymupdf
import pytest

from open_fixtures import add_open
from run_fixtures import R_COMPLY, R_DEVIATION, make_package, make_run
from spec_review.llm.client import LLMBudgetError
from spec_review.models import CoverageReport, FilterResult, SectionDecision
from spec_review.public import export
from spec_review.public.export import ReviewInfo, gaps, write_review
from spec_review.review.run_view import load_run
from spec_review.runs import RunWriter
from test_export_demo import demo_run

INFO = ReviewInfo(slug="abc", title="My bid", kind="upload", about="Your upload: 1 file, 2 pages.")


def _coverage(run: Path, **found: object) -> None:
    counts = dict.fromkeys(("pages_total", "pages_text", "pages_ocr", "pages_blank", "blocks_total", "blocks_unassigned",
                            "removed_header_footer_lines", "sections_total", "sections_kept", "pages_in_kept_sections",
                            "unparsed_addendum_items", "unresolved_xrefs", "silent_drops"), 0)
    RunWriter(run.name, root=run.parent).write("coverage", CoverageReport(package_id="pkg", **(counts | found)))  # type: ignore[arg-type]


def _reasons(run: Path, reason: str, *req_ids: str) -> None:
    match = json.loads((run / "match.json").read_text())
    for r in match["results"]:
        if r["req_id"] in req_ids:
            r |= {"status": "needs_engineer", "reason": reason, "evidence_ids": [], "confidence": 0.0}
    (run / "match.json").write_text(json.dumps(match))


def test_a_complete_review_has_no_gaps(tmp_path: Path) -> None:
    assert gaps(load_run(demo_run(tmp_path), {})) == []


def test_unread_files_and_pages_are_named(tmp_path: Path) -> None:
    run = demo_run(tmp_path)
    _coverage(run, skipped_files=["plans.pdf: the file is encrypted"],
              needs_ocr_pages=["specs:3", "specs:9", "specs:4", "bid_form:1"])
    first, second = gaps(load_run(run, {}))
    assert first == "plans.pdf wasn't read: the file is encrypted."
    assert second == "4 scanned pages couldn't be read: bid_form page 1; specs pages 3, 4, 9."


def test_a_review_that_reached_its_spending_limit_says_what_was_left(tmp_path: Path) -> None:
    run = demo_run(tmp_path)
    _reasons(run, f"judge call failed: {LLMBudgetError(3.0)}", R_COMPLY, R_DEVIATION)
    [gap] = gaps(load_run(run, {}))
    assert "spending limit" in gap and "2 requirements weren't judged" in gap and "smaller package" in gap


def test_failed_calls_are_counted(tmp_path: Path) -> None:
    run = demo_run(tmp_path)
    add_open(run, groups_failed=2)
    _reasons(run, "judge call failed: LLM call for prompt 'judge_v9' failed: 500", R_COMPLY)
    text = " ".join(gaps(load_run(run, {})))
    assert "2 parts of the text got no answer from the model" in text and "1 requirement wasn't judged" in text


@pytest.mark.parametrize(("skipped", "says"), [(True, "listed but not judged"), (False, "")])
def test_a_match_that_did_not_happen_is_said(tmp_path: Path, skipped: bool, says: str) -> None:
    run = make_run(tmp_path / "runs", make_package(tmp_path), skipped=skipped)
    assert any(says in g for g in gaps(load_run(run, {}))) if says else gaps(load_run(run, {})) == []


def test_two_files_with_similar_names_keep_their_own_pages(tmp_path: Path) -> None:
    """Review, 2026-12-25: "spec.v2.pdf" and "spec_v2.pdf" got one picture between them, so a requirement of one was
    shown on a page of the other, and nothing said so."""
    run = demo_run(tmp_path)
    for name, width in (("spec.v2", 300), ("spec_v2", 500)):
        with pymupdf.open() as doc:
            doc.new_page(width=width, height=400).insert_text((72, 72), f"The page of {name}")
            doc.save(tmp_path / "pkg" / f"{name}.pdf")
    extract = json.loads((run / "extract.json").read_text())
    for r, doc_id in zip(extract["requirements"], ("spec.v2", "spec_v2", "spec_v2"), strict=True):
        r |= {"doc_id": doc_id, "page": 1}
    (run / "extract.json").write_text(json.dumps(extract))
    out = write_review(load_run(run, {}), INFO, tmp_path / "out", run_dir=run)
    pages = {p["doc"]: p for p in json.loads((out / "review.json").read_text())["pages"]}
    assert pages["spec.v2"]["src"] != pages["spec_v2"]["src"]
    for doc_id, page in pages.items():
        with pymupdf.open(out / page["src"]) as picture:
            assert round(picture[0].rect.width / picture[0].rect.height, 2) == {"spec.v2": 0.75, "spec_v2": 1.25}[doc_id]


def _specs(tmp_path: Path, *heights: float) -> None:
    """The package's specs.pdf with pages of these heights in place of its own."""
    with pymupdf.open() as doc:
        for height in heights:
            doc.new_page(width=100, height=height).insert_text((10, 90), "Screens shall be steel.", fontsize=6)
        doc.save(tmp_path / "pkg" / "specs.pdf")


def test_a_very_tall_page_still_gets_a_picture(tmp_path: Path) -> None:
    run = demo_run(tmp_path)
    _specs(tmp_path, 50_000, 700)
    data = json.loads((write_review(load_run(run, {}), INFO, tmp_path / "out", run_dir=run) / "review.json").read_text())
    assert [p["page"] for p in data["pages"]] == [1, 2] and data["pages"][0]["h"] <= 65_500 and data["gaps"] == []


def test_a_huge_page_gets_a_smaller_picture(tmp_path: Path) -> None:
    """Security review, 2026-12-25: a 250 KB file became 12 MB for each of its pages, and 45 such uploads filled the storage."""
    run = demo_run(tmp_path)
    with pymupdf.open() as doc:
        for side in (3000, 700):
            doc.new_page(width=side, height=side).insert_text((10, 90), "Screens shall be steel.")
        doc.save(tmp_path / "pkg" / "specs.pdf")
    data = json.loads((write_review(load_run(run, {}), INFO, tmp_path / "out", run_dir=run) / "review.json").read_text())
    huge, usual = data["pages"]
    assert 5_000_000 < huge["w"] * huge["h"] <= 6_000_000 and abs(usual["w"] - 700 / 72 * 110) < 2


def test_the_pictures_of_one_review_stop_at_a_limit_and_the_rest_are_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = demo_run(tmp_path)
    _specs(tmp_path, 700, 700)
    whole = write_review(load_run(run, {}), INFO, tmp_path / "whole", run_dir=run)
    one = max(p.stat().st_size for p in (whole / "pages").iterdir())
    monkeypatch.setattr(export, "MOST_PICTURES", int(1.5 * one))
    out = write_review(load_run(run, {}), INFO, tmp_path / "out", run_dir=run)
    data = json.loads((out / "review.json").read_text())
    assert [p["page"] for p in data["pages"]] == [1] and len(list((out / "pages").iterdir())) == 1 and data["total"] == 3
    assert data["gaps"] == ["1 page couldn't be drawn, so its requirements have no picture here: specs page 2."]


def test_a_page_that_cannot_be_drawn_is_named_and_the_review_is_published(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The review is paid for by then. One odd page must not cost the visitor all of it."""
    run, real = demo_run(tmp_path), pymupdf.Page.get_pixmap

    def draw(page: pymupdf.Page, **options: object) -> pymupdf.Pixmap:
        if page.number == 0:
            raise RuntimeError("malloc failed")
        return real(page, **options)
    monkeypatch.setattr(pymupdf.Page, "get_pixmap", draw)
    data = json.loads((write_review(load_run(run, {}), INFO, tmp_path / "out", run_dir=run) / "review.json").read_text())
    assert [p["page"] for p in data["pages"]] == [2] and data["total"] == 3
    assert data["gaps"] == ["1 page couldn't be drawn, so its requirements have no picture here: specs page 1."]


def test_a_package_with_nothing_for_the_company_says_so(tmp_path: Path) -> None:
    run = demo_run(tmp_path)
    (run / "extract.json").write_text(json.dumps({"package_id": "pkg", "requirements": []}))
    [gap] = gaps(load_run(run, {}))
    assert "No requirement was found" in gap


@pytest.mark.parametrize("found", [True, False])
def test_sentences_nobody_settled_are_counted(tmp_path: Path, found: bool) -> None:
    """The model answered but left sentences out. "No requirement was found" alone would hide that (rule 9)."""
    run = demo_run(tmp_path)
    add_open(run)
    if not found:
        extract = json.loads((run / "extract.json").read_text())
        (run / "extract.json").write_text(json.dumps(extract | {"requirements": []}))
    view = load_run(run, {})
    assert len(view.open_candidates) == 2 and (len(view.items) > 0) == found
    text = " ".join(gaps(view))
    assert "2 sentences" in text and "may be a requirement" in text and "brief" in text
    assert ("No requirement was found" in text) == (not found)


def test_a_dismissed_sentence_that_says_shall_is_shown_with_the_reason(tmp_path: Path) -> None:
    """Security review, 2026-12-25: text in a bid can talk the model into dismissing a requirement. The visitor saw nothing of
    it (CLAUDE.md rule 9)."""
    run = demo_run(tmp_path)
    add_open(run)
    data = json.loads((write_review(load_run(run, {}), INFO, tmp_path / "out", run_dir=run) / "review.json").read_text())
    assert data["dismissed"] == [{"doc": "specs", "page": 2, "path": "2.01.D", "text": "Spare parts shall be stocked on site.",
                                  "reason": "general note"}]


def test_the_review_carries_its_gaps_and_the_sections_it_left_out(tmp_path: Path) -> None:
    run = demo_run(tmp_path)
    segment = json.loads((run / "addenda.json").read_text())
    segment["sections"].append(segment["sections"][0] | {"section_id": "specs#2", "number": "31 00 00", "title": "EARTHWORK",
                                                         "page_start": 2, "page_end": 2, "blocks": []})
    (run / "addenda.json").write_text(json.dumps(segment))
    RunWriter(run.name, root=run.parent).write("filter", FilterResult(package_id="pkg", decisions=[
        SectionDecision(section_id="specs#1", number="46 61 00", title="MEMBRANES", keep=True, reasons=["prefix"], method="rule"),
        SectionDecision(section_id="specs#2", number="31 00 00", title="EARTHWORK", keep=False, reasons=["none"], method="rule")]))
    write_review(load_run(run, {}), INFO, tmp_path / "out/abc", run_dir=run)
    data = json.loads((tmp_path / "out/abc/review.json").read_text())
    assert data["kind"] == "upload" and data["gaps"] == []
    assert data["brief"]["left_out"] == [{"number": "31 00 00", "title": "EARTHWORK", "doc": "specs", "pages": [2, 2]}]


def test_the_review_lists_the_sections_it_read_in_part(tmp_path: Path) -> None:
    run = demo_run(tmp_path)
    old = json.loads((write_review(load_run(run, {}), INFO, tmp_path / "old", run_dir=run) / "review.json").read_text())
    assert old["brief"]["partly_read"] == []
    path = run / "brief.json"
    brief = json.loads(path.read_text()) if path.is_file() else {"package_id": "pkg"}
    brief.pop("partly_read", None)  # a review finished before this change has no such key
    path.write_text(json.dumps(brief))
    old = json.loads((write_review(load_run(run, {}), INFO, tmp_path / "old2", run_dir=run) / "review.json").read_text())
    assert old["brief"]["partly_read"] == []
    path.write_text(json.dumps(brief | {"partly_read": [
        {"number": "40 05 13", "title": "PIPING", "doc_id": "specs", "page_start": 2, "page_end": 2, "product_line": None,
         "sentences_read": 3, "sentences_left": 181}]}))
    new = json.loads((write_review(load_run(run, {}), INFO, tmp_path / "new", run_dir=run) / "review.json").read_text())
    assert new["brief"]["partly_read"] == [{"number": "40 05 13", "title": "PIPING", "doc": "specs", "pages": [2, 2],
                                            "read": 3, "left": 181}]


def test_an_upload_may_quote_any_path_from_its_own_document(tmp_path: Path) -> None:
    """The local-path check protects the owner's machine when the sample is exported. A visitor's own file name or text
    must not fail a review that was already paid for."""
    run = demo_run(tmp_path)
    info = INFO.model_copy(update={"title": "Copy of /Users/me/bid"})
    assert (write_review(load_run(run, {}), info, tmp_path / "out/abc", run_dir=run) / "review.json").is_file()


def test_an_upload_never_says_where_the_server_keeps_it(tmp_path: Path) -> None:
    from scripts.export_demo import readable_texts
    run = demo_run(tmp_path)
    out = write_review(load_run(run, {}), INFO, tmp_path / "out/abc", run_dir=run)
    for f in out.rglob("*"):
        if f.is_file():
            assert not any(str(tmp_path) in t for t in readable_texts(f)), f.name
