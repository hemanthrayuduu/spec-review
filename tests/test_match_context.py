"""Each requirement's context: its article heading and the lead-ins of the paragraphs above it (tuning round 3).

A list item such as "Inspection of the cassette installation and alignment." says nothing about who does it until it
is read under "3.08 MANUFACTURER'S FIELD SERVICES" and "C. Field services shall include the following:".
"""

from block_fixtures import blocks_from, sec
from spec_review.match.context import requirement_contexts
from test_match_rules import req

LINES = [("3", "PART 3 EXECUTION"), ("3.08", "3.08 MANUFACTURER'S FIELD SERVICES"),
         ("3.08.C", "C. Field services shall include the following:"),
         ("3.08.C.2", "2. Inspection of the cassette installation and alignment.")]


def _section() -> object:
    s = sec("46 61 00", "Membrane Filtration")
    body = [b.model_copy(update={"paragraph_path": p}) for b, (p, _) in zip(blocks_from([t for _, t in LINES]), LINES)]
    return s.model_copy(update={"blocks": [*s.blocks, *body]})


def _item(path: str) -> object:
    return req("<=", "6", "mm", "inspection").model_copy(
        update={"req_id": "specs#46 61 00:g1:r1", "paragraph_path": path, "section_number": "46 61 00"})


def test_a_list_item_reads_under_its_article_heading_and_stem() -> None:
    item = _item("3.08.C.2")
    contexts = requirement_contexts([item], [_section()])  # type: ignore[list-item]
    assert contexts[item.req_id] == ("PART 3 EXECUTION > 3.08 MANUFACTURER'S FIELD SERVICES > "  # type: ignore[attr-defined]
                                     "C. Field services shall include the following:")


def test_a_paragraph_without_parents_in_the_section_has_no_context() -> None:
    item = _item("9.99")
    assert requirement_contexts([item], [_section()]) == {}  # type: ignore[list-item]


def test_a_long_lead_in_is_cut() -> None:
    s = _section()
    long = "C. " + "Field services shall include the following items " * 20
    s = s.model_copy(update={"blocks": [b.model_copy(update={"text": long}) if b.paragraph_path == "3.08.C" else b  # type: ignore[attr-defined]
                                        for b in s.blocks]})  # type: ignore[attr-defined]
    item = _item("3.08.C.2")
    context = requirement_contexts([item], [s])[item.req_id]  # type: ignore[list-item,attr-defined]
    assert len(context) < 400 and context.endswith("…")


def test_contents_lines_are_not_headings() -> None:
    """Avila Beach: 296 front-matter items read under "1.1 Project Information ......" from the contents page,
    because the contents line was the first block with that paragraph path (owner, 2026-11-16)."""
    dots = "." * 60
    toc = [("1", f"1.0 Instructions to Proposers {dots} 4"), ("1.1", f"1.1 Project Information {dots} 4"),
           ("1.2", f"1.2 Scope of Supply {dots} 6")]
    body = [("1", "1.0 INSTRUCTIONS TO PROPOSERS"), ("1.1", "1.1 PROJECT INFORMATION"),
            ("1.1.1", "1.1.1 The Supplier shall provide a submerged MBR system.")]
    blocks = [b.model_copy(update={"paragraph_path": p}) for page, lines in ((1, toc), (2, body))
              for b, (p, _) in zip(blocks_from([t for _, t in lines], page=page, doc="rfp"), lines)]
    front = sec("00 00 00", "FRONT MATTER").model_copy(update={"section_id": "rfp#1", "number": None, "doc_id": "rfp",
                                                               "numbering_style": "front_end", "blocks": blocks})
    item = req("<=", "6", "mm", "supply").model_copy(update={"req_id": "rfp#1:g3:r1", "paragraph_path": "1.1.1",
                                                              "section_number": None, "doc_id": "rfp", "page": 2})
    assert requirement_contexts([item], [front]) == {  # type: ignore[list-item]
        item.req_id: "1.0 INSTRUCTIONS TO PROPOSERS > 1.1 PROJECT INFORMATION"}
