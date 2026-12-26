"""RunView: requirements, match results, and review decisions joined into final statuses."""

from pathlib import Path

import pytest

from run_fixtures import R_COMPLY, R_DEVIATION, R_OPEN, make_package, make_run
from spec_review.models import CandidateDisposition, CoverageReport, MatchReport, ReviewDecision
from spec_review.review.run_view import CODES, load_run, status_label


@pytest.fixture
def run_dir(tmp_path: Path) -> Path:
    return make_run(tmp_path / "runs", make_package(tmp_path))


def test_decision_overrides_the_ai_status(run_dir: Path) -> None:
    view = load_run(run_dir, {R_COMPLY: ReviewDecision(req_id=R_COMPLY, final_status="deviation", reviewer="hr")})
    it = view.item(R_COMPLY)
    assert (it.final_status, it.code, it.reviewed, status_label(it)) == ("deviation", "D", True, "deviation")


def test_unreviewed_items_show_draft_and_the_banner_counts_them(run_dir: Path) -> None:
    view = load_run(run_dir, {R_COMPLY: ReviewDecision(req_id=R_COMPLY, final_status="comply", reviewer="hr")})
    assert status_label(view.item(R_OPEN)) == "needs_engineer (draft)" and view.unreviewed == 2
    assert view.draft_banner == "DRAFT: 2 of 3 items not yet reviewed by an engineer."
    reviewed = {r: ReviewDecision(req_id=r, final_status="comply", reviewer="hr") for r in (R_COMPLY, R_DEVIATION, R_OPEN)}
    assert load_run(run_dir, reviewed).draft_banner is None


def test_evidence_and_codes_come_through(run_dir: Path) -> None:
    view = load_run(run_dir, {})
    assert [e.evidence_id for e in view.item(R_DEVIATION).evidence] == ["cap:MBR-32"]
    assert [i.code for i in view.items] == ["C", "D", "?"] and view.info is not None


def test_a_run_without_match_json_still_loads(tmp_path: Path) -> None:  # Review Focus 4
    view = load_run(make_run(tmp_path / "runs", None, with_match=False), {})
    assert all(i.result is None for i in view.items) and status_label(view.items[0]) == "not matched"
    assert view.info is None and view.match is None and view.items[0].code == ""


def test_a_skipped_match_reads_not_matched(tmp_path: Path) -> None:
    view = load_run(make_run(tmp_path / "runs", None, skipped=True), {})
    assert all(i.result is None for i in view.items) and view.match is not None and view.match.skipped


def test_unknown_item_raises(run_dir: Path) -> None:
    with pytest.raises(KeyError):
        load_run(run_dir, {}).item("nope")


def test_codes_follow_the_defaults() -> None:
    assert [CODES[s] for s in ("comply", "comply_with_clarification", "deviation", "needs_engineer",
                               "not_applicable")] == ["C", "R", "D", "?", ""]


def test_coverage_reaches_the_view_with_skipped_files_and_needs_ocr_pages(run_dir: Path) -> None:  # review item 5
    assert load_run(run_dir, {}).coverage is None  # old runs without coverage.json still load
    cov = CoverageReport(package_id="pkg", pages_total=3, pages_text=2, pages_ocr=0, pages_blank=0, blocks_total=1,
                         blocks_unassigned=0, removed_header_footer_lines=0, sections_total=1, sections_kept=1,
                         pages_in_kept_sections=1, unparsed_addendum_items=0, unresolved_xrefs=0, silent_drops=0,
                         needs_ocr_pages=["scan:1"], skipped_files=["b.pdf: read failed"])
    (run_dir / "coverage.json").write_text(cov.model_dump_json(), encoding="utf-8")
    view = load_run(run_dir, {})
    assert view.coverage is not None and view.coverage.needs_ocr_pages == ["scan:1"]
    assert view.coverage.skipped_files == ["b.pdf: read failed"]


def test_match_state_separates_failed_from_skipped_and_exposes_notes(tmp_path: Path) -> None:  # review item 12
    assert load_run(make_run(tmp_path / "a", None, with_match=False), {}).match_state == "none"
    skipped = load_run(make_run(tmp_path / "b", None, skipped=True), {})  # the fixture's notes say "matching failed"
    assert skipped.match_state == "skipped" and skipped.match_notes
    run = make_run(tmp_path / "c", None, skipped=True)
    mp = run / "match.json"
    mp.write_text(MatchReport.model_validate_json(mp.read_text()).model_copy(update={"failed": True}).model_dump_json())
    assert load_run(run, {}).match_state == "failed"
    ok = load_run(make_run(tmp_path / "d", make_package(tmp_path)), {})
    assert ok.match_state == "matched"


def test_partial_rejects_reach_the_view(run_dir: Path) -> None:  # review item 21
    from spec_review.models import ExtractResult, RejectedRecord
    path = run_dir / "extract.json"
    ex = ExtractResult.model_validate_json(path.read_text())
    cid = "specs#1:c1"
    ex = ex.model_copy(update={
        "dispositions": [CandidateDisposition(candidate_id=cid, outcome="requirement", req_ids=[R_COMPLY],
                                              rejected_checks=["quote"]),
                         CandidateDisposition(candidate_id="specs#1:c2", outcome="requirement", req_ids=[R_OPEN])],
        "rejected": [RejectedRecord(group_id="specs#1:g1", source_text="lost half", reason="quote", detail="x",
                                    candidate_ids=[cid]),
                     RejectedRecord(group_id="specs#1:g1", source_text="whole loss", reason="quote", detail="x",
                                    candidate_ids=["specs#1:c9"])]})
    path.write_text(ex.model_dump_json())
    assert [r.source_text for r in load_run(run_dir, {}).partial_rejects] == ["lost half"]
