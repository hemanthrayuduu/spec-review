"""The public engine (open upload, 2026-12-25): anyone's package in, a published review out, inside the owner's caps.

Only the gateway can reach it. It holds the AI keys, reads files from strangers, and spends real money, so most of
these tests are about what it refuses, what it says, and what it leaves behind.
"""

import json
import logging
import os
import threading
import time
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import docx
import pytest
from fastapi.testclient import TestClient

from pdf_fixtures import make_pdf
from public_fixtures import (FOURTH, KEY, LARKMERE, OTHER, THIRD, TOKEN, engine_settings, locked, on_disk,
                             published, review_runner, send, status_of, two_pages, wait_for)
from run_fixtures import R_COMPLY, R_DEVIATION
from spec_review.api.spend import SpendRefused
from spec_review.config import REPO_ROOT, Settings
from spec_review.models import ExtractResult, VerifyReport
from spec_review.public import engine as engine_module
from spec_review.public.engine import create_engine
from spec_review.public.http import KEY_HEADER
from spec_review.public.limits import Limits
from spec_review.public.status import ReviewStatus, read_budget, write_status
from spec_review.public.work import inspect_files
from spec_review.runs import RunWriter

HEADERS = {KEY_HEADER: KEY}


def engine(settings: Settings, runner: Any = review_runner, **limits: int) -> TestClient:
    return TestClient(create_engine(settings, limits=Limits(**limits), runner=runner, heartbeat=0.02))  # type: ignore[arg-type]


class Gate:
    """A runner that writes the stages it is given, waits until the test lets it go on, then leaves a finished run."""

    def __init__(self, *stages: str) -> None:
        self.go, self.started, self.stages = threading.Event(), threading.Event(), stages

    def __call__(self, package_dir: Path, writer: RunWriter) -> None:
        for stage in self.stages:
            assert writer.on_write is not None
            writer.on_write(stage)
        self.started.set()
        assert self.go.wait(10)
        review_runner(package_dir, writer)


# ---- who gets in, and when it does not start ----

def test_nobody_gets_in_without_the_key(tmp_path: Path) -> None:
    settings = engine_settings(tmp_path)
    client = engine(settings)
    assert client.get("/health").json() == {"status": "ok"}
    for reply in (send(client, TOKEN, ("specs.pdf", two_pages(tmp_path)), key="x" * 64),
                  client.post(f"/public/reviews/{TOKEN}/drafts", json={"decisions": []})):
        assert reply.status_code == 401
    assert on_disk(settings.runs_dir, settings.uploads_dir, published(settings)) == []


def test_only_the_public_routes_exist(tmp_path: Path) -> None:
    """The review app's API lists every run and serves every page. None of that may be reachable from here."""
    client = engine(engine_settings(tmp_path))
    for path in ("/runs", "/groups", "/docs", "/redoc", "/openapi.json", "/jobs/abc", f"/runs/{TOKEN}/items"):
        assert client.get(path, headers=HEADERS).status_code == 404, path


@pytest.mark.parametrize(("changes", "why"), [
    ({"engine_key": ""}, "ENGINE_KEY"), ({"engine_key": "short"}, "ENGINE_KEY"),
    ({"knowledge_dir": REPO_ROOT / "data" / "knowledge"}, "fictional"),
    ({"provider_llm": "azure", "spend_cap_run_usd": 0.0}, "SPEND_CAP_RUN_USD"),
    ({"provider_llm": "azure", "spend_cap_daily_usd": 0.0}, "SPEND_CAP_DAILY_USD"),
    ({"provider_ocr": "azure", "spend_cap_monthly_usd": 0.0}, "SPEND_CAP_MONTHLY_USD"),
    # Without a price every call counts as $0, and no cap ever trips.
    ({"provider_llm": "azure", "llm_price_input_per_mtok": 0.0}, "LLM_PRICE_INPUT_PER_MTOK"),
    ({"provider_llm": "azure", "llm_price_output_per_mtok": 0.0}, "LLM_PRICE_OUTPUT_PER_MTOK"),
    ({"provider_llm": "azure", "azure_openai_judge_deployment": "gpt-5.1"}, "LLM_JUDGE_PRICE_INPUT_PER_MTOK")])
def test_it_does_not_start_open_to_everyone_or_without_its_caps(tmp_path: Path, changes: dict[str, Any], why: str) -> None:
    with pytest.raises(ValueError, match=why):
        create_engine(engine_settings(tmp_path, **changes))


def test_the_owners_own_folders_are_never_used(tmp_path: Path) -> None:
    """2026-12-25: the first sweep would have emptied the owner's reply cache, because the engine shared its folders
    with everything else on the machine. Now it has one folder of its own, whatever the other settings say."""
    mine = {name: tmp_path / "owner" / name for name in ("runs_dir", "uploads_dir", "llm_cache_dir", "ingest_cache_dir", "docintel_cache_dir")}
    for folder in mine.values():
        folder.mkdir(parents=True)
        (folder / "old.json").write_text("paid for")
        os.utime(folder / "old.json", (0, 0))
    settings = Settings(_env_file=None, engine_key=KEY, knowledge_dir=LARKMERE, job_in_subprocess=False,  # type: ignore[call-arg]
                        engine_dir=tmp_path / "engine", **mine)
    with engine(settings) as client:
        send(client, TOKEN, ("specs.pdf", two_pages(tmp_path)))
        assert wait_for(settings, TOKEN).state == "done"
    assert on_disk(tmp_path / "owner") == ["old.json"] * 5
    assert {p.name for p in (tmp_path / "engine").iterdir()} >= {"runs", "uploads", "published"}


# ---- an upload that works ----

def test_an_upload_becomes_a_published_review(tmp_path: Path) -> None:
    settings = engine_settings(tmp_path)
    reply = send(engine(settings), TOKEN, ("specs.pdf", two_pages(tmp_path)), title="  Plant \n upgrade ")
    assert reply.status_code == 202, reply.text
    assert reply.json()["state"] in ("queued", "running", "done") and reply.json()["pages"] == 2
    done = wait_for(settings, TOKEN)
    assert (done.state, done.title, done.files, done.requirements) == ("done", "Plant upgrade", ["specs.pdf"], 3)
    assert done.expires - done.created == timedelta(days=7) and done.message is None
    review = published(settings) / TOKEN / "review"
    data = json.loads((review / "review.json").read_text())
    assert (data["kind"], data["title"], data["total"]) == ("upload", "Plant upgrade", 3)
    assert all((review / p["src"]).is_file() for p in data["pages"]) and data["pages"]
    assert (settings.runs_dir / TOKEN / "run.json").is_file()  # the run has the review's address
    assert on_disk(settings.uploads_dir / TOKEN) == ["specs.pdf"]


def test_what_is_published_names_no_folder_of_the_server(tmp_path: Path) -> None:
    settings = engine_settings(tmp_path)
    send(engine(settings), TOKEN, ("specs.pdf", two_pages(tmp_path)))
    wait_for(settings, TOKEN, "done")
    for path in (published(settings) / TOKEN).rglob("*"):
        if path.is_file():
            assert str(tmp_path).encode() not in path.read_bytes(), path.name


def test_two_files_with_the_same_name_are_both_kept(tmp_path: Path) -> None:
    settings, pdf = engine_settings(tmp_path), two_pages(tmp_path)
    assert send(engine(settings), TOKEN, ("specs.pdf", pdf), ("specs.pdf", pdf)).status_code == 202
    assert wait_for(settings, TOKEN).files == ["specs.pdf", "specs_2.pdf"]


@pytest.mark.parametrize("name", ["../../etc/specs.pdf", "..\\..\\specs.pdf", "/etc/specs.pdf", ".specs.PDF"])
def test_a_file_name_never_becomes_a_path(tmp_path: Path, name: str) -> None:
    settings = engine_settings(tmp_path)
    assert send(engine(settings), TOKEN, (name, two_pages(tmp_path)), title="../../../x").status_code == 202
    assert wait_for(settings, TOKEN).state == "done"
    [upload] = [p for p in settings.uploads_dir.rglob("*") if p.is_file()]
    assert upload.name == "specs.pdf" and upload.parent.parent == settings.uploads_dir / TOKEN


def test_a_title_is_plain_text_of_a_sensible_length(tmp_path: Path) -> None:
    settings = engine_settings(tmp_path)
    client = engine(settings)
    send(client, TOKEN, ("specs.pdf", two_pages(tmp_path)), title="a\u202eb\x00c " + "x" * 200)
    assert wait_for(settings, TOKEN).title == "abc " + "x" * 76
    send(client, OTHER, ("specs.pdf", two_pages(tmp_path)), title=" ")
    assert wait_for(settings, OTHER).title == "specs"  # without a title, the first file's name


@pytest.mark.parametrize("token", ["abc", TOKEN.upper(), TOKEN + "0", "..%2f..%2fx"])
def test_only_a_real_address_is_taken(tmp_path: Path, token: str) -> None:
    settings = engine_settings(tmp_path)
    assert send(engine(settings), token, ("specs.pdf", two_pages(tmp_path))).status_code == 404
    assert on_disk(settings.uploads_dir) == []


def test_an_address_is_used_once(tmp_path: Path) -> None:
    settings, client = engine_settings(tmp_path), None
    client = engine(settings)
    send(client, TOKEN, ("specs.pdf", two_pages(tmp_path)))
    wait_for(settings, TOKEN, "done")
    assert send(client, TOKEN, ("specs.pdf", two_pages(tmp_path))).status_code == 409
    assert wait_for(settings, TOKEN).state == "done"


# ---- what is refused, with a reason a visitor can act on ----

def test_files_that_cannot_be_reviewed_are_refused_by_name_and_not_kept(tmp_path: Path) -> None:
    settings, good = engine_settings(tmp_path), ("specs.pdf", two_pages(tmp_path))
    client = engine(settings)
    cases = [(("notes.txt", b"hello"), "notes.txt isn't a PDF"), (("drawing.pdf", b"PK\x03\x04 a zip file"), "drawing.pdf isn't a PDF"),
             (("empty.pdf", b""), "empty.pdf isn't a PDF"), (("hidden.pdf", b"GIF89a %PDF-1.7"), "hidden.pdf isn't a PDF"),
             (("broken.pdf", b"%PDF-1.7\nnothing else"), "broken.pdf can't be opened"),
             (("secret.pdf", locked(tmp_path)), "secret.pdf is locked with a password")]
    for bad, says in cases:
        reply = send(client, TOKEN, good, bad)
        assert reply.status_code == 400 and says in reply.json()["detail"], (bad[0], reply.text)
    assert on_disk(settings.uploads_dir, settings.runs_dir, published(settings)) == []


def test_too_many_files_pages_or_megabytes_are_refused(tmp_path: Path) -> None:
    settings, pdf = engine_settings(tmp_path), two_pages(tmp_path)
    client = engine(settings, files=2, pages=3, upload_mb=1)
    many = send(client, TOKEN, *[("specs.pdf", pdf)] * 3)
    assert many.status_code == 400 and "2 files" in many.json()["detail"]
    long = send(client, TOKEN, ("a.pdf", pdf), ("b.pdf", pdf))
    assert long.status_code == 400 and "4 pages" in long.json()["detail"] and "3" in long.json()["detail"]
    big = send(client, TOKEN, ("a.pdf", pdf + b"\0" * 1_100_000))
    assert big.status_code == 413 and "1 MB" in big.json()["detail"]
    assert on_disk(settings.uploads_dir, settings.runs_dir, published(settings)) == []


def test_a_form_without_files_gets_a_sentence_and_not_a_validation_dump(tmp_path: Path) -> None:
    client = engine(engine_settings(tmp_path))
    reply = client.post(f"/public/reviews/{TOKEN}", data={"title": "x"}, headers=HEADERS)
    assert reply.status_code == 400 and isinstance(reply.json()["detail"], str) and "PDF" in reply.json()["detail"]


def test_a_full_queue_is_refused(tmp_path: Path) -> None:
    settings, gate, pdf = engine_settings(tmp_path), Gate(), two_pages(tmp_path)
    client = engine(settings, gate, waiting=2)
    try:
        assert [send(client, t, ("specs.pdf", pdf)).status_code for t in (TOKEN, OTHER, THIRD)] == [202] * 3
        full = send(client, FOURTH, ("specs.pdf", pdf))
        assert full.status_code == 429 and "try again" in full.json()["detail"].lower()
        assert status_of(settings, FOURTH) is None and not (settings.uploads_dir / FOURTH).exists()
    finally:
        gate.go.set()
    assert {wait_for(settings, t).state for t in (TOKEN, OTHER, THIRD)} == {"done"}
    assert send(client, FOURTH, ("specs.pdf", pdf)).status_code == 202  # and there is room again
    wait_for(settings, FOURTH)


def _spent(settings: Settings, dollars: float, run_id: str = "earlier", days_ago: int = 0) -> None:
    folder = settings.runs_dir / run_id
    folder.mkdir(parents=True, exist_ok=True)
    when = datetime.now(UTC) - timedelta(days=days_ago)
    (folder / "llm_calls.jsonl").write_text(json.dumps({"prompt_id": "judge_v9", "cost_usd": dollars, "timestamp": when.isoformat()}) + "\n")


@pytest.mark.parametrize(("spent", "says"), [(9.99, "is used up"), (9.95, "covers 1 more page")])
def test_when_the_budget_is_used_up_the_visitor_is_told_when_to_come_back(tmp_path: Path, spent: float, says: str) -> None:
    settings = engine_settings(tmp_path, provider_llm="azure", spend_cap_monthly_usd=100.0)
    _spent(settings, spent)
    reply = send(engine(settings), TOKEN, ("specs.pdf", two_pages(tmp_path)))
    text = reply.json()["detail"]
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    assert reply.status_code == 429 and says in text and f"{tomorrow.day} {tomorrow:%B}" in text and "UTC" in text
    assert "CAP" not in text and "_" not in text  # no setting names: this is for a visitor, not for the owner
    assert on_disk(settings.uploads_dir, published(settings)) == []


def test_money_spent_while_it_waited_fails_the_review_in_plain_words(tmp_path: Path) -> None:
    settings = engine_settings(tmp_path)
    send(engine(settings, _out_of_money), TOKEN, ("specs.pdf", two_pages(tmp_path)))
    failed = wait_for(settings, TOKEN)
    assert failed.state == "failed" and "budget" in (failed.message or "") and "SPEND" not in (failed.message or "")


# ---- what a visitor sees while it runs ----

def test_each_step_is_named_as_it_starts(tmp_path: Path) -> None:
    settings, seen = engine_settings(tmp_path), []

    def runner(package_dir: Path, writer: RunWriter) -> None:
        def look() -> None:
            now = status_of(settings, TOKEN)
            assert now is not None and now.state == "running"
            seen.append((now.steps_done, now.step))
        look()
        assert writer.on_write is not None
        for stage in ("run", "ingest", "segment", "addenda", "xrefs", "filter", "coverage", "candidates"):
            writer.on_write(stage)
            look()
        review_runner(package_dir, writer)
        look()

    send(engine(settings, runner), TOKEN, ("specs.pdf", two_pages(tmp_path)))
    done = wait_for(settings, TOKEN)
    assert done.state == "done" and done.steps_done == done.steps_total == 6
    assert [n for n, _ in seen] == [0, 0, 1, 1, 1, 1, 1, 1, 2, 5]  # "coverage" is written early and late: never back
    assert seen[0][1] == "Reading the pages" and seen[-1][1] == "Drafting the outputs"
    assert len({text for _, text in seen}) == 4


def test_the_requirements_found_show_as_soon_as_they_are_known(tmp_path: Path) -> None:
    settings, found = engine_settings(tmp_path), []

    def runner(package_dir: Path, writer: RunWriter) -> None:
        told = writer.on_write
        assert told is not None

        def note(stage: str) -> None:
            told(stage)
            if stage == "extract":
                found.append(status_of(settings, TOKEN).requirements)  # type: ignore[union-attr]
        writer.on_write = note
        review_runner(package_dir, writer)

    send(engine(settings, runner), TOKEN, ("specs.pdf", two_pages(tmp_path)))
    wait_for(settings, TOKEN, "done")
    assert found == [3]


def test_the_heartbeat_keeps_active_reviews_fresh_and_counts_what_is_judged(tmp_path: Path) -> None:
    settings, gate, pdf = engine_settings(tmp_path), Gate("run", "ingest", "candidates", "extract", "brief"), two_pages(tmp_path)
    client = engine(settings, gate)
    try:
        send(client, TOKEN, ("specs.pdf", pdf))
        send(client, OTHER, ("specs.pdf", pdf))
        assert gate.started.wait(5)
        first, waiting = wait_for(settings, TOKEN, "running"), wait_for(settings, OTHER, "queued")
        assert waiting.ahead == 1 and first.ahead == 0
        log = settings.runs_dir / TOKEN / "llm_calls.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("".join(json.dumps({"prompt_id": p}) + "\n" for p in ("extract_v5", "judge_v9", "judge_v9")) + "{half a li")
        deadline = threading.Event()
        for _ in range(500):
            now = status_of(settings, TOKEN)
            if now is not None and now.checked == 2 and now.updated > first.updated:
                break
            deadline.wait(0.01)
        else:
            raise AssertionError(f"no heartbeat: {status_of(settings, TOKEN)}")
        assert wait_for(settings, OTHER, "queued").updated > waiting.updated
    finally:
        gate.go.set()
    done = wait_for(settings, TOKEN)
    assert done.state == wait_for(settings, OTHER).state == "done"
    assert done.checked is None and wait_for(settings, OTHER).ahead == 0


# ---- when something breaks ----

def _explode(package_dir: Path, writer: RunWriter) -> None:
    raise RuntimeError(f"boom at {package_dir} with key sk-secret")


def _too_slow(package_dir: Path, writer: RunWriter) -> None:
    raise TimeoutError("the package job ran over its time limit of 60 minutes and was stopped")


def _for_a_real_company(package_dir: Path, writer: RunWriter) -> None:
    review_runner(package_dir, writer, company="Real Works Inc.")


def _no_answers(package_dir: Path, writer: RunWriter, failed: int = 4) -> None:
    """A model service that is down: the pipeline goes on, and every part of the text ends as a failed call."""
    review_runner(package_dir, writer)
    if failed == 4:
        writer.write("extract", ExtractResult(package_id=package_dir.name))
    writer.write("verify", VerifyReport(package_id=package_dir.name, records_total=0, quote_passed=0, number_passed=0, quote_pass_rate=None,
                                        number_pass_rate=None, citation_ok=0, records_without_candidate=0, candidates_total=9,
                                        groups_total=4, groups_failed=failed))


def _out_of_money(package_dir: Path, writer: RunWriter) -> None:
    raise SpendRefused(429, "Refused: SPEND_CAP_DAILY_USD")


def _paid(runner: Any) -> Any:
    """The same runner, after model calls that were billed."""
    def run(package_dir: Path, writer: RunWriter) -> None:
        writer.run_dir.mkdir(parents=True, exist_ok=True)
        (writer.run_dir / "llm_calls.jsonl").write_text(json.dumps(
            {"prompt_id": "extract_v5", "cost_usd": 0.4, "timestamp": datetime.now(UTC).isoformat()}) + "\n")
        runner(package_dir, writer)
    return run


@pytest.mark.parametrize(("runner", "counts"), [
    (_explode, False), (_no_answers, False), (_out_of_money, False), (_for_a_real_company, False),
    (_paid(_explode), True), (_paid(_no_answers), True), (_paid(_too_slow), True), (_paid(_for_a_real_company), True)])
def test_a_failed_review_counts_when_the_model_was_paid(tmp_path: Path, runner: Any, counts: bool) -> None:
    """Security review, 2026-12-25: a review that failed after its calls were paid was free, so one address could use up
    the budget of the day with it, and of the month in two."""
    settings = engine_settings(tmp_path)
    send(engine(settings, runner), TOKEN, ("specs.pdf", two_pages(tmp_path)))
    failed = wait_for(settings, TOKEN)
    assert failed.state == "failed" and failed.counts == counts
    assert ("still counts as one of" if counts else "does not count as one of") in (failed.message or "")


def test_replies_nobody_could_use_are_not_called_a_service_that_did_not_answer(tmp_path: Path) -> None:
    settings = engine_settings(tmp_path)
    send(engine(settings, _paid(_no_answers)), TOKEN, ("specs.pdf", two_pages(tmp_path)))
    message = wait_for(settings, TOKEN).message or ""
    assert "could not be used" in message and "did not answer" not in message


@pytest.mark.parametrize(("reading", "asking", "counts"), [(0.3, 0.0, True), (0.3, None, True), (0.0, 0.3, False), (0.0, None, False)])
def test_a_failed_review_counts_when_its_files_kept_the_service_busy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reading: float,
                                                                     asking: float | None, counts: bool) -> None:
    """Security review, 2026-12-25: a 5 KB PDF held the only worker until the time limit, for free, as often as it was sent.
    The time a model takes is not the visitor's doing."""
    from spec_review.public import engine as module
    monkeypatch.setattr(module, "PATIENCE", 0.2)

    def runner(package_dir: Path, writer: RunWriter) -> None:
        time.sleep(reading)
        if asking is not None:
            assert writer.on_write is not None
            writer.on_write("candidates")  # the text is read, and the next step asks the model
            time.sleep(asking)
        raise TimeoutError("too slow")

    settings = engine_settings(tmp_path)
    send(engine(settings, runner), TOKEN, ("specs.pdf", two_pages(tmp_path)))
    assert wait_for(settings, TOKEN).counts == counts


def test_a_model_that_answers_some_of_the_time_still_gives_a_review(tmp_path: Path) -> None:
    settings = engine_settings(tmp_path)
    send(engine(settings, partial(_no_answers, failed=3)), TOKEN, ("specs.pdf", two_pages(tmp_path)))
    assert wait_for(settings, TOKEN).state == "done"
    assert "3 parts of the text got no answer" in (published(settings) / TOKEN / "review" / "review.json").read_text()


@pytest.mark.parametrize(("runner", "says"), [(_explode, "went wrong"), (_too_slow, "too long"), (_for_a_real_company, "went wrong"),
                                              (_no_answers, "did not answer")])
def test_a_failed_review_says_so_without_the_details(tmp_path: Path, runner: Any, says: str, caplog: pytest.LogCaptureFixture) -> None:
    settings = engine_settings(tmp_path)
    with caplog.at_level(logging.ERROR):
        send(engine(settings, runner), TOKEN, ("specs.pdf", two_pages(tmp_path)))
        failed = wait_for(settings, TOKEN)
        for _ in range(500):  # the visitor is told first; the job's own thread logs the reason right after
            if caplog.records:
                break
            time.sleep(0.01)
    assert failed.state == "failed" and says in (failed.message or "")
    for inside in ("boom", "sk-secret", str(tmp_path), "RuntimeError", "Real Works", "ExportError"):
        assert inside not in failed.model_dump_json()
    assert not (published(settings) / TOKEN / "review").exists()
    assert caplog.records  # the owner's log has the reason


def test_a_failed_review_does_not_stop_the_next_one(tmp_path: Path) -> None:
    settings, calls = engine_settings(tmp_path), []

    def runner(package_dir: Path, writer: RunWriter) -> None:
        calls.append(writer.run_id)
        (_explode if len(calls) == 1 else review_runner)(package_dir, writer)

    client = engine(settings, runner)
    send(client, TOKEN, ("specs.pdf", two_pages(tmp_path)))
    send(client, OTHER, ("specs.pdf", two_pages(tmp_path)))
    assert (wait_for(settings, TOKEN).state, wait_for(settings, OTHER).state) == ("failed", "done")


def test_a_status_that_cannot_be_saved_is_tried_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The share can refuse a write while the gateway reads the same file. A finished review must not stay 'running'."""
    from spec_review.public import work
    real, failures = work.write_status, []

    def flaky(published: Path, token: str, status: ReviewStatus) -> None:
        if status.state == "done" and len(failures) < 3:
            failures.append(token)
            raise PermissionError("the file is in use")
        real(published, token, status)

    monkeypatch.setattr(work, "write_status", flaky)
    settings = engine_settings(tmp_path)
    send(engine(settings), TOKEN, ("specs.pdf", two_pages(tmp_path)))
    assert wait_for(settings, TOKEN).state == "done" and len(failures) == 3


def test_reviews_left_over_from_before_a_restart_fail_at_once(tmp_path: Path) -> None:
    settings, now = engine_settings(tmp_path), datetime.now(UTC)
    base = ReviewStatus(state="running", title="x", files=["a.pdf"], pages=1, created=now, updated=now, expires=now + timedelta(days=7))
    write_status(published(settings), TOKEN, base)
    write_status(published(settings), OTHER, base.model_copy(update={"state": "queued"}))
    write_status(published(settings), THIRD, base.model_copy(update={"state": "done"}))
    write_status(published(settings), FOURTH, base)
    _spent(settings, 0.4, TOKEN)
    with engine(settings):
        states = {t: status_of(settings, t) for t in (TOKEN, OTHER, THIRD, FOURTH)}
    assert [s.state for s in states.values() if s] == ["failed", "failed", "done", "failed"]
    assert "upload" in (states[TOKEN].message or "")  # type: ignore[union-attr]
    assert [s.counts for s in states.values() if s] == [True, False, True, False]  # only one had asked the model anything


def test_an_unexpected_error_names_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from spec_review.public import engine as module
    monkeypatch.setattr(module, "inspect_files", lambda folder: (_ for _ in ()).throw(OSError(f"disk full at {folder}")))
    settings = engine_settings(tmp_path)
    client = TestClient(create_engine(settings, runner=review_runner), raise_server_exceptions=False)
    reply = send(client, TOKEN, ("specs.pdf", two_pages(tmp_path)))
    assert reply.status_code == 500 and "disk full" not in reply.text and str(tmp_path) not in reply.text
    assert on_disk(settings.uploads_dir, published(settings)) == []


# ---- the budget file ----

def test_the_budget_is_written_at_the_start_and_after_every_review(tmp_path: Path) -> None:
    settings = engine_settings(tmp_path, provider_llm="azure")
    _spent(settings, 2.0)
    _spent(settings, 3.0, "older", days_ago=0)
    client = engine(settings, lambda package_dir, writer: (_spent(settings, 1.25, writer.run_id), review_runner(package_dir, writer)))
    with client:
        start = read_budget(published(settings))
        assert start is not None and (start.day_usd, start.day_cap, start.month_cap) == (5.0, 10.0, 20.0)
        send(client, TOKEN, ("specs.pdf", two_pages(tmp_path)))
        wait_for(settings, TOKEN, "done")
        for _ in range(200):
            after = read_budget(published(settings))
            if after is not None and after.day_usd == 6.25:
                break
            threading.Event().wait(0.01)
        assert after is not None and after.day_usd == after.month_usd == 6.25


def test_a_mock_engine_has_no_caps_to_report(tmp_path: Path) -> None:
    settings = engine_settings(tmp_path)
    with engine(settings):
        budget = read_budget(published(settings))
    assert budget is not None and budget.day_cap == budget.month_cap == 0.0


# ---- drafts from the visitor's decisions ----

def _drafts(client: TestClient, token: str, *decisions: tuple[str, str, str]) -> Any:
    return client.post(f"/public/reviews/{token}/drafts", headers=HEADERS,
                       json={"decisions": [{"id": i, "status": s, "note": n} for i, s, n in decisions]})


@pytest.fixture
def reviewed(tmp_path: Path) -> tuple[Settings, TestClient]:
    settings = engine_settings(tmp_path)
    client = engine(settings, drafts=3)
    send(client, TOKEN, ("specs.pdf", two_pages(tmp_path)))
    assert wait_for(settings, TOKEN).state == "done"
    return settings, client


def test_drafts_carry_the_visitors_decisions(reviewed: tuple[Settings, TestClient]) -> None:
    settings, client = reviewed
    before = {p: p.read_bytes() for p in (published(settings) / TOKEN / "review").rglob("*") if p.is_file()}
    reply = _drafts(client, TOKEN, (R_COMPLY, "deviation", "We offer 5 mm slots."), (R_DEVIATION, "comply", ""))
    assert reply.status_code == 200, reply.text
    made = reply.json()
    folder = published(settings) / TOKEN / "drafts" / made["id"]
    assert {f["file"] for f in made["files"]} >= {"compliance_matrix.xlsx", "exceptions_and_clarifications.docx"}
    assert all((folder / f["file"]).stat().st_size == f["bytes"] for f in made["files"])
    letter = "\n".join(p.text for p in docx.Document(str(folder / "exceptions_and_clarifications.docx")).paragraphs)
    assert "We offer 5 mm slots." in letter and "DRAFT" in letter  # one item has no decision, so it is still a draft
    assert (made["decided"], made["of"]) == (2, 3)
    assert before == {p: p.read_bytes() for p in before}  # the review itself is not touched


def test_the_same_decisions_are_made_once(reviewed: tuple[Settings, TestClient]) -> None:
    settings, client = reviewed
    one = _drafts(client, TOKEN, (R_COMPLY, "comply", ""), (R_DEVIATION, "deviation", "x")).json()
    again = _drafts(client, TOKEN, (R_DEVIATION, "deviation", "x"), (R_COMPLY, "comply", "")).json()  # any order
    assert one == again and len(list((published(settings) / TOKEN / "drafts").iterdir())) == 1


def test_a_review_makes_only_so_many_sets_of_drafts(reviewed: tuple[Settings, TestClient]) -> None:
    _, client = reviewed
    replies = [_drafts(client, TOKEN, (R_COMPLY, "comply", f"note {n}")).status_code for n in range(4)]
    assert replies == [200, 200, 200, 429]
    assert _drafts(client, TOKEN, (R_COMPLY, "comply", "note 0")).status_code == 200  # what exists still answers


@pytest.mark.parametrize(("decisions", "status"), [
    ([("specs#9:g9:r9", "comply", "")], 400), ([(R_COMPLY, "approved", "")], 400), ([(R_COMPLY, "comply", "x" * 2001)], 400),
    ([(R_COMPLY, "comply", "")] * 2001, 400), ([(R_COMPLY, "comply", ""), (R_COMPLY, "deviation", "")], 400)])
def test_decisions_that_make_no_sense_are_refused(reviewed: tuple[Settings, TestClient], decisions: list[tuple[str, str, str]],
                                                  status: int) -> None:
    settings, client = reviewed
    reply = _drafts(client, TOKEN, *decisions)
    assert reply.status_code == status and isinstance(reply.json()["detail"], str)
    assert not (published(settings) / TOKEN / "drafts").exists()


def test_drafts_need_a_finished_review(tmp_path: Path) -> None:
    settings, gate = engine_settings(tmp_path), Gate()
    client = engine(settings, gate)
    try:
        send(client, TOKEN, ("specs.pdf", two_pages(tmp_path)))
        assert _drafts(client, TOKEN, (R_COMPLY, "comply", "")).status_code == 409
        assert _drafts(client, OTHER, (R_COMPLY, "comply", "")).status_code == 404
        assert _drafts(client, "nope", (R_COMPLY, "comply", "")).status_code == 404
    finally:
        gate.go.set()
    wait_for(settings, TOKEN)


def test_nothing_new_is_stored_while_the_storage_is_nearly_full(reviewed: tuple[Settings, TestClient], tmp_path: Path,
                                                                monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Security review, 2026-12-25: on a full share the gateway can't save its counts, and then it closes for everyone."""
    settings, client = reviewed
    free = [50_000_000_000]
    monkeypatch.setattr(engine_module.shutil, "disk_usage", lambda path: SimpleNamespace(free=free[0]))
    assert _drafts(client, TOKEN, (R_COMPLY, "comply", "before")).status_code == 200
    free[0] = 1_900_000_000
    for reply in (send(client, OTHER, ("specs.pdf", two_pages(tmp_path))), _drafts(client, TOKEN, (R_COMPLY, "comply", "new"))):
        assert reply.status_code == 429 and "storage" in reply.json()["detail"]  # the gateway passes a 429 on
    assert status_of(settings, OTHER) is None and not (settings.uploads_dir / OTHER).exists()
    assert "1.9 GB" in caplog.text  # for the owner
    assert _drafts(client, TOKEN, (R_COMPLY, "comply", "before")).status_code == 200  # what exists still answers


# ---- the processes that open the files ----

@pytest.mark.parametrize("problem", [TimeoutError("over its limit"), RuntimeError("ended with exit code -9")])
def test_files_that_cannot_even_be_counted_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: Exception) -> None:
    """A file that unpacks to gigabytes ends the process that counts its pages. That is the file's fault, not a fault here."""
    def fails(*args: Any, **kwargs: Any) -> str:
        raise problem

    monkeypatch.setattr(engine_module, "run_work", fails)
    settings = engine_settings(tmp_path)
    reply = send(engine(settings), TOKEN, ("specs.pdf", two_pages(tmp_path)))
    assert reply.status_code == 400 and "can't be opened" in reply.json()["detail"]
    assert status_of(settings, TOKEN) is None


def test_files_are_counted_one_upload_at_a_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each count is a process with up to 300 MB, and the container has 2 GB for everything."""
    now, most, guard = [0], [0], threading.Lock()

    def watched(settings: Any, work: Any, *args: Any, **kwargs: Any) -> str:
        if work is not inspect_files:
            return str(work(*args))
        with guard:
            now[0] += 1
            most[0] = max(most[0], now[0])
        time.sleep(0.05)
        with guard:
            now[0] -= 1
        return str(work(*args))

    monkeypatch.setattr(engine_module, "run_work", watched)
    settings, codes = engine_settings(tmp_path), []
    client, pdf = engine(settings), two_pages(tmp_path)
    threads = [threading.Thread(target=lambda n=n: codes.append(send(client, f"{n}" * 32, ("specs.pdf", pdf)).status_code)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert len(codes) == 4 and most == [1]
    for n, code in enumerate(codes):
        assert code == 202 and wait_for(settings, f"{n}" * 32).state == "done"


def test_each_process_is_given_only_the_folders_it_works_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    given: dict[str, tuple[list[str], list[str]]] = {}

    def watched(settings: Any, work: Any, *args: Any, allowed: Any, reads: Any = (), writes: Any = (), answer: Any = None) -> str:
        given[work.__name__] = ([str(p) for p in reads], [str(p) for p in writes])
        return str(work(*args))

    monkeypatch.setattr(engine_module, "run_work", watched)
    settings = engine_settings(tmp_path)
    client = engine(settings)
    send(client, TOKEN, ("specs.pdf", two_pages(tmp_path)))
    wait_for(settings, TOKEN, "done")
    assert _drafts(client, TOKEN, (R_COMPLY, "comply", "")).status_code == 200
    [checked], nothing = given.pop("inspect_files")
    assert nothing == [] and str(settings.engine_dir) not in checked  # a refused upload never reaches the share
    own = ([str(settings.runs_dir / TOKEN), str(settings.uploads_dir / TOKEN)], [str(published(settings) / TOKEN)])
    assert given == {"publish_review": own, "draft_files": own}


# ---- the real thing, in its child processes ----

def test_a_real_mock_run_in_child_processes(tmp_path: Path) -> None:
    """The pipeline, the file check, publishing and the drafts each run in a process of their own, as when hosted."""
    settings = engine_settings(tmp_path, job_in_subprocess=True)
    client = TestClient(create_engine(settings))
    pdf = make_pdf(tmp_path / "m.pdf", ["<p>SECTION 46 61 00</p><p>MEMBRANE FILTRATION</p><p>PART 2 PRODUCTS</p>"
                                        "<p>2.01 MEMBRANES</p><p>A. Membranes shall carry a warranty of 7 years.</p>"]).read_bytes()
    broken = send(client, OTHER, ("specs.pdf", pdf), ("broken.pdf", b"%PDF-1.7\nnothing"))
    assert broken.status_code == 400 and "broken.pdf" in broken.json()["detail"]
    assert send(client, TOKEN, ("specs.pdf", pdf)).status_code == 202
    done = wait_for(settings, TOKEN, timeout=60)
    assert done.state == "done", done
    data = json.loads((published(settings) / TOKEN / "review/review.json").read_text())
    assert data["company"].startswith("Larkmere") and data["kind"] == "upload"
    made = _drafts(client, TOKEN)
    assert made.status_code == 200 and made.json()["files"], made.text


def test_the_pack_it_runs_with_is_the_fictional_one() -> None:
    assert (LARKMERE / "company.json").is_file()
