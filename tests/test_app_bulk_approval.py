"""Bulk approval covers comply items only (owner, 2026-12-24).

A comply already rests on a guaranteed capability row (owner rule, 2026-11-14). A clarification changes the letter,
and a not_applicable can hide an obligation, for example when text in the bid steers the judge (review 2026-12-02,
item 18), so both need a look of their own.
"""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from api_fixtures import api_settings, fake_runner
from run_fixtures import R_COMPLY, R_DEVIATION, R_OPEN, make_package, make_run, match_report
from spec_review.api.main import create_app
from spec_review.runs import RunWriter

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "app"))
from api_client import ApiClient  # noqa: E402


@pytest.fixture
def api(tmp_path: Path) -> ApiClient:
    settings = api_settings(tmp_path)
    make_run(settings.runs_dir, make_package(tmp_path))
    report = match_report()
    changed = {R_DEVIATION: "comply_with_clarification", R_OPEN: "not_applicable"}
    RunWriter("run1", root=settings.runs_dir).write("match", report.model_copy(update={
        "results": [r.model_copy(update={"status": changed.get(r.req_id, r.status)}) for r in report.results]}))
    return ApiClient("http://testserver", http=TestClient(create_app(settings, runner=fake_runner)))


def test_bulk_approval_offers_only_the_comply_items(api: ApiClient) -> None:
    at = AppTest.from_file(str(ROOT / "app/views/checklist.py"), default_timeout=60)
    at.session_state["api"], at.session_state["run_id"], at.session_state["reviewer"] = api, "run1", "hr"
    at.run()
    assert [b.label for b in at.button if "Approve all" in b.label] == ["Approve all shown (1)"]
    [tick] = [c for c in at.checkbox if "I checked" in c.label]
    assert "comply items" in tick.label and "clarification" not in tick.label
    tick.check().run()
    next(b for b in at.button if "Approve all" in b.label).click().run()
    saved = {i["req_id"]: i["final_status"] for i in api.items("run1") if i["reviewed"]}
    assert saved == {R_COMPLY: "comply"}
