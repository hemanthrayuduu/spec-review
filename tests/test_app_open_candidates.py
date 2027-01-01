"""The review app shows what needs an engineer even when it is not an item (review 2026-12-02 items 2, 3, 18)."""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from api_fixtures import api_settings, fake_runner
from open_fixtures import C_OPEN, add_open
from run_fixtures import make_package, make_run
from spec_review.api.main import create_app
from spec_review.models import CoverageReport
from spec_review.runs import RunWriter

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "app"))
from api_client import ApiClient  # noqa: E402


@pytest.fixture
def api(tmp_path: Path) -> ApiClient:
    settings = api_settings(tmp_path)
    run = make_run(settings.runs_dir, make_package(tmp_path))
    add_open(run, groups_failed=2)
    RunWriter("run1", root=settings.runs_dir).write("coverage", CoverageReport(
        package_id="pkg", pages_total=3, pages_text=2, pages_ocr=0, pages_blank=0, blocks_total=1, blocks_unassigned=0,
        removed_header_footer_lines=0, sections_total=1, sections_kept=1, pages_in_kept_sections=1,
        unparsed_addendum_items=0, unresolved_xrefs=0, silent_drops=0, skipped_files=["b.pdf: not a PDF"],
        needs_ocr_pages=["specs:2"]))
    return ApiClient("http://testserver", http=TestClient(create_app(settings, runner=fake_runner)))


def page(name: str, api: ApiClient) -> AppTest:
    at = AppTest.from_file(str(ROOT / "app/views" / f"{name}.py"), default_timeout=60)
    at.session_state["api"], at.session_state["run_id"], at.session_state["reviewer"] = api, "run1", "hr"
    return at.run()


def text(at: AppTest) -> str:
    parts = [m.value for m in (*at.markdown, *at.warning, *at.error, *at.caption, *at.subheader, *at.info, *at.success)]
    for df in at.dataframe:
        parts.append(df.value.to_csv())
    return "\n".join(parts).replace("\\", "")  # md() escapes Markdown characters


def test_checklist_lists_open_candidates_with_document_page_and_text(api: ApiClient) -> None:
    at = page("checklist", api)
    assert not at.exception
    body = text(at)
    assert "The supplier shall coordinate all work with the Owner." in body and "specs p.2" in body
    assert "no citation" in body.lower()
    assert "2 candidates still need an engineer" in body  # the draft banner


def test_checklist_can_decide_an_open_candidate(api: ApiClient) -> None:
    at = page("checklist", api)
    at.selectbox(key="cand_pick").set_value(f"candidate:{C_OPEN}").run()
    at.selectbox(key=f"cand_final_candidate:{C_OPEN}").set_value("deviation").run()
    at.text_input(key=f"cand_note_candidate:{C_OPEN}").input("we cannot coordinate").run()
    at.button(key=f"cand_save_candidate:{C_OPEN}").click().run()
    assert not at.exception
    got = {c["candidate_id"]: c for c in api.candidates("run1")["decided"]}
    assert got[C_OPEN]["final_status"] == "deviation" and got[C_OPEN]["reviewer"] == "hr"


def test_checklist_lists_dismissed_shall_candidates_apart(api: ApiClient) -> None:
    body = text(page("checklist", api))
    assert "Dismissed as not a requirement, but contain shall or must" in body and "Spare parts shall be stocked" in body
    assert "general note" in body


def test_checklist_warns_when_the_run_is_degraded(api: ApiClient) -> None:
    assert any("2 extraction groups failed" in w.value for w in page("checklist", api).warning)


def test_brief_counts_open_candidates_and_shows_coverage_and_match_state(api: ApiClient) -> None:
    at = page("brief", api)
    assert not at.exception
    assert {m.label: m.value for m in at.metric}["Open candidates"] == "2"
    body = text(at)
    assert "b.pdf: not a PDF" in body and "specs:2" in body


def test_a_skipped_match_says_why(tmp_path: Path) -> None:
    settings = api_settings(tmp_path)
    make_run(settings.runs_dir, make_package(tmp_path), skipped=True)
    client = ApiClient("http://testserver", http=TestClient(create_app(settings, runner=fake_runner)))
    body = text(page("brief", client)) + text(page("checklist", client))
    assert "matching failed: KnowledgeError: test" in body.replace("\\", "")


def test_partial_rejects_are_shown(tmp_path: Path) -> None:
    settings = api_settings(tmp_path)
    run = make_run(settings.runs_dir, make_package(tmp_path))
    add_open(run)  # the fixture's rejected record names an open candidate, not a settled requirement: not partial
    from spec_review.models import CandidateDisposition, ExtractResult, RejectedRecord
    from run_fixtures import R_COMPLY, requirements
    ex = ExtractResult(package_id="pkg", requirements=requirements(), rejected=[RejectedRecord(
        group_id="g1", source_text="Screens shall be 3 mm.", reason="number", detail="3 not on page",
        candidate_ids=["specs#1:c1"])], dispositions=[CandidateDisposition(
            candidate_id="specs#1:c1", outcome="requirement", req_ids=[R_COMPLY], rejected_checks=["number"])])
    RunWriter("run1", root=settings.runs_dir).write("extract", ex)
    client = ApiClient("http://testserver", http=TestClient(create_app(settings, runner=fake_runner)))
    assert "Screens shall be 3 mm." in text(page("brief", client)).replace("\\", "")


def test_the_app_does_not_say_everything_was_read_when_sections_were_read_in_part(api: ApiClient, tmp_path: Path) -> None:
    """Review 2026-12-29: both pages claimed a complete reading while 60 "shall" sentences had been set aside."""
    path = next(tmp_path.rglob("coverage.json"))
    cov = CoverageReport.model_validate_json(path.read_text()).model_copy(update={"skipped_files": [], "needs_ocr_pages": []})
    path.write_text(cov.model_dump_json())
    assert "Every file and page was read." in text(page("brief", api))
    assert "read only in part" not in text(page("checklist", api))
    path.write_text(cov.model_copy(update={"sections_partly_read": 2}).model_dump_json())
    brief = text(page("brief", api))
    assert "Every file and page was read." not in brief
    assert "Every file and page was opened, but 2 sections about something else were read only in part." in brief
    assert "2 sections about something else were read only in part. Their other sentences are not listed here" in text(page("checklist", api))
