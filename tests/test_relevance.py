import pytest

from spec_review.eval.golden import GoldenPackage
from spec_review.filter.relevance import ProductLine, decide, load_product_map
from spec_review.models import CrossRef, Section
from spec_review.segment.paths import section_key
from tests.block_fixtures import blocks_from, sec


def test_title_keyword_beats_prefix_for_mountain_regional_style() -> None:
    d = decide([sec("46 51 42.01", "MEMBRANE FILTRATION SYSTEM")], [], load_product_map())[0]
    assert d.keep and d.product_lines == ["membranes"] and any("aeration" in r for r in d.reasons)
    assert d.method == "rule"


def test_prefix_alone_assigns_the_product_line() -> None:
    d = decide([sec("46 21 00", "MECHANICAL EQUIPMENT")], [], load_product_map())[0]
    assert d.keep and d.product_lines == ["screens"] and d.reasons == ["section prefix 46 21 → screens"]


def test_plural_title_keyword_matches() -> None:
    d = decide([sec("11 33 00", "BAND SCREENS")], [], load_product_map())[0]
    assert d.keep and d.method == "rule" and d.product_lines == ["screens"]


def test_body_keywords_keep_a_section() -> None:
    body = ["A. Membrane cleaning chemicals.", "B. Membrane tank drains.", "C. Membranes shall be protected."]
    d = decide([sec("40 05 00", "PROCESS PIPING", body)], [], load_product_map())[0]
    assert d.keep and d.product_lines == ["membranes"] and d.reasons == ["keyword 'membrane' ×3"]


def test_two_body_mentions_are_not_enough() -> None:
    d = decide([sec("03 30 00", "CAST-IN-PLACE CONCRETE", ["A. Membrane-forming curing compound.",
                                                           "B. Membrane curing."])], [], load_product_map())[0]
    assert not d.keep


def test_linked_section_kept_through_xref() -> None:
    s1, s2 = sec("46 61 00", "MEMBRANE FILTRATION EQUIPMENT"), sec("05 50 00", "METAL FABRICATIONS")
    ref = CrossRef(from_section_id=s1.section_id, to_number="05 50 00", to_section_id=s2.section_id, doc_id="specs",
                   page=1, source_text="per Section 05 50 00")
    d = {x.section_id: x for x in decide([s1, s2], [ref], load_product_map())}
    assert d[s2.section_id].keep and d[s2.section_id].method == "linked"
    assert d[s2.section_id].reasons == ["referenced from 46 61 00"]


def test_links_chain_until_nothing_changes() -> None:
    a, b, c = sec("46 61 00", "MEMBRANES"), sec("05 50 00", "METAL FABRICATIONS"), sec("09 90 00", "PAINTING")
    refs = [CrossRef(from_section_id=b.section_id, to_number="09 90 00", to_section_id=c.section_id, doc_id="specs",
                     page=1, source_text="x"),
            CrossRef(from_section_id=a.section_id, to_number="05 50 00", to_section_id=b.section_id, doc_id="specs",
                     page=1, source_text="x")]
    assert [x.method for x in decide([a, b, c], refs, load_product_map())] == ["rule", "linked", "linked"]


def test_reference_from_a_dropped_section_keeps_nothing() -> None:
    a, b = sec("03 30 00", "CAST-IN-PLACE CONCRETE"), sec("31 00 00", "EARTHWORK")
    ref = CrossRef(from_section_id=a.section_id, to_number="31 00 00", to_section_id=b.section_id, doc_id="specs",
                   page=1, source_text="x")
    assert [x.keep for x in decide([a, b], [ref], load_product_map())] == [False, False]


def test_irrelevant_section_excluded_with_reason() -> None:
    d = decide([sec("03 30 00", "CAST-IN-PLACE CONCRETE")], [], load_product_map())[0]
    assert not d.keep and d.reasons == ["no product prefix or keyword; division 03"]


def test_unclear_process_section_kept_by_default() -> None:
    d = decide([sec("43 23 13", "HORIZONTAL CENTRIFUGAL PUMPS")], [], load_product_map())[0]
    assert d.keep and d.method == "default_keep"
    assert d.reasons == ["process-equipment division, no clear signal — kept (recall)"]


def test_legacy_number_uses_keywords_only() -> None:
    pm = load_product_map()
    assert decide([sec("13226A", "MEMBRANE PACKAGE PLANT")], [], pm)[0].product_lines == ["membranes"]
    assert decide([sec("16050", "BASIC ELECTRICAL MATERIALS")], [], pm)[0].keep is False


def test_always_include_prefix_and_title_keyword() -> None:
    pm = load_product_map()
    d = decide([sec("01 33 00", "SUBMITTAL PROCEDURES")], [], pm)[0]
    assert d.keep and d.reasons == ["always include: 01 33"]
    d = decide([sec("26 00 10", "BUY AMERICA REQUIREMENTS")], [], pm)[0]
    assert d.keep and d.reasons == ["always include keyword 'Buy America' in title"]


def test_permit_and_front_end_always_kept() -> None:
    blocks = blocks_from(["NPDES DISCHARGE PERMIT EXCERPT", "Permit No. LV0100421"], doc="permit")
    permit = Section(section_id="permit#1", number=None, title="NPDES DISCHARGE PERMIT EXCERPT",
                     numbering_style="front_end", doc_id="permit", page_start=1, page_end=5, blocks=blocks)
    front = Section(section_id="specs#1", number=None, title="FRONT MATTER", numbering_style="front_end",
                    doc_id="specs", page_start=1, page_end=2, blocks=blocks_from(["TABLE OF CONTENTS"]))
    dp, df = decide([permit, front], [], load_product_map())
    assert dp.keep and dp.permit and any("NPDES" in r for r in dp.reasons)
    assert df.keep and not df.permit and df.reasons == ["front end / general requirements"]


def test_superseded_section_is_dropped_with_reason() -> None:
    s = sec("46 61 00", "MEMBRANE FILTRATION EQUIPMENT").model_copy(update={"superseded_by": "Addendum 2"})
    d = decide([s], [], load_product_map())[0]
    assert not d.keep and d.reasons == ["superseded by Addendum 2"]


def test_every_decision_has_a_reason() -> None:
    secs = [sec("46 61 00", "MEMBRANES"), sec("03 30 00", "CONCRETE"), sec("43 23 13", "PUMPS"),
            sec("01 11 00", "SUMMARY OF WORK"), sec("13226A", "PACKAGE PLANT")]
    out = decide(secs, [], load_product_map())
    assert len(out) == len(secs) and all(d.reasons for d in out)
    assert [d.section_id for d in out] == [s.section_id for s in secs]


def test_lakeview_filter_recall_is_100(lakeview_segmented: tuple[list[Section], list[CrossRef]],
                                      lakeview_golden: GoldenPackage) -> None:
    secs, refs = lakeview_segmented
    decisions = decide(secs, refs, load_product_map())
    kept = {(s.doc_id, section_key(s.number or s.title)) for s, d in zip(secs, decisions, strict=True) if d.keep}
    want = {(g.doc_id, section_key(g.number or g.title)) for g in lakeview_golden.relevant_sections}
    assert want <= kept
    dropped = {section_key(s.number) for s, d in zip(secs, decisions, strict=True) if not d.keep and s.number}
    assert {"033000", "260500", "310000"} <= dropped


# A section about something else is read only where it names the company's equipment (2026-12-29).

FILLER = ["B. Pipe shall be ductile iron, cement lined."] * 100
OWN = sec("46 21 00", "BAND SCREENS", ["A. Openings shall not exceed 6 mm."])


def numbered(number: str, title: str, body: list[str]) -> Section:
    """Like sec, with the paragraph paths the splitter would give: "A. ..." is 1.01.A."""
    s = sec(number, title, body)
    return s.model_copy(update={"blocks": [b.model_copy(update={"paragraph_path": f"1.01.{b.text[0]}"})
                                           if b.text[1:3] == ". " else b for b in s.blocks]})


def ref(a: Section, b: Section) -> CrossRef:
    return CrossRef(from_section_id=a.section_id, to_number=b.number or "", to_section_id=b.section_id, doc_id="specs",
                    page=1, source_text=f"per Section {b.number}")


def limited(sections: list[Section], refs: list[CrossRef] = []) -> dict[str | None, bool]:
    return {d.number: d.mentions_only for d in decide(sections, refs, load_product_map())}


def test_a_section_about_something_else_is_limited_to_its_mentions() -> None:
    piping = numbered("40 05 13", "PROCESS PIPING", ["A. Connect to the band screen."] * 3 + FILLER)
    pumps = sec("43 23 13", "CENTRIFUGAL PUMPS", FILLER)
    assert limited([OWN, piping, pumps]) == {"46 21 00": False, "40 05 13": True, "43 23 13": True}
    d = decide([OWN, piping, pumps], [], load_product_map())
    assert d[1].keep and d[1].method == "rule" and d[1].product_lines == ["screens"]
    assert d[1].reasons == ["keyword 'band screen' ×3",
                            "about something else: read only where it names the company's equipment"]
    assert d[2].keep and d[2].method == "default_keep" and d[2].product_lines == []


def test_a_limited_section_carries_every_line_it_names() -> None:
    piping = numbered("40 05 13", "PROCESS PIPING", ["A. Connect to the clarifier.", *FILLER, "C. Membranes and a band screen."])
    assert decide([OWN, piping], [], load_product_map())[1].product_lines == ["screens", "clarifiers", "membranes"]


def test_a_section_our_section_refers_to_is_read_in_full() -> None:
    coat = sec("09 90 00", "PAINTING", FILLER)
    assert limited([OWN, coat], [ref(OWN, coat)]) == {"46 21 00": False, "09 90 00": False}


def test_a_reference_from_the_front_end_or_at_second_hand_is_not_enough() -> None:
    front, coat, elec = sec("01 75 17", "STARTUP"), sec("09 90 00", "PAINTING", FILLER), sec("26 05 00", "ELECTRICAL", FILLER)
    pumps = sec("43 23 13", "PUMPS", FILLER)
    got = limited([OWN, front, coat, elec, pumps], [ref(OWN, coat), ref(coat, elec), ref(front, pumps)])
    assert got == {"46 21 00": False, "01 75 17": False, "09 90 00": False, "26 05 00": True, "43 23 13": True}


def test_a_book_that_is_one_purchase_is_read_in_full() -> None:
    own = sec("46 61 00", "MEMBRANE FILTRATION SYSTEM", FILLER)
    assert not any(limited([own, sec("43 23 13", "PUMPS", FILLER * 3)]).values())  # 25% of the words
    assert limited([own, sec("43 23 13", "PUMPS", FILLER * 5)])["43 23 13"]  # 17%


def test_a_package_without_a_section_of_ours_is_read_in_full() -> None:
    assert not any(limited([sec("43 23 13", "PUMPS", FILLER), sec("40 05 13", "PIPING", FILLER)]).values())


def test_a_replaced_section_of_ours_does_not_limit_the_others() -> None:
    old = OWN.model_copy(update={"superseded_by": "Addendum 1"})
    assert not any(limited([old, sec("43 23 13", "PUMPS", FILLER)]).values())


def test_domestic_content_and_permit_sections_are_read_in_full() -> None:
    baba = sec("26 00 10", "BUY AMERICA REQUIREMENTS", FILLER)
    permit = sec("40 90 00", "MONITORING", ["A. See the NPDES permit.", *FILLER])
    assert not any(limited([OWN, baba, permit]).values())


@pytest.mark.parametrize("title", [
    "GENERAL EQUIPMENT REQUIREMENTS", "EQUIPMENT GENERAL PROVISIONS", "COMMON MOTOR REQUIREMENTS FOR PROCESS EQUIPMENT",
    "BASIC MECHANICAL REQUIREMENTS FOR EQUIPMENT", "COMMON WORK RESULTS FOR WATER AND WASTEWATER EQUIPMENT"])
def test_a_section_general_to_all_equipment_is_read_in_full(title: str) -> None:
    """It binds every supplier in the book, whether or not it names one (found while reading what was skipped)."""
    assert limited([OWN, sec("44 05 00", title, FILLER)])["44 05 00"] is False


@pytest.mark.parametrize("title", ["PROCESS PIPING - GENERAL", "POLYMER FEED EQUIPMENT", "PROGRESSING CAVITY PUMPS GENERAL"])
def test_a_section_general_to_something_else_is_still_limited(title: str) -> None:
    assert limited([OWN, sec("43 21 10", title, FILLER)])["43 21 10"] is True


# Found by the review of 2026-12-29: each of these lost text a supplier has to answer.

def test_a_section_largely_about_our_equipment_is_read_in_full_whatever_its_title() -> None:
    """A "Continuous Loop Reactor" is an oxidation ditch, and the map does not know the name."""
    ditch = numbered("44 53 62", "CONTINUOUS LOOP REACTOR", ["A. Each oxidation ditch shall hold 1 MG."] * 50 + FILLER[:50])
    assert limited([OWN, ditch]) == {"46 21 00": False, "44 53 62": False}
    mostly_pipe = numbered("44 53 62", "CONTINUOUS LOOP REACTOR", ["A. Each oxidation ditch shall hold 1 MG."] * 20 + FILLER)
    assert limited([OWN, mostly_pipe])["44 53 62"] is True


def test_one_row_of_a_long_list_does_not_make_a_section_ours() -> None:
    """Tulsa 40 91 00: a 400-row instrument list, all under one paragraph, with "Clarifier" in one row."""
    rows = ["A. TAG: 1; SERVICE: clarifier level", *["A. TAG: 2; SERVICE: raw sewage pump, digital communication"] * 400]
    parts = numbered("40 91 00", "INSTRUMENTATION COMPONENTS", rows + FILLER)
    parts = parts.model_copy(update={"blocks": [b.model_copy(update={"kind": "table_row"}) if "TAG:" in b.text else b
                                                for b in parts.blocks]})
    assert limited([OWN, parts])["40 91 00"] is True


def test_a_title_over_two_lines_is_read_whole() -> None:
    clar = sec("44 99 10", "CIRCULAR SECONDARY SLUDGE COLLECTION", ["AND CLARIFIER MECHANISMS", "PART 1 GENERAL", *FILLER])
    assert limited([OWN, clar])["44 99 10"] is False


@pytest.mark.parametrize(("number", "title"), [("07 52 00", "MODIFIED BITUMINOUS MEMBRANE ROOFING"),
                                               ("23 37 13", "DIFFUSERS, REGISTERS, AND GRILLES")])
def test_a_building_section_with_one_of_our_words_does_not_switch_the_limit_on(number: str, title: str) -> None:
    screens = sec("11350", "TRAVELING WATER SCREENS", FILLER)
    assert limited([screens, sec(number, title)]) == {"11350": False, number: False}


def test_a_packs_own_division_counts_as_equipment() -> None:
    pmap = load_product_map().model_copy(update={"product_lines": {
        "generators": ProductLine(section_prefixes=["26 32"], keywords=["engine generator"])}})
    secs = [sec("26 33 00", "ENGINE GENERATOR CONTROLS"), sec("43 23 13", "PUMPS", FILLER)]
    assert [d.mentions_only for d in decide(secs, [], pmap)] == [False, True]


@pytest.mark.parametrize("line", ["A. 40 90 00 - Instrumentation and Controls", "A. See Sections 01_33_00 - Submittals and 40_90_00 - Controls."])
def test_a_section_ours_names_by_number_alone_is_read_in_full(line: str) -> None:
    own = sec("46 21 00", "BAND SCREENS", ["1.01 RELATED SECTIONS", line])
    assert limited([own, sec("40 90 00", "INSTRUMENTATION", FILLER)])["40 90 00"] is False


def test_both_current_copies_of_a_section_ours_refers_to_are_read_in_full() -> None:
    first = sec("40 90 00", "INSTRUMENTATION", FILLER)
    second = sec("40 90 00", "INSTRUMENTATION", FILLER[:20], doc="addendum_1")
    d = decide([OWN, first, second], [ref(OWN, first)], load_product_map())
    assert [x.mentions_only for x in d] == [False, False, False]


def test_water_and_wastewater_equipment_is_always_read_in_full() -> None:
    """The Manor check, 2026-12-29: "Gravity Thickener Equipment" was read only in part, because the product words say
    "thickener mechanism". Owner decision the same day: in Division 46 an unknown name is not enough to skip text."""
    assert limited([OWN, sec("46 71 13", "GRAVITY THICKENER EQUIPMENT", FILLER), sec("43 23 13", "PUMPS", FILLER)]) == {
        "46 21 00": False, "46 71 13": False, "43 23 13": True}


def test_a_company_with_no_product_in_division_46_still_skims_it() -> None:
    pmap = load_product_map().model_copy(update={"product_lines": {
        "generators": ProductLine(section_prefixes=["26 32"], keywords=["engine generator"])}})
    gen, grit = sec("26 32 13", "ENGINE GENERATORS", FILLER[:20]), sec("46 23 00", "GRIT REMOVAL EQUIPMENT", FILLER)
    assert {d.number: d.mentions_only for d in decide([gen, grit], [], pmap)} == {"26 32 13": False, "46 23 00": True}


def test_a_warranty_section_is_read_in_full_however_often_it_names_the_equipment() -> None:
    warranty = numbered("44 00 10", "PROCESS WARRANTY", ["A. The band screen shall be covered."] * 3 + FILLER)
    assert limited([OWN, warranty])["44 00 10"] is False


def test_a_dropped_section_is_not_marked() -> None:
    assert limited([OWN, sec("03 30 00", "CONCRETE", FILLER)])["03 30 00"] is False


def test_lakeview_has_no_limited_section(lakeview_segmented: tuple[list[Section], list[CrossRef]]) -> None:
    assert not any(d.mentions_only for d in decide(*lakeview_segmented, load_product_map()))


def parts(sections: list[Section]) -> dict[str | None, str | None]:
    return {d.number: d.part for d in decide(sections, [], load_product_map())}


def test_every_section_knows_its_part_of_the_bid() -> None:
    """2026-12-31: in Wheeling 270 of 3,034 listed sentences are about our equipment, the rest hid them."""
    front = sec("7", "COMMERCIAL TERMS", FILLER).model_copy(update={"numbering_style": "front_end"})
    unnumbered = sec("x", "FRONT MATTER", FILLER).model_copy(update={"number": None})
    assert parts([OWN, front, unnumbered, sec("00 72 00", "GENERAL CONDITIONS", FILLER),
                  sec("01 33 00", "SUBMITTAL PROCEDURES", FILLER), sec("09 90 00", "COATINGS", FILLER)]) == {
        "46 21 00": "Our equipment", "7": "Bid and contract", None: "Bid and contract",
        "00 72 00": "Bid and contract", "01 33 00": "Project rules", "09 90 00": "Other sections"}


def test_a_bid_without_a_section_of_ours_has_no_parts() -> None:  # a short purchase request: one list, as before
    assert set(parts([sec("01 33 00", "SUBMITTALS", FILLER), sec("43 23 13", "PUMPS", FILLER)]).values()) == {None}


def test_a_replaced_section_has_no_part_and_makes_none() -> None:
    old = OWN.model_copy(update={"superseded_by": "Addendum 1"})
    assert set(parts([old, sec("43 23 13", "PUMPS", FILLER)]).values()) == {None}
    assert parts([old, sec("46 43 00", "CIRCULAR CLARIFIER EQUIPMENT", FILLER)]) == {
        "46 21 00": None, "46 43 00": "Our equipment"}
