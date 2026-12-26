"""Table-of-contents entries settle as "not a requirement" before the model sees them (owner, 2026-11-16).

Every numbered line is a structural candidate, so a contents line such as "3.1.1 Cost Escalation ...... 27" went to the
model. On Avila Beach it rejected the 42 entries on p.3 as "Table of contents heading" and kept the 15 on pp.4-5 as
requirements, two of them in the engineer's queue.
"""

from pathlib import Path

from spec_review.config import Settings
from spec_review.extract.candidates import section_candidates
from spec_review.extract.contents import CONTENTS_REASON, settle_contents_entries
from spec_review.llm.client import LLMClient
from spec_review.models import Section
from spec_review.pipeline import run_package
from spec_review.runs import RunWriter
from tests.block_fixtures import blocks_from
from tests.llm_fakes import EchoProvider
from tests.pdf_fixtures import make_pdf

DOTS = "." * 40
TOC = ["TABLE OF CONTENTS", f"1.1 Project Information {DOTS} 4", f"1.1.1 MBR System {DOTS} 4",
       f"1.2 Scope of Supply {DOTS} 6", f"1.3 Minimum Requirements {DOTS} 7"]
BODY = ["1.1 PROJECT INFORMATION", "1.1.1 The Supplier shall provide a submerged MBR system."]


def _front(pages: list[list[str]]) -> Section:
    blocks = [b for n, lines in enumerate(pages, start=1) for b in blocks_from(lines, page=n, doc="rfp")]
    return Section(section_id="rfp#1", number=None, title="FRONT MATTER", numbering_style="front_end", doc_id="rfp",
                   page_start=1, page_end=len(pages), blocks=blocks)


def _settle(pages: list[list[str]]) -> tuple[list[str], list[str], list[str]]:
    """(settled sentences, sentences left for the model, reasons of the settled ones)."""
    section = _front(pages)
    pairs = {section.section_id: section_candidates(section)}
    by_id = {c.candidate_id: c.sentence for _, c in pairs[section.section_id]}
    left, settled = settle_contents_entries([section], pairs)
    assert len(settled) + len(left[section.section_id]) == len(by_id)  # nothing lost on the way
    return ([by_id[d.candidate_id] for d in settled], [c.sentence for _, c in left[section.section_id]],
            [d.reason or "" for d in settled if d.outcome == "not_requirement"])


def test_contents_entries_settle_and_a_requirement_word_still_goes_to_the_model() -> None:
    settled, left, reasons = _settle([TOC, BODY])
    assert [s.split(" .")[0] for s in settled] == ["Project Information", "MBR System", "Scope of Supply"]
    assert reasons == [CONTENTS_REASON] * 3
    assert any(s.startswith("Minimum Requirements") for s in left)  # "minimum": the model decides
    assert "The Supplier shall provide a submerged MBR system." in left


def test_entries_whose_page_numbers_sit_elsewhere_settle_too() -> None:  # Sandy, EJCDC general conditions contents
    settled, _, _ = _settle([["TABLE OF CONTENTS", "Page", f"1.01 Defined Terms {DOTS}", f"1.02 Terminology {DOTS}",
                              f"2.01 Delivery of Bonds {DOTS}"]])
    assert len(settled) == 3


def test_a_data_list_whose_numbers_go_down_is_not_contents() -> None:
    settled, left, _ = _settle([[f"A. Number of trains {DOTS} 8", f"B. Cassettes per train {DOTS} 4",
                                 f"C. Spare cassettes {DOTS} 1"]])
    assert settled == [] and len(left) == 3


def test_two_dotted_lines_do_not_make_a_contents_page() -> None:
    settled, _, _ = _settle([[f"1.1 Scope {DOTS} 4", f"1.2 Schedule {DOTS} 5", "1.3 The Supplier shall comply."]])
    assert settled == []


def test_dots_inside_a_line_are_not_contents() -> None:  # Sandy addendum 3 cost tables
    row = "A. Asphalt Paving, Cement…… Type/Size Unit Unit Cost"
    settled, _, _ = _settle([[row, row.replace("Asphalt", "Lumber"), row.replace("Asphalt", "Steel")]])
    assert settled == []


def test_contents_entries_never_reach_the_model(tmp_path: Path) -> None:
    """The echo model keeps every candidate it is shown, as the real one kept Avila's pp.4-5 entries."""
    pkg = tmp_path / "pkg"
    toc = "".join(f"<p>{line}</p>" for line in ["TABLE OF CONTENTS", f"1.1 Project Information {DOTS} 2",
                                                f"1.2 Scope of Supply {DOTS} 2", f"1.3 Proposal Forms {DOTS} 3"])
    make_pdf(pkg / "rfp.pdf", [toc, "<p>1.1 PROJECT INFORMATION</p><p>1.1.1 The Supplier shall provide an MBR "
                                    "system.</p>"])
    out = run_package(pkg, RunWriter("toc", root=tmp_path), Settings(_env_file=None),  # type: ignore[call-arg]
                      client=LLMClient(EchoProvider()), cache_dir=None)
    quotes = [r.source_text for r in out.extract.requirements]
    assert not any("...." in q for q in quotes) and any("shall provide" in q for q in quotes)
    assert sum(d.reason == CONTENTS_REASON for d in out.extract.dispositions) == 3
    assert out.read.coverage.candidates_without_disposition == 0
    assert out.read.coverage.candidates_not_requirement == 3


def test_section_page_labels_count_as_page_numbers() -> None:
    """Sandy's EJCDC contents end in labels like 00700-5; a new section restarts the count (00800-1)."""
    settled, _, _ = _settle([["TABLE OF CONTENTS", "Page", f"1.01 Defined Terms {DOTS} 00700-5",
                              f"1.02 Terminology {DOTS} 00700-12", f"2.01 Delivery of Bonds {DOTS} 00800-1",
                              f"2.02 Copies of Documents {DOTS} 01 33 00-2"]])
    assert len(settled) == 4


def test_a_long_dot_run_does_not_freeze_the_entry_regex() -> None:  # review 2026-12-02 item 1: 8,000 dots took 5 s
    import time

    from spec_review.extract.contents import ENTRY_RE

    line = "1.1 Scope " + "." * 8000 + " q"  # a long run that does not end as an entry
    start = time.perf_counter()
    assert ENTRY_RE.search(line) is None
    assert ENTRY_RE.search("1.1 Scope " + "." * 8000 + " 4").group("page") == "4"
    assert time.perf_counter() - start < 0.5


def test_dotted_lines_without_page_numbers_need_a_contents_heading() -> None:  # review item 6
    data = [f"A. Provide the O&M manual {DOTS}", f"B. Provide the spare parts list {DOTS}",
            f"C. Provide the test report {DOTS}"]
    settled, left, _ = _settle([data])
    assert settled == [] and len(left) == 3  # a data form: the model decides
    settled, _, _ = _settle([["CONTENTS", *data]])
    assert len(settled) == 3  # the same lines under a heading are contents
