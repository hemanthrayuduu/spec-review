"""In a section about something else, only the paragraphs that name the company's equipment reach the model
(2026-12-29). The rest settle as "not a requirement" with their reason, so nothing is dropped silently."""

from spec_review.extract.candidates import section_candidates
from spec_review.extract.mentions import OUTSIDE_REASON, settle_outside
from spec_review.filter.relevance import load_product_map
from spec_review.models import Block, Section, SectionDecision
from tests.block_fixtures import blocks_from

PIPE = "Pipe shall be ductile iron."


def _section(lines: list[tuple[str | None, str]], number: str = "40 05 13") -> Section:
    """A section from (paragraph path, text) pairs."""
    blocks = [b.model_copy(update={"paragraph_path": path})
              for b, (path, _) in zip(blocks_from([t for _, t in lines]), lines, strict=True)]
    return Section(section_id=f"specs#{number}", number=number, title="PROCESS PIPING", numbering_style="csi",
                   doc_id="specs", page_start=1, page_end=1, blocks=blocks)


def _decision(section: Section, mentions_only: bool = True) -> SectionDecision:
    return SectionDecision(section_id=section.section_id, number=section.number, title=section.title, keep=True,
                           mentions_only=mentions_only, reasons=["x"], method="rule")


def _settle(*sections: Section, mentions_only: bool = True, own: Section | None = None) -> tuple[list[str], list[str]]:
    """(paths left for the model, paths settled). Every candidate is in exactly one of the two. own is a section of ours
    in the same book; its candidates are not counted."""
    pairs = {s.section_id: section_candidates(s) for s in sections}
    path = {c.candidate_id: c.paragraph_path for items in pairs.values() for _, c in items}
    decisions = [_decision(s, mentions_only) for s in sections]
    if own is not None:
        sections, decisions = (own, *sections), [_decision(own, False), *decisions]
        pairs = {own.section_id: []} | pairs
    left, settled = settle_outside(sections, decisions, pairs, load_product_map())
    ids = [c.candidate_id for items in left.values() for _, c in items]
    done = [d.candidate_id for d in settled]
    assert sorted(ids + done) == sorted(path) and len(set(ids + done)) == len(path)
    assert set(left) == set(pairs)  # the stages after this one look every section up
    assert all(d.outcome == "not_requirement" and d.reason == OUTSIDE_REASON for d in settled)
    return [path[i] for i in ids], [path[i] for i in done]


def _replaced(b: Block) -> Block:
    return b.model_copy(update={"superseded_by": "Addendum 1"})


def _added(b: Block) -> Block:
    return b.model_copy(update={"from_addendum": "Addendum 1", "doc_id": "addendum_1"})


def test_a_named_paragraph_and_the_list_under_it_are_read() -> None:
    left, settled = _settle(_section([("2.03", "2.03 SUPPORTS"), ("2.03.A", f"A. {PIPE}"),
                                      ("2.03.B", "B. Band screen supports shall be as follows:"),
                                      ("2.03.B.1", "1. Anchors shall be stainless steel."),
                                      ("2.03.B.2", "2. Spacing shall not exceed 6 feet."), ("2.03.C", f"C. {PIPE}")]))
    assert [p for p in left if p != "2.03"] == ["2.03.B", "2.03.B.1", "2.03.B.2"]
    assert [p for p in settled if p != "2.03"] == ["2.03.A", "2.03.C"]


def test_a_path_that_only_starts_with_the_same_letters_is_not_under_it() -> None:
    left, settled = _settle(_section([("2.03.B", "B. Connect to the band screen; joints shall be flanged."),
                                      ("2.03.BB", f"BB. {PIPE}")]))
    assert (left, settled) == (["2.03.B"], ["2.03.BB"])


def test_a_paragraph_an_addendum_replaced_no_longer_names_the_equipment() -> None:
    s = _section([("2.03.B", "B. Band screen supports shall be as follows:"), ("2.03.B", "B. Pump supports shall be as follows:"),
                  ("2.03.B.1", "1. Anchors shall be stainless steel."), ("2.05.C", "C. Membrane tanks shall be drained.")])
    s = s.model_copy(update={"blocks": [_replaced(s.blocks[0]), _added(s.blocks[1]), s.blocks[2], _added(s.blocks[3])]})
    assert _settle(s) == (["2.05.C"], ["2.03.B", "2.03.B.1"])


def test_a_replacement_that_names_the_equipment_brings_the_list_already_under_it() -> None:
    s = _section([("2.03.B", "B. Pump supports shall be as follows:"), ("2.03.B", "B. Band screen supports shall be as follows:"),
                  ("2.03.B.1", "1. Anchors shall be stainless steel.")])
    s = s.model_copy(update={"blocks": [_replaced(s.blocks[0]), _added(s.blocks[1]), s.blocks[2]]})
    assert _settle(s) == (["2.03.B", "2.03.B.1"], [])


def test_a_name_broken_over_two_lines_still_counts() -> None:
    left, settled = _settle(_section([("2.03.B", "B. Flushing water shall be supplied to each band"),
                                      ("2.03.B", "screen at 40 psi minimum."), ("2.03.C", f"C. {PIPE}")]))
    assert set(left) == {"2.03.B"} and settled == ["2.03.C"]


def test_text_without_paragraph_numbers_is_read_together() -> None:  # nothing says where the paragraph ends: keep it
    unnumbered = [(None, "BAND SCREEN CONNECTIONS"), (None, "Joints shall be flanged."), ("1.01.A", f"A. {PIPE}"),
                  (None, "Valves shall be bronze.")]
    left, settled = _settle(_section(unnumbered))
    assert (left, settled) == ([""], ["1.01.A", ""])


def test_every_candidate_is_left_or_settled_once() -> None:
    a = _section([("1.01.A", f"A. {PIPE}"), ("1.01.B", "B. The clarifier drain shall be 6 inches.")])
    b = _section([("1.01.A", f"A. {PIPE}")], number="43 23 13")
    left, settled = _settle(a, b)  # _settle checks the accounting
    assert (left, settled) == (["1.01.B"], ["1.01.A", "1.01.A"])


def test_a_section_read_in_full_is_untouched() -> None:
    s = _section([("1.01.A", f"A. {PIPE}"), ("1.01.B", f"B. {PIPE}")])
    assert _settle(s, mentions_only=False) == (["1.01.A", "1.01.B"], [])


# Found by the review of 2026-12-29: the usual ways a spec points at our equipment without a product word.

def test_the_lead_in_above_a_named_item_is_read() -> None:
    left, settled = _settle(_section([("2.03.A", "A. The manufacturer of each of the following shall furnish a NEMA 4X panel:"),
                                      ("2.03.A.1", "1. Band screens."), ("2.03.A.2", "2. Pumps."), ("2.03.B", f"B. {PIPE}")]))
    assert (left, settled) == (["2.03.A", "2.03.A.1"], ["2.03.A.2", "2.03.B"])


SCREENING = _section([("1.01.A", "A. Openings shall not exceed 6 mm.")], number="46 21 00").model_copy(update={"title": "SCREENING EQUIPMENT"})


def test_our_sections_number_and_title_count_as_names() -> None:
    controls = _section([("2.01.A", "A. Panels furnished under Section 46 21 00 shall be NEMA 4X."),
                         ("2.01.B", "B. Panels furnished under Section 462100 shall be NEMA 4X."),
                         ("2.01.C", "C. The screening equipment shall be furnished with a disconnect."),
                         ("2.01.D", f"D. {PIPE}"), ("2.01.E", "E. Panels furnished under Section 43 23 13 shall be NEMA 12.")])
    assert _settle(controls, own=SCREENING) == (["2.01.A", "2.01.B", "2.01.C"], ["2.01.D", "2.01.E"])
    assert _settle(controls)[0] == []  # without a section of ours in the book, neither is ours


def test_an_unnumbered_heading_covers_the_list_under_it() -> None:
    """The splitter gives such a heading the path of the paragraph before it."""
    left, settled = _settle(_section([
        ("1.02", "1.02 CONNECTIONS"), ("1.02.C", f"C. {PIPE}"), ("1.02.C", "BAND SCREEN CONNECTIONS"),
        ("1.02.A", "A. Joints shall be flanged."), ("1.02.B", "B. Bolts shall be stainless steel."),
        ("1.02.B", "PUMP CONNECTIONS"), ("1.02.D", "D. Valves shall be bronze."),
        ("1.03", "1.03 TESTING"), ("1.03.A", "A. Test pressure shall be 150 psi.")]))
    assert [p for p in left if p.count(".") == 2] == ["1.02.C", "1.02.A", "1.02.B"]
    assert [p for p in settled if p.count(".") == 2] == ["1.02.D", "1.03.A"]


def test_a_named_heading_stops_at_the_next_article() -> None:
    left, settled = _settle(_section([("1.02.C", "BAND SCREEN CONNECTIONS"), ("1.02.D", "D. Joints shall be flanged."),
                                      ("1.03.A", "A. Test pressure shall be 150 psi.")]))
    assert "1.02.D" in left and settled == ["1.03.A"]
