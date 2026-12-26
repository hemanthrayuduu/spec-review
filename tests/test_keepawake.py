"""The hosted API keeps itself awake while a package job runs (owner, 2026-11-17).

Container Apps scales the API to zero five minutes after its last HTTP request, and a job runs inside the API, so
two Avila Beach runs nobody was watching stopped mid-way. While a job is queued or running, the API calls its own
address through the environment's ingress, which the platform counts as traffic.
"""

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from spec_review.api.jobs import JobManager
from spec_review.api.keepawake import THREAD_NAME, KeepAwake
from spec_review.runs import RunWriter

URL = "https://ca-specreview-api.internal.example/health"


def _until(check: Callable[[], bool], timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.005)
    return check()


def _pingers() -> int:
    return sum(t.name == THREAD_NAME and t.is_alive() for t in threading.enumerate())


def test_pings_while_busy_and_stops_when_idle() -> None:
    pings: list[str] = []
    busy = {"now": True}
    awake = KeepAwake(URL, every=0.01, ping=pings.append)
    awake.start(lambda: busy["now"])
    assert _until(lambda: len(pings) >= 3) and set(pings) == {URL}
    busy["now"] = False
    assert _until(lambda: _pingers() == 0)
    count = len(pings)
    time.sleep(0.05)
    assert len(pings) == count  # stopped


def test_one_pinger_however_many_jobs_start_and_a_new_job_wakes_it_again() -> None:
    pings: list[str] = []
    busy = {"now": True}
    awake = KeepAwake(URL, every=0.01, ping=pings.append)
    for _ in range(3):
        awake.start(lambda: busy["now"])
    assert _until(lambda: len(pings) >= 2) and _pingers() == 1
    busy["now"] = False
    assert _until(lambda: _pingers() == 0)
    busy["now"] = True
    count = len(pings)
    awake.start(lambda: busy["now"])
    assert _until(lambda: len(pings) > count)
    busy["now"] = False
    assert _until(lambda: _pingers() == 0)


def test_a_failed_ping_is_logged_and_the_pings_go_on(caplog: pytest.LogCaptureFixture) -> None:
    calls: list[str] = []
    busy = {"now": True}

    def flaky(url: str) -> None:
        calls.append(url)
        if len(calls) == 1:
            raise OSError("ingress unreachable")

    awake = KeepAwake(URL, every=0.01, ping=flaky)
    with caplog.at_level(logging.WARNING, logger="spec_review.api"):
        awake.start(lambda: busy["now"])
        assert _until(lambda: len(calls) >= 3)
    busy["now"] = False
    assert _until(lambda: _pingers() == 0)
    assert "ingress unreachable" in caplog.text


def test_the_job_manager_keeps_awake_while_its_job_runs(tmp_path: Path) -> None:
    pings: list[str] = []
    release = threading.Event()

    def slow(package_dir: Path, writer: RunWriter) -> None:
        release.wait(5)

    jobs = JobManager(tmp_path / "runs", slow, keepawake=KeepAwake(URL, every=0.01, ping=pings.append))
    job = jobs.submit(tmp_path / "pkg")
    assert _until(lambda: len(pings) >= 3) and jobs.active()
    release.set()
    assert jobs.wait(job.job_id, timeout=5).status == "done"
    assert _until(lambda: _pingers() == 0) and not jobs.active()


def test_the_api_keeps_awake_only_when_hosted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from api_fixtures import api_settings
    from spec_review.api import keepawake
    from spec_review.api.main import create_app

    pings: list[str] = []
    monkeypatch.setattr(keepawake, "ping_url", pings.append)
    release = threading.Event()

    def slow(package_dir: Path, writer: RunWriter) -> None:
        release.wait(5)

    hosted = api_settings(tmp_path).model_copy(update={"keepalive_url": URL, "keepalive_seconds": 0.01})
    from fastapi.testclient import TestClient
    client = TestClient(create_app(hosted, runner=slow))
    pdf = (tmp_path / "a.pdf")
    pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    r = client.post("/jobs/upload", data={"package_name": "p"}, files=[("files", ("a.pdf", pdf.read_bytes(),
                                                                                  "application/pdf"))])
    assert r.status_code == 200, r.text
    assert _until(lambda: len(pings) >= 2) and set(pings) == {URL}
    release.set()
    assert _until(lambda: _pingers() == 0)
    local = api_settings(tmp_path / "local")
    assert local.keepalive_url == ""  # off unless the deploy script sets it


def test_a_job_whose_first_job_json_write_fails_ends_failed_not_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Item 2 of the 2026-12-02 review: the 'running' write was outside the try, so an OSError left the job running
    in memory and keep-awake pinging forever."""
    awake_calls: list[bool] = []
    jobs = JobManager(tmp_path / "runs", lambda package_dir, writer: None)
    monkeypatch.setattr(jobs, "_record", lambda *a, **k: (_ for _ in ()).throw(OSError("share hiccup")))
    job = jobs.submit(tmp_path / "pkg")
    done = jobs.wait(job.job_id, timeout=5)
    awake_calls.append(jobs.active())
    assert done.status == "failed" and "share hiccup" in (done.error or "")
    assert awake_calls == [False]
