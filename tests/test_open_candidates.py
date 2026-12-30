"""Candidates that extraction settled as needs_engineer are listed, counted and kept out of "accepted as written"
(review 2026-12-02 item 3); dismissed shall/must candidates are listed apart (item 18)."""

import json
from pathlib import Path

import docx

from open_fixtures import C_LOST, C_OPEN, C_SHALL, add_open
from run_fixtures import R_COMPLY, R_DEVIATION, R_OPEN, make_package, make_run
from spec_review.extract.mentions import OUTSIDE_REASON
from spec_review.models import ReviewDecision
from spec_review.outputs.letter_docx import write_letter
from spec_review.outputs.questions import write_questions
from spec_review.review.run_view import load_run

ALL = {r: ReviewDecision(req_id=r, final_status="comply", reviewer="hr") for r in (R_COMPLY, R_DEVIATION, R_OPEN)}


def make(tmp_path: Path, **kw: object):  # type: ignore[no-untyped-def]
    run_dir = make_run(tmp_path / "runs", make_package(tmp_path))
    add_open(run_dir, **kw)  # type: ignore[arg-type]
    return run_dir


def test_open_candidates_carry_document_page_and_text_from_candidates_json(tmp_path: Path) -> None:
    view = load_run(make(tmp_path), {})
    by_id = {c.candidate_id: c for c in view.open_candidates}
    assert set(by_id) == {C_OPEN, C_LOST}
    c = by_id[C_OPEN]
    assert (c.doc_id, c.page, c.paragraph_path, c.text) == ("specs", 2, "2.01.D",
                                                            "The supplier shall coordinate all work with the Owner.")
    assert c.reason == "model could not decide" and c.cited


def test_a_candidate_with_no_citation_says_so_and_invents_nothing(tmp_path: Path) -> None:
    lost = next(c for c in load_run(make(tmp_path), {}).open_candidates if c.candidate_id == C_LOST)
    assert (lost.doc_id, lost.page, lost.text) == (None, None, None) and not lost.cited
    no_file = load_run(make(tmp_path / "b", with_candidates=False), {})
    assert all(not c.cited for c in no_file.open_candidates) and len(no_file.open_candidates) == 2


def test_an_old_run_without_dispositions_loads_with_no_open_candidates(tmp_path: Path) -> None:
    view = load_run(make_run(tmp_path / "runs", None), {})
    assert view.open_candidates == [] and view.dismissed_shall == [] and view.groups_failed == 0


def test_banner_counts_open_candidates_even_when_every_item_is_reviewed(tmp_path: Path) -> None:
    view = load_run(make(tmp_path), ALL)
    assert view.draft_banner == "DRAFT: 2 candidates still need an engineer and are not in the checklist."
    both = load_run(make(tmp_path / "c"), {R_COMPLY: ALL[R_COMPLY]})
    assert both.draft_banner == ("DRAFT: 2 of 3 items not yet reviewed by an engineer; "
                                 "2 candidates still need an engineer and are not in the checklist.")


def test_letter_cannot_say_everything_else_is_accepted_while_candidates_are_open(tmp_path: Path) -> None:
    text = "\n".join(p.text for p in docx.Document(write_letter(load_run(make(tmp_path), ALL), tmp_path / "l.docx")).paragraphs)
    assert "accepted as written" not in text
    assert "2 requirements remain open (2 of them candidate requirements" in text and "The supplier shall coordinate" in text
    assert "no citation" in text.lower()


def test_letter_still_accepts_the_rest_when_nothing_is_open(tmp_path: Path) -> None:
    view = load_run(make_run(tmp_path / "runs", make_package(tmp_path)), ALL)
    text = "\n".join(p.text for p in docx.Document(write_letter(view, tmp_path / "l.docx")).paragraphs)
    assert "All other requirements are accepted as written." in text


def test_questions_list_open_candidates_with_their_citation(tmp_path: Path) -> None:
    text = write_questions(load_run(make(tmp_path), ALL), tmp_path / "q.md").read_text()
    assert "No open questions." not in text
    assert "specs p.2" in text and "The supplier shall coordinate" in text and "no citation" in text.lower()


def _letter(run: Path, tmp_path: Path) -> str:
    return "\n".join(p.text for p in docx.Document(write_letter(load_run(run, ALL), tmp_path / "l.docx")).paragraphs)


def test_letter_does_not_accept_a_section_read_in_part_or_left_out(tmp_path: Path) -> None:
    """Review 2026-12-29: on a plant book it would have accepted about 10,000 sentences nobody read."""
    run = make_run(tmp_path / "runs", make_package(tmp_path))
    assert "All other requirements are accepted as written." in _letter(run, tmp_path)
    segment = json.loads((run / "addenda.json").read_text())
    base = segment["sections"][0]
    segment["sections"] += [base | {"section_id": "specs#2", "number": "40 91 00", "title": "CONTROLS", "blocks": []},
                            base | {"section_id": "specs#3", "number": "31 00 00", "title": "EARTHWORK", "blocks": []},
                            base | {"section_id": "specs#4", "number": "32 00 00", "title": "PAVING", "blocks": [], "superseded_by": "Addendum 1"}]
    (run / "addenda.json").write_text(json.dumps(segment))

    def kept(sid: str, number: str, **how: object) -> dict[str, object]:
        return {"section_id": sid, "number": number, "title": "x", "reasons": ["x"], "method": "rule", "keep": True} | how
    (run / "filter.json").write_text(json.dumps({"package_id": "pkg", "decisions": [
        kept(base["section_id"], base["number"]), kept("specs#2", "40 91 00", mentions_only=True),
        kept("specs#3", "31 00 00", keep=False), kept("specs#4", "32 00 00", keep=False)]}))
    text = _letter(run, tmp_path)
    assert "All other requirements are accepted as written." not in text
    assert "All other requirements in the sections this letter covers are accepted as written." in text
    after = text.split("Sections this letter does not cover", 1)[1]
    assert "40 91 00 CONTROLS: reviewed only where it names our equipment" in after
    assert "31 00 00 EARTHWORK: not reviewed" in after
    assert "PAVING" not in after  # an addendum replaced it, so it is not part of the bid


def test_dismissed_shall_and_must_candidates_are_listed_apart(tmp_path: Path) -> None:
    view = load_run(make(tmp_path), {})
    assert [d.candidate_id for d in view.dismissed_shall] == [C_SHALL]
    assert view.dismissed_shall[0].reason == "general note" and view.dismissed_shall[0].page == 2
    assert C_SHALL not in {c.candidate_id for c in view.open_candidates}


def test_sentences_outside_our_equipment_are_not_listed_as_dismissed(tmp_path: Path) -> None:
    """A plant book has thousands of them. They stay in extract.json and in the "Not requirements" sheet."""
    run = make(tmp_path)
    extract = json.loads((run / "extract.json").read_text())
    for d in extract["dispositions"]:
        if d["candidate_id"] == C_SHALL:
            d["reason"] = OUTSIDE_REASON
    (run / "extract.json").write_text(json.dumps(extract))
    assert load_run(run, {}).dismissed_shall == []


def test_groups_failed_comes_from_verify_json(tmp_path: Path) -> None:
    assert load_run(make(tmp_path, groups_failed=2), {}).groups_failed == 2


def test_letter_does_not_accept_files_pages_or_permit_text_nobody_read(tmp_path: Path) -> None:
    from dataclasses import replace

    from spec_review.models import CoverageReport
    cov = CoverageReport(package_id="pkg", pages_total=3, pages_text=2, pages_ocr=0, pages_blank=0, blocks_total=1,
                         blocks_unassigned=0, removed_header_footer_lines=0, sections_total=1, sections_kept=1,
                         pages_in_kept_sections=1, unparsed_addendum_items=0, unresolved_xrefs=0, silent_drops=0,
                         skipped_files=["addendum_2.pdf: not a PDF"], needs_ocr_pages=["specs:2"])
    view = load_run(make(tmp_path), ALL)
    view.candidates = []
    for item in view.items:  # nothing else is open, so only the unread text stands in the way
        assert item.decision is not None
    view.items = [i for i in view.items if i.final_status not in (None, "needs_engineer")]

    def text(v: object) -> str:
        return "\n".join(p.text for p in docx.Document(write_letter(v, tmp_path / "l.docx")).paragraphs)  # type: ignore[arg-type]
    assert "All other requirements are accepted as written." in text(replace(view, coverage=None))
    unread = text(replace(view, coverage=cov))
    assert "accepted as written" not in unread
    assert "file addendum_2.pdf; page specs:2" in unread and "are not accepted by this letter" in unread
    permit = replace(view, coverage=None, brief=view.brief.model_copy(update={"permit_unread": ["p1: timeout"]}))
    assert "part of the permit" in text(permit) and "accepted as written" not in text(permit)
