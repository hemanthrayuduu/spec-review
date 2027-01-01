"""The parts of a bid (2026-12-31): the list opens on the company's equipment, and what is in the other parts stays
visible. In Wheeling 270 of 3,034 listed sentences are about our equipment."""

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from api_fixtures import api_settings, fake_runner
from run_fixtures import R_COMPLY, R_DEVIATION, R_OPEN, make_package, make_run
from spec_review.api.main import create_app
from spec_review.models import FilterResult, SectionDecision
from spec_review.outputs.compliance_xlsx import write_compliance_matrix
from spec_review.public.export import ReviewInfo, write_review
from spec_review.review.run_view import load_run
from spec_review.runs import RunWriter
from test_app_groups import page, shown
from test_export_demo import demo_run

sys.path.insert(0, str(Path(__file__).parents[1] / "app"))
from api_client import ApiClient  # noqa: E402

R_TERM = "rfp#1:g1:r1"  # the deviation, moved to the contract terms
OURS, TERMS = "Our equipment", "Bid and contract"


def split_in_parts(run: Path, ours: str | None = OURS, terms: str | None = TERMS, **about: object) -> Path:
    """The run's second item becomes a contract term with a red flag in it, and filter.json says who is what."""
    for name in ("extract.json", "match.json"):
        (run / name).write_text((run / name).read_text().replace(R_DEVIATION, R_TERM))
    extract = json.loads((run / "extract.json").read_text())
    for r in extract["requirements"]:
        if r["req_id"] == R_TERM:
            r |= {"source_text": "Liquidated damages of $1,500 per day shall apply.", "section_number": "7"}
    (run / "extract.json").write_text(json.dumps(extract))
    RunWriter(run.name, root=run.parent).write("filter", FilterResult(package_id="pkg", decisions=[
        SectionDecision(section_id="specs#1", number="46 61 00", title="MEMBRANES", keep=True, part=ours,  # type: ignore[arg-type]
                        reasons=["prefix"], method="rule"),
        SectionDecision(**{"section_id": "rfp#1", "number": "7", "title": "COMMERCIAL TERMS", "keep": True,
                           "part": terms, "reasons": ["front end"], "method": "rule"} | about)]))
    return run


@pytest.fixture
def run(tmp_path: Path) -> Path:
    return make_run(api_settings(tmp_path).runs_dir, make_package(tmp_path))


@pytest.fixture
def api(tmp_path: Path, run: Path) -> ApiClient:
    return ApiClient("http://testserver", http=TestClient(create_app(api_settings(tmp_path), runner=fake_runner)))


def test_each_item_carries_the_part_of_its_section(run: Path) -> None:
    assert [i.part for i in load_run(run, {}).items] == [None, None, None]  # a review from before the parts
    assert {i.req.req_id: i.part for i in load_run(split_in_parts(run), {}).items} == {
        R_COMPLY: OURS, R_TERM: TERMS, R_OPEN: OURS}


def test_the_checklist_opens_on_our_equipment(api: ApiClient, run: Path) -> None:
    split_in_parts(run)
    at = page("checklist", api)
    parts = at.radio(key="cl_part")
    assert not at.exception and parts.value == OURS and shown(at).startswith("2 of 3 shown")
    assert parts.options == ["Our equipment", "Other sections", "Project rules", "Bid and contract", "All"]
    assert list(parts.proto.captions) == ["0 of 2 reviewed", "none", "none", "0 of 1 reviewed", "0 of 3 reviewed"]
    assert sum(at.dataframe[0].value["Items"]) == 2  # the group table counts what is shown
    parts.set_value("All").run()
    assert shown(at).startswith("3 of 3 shown") and sum(at.dataframe[0].value["Items"]) == 3


def test_red_flags_in_the_other_parts_are_named_on_the_first_page(api: ApiClient, run: Path) -> None:
    split_in_parts(run)
    at = page("checklist", api)
    said = "Red flags in the other parts: 1 in Bid and contract."
    assert said in [c.value for c in at.caption]
    at.radio(key="cl_part").set_value(TERMS).run()
    assert not at.exception and not [c for c in at.caption if "Red flags in the other parts" in c.value]


def test_bulk_approval_covers_only_the_part_shown(api: ApiClient, run: Path) -> None:
    split_in_parts(run)
    at = page("checklist", api)
    at.radio(key="cl_part").set_value(TERMS).run()
    assert not [b for b in at.button if b.label.startswith("Approve all shown")]  # the comply item is in our equipment


def test_a_filter_left_from_another_part_does_not_break_the_page(api: ApiClient, run: Path) -> None:
    split_in_parts(run)
    at = page("checklist", api)
    at.radio(key="cl_part").set_value(TERMS).run()
    at.multiselect(key="cl_section").set_value(["7"]).run()
    assert shown(at).startswith("1 of 3 shown")
    at.radio(key="cl_part").set_value(OURS).run()  # section 7 is not among these
    assert not at.exception and shown(at).startswith("2 of 3 shown")


def test_a_review_without_parts_keeps_one_list(api: ApiClient, run: Path) -> None:
    at = page("checklist", api)
    assert not at.exception and not [r for r in at.radio if r.key == "cl_part"] and shown(at).startswith("3 of 3 shown")
    split_in_parts(run, ours=None, terms=None)
    assert shown(page("checklist", api)).startswith("3 of 3 shown")


def test_the_list_opens_on_everything_when_our_sections_gave_no_item(api: ApiClient, run: Path) -> None:
    split_in_parts(run, ours="Other sections")
    at = page("checklist", api)
    assert at.radio(key="cl_part").value == "All" and shown(at).startswith("3 of 3 shown")


def test_the_matrix_names_the_part(run: Path, tmp_path: Path) -> None:
    def column(name: str) -> list[object]:
        ws = load_workbook(write_compliance_matrix(load_run(run, {}), tmp_path / "m.xlsx"))["Compliance matrix"]
        at = [c.value for c in ws[1]].index(name)
        return [row[at].value for row in ws.iter_rows(min_row=2)]

    assert column("Part of the bid") == [None, None, None]
    split_in_parts(run)
    assert column("Part of the bid") == [OURS, TERMS, OURS]


def test_the_website_gets_the_part_and_the_red_flags_of_each_item(tmp_path: Path) -> None:
    run = split_in_parts(demo_run(tmp_path))
    items = json.loads((write_review(load_run(run, {}), ReviewInfo(slug="abc", title="My bid", kind="upload", about="x"),
                                     tmp_path / "out", run_dir=run) / "review.json").read_text())["items"]
    assert [(i["id"], i["part"], i["flags"]) for i in items] == [
        (R_COMPLY, OURS, []), (R_TERM, TERMS, ["liquidated_damages"]), (R_OPEN, OURS, [])]


def pickers(at: object) -> dict[str, list[str]]:
    """Every keyed picker's option labels. The status filter lists the statuses there are, so a decision may change it."""
    return {w.key: list(w.options) for w in [*at.radio, *at.selectbox, *at.multiselect]  # type: ignore[attr-defined]
            if w.key and w.key != "cl_status"}


def test_a_decision_changes_no_picker_label(api: ApiClient, run: Path) -> None:
    """Review 2026-12-31: the browser keeps a choice as its label's text. The labels held review counts and the final
    status, so after a decision the choice was gone, the pickers jumped to their first option, and the next Approve was
    saved on a requirement the engineer had never opened. AppTest does not keep the old text, so the labels are checked."""
    split_in_parts(run)
    at = page("checklist", api)
    at.radio(key="cl_part").set_value("All").run()
    at.selectbox(key="cl_req").set_value(R_TERM).run()
    before = pickers(at)
    at.selectbox(key=f"cl_final_{R_TERM}").set_value("comply").run()
    at.button(key=f"cl_approve_{R_TERM}").click().run()
    assert not at.exception and pickers(at) == before
    assert next(i for i in api.items("run1") if i["req_id"] == R_TERM)["final_status"] == "comply"


def test_the_filters_keep_their_labels_in_every_part(api: ApiClient, run: Path) -> None:
    split_in_parts(run)
    at = page("checklist", api)
    filters = ("cl_group", "cl_evidence", "cl_answer", "cl_part")
    ours = {k: v for k, v in pickers(at).items() if k in filters}
    at.radio(key="cl_part").set_value(TERMS).run()
    assert {k: v for k, v in pickers(at).items() if k in filters} == ours


def water_equipment(run: Path, **about: object) -> Path:
    return split_in_parts(run, terms="Other sections", number="46 71 13", title="GRAVITY THICKENER EQUIPMENT", **about)


MAYBE = "46 71 13 GRAVITY THICKENER EQUIPMENT"


def test_water_equipment_filed_elsewhere_is_named_on_the_first_page(api: ApiClient, run: Path) -> None:
    """Review 2026-12-31: Manor's thickener section is the company's, but its title is not among the product words. It
    was filed under "Other sections" without a word, so an engineer could finish the first page and never see it."""
    water_equipment(run)
    assert api.health("run1")["maybe_ours"] == [MAYBE]
    at = page("checklist", api)
    named = [c.value for c in at.caption if "may also be yours" in c.value]
    assert len(named) == 1 and MAYBE in named[0] and "Other sections" in named[0]
    at.radio(key="cl_part").set_value("Other sections").run()
    assert not at.exception and not [c for c in at.caption if "may also be yours" in c.value]


@pytest.mark.parametrize("terms,about", [
    ("Other sections", {"number": "46 71 13", "mentions_only": True}),  # the brief names these
    ("Other sections", {"number": "09 90 00"}), (OURS, {"number": "46 71 13"}), (None, {"number": "46 71 13"})])
def test_only_water_equipment_read_in_full_may_also_be_ours(run: Path, terms: str | None, about: dict[str, object]) -> None:
    assert load_run(split_in_parts(run, terms=terms, title="X", **about), {}).maybe_ours == []


def test_the_website_gets_the_water_equipment_filed_elsewhere(tmp_path: Path) -> None:
    run = water_equipment(demo_run(tmp_path))
    data = json.loads((write_review(load_run(run, {}), ReviewInfo(slug="abc", title="My bid", kind="upload", about="x"),
                                    tmp_path / "out", run_dir=run) / "review.json").read_text())
    assert data["maybe_ours"] == [MAYBE]
