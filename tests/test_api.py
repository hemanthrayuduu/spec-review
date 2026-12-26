"""The API service: jobs, runs, items, decisions, page images, and outputs (Phase 3, spec 5 layer 2)."""

import json
import os
import time
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from api_fixtures import api_settings, client_with_run, failing_runner, fake_runner
from run_fixtures import R_COMPLY, R_DEVIATION, make_package, make_run
from spec_review.api.main import create_app, safe_name
from spec_review.api.uploads import unique_path
from spec_review.outputs.bundle import OutputsResult

def _pdf_bytes(tmp_path: Path) -> bytes:
    from pdf_fixtures import make_pdf
    return make_pdf(tmp_path / "up.pdf", ["<p>Screens shall be stainless.</p>"]).read_bytes()


def _wait(client, job_id: str) -> dict:  # type: ignore[no-untyped-def]
    for _ in range(200):
        job = client.get(f"/jobs/{job_id}").json()
        if job["status"] in ("done", "failed"):
            return job
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def test_upload_runs_a_job_and_reports_progress(tmp_path: Path) -> None:
    client, settings = client_with_run(tmp_path)
    r = client.post("/jobs/upload", data={"package_name": "My Package"},
                    files=[("files", ("specs.pdf", _pdf_bytes(tmp_path), "application/pdf"))])
    assert r.status_code == 200, r.text
    job = _wait(client, r.json()["job_id"])
    assert job["status"] == "done" and job["stages_done"] == 3 and job["run_id"]
    assert job["stages_total"] == 13 and job["stage"] == "addenda"
    assert any(p.name.startswith("my_package-") for p in settings.uploads_dir.iterdir())


def test_upload_names_are_made_safe_and_non_pdfs_refused(tmp_path: Path) -> None:  # Review Focus 1
    client, settings = client_with_run(tmp_path)
    r = client.post("/jobs/upload", data={"package_name": "x"},
                    files=[("files", ("../../etc/x.pdf", _pdf_bytes(tmp_path), "application/pdf"))])
    assert r.status_code == 200 and not (tmp_path / "etc").exists()
    saved = [p for p in settings.uploads_dir.rglob("*.pdf")]
    assert [p.name for p in saved] == ["x.pdf"] and all(settings.uploads_dir in p.parents for p in saved)
    bad = client.post("/jobs/upload", data={"package_name": "x"}, files=[("files", ("notes.txt", b"hi", "text/plain"))])
    assert bad.status_code == 400


def test_safe_name() -> None:
    assert safe_name("../../etc/My Spec (final).PDF") == "My_Spec__final_.pdf"
    assert safe_name("a/b\\c.pdf") == "c.pdf" and safe_name("..hidden.pdf") == "hidden.pdf"


def test_sample_refuses_paths_outside_dev(tmp_path: Path) -> None:
    client, settings = client_with_run(tmp_path)
    assert client.post("/jobs/sample", json={"package": "../../test/x"}).status_code == 400
    (settings.raw_dir / "dev" / "lakeview").mkdir(parents=True)
    r = client.post("/jobs/sample", json={"package": "lakeview"})
    assert r.status_code == 200 and _wait(client, r.json()["job_id"])["status"] == "done"


def test_a_failed_job_reports_its_error(tmp_path: Path) -> None:
    client, settings = client_with_run(tmp_path, runner=failing_runner)
    (settings.raw_dir / "dev" / "lakeview").mkdir(parents=True)
    job = _wait(client, client.post("/jobs/sample", json={"package": "lakeview"}).json()["job_id"])
    assert job["status"] == "failed" and job["error"] == "RuntimeError: extraction exploded"


def test_unknown_job_is_404(tmp_path: Path) -> None:
    client, _ = client_with_run(tmp_path)
    assert client.get("/jobs/nope").status_code == 404


def test_runs_list_the_finished_run(tmp_path: Path) -> None:
    client, _ = client_with_run(tmp_path)
    [run] = client.get("/runs").json()
    assert (run["run_id"], run["package_id"], run["requirements"], run["matched"], run["unreviewed"]) == \
        ("run1", "pkg", 3, True, 3)


def test_stage_files_are_served_by_name_only(tmp_path: Path) -> None:
    client, _ = client_with_run(tmp_path)
    assert client.get("/runs/run1/stage/match").json()["package_id"] == "pkg"
    assert client.get("/runs/run1/stage/secrets").status_code == 404
    assert client.get("/runs/..%2F..%2Fetc/stage/match").status_code == 404


def test_items_show_the_saved_decision(tmp_path: Path) -> None:
    client, _ = client_with_run(tmp_path)
    r = client.post("/runs/run1/decisions", json={"req_id": R_COMPLY, "final_status": "deviation", "reviewer": "hr",
                                                  "note": "panels are 304L"})
    assert r.status_code == 200
    item = next(i for i in client.get("/runs/run1/items").json() if i["req_id"] == R_COMPLY)
    assert (item["final_status"], item["reviewed"], item["code"], item["note"], item["ai_status"]) == \
        ("deviation", True, "D", "panels are 304L", "comply")
    assert [d["final_status"] for d in client.get(f"/runs/run1/decisions/{quote(R_COMPLY, safe='')}/history").json()] == ["deviation"]


def test_an_approved_deviation_lands_in_review_exceptions(tmp_path: Path) -> None:
    client, settings = client_with_run(tmp_path)
    client.post("/runs/run1/decisions", json={"req_id": R_DEVIATION, "final_status": "deviation", "reviewer": "hr"})
    assert R_DEVIATION in (settings.knowledge_dir / "review_exceptions.csv").read_text()


def test_decision_for_an_unknown_requirement_is_404_and_writes_nothing(tmp_path: Path) -> None:  # Review Focus 2
    client, _ = client_with_run(tmp_path)
    r = client.post("/runs/run1/decisions", json={"req_id": "nope", "final_status": "comply", "reviewer": "hr"})
    assert r.status_code == 404 and client.get("/runs/run1/decisions/nope/history").json() == []


def test_decision_with_a_bad_status_is_422(tmp_path: Path) -> None:
    client, _ = client_with_run(tmp_path)
    r = client.post("/runs/run1/decisions", json={"req_id": R_COMPLY, "final_status": "maybe", "reviewer": "hr"})
    assert r.status_code == 422


def test_page_png_renders_with_a_highlight(tmp_path: Path) -> None:
    client, _ = client_with_run(tmp_path)
    plain = client.get("/runs/run1/page/specs/1.png")
    r = client.get("/runs/run1/page/specs/1.png", params={"req_id": R_COMPLY})
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.content[:4] == b"\x89PNG"
    assert r.content != plain.content  # the highlight changed the image
    assert client.get("/runs/run1/page/specs/9.png").status_code == 404
    assert client.get("/runs/run1/page/..%2Fsecret/1.png").status_code == 404


def test_outputs_generate_and_download(tmp_path: Path) -> None:
    client, _ = client_with_run(tmp_path)
    res = client.post("/runs/run1/outputs").json()
    assert "compliance_matrix.xlsx" in res["files"] and "specs_marked.pdf" in res["files"]
    r = client.get("/runs/run1/outputs/addendum_diff.md")
    assert r.status_code == 200 and "7 years" in r.text
    assert client.get("/runs/run1/outputs/run.json").status_code == 404


def test_addenda_route_pairs_before_and_after(tmp_path: Path) -> None:
    client, _ = client_with_run(tmp_path)
    [replace, date] = client.get("/runs/run1/addenda").json()
    assert replace["target_paragraph"] == "2.01.B" and "5 years" in replace["before"][0]["text"]
    assert "7 years" in replace["after"][0]["text"] and replace["items"][0]["req_id"] == R_DEVIATION
    assert date["action"] == "revise_date" and date["new_text"] == "December 15, 2026."
    assert replace["after_placeholder"] == "(no new text found)"  # final review: "(deleted)" only for a deletion


def test_names_that_differ_only_in_case_are_kept_apart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review, 2026-12-25: the hosted share does not tell A.pdf from a.pdf, so one of them overwrote the other after both
    had passed on the container's own disk, which does."""
    monkeypatch.setattr(Path, "exists", lambda self: self.name in {p.name for p in self.parent.iterdir()})  # like that disk
    (tmp_path / "Specs.pdf").write_bytes(b"%PDF-")
    assert unique_path(tmp_path, "specs.pdf").name == "specs_2.pdf"
    (tmp_path / "specs_2.pdf").write_bytes(b"%PDF-")
    assert unique_path(tmp_path, "SPECS.pdf").name == "SPECS_3.pdf"
    assert unique_path(tmp_path, "rfp.pdf").name == "rfp.pdf"


def test_upload_keeps_two_files_whose_safe_names_collide(tmp_path: Path) -> None:
    """Final review: "Spec (1).pdf" and "Spec [1].pdf" both became Spec__1_.pdf, and one file was lost."""
    client, settings = client_with_run(tmp_path)
    pdf = _pdf_bytes(tmp_path)
    r = client.post("/jobs/upload", data={"package_name": "x"},
                    files=[("files", ("Spec (1).pdf", pdf, "application/pdf")),
                           ("files", ("Spec [1].pdf", pdf + b"\n", "application/pdf"))])
    assert r.status_code == 200, r.text
    assert sorted(p.name for p in settings.uploads_dir.rglob("*.pdf")) == ["Spec__1_.pdf", "Spec__1__2.pdf"]


def test_runs_list_a_folder_with_an_unreadable_run_file_as_damaged(tmp_path: Path) -> None:
    """Final review: one broken run.json made GET /runs fail, which emptied the app's run picker. Review 2026-12-02
    item 4: it must not vanish silently either."""
    client, settings = client_with_run(tmp_path)
    (settings.runs_dir / "broken").mkdir()
    (settings.runs_dir / "broken" / "run.json").write_text("{")
    r = client.get("/runs")
    rows = {x["run_id"]: x for x in r.json()}
    assert r.status_code == 200 and set(rows) == {"run1", "broken"}
    assert rows["broken"]["status"] == "damaged" and rows["run1"]["status"] != "damaged"


def test_a_truncated_stage_file_is_damaged_not_a_500(tmp_path: Path) -> None:
    """Review item 4: a kill mid-write truncated extract.json; the run vanished and /items returned 500."""
    client, settings = client_with_run(tmp_path)
    (settings.runs_dir / "run1" / "extract.json").write_text('{"package_id": "x", "requirem')
    rows = {x["run_id"]: x for x in client.get("/runs").json()}
    assert rows["run1"]["status"] == "damaged"
    r = client.get("/runs/run1/items")
    assert r.status_code == 422 and "damaged" in r.json()["detail"]


def test_run_files_are_written_through_a_temp_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review item 4: a write that dies part way leaves the old file whole and no temp file behind."""
    from spec_review.runs import write_atomic
    target = tmp_path / "extract.json"
    target.write_text("old")
    real_replace = os.replace
    monkeypatch.setattr(os, "replace", lambda *a: (_ for _ in ()).throw(OSError("killed")))
    with pytest.raises(OSError):
        write_atomic(target, "new")
    monkeypatch.setattr(os, "replace", real_replace)
    assert target.read_text() == "old" and [p.name for p in tmp_path.iterdir()] == ["extract.json"]
    write_atomic(target, "new")
    assert target.read_text() == "new"


def test_page_png_serves_a_document_in_a_subfolder(tmp_path: Path) -> None:
    """Final review: doc_id "sub/specs" (spec 7) could not reach the page route."""
    settings = api_settings(tmp_path)
    pkg = make_package(tmp_path)
    (pkg / "sub").mkdir()
    (pkg / "specs.pdf").rename(pkg / "sub" / "specs.pdf")
    run_dir = make_run(settings.runs_dir, pkg)
    extract = json.loads((run_dir / "extract.json").read_text())
    for req in extract["requirements"]:
        req["doc_id"] = "sub/specs"
    (run_dir / "extract.json").write_text(json.dumps(extract))
    client = TestClient(create_app(settings, runner=fake_runner))
    r = client.get("/runs/run1/page/sub%2Fspecs/1.png", params={"req_id": R_COMPLY})
    assert r.status_code == 200 and r.content[:4] == b"\x89PNG"


def test_page_png_serves_a_pdf_with_an_upper_case_suffix(tmp_path: Path, case_sensitive_disk: None) -> None:
    """Code review: the page route looked for specs.pdf, so Specs.PDF on a Linux disk gave 404."""
    settings = api_settings(tmp_path)
    pkg = make_package(tmp_path)
    (pkg / "specs.pdf").rename(pkg / "specs.PDF")
    make_run(settings.runs_dir, pkg)
    client = TestClient(create_app(settings, runner=fake_runner))
    assert client.get("/runs/run1/page/specs/1.png").status_code == 200


@pytest.mark.parametrize("run_id", ["%2e%2e", "%2e", ".hidden"])
def test_a_dot_name_is_never_a_run(tmp_path: Path, run_id: str) -> None:
    """Code review: run id ".." passed the check and pointed at the folder above runs/."""
    client, settings = client_with_run(tmp_path)
    (settings.runs_dir / ".hidden").mkdir()
    assert client.get(f"/runs/{run_id}/decisions/x/history").status_code == 404


def test_health_answers_without_touching_runs(tmp_path: Path) -> None:
    """Phase 4: container health checks and the hosted app probe this route."""
    client, _ = client_with_run(tmp_path)
    r = client.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


def test_the_api_keeps_ingest_results_in_the_configured_cache(tmp_path: Path) -> None:
    """Hosted, INGEST_CACHE_DIR is on the file share: the API's runs must use it, not the container's disk."""
    from spec_review.api.main import package_runner
    from spec_review.config import Settings
    from spec_review.runs import RunWriter

    settings = api_settings(tmp_path).model_copy(update={
        "ingest_cache_dir": tmp_path / "share/ingest",
        "knowledge_dir": Settings(_env_file=None).knowledge_dir})  # type: ignore[call-arg]
    package_runner(settings)(make_package(tmp_path), RunWriter("r-cache", root=settings.runs_dir))
    assert list((tmp_path / "share/ingest").glob("*.json"))


def test_a_second_generate_for_the_same_run_is_refused_while_one_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review item 14: two Generate clicks interleaved their writes into the same files."""
    import threading
    from spec_review.api import main
    client, _ = client_with_run(tmp_path)
    started, release = threading.Event(), threading.Event()
    real = main.publish_outputs

    def slow(view, out_dir):  # type: ignore[no-untyped-def]
        started.set()
        release.wait(5)
        return real(view, out_dir)

    monkeypatch.setattr(main, "publish_outputs", slow)
    first: list[int] = []
    t = threading.Thread(target=lambda: first.append(client.post("/runs/run1/outputs").status_code))
    t.start()
    assert started.wait(5)
    assert client.post("/runs/run1/outputs").status_code == 409
    release.set()
    t.join(10)
    assert first == [200]
    assert client.post("/runs/run1/outputs").status_code == 200  # the lock is released


def test_outputs_are_built_in_a_temp_folder_and_outputs_json_comes_last(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review item 14: a failure mid-build leaves no half-written output and no listing that names one."""
    client, settings = client_with_run(tmp_path)
    first = client.post("/runs/run1/outputs").json()
    out = settings.runs_dir / "run1" / "outputs"
    old_matrix = (out / "compliance_matrix.xlsx").read_bytes()

    def boom(view, out_dir):  # type: ignore[no-untyped-def]
        (out_dir / "compliance_matrix.xlsx").write_bytes(b"partial")
        raise RuntimeError("died mid-build")

    from spec_review.outputs import bundle
    monkeypatch.setattr(bundle, "write_outputs", boom)
    with pytest.raises(RuntimeError):
        client.post("/runs/run1/outputs")
    assert (out / "compliance_matrix.xlsx").read_bytes() == old_matrix
    assert OutputsResult.model_validate_json((out / "outputs.json").read_text()).files == first["files"]
    assert [p.name for p in out.iterdir() if p.name.startswith(".building")] == []


def test_over_cap_upload_leaves_no_folder_behind(tmp_path: Path) -> None:
    """Review item 15: the folder was made before the size check, so a refused upload left files."""
    client, settings = client_with_run(tmp_path)
    settings.max_upload_mb = 1
    data = b"%PDF-1.4\n" + b"x" * 1_100_000
    r = client.post("/jobs/upload", data={"package_name": "big"}, files=[("files", ("a.pdf", data, "application/pdf"))])
    assert r.status_code == 413
    assert not settings.uploads_dir.exists() or list(settings.uploads_dir.iterdir()) == []


def test_upload_cap_counts_the_streamed_bytes_and_cleans_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review item 15: when the declared size is unknown, the running total still refuses and removes the partial."""
    from starlette.datastructures import UploadFile
    real_init = UploadFile.__init__

    def no_size(self, *a, **k):  # type: ignore[no-untyped-def]
        real_init(self, *a, **k)
        self.size = None

    monkeypatch.setattr(UploadFile, "__init__", no_size)
    client, settings = client_with_run(tmp_path)
    settings.max_upload_mb = 1
    data = b"%PDF-1.4\n" + b"x" * 1_100_000
    r = client.post("/jobs/upload", data={"package_name": "big"}, files=[("files", ("a.pdf", data, "application/pdf"))])
    assert r.status_code == 413
    assert list(settings.uploads_dir.iterdir()) == []


def test_upload_names_are_capped_and_same_name_uploads_do_not_collide(tmp_path: Path) -> None:
    """Review item 15: unbounded names gave 500s; same-second same-name uploads shared a folder."""
    client, settings = client_with_run(tmp_path)
    assert len(safe_name("a" * 400 + ".pdf")) <= 104
    pdf = _pdf_bytes(tmp_path)
    for _ in range(2):
        r = client.post("/jobs/upload", data={"package_name": "p" * 300},
                        files=[("files", ("n" * 400 + ".pdf", pdf, "application/pdf"))])
        assert r.status_code == 200, r.text
    folders = [p for p in settings.uploads_dir.iterdir()]
    assert len(folders) == 2 and all(len(p.name) < 100 for p in folders)
    assert not [p for p in folders if p.name.startswith(".incoming")]


def test_an_unhandled_error_is_json_with_a_request_id_and_a_logged_traceback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                             caplog: pytest.LogCaptureFixture) -> None:
    """Review item 19: partners saw plain-text 'Internal Server Error' and the traceback was not tied to anything."""
    from spec_review.api import main
    settings = api_settings(tmp_path)
    make_run(settings.runs_dir, make_package(tmp_path))
    client = TestClient(create_app(settings, runner=fake_runner), raise_server_exceptions=False)
    monkeypatch.setattr(main, "load_run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom secret")))
    r = client.get("/runs/run1/items")
    body = r.json()
    assert r.status_code == 500 and r.headers["content-type"].startswith("application/json")
    assert len(body["request_id"]) == 8 and body["request_id"] in body["detail"] and "boom secret" not in body["detail"]
    record = next(x for x in caplog.records if body["request_id"] in x.getMessage())
    assert record.exc_info is not None and "boom secret" in str(record.exc_info[1])
