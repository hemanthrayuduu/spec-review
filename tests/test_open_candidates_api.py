"""The API and jobs for open candidates: lists, decisions, a degraded job, and the run health block."""

from pathlib import Path

from fastapi.testclient import TestClient

from api_fixtures import api_settings, client_with_run, fake_runner
from open_fixtures import C_LOST, C_OPEN, C_SHALL, add_open
from run_fixtures import make_package, make_run
from spec_review.api.main import create_app
from spec_review.models import CoverageReport
from spec_review.runs import RunWriter


def open_client(tmp_path: Path, **kw: object) -> TestClient:
    client, settings = client_with_run(tmp_path)
    add_open(settings.runs_dir / "run1", **kw)  # type: ignore[arg-type]
    return client


def test_candidates_endpoint_lists_open_dismissed_and_uncited(tmp_path: Path) -> None:
    body = open_client(tmp_path).get("/runs/run1/candidates").json()
    by_id = {c["candidate_id"]: c for c in body["open"]}
    assert set(by_id) == {C_OPEN, C_LOST} and body["candidates_known"] is True
    assert (by_id[C_OPEN]["doc_id"], by_id[C_OPEN]["page"]) == ("specs", 2) and by_id[C_OPEN]["cited"]
    assert by_id[C_LOST]["text"] is None and not by_id[C_LOST]["cited"] and "no citation" in by_id[C_LOST]["where"]
    assert [d["candidate_id"] for d in body["dismissed_shall"]] == [C_SHALL]


def test_a_candidate_decision_closes_it_and_leaves_the_items_alone(tmp_path: Path) -> None:
    client = open_client(tmp_path)
    key = f"candidate:{C_OPEN}"
    r = client.post("/runs/run1/decisions", json={"req_id": key, "final_status": "not_applicable",
                                                  "note": "boilerplate", "reviewer": "hr"})
    assert r.status_code == 200
    body = client.get("/runs/run1/candidates").json()
    assert [c["candidate_id"] for c in body["open"]] == [C_LOST]
    assert body["decided"][0]["final_status"] == "not_applicable" and body["decided"][0]["note"] == "boilerplate"
    run = next(r for r in client.get("/runs").json() if r["run_id"] == "run1")
    assert run["unreviewed"] == 3 and run["open_candidates"] == 1  # the candidate decision is not an item decision
    assert client.post("/runs/run1/decisions", json={"req_id": "candidate:nope", "final_status": "comply",
                                                     "reviewer": "hr"}).status_code == 404


def test_a_deviation_decision_on_a_candidate_is_recorded_without_a_citation(tmp_path: Path) -> None:
    client = open_client(tmp_path)
    r = client.post("/runs/run1/decisions", json={"req_id": f"candidate:{C_LOST}", "final_status": "deviation",
                                                  "note": "we cannot", "reviewer": "hr"})
    assert r.status_code == 200


def test_health_reports_coverage_match_state_and_partial_rejects(tmp_path: Path) -> None:
    client, settings = client_with_run(tmp_path)
    run = settings.runs_dir / "run1"
    add_open(run)
    RunWriter("run1", root=settings.runs_dir).write("coverage", CoverageReport(
        package_id="pkg", pages_total=3, pages_text=2, pages_ocr=0, pages_blank=0, blocks_total=1, blocks_unassigned=0,
        removed_header_footer_lines=0, sections_total=1, sections_kept=1, pages_in_kept_sections=1,
        unparsed_addendum_items=0, unresolved_xrefs=0, silent_drops=0, skipped_files=["b.pdf: not a PDF"],
        needs_ocr_pages=["specs:2"]))
    h = client.get("/runs/run1/health").json()
    assert h["coverage"]["skipped_files"] == ["b.pdf: not a PDF"] and h["coverage"]["needs_ocr_pages"] == ["specs:2"]
    assert h["match_state"] == "matched" and h["match_notes"] == [] and h["groups_failed"] == 0
    assert h["open_candidates"] == 2 and h["draft_banner"].startswith("DRAFT")


def test_health_of_an_old_run_has_no_coverage(tmp_path: Path) -> None:
    client, _ = client_with_run(tmp_path)
    h = client.get("/runs/run1/health").json()
    assert h["coverage"] is None and h["open_candidates"] == 0


def test_health_says_why_a_match_failed(tmp_path: Path) -> None:
    settings = api_settings(tmp_path)
    make_run(settings.runs_dir, make_package(tmp_path), skipped=True)
    h = TestClient(create_app(settings, runner=fake_runner)).get("/runs/run1/health").json()
    assert h["match_state"] == "skipped" and h["match_notes"] == ["matching failed: KnowledgeError: test"]


def test_a_job_whose_extraction_groups_failed_is_degraded(tmp_path: Path) -> None:
    settings = api_settings(tmp_path)

    def runner(package_dir: Path, writer: RunWriter) -> None:
        fake_runner(package_dir, writer)
        run = writer.run_dir
        make_run(settings.runs_dir, make_package(tmp_path / "x"), run.name)  # a complete run in this run's folder
        add_open(run, groups_failed=2)

    from spec_review.api.jobs import JobManager
    jobs = JobManager(settings.runs_dir, runner)
    pkg = make_package(tmp_path / "p")
    job = jobs.wait(jobs.submit(pkg).job_id, 30)
    assert job.status == "done" and job.degraded and "2" in (job.degraded_reason or "")
    jobs2 = JobManager(settings.runs_dir, fake_runner)
    assert not jobs2.wait(jobs2.submit(pkg).job_id, 30).degraded


def test_run_list_marks_a_degraded_run(tmp_path: Path) -> None:
    client = open_client(tmp_path, groups_failed=3)
    run = next(r for r in client.get("/runs").json() if r["run_id"] == "run1")
    assert run["degraded"] is True and "3" in run["degraded_reason"]
