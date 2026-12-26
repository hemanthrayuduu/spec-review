"""Review 2026-12-02 item 7: a pixel budget for page renders, a page cap, and jobs in a child process with a time limit."""

import os
import struct
import time
from pathlib import Path

import pymupdf
import pytest

from api_fixtures import api_settings
from pdf_fixtures import make_pdf
from run_fixtures import make_package
from spec_review import render
from spec_review.api.job_child import PackageTooLarge, check_page_cap, run_in_child, subprocess_runner
from spec_review.runs import RunWriter


def test_dpi_drops_until_the_render_fits_the_budget() -> None:
    assert render.dpi_within_budget(612, 792, 110) == 110  # a Letter page is untouched
    dpi = render.dpi_within_budget(14400, 14400, 110)  # the 788-byte PDF of the review
    pixels = (14400 * dpi / 72) ** 2
    assert dpi < 110 and pixels <= render.MAX_PIXELS * 1.001
    assert (14400 * 110 / 72) ** 2 * 4 > 1.4e9  # what it would have cost: the 1.45 GB of the review (RGBA)


@pytest.mark.parametrize(("width", "height"), [(100, 50_000), (50_000, 100), (20, 400_000)])
def test_no_picture_is_longer_than_a_jpeg_can_be(width: float, height: float) -> None:
    """Security review, 2026-12-25: 76,389 pixels in height fit the budget and failed the review after it was paid for."""
    dpi = render.dpi_within_budget(width, height, 110)
    assert 1 <= dpi < 110 and max(width, height) * dpi / 72 <= 65_500


def test_a_huge_page_is_served_at_a_reduced_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Through the page route, with a small budget so the test itself stays cheap."""
    from fastapi.testclient import TestClient
    from api_fixtures import fake_runner
    from run_fixtures import R_COMPLY, make_run
    from spec_review.api.main import create_app
    settings = api_settings(tmp_path)
    pkg = make_package(tmp_path)
    with pymupdf.open() as doc:
        doc.new_page(width=1000, height=1000)
        doc.save(pkg / "specs.pdf")
    make_run(settings.runs_dir, pkg)
    monkeypatch.setattr(render, "MAX_PIXELS", 1_000_000)
    r = TestClient(create_app(settings, runner=fake_runner)).get("/runs/run1/page/specs/1.png", params={"req_id": R_COMPLY})
    assert r.status_code == 200
    width, height = struct.unpack(">II", r.content[16:24])
    assert width * height <= 1_000_000 * 1.02  # at 110 dpi it would have been 2.3 million


def test_a_package_over_the_page_cap_is_refused_with_a_reason(tmp_path: Path) -> None:
    pkg = tmp_path / "big"
    pkg.mkdir()
    make_pdf(pkg / "a.pdf", ["<p>one</p>", "<p>two</p>", "<p>three</p>"])
    check_page_cap(pkg, 3)
    with pytest.raises(PackageTooLarge, match="3 pages, over the limit of 2"):
        check_page_cap(pkg, 2)


def test_the_job_runs_in_a_child_process_and_reports_each_stage(tmp_path: Path) -> None:
    settings = api_settings(tmp_path).model_copy(update={"ingest_cache_dir": tmp_path / "ingest",
                                                         "knowledge_dir": __import__("spec_review.config", fromlist=["x"]).Settings(_env_file=None).knowledge_dir})  # type: ignore[call-arg]
    stages: list[str] = []
    writer = RunWriter("r-child", root=settings.runs_dir, on_write=stages.append)
    subprocess_runner(settings)(make_package(tmp_path), writer)
    assert "run" in stages and "extract" in stages and (settings.runs_dir / "r-child" / "extract.json").is_file()


def test_a_child_job_over_the_page_cap_fails_with_the_reason(tmp_path: Path) -> None:
    settings = api_settings(tmp_path).model_copy(update={"max_package_pages": 1})
    pkg = tmp_path / "big"
    pkg.mkdir()
    make_pdf(pkg / "a.pdf", ["<p>one</p>", "<p>two</p>"])
    with pytest.raises(RuntimeError, match="2 pages, over the limit of 1"):
        subprocess_runner(settings)(pkg, RunWriter("r-big", root=settings.runs_dir))


def _sleeper(events, seconds: float) -> None:  # type: ignore[no-untyped-def]
    time.sleep(seconds)
    events.put(("done", ""))


def _dies(events) -> None:  # type: ignore[no-untyped-def]
    os._exit(9)


def test_a_child_past_its_time_limit_is_stopped() -> None:
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="time limit"):
        run_in_child(_sleeper, (60.0,), lambda k, t: None, 1.0, "package job")
    assert time.monotonic() - started < 30  # not the 60 s the child wanted


def test_a_child_that_dies_is_reported_not_hung() -> None:
    with pytest.raises(RuntimeError, match="exit code 9"):
        run_in_child(_dies, (), lambda k, t: None, 30.0, "package job")


# Security review, 2026-12-25: a child that opened a stranger's PDF may have been taken over, so its parent trusts nothing it sends.

def _keeps_talking(events) -> None:  # type: ignore[no-untyped-def]
    end = time.monotonic() + 20
    while time.monotonic() < end:
        events.put(("stage", "x"))


def _keeps_asking(events) -> None:  # type: ignore[no-untyped-def]
    while True:  # and never reads what it is told
        events.put(("ask", "x"))


def _leaves_a_process_behind(events) -> None:  # type: ignore[no-untyped-def]
    if os.fork() == 0:
        time.sleep(20)
    os._exit(9)


class _RunsWhenOpened:
    def __init__(self, proof: str) -> None:
        self.proof = proof

    def __reduce__(self):  # type: ignore[no-untyped-def]
        return exec, (f"import os; open({self.proof!r}, 'w').write(str(os.getpid()))",)


def _sends_code(events, proof: str) -> None:  # type: ignore[no-untyped-def]
    import pickle
    try:
        events.put(("done", _RunsWhenOpened(proof)))
    except TypeError:
        os.write(events.fileno(), pickle.dumps(("done", _RunsWhenOpened(proof))) + b"\n")
    time.sleep(1)


def _sends(events, line: bytes, times: int) -> None:  # type: ignore[no-untyped-def]
    for _ in range(times):
        os.write(events.fileno(), line)
    time.sleep(20)


def _asks(events) -> None:  # type: ignore[no-untyped-def]
    events.put(("done", events.ask("page 1") + " and " + events.ask("page 2 \n ü")))


@pytest.mark.parametrize("child", [_keeps_talking, _keeps_asking])
def test_a_child_that_never_stops_sending_is_stopped_at_its_time_limit(child) -> None:  # type: ignore[no-untyped-def]
    """The limit was looked at only when the line was quiet, so a child that kept sending ran on."""
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="time limit"):
        run_in_child(child, (), lambda k, t: "a long answer " * 1000 if k == "ask" else None, 1.5, "package job")
    assert time.monotonic() - started < 10


def test_a_child_that_leaves_a_process_behind_does_not_keep_its_parent_waiting() -> None:
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="exit code 9"):
        run_in_child(_leaves_a_process_behind, (), lambda k, t: None, 15.0, "package job")
    assert time.monotonic() - started < 10


def test_what_a_child_sends_is_never_run(tmp_path: Path) -> None:
    """Its answer came back as a pickle, and opening one runs what it holds: in the engine, which has every key."""
    with pytest.raises(RuntimeError):
        run_in_child(_sends_code, (str(tmp_path / "ran"),), lambda k, t: None, 15.0, "package job")
    assert not (tmp_path / "ran").exists()


@pytest.mark.parametrize(("line", "times"), [(b"hello\n", 1), (b'["done"]\n', 1), (b'["done", 5]\n', 1), (b"x" * 60_000, 40)])
def test_a_child_that_sends_nonsense_or_too_much_is_stopped(monkeypatch: pytest.MonkeyPatch, line: bytes, times: int) -> None:
    from spec_review.api import job_child
    monkeypatch.setattr(job_child, "MOST_BYTES", 1_000_000)
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="package job process sent"):
        run_in_child(_sends, (line, times), lambda k, t: None, 15.0, "package job")
    assert time.monotonic() - started < 10


def test_a_child_can_ask_its_parent_for_what_it_may_not_do_itself() -> None:
    assert run_in_child(_asks, (), lambda kind, text: f"read {text!r}", 15.0, "package job") == "read 'page 1' and read 'page 2 \\n ü'"


# Review item 13

def test_outputs_are_built_in_a_child_process_and_match_the_listing(tmp_path: Path) -> None:
    from api_fixtures import client_with_run
    from spec_review.api.job_child import build_outputs_in_child
    _, settings = client_with_run(tmp_path)
    result = build_outputs_in_child(settings.runs_dir / "run1", {}, 120.0)
    out = settings.runs_dir / "run1" / "outputs"
    assert "compliance_matrix.xlsx" in result.files and all((out / n).is_file() for n in result.files)
    assert (out / "outputs.json").is_file()


def test_the_outputs_route_uses_the_child_when_jobs_are_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient
    from api_fixtures import fake_runner
    from run_fixtures import make_run
    from spec_review.api import main
    from spec_review.api.main import create_app
    settings = api_settings(tmp_path).model_copy(update={"job_in_subprocess": True})
    make_run(settings.runs_dir, make_package(tmp_path))
    called: list[Path] = []
    real = main.build_outputs_in_child
    monkeypatch.setattr(main, "build_outputs_in_child", lambda d, dec, t: (called.append(d), real(d, dec, t))[1])
    r = TestClient(create_app(settings, runner=fake_runner)).post("/runs/run1/outputs")
    assert r.status_code == 200 and called and "compliance_matrix.xlsx" in r.json()["files"]


def test_the_upload_route_is_a_plain_def_so_it_never_writes_on_the_event_loop(tmp_path: Path) -> None:
    import inspect
    from api_fixtures import fake_runner
    from spec_review.api.main import create_app
    app = create_app(api_settings(tmp_path), runner=fake_runner)
    route = next(r for r in app.routes if getattr(r, "path", "") == "/jobs/upload")
    assert not inspect.iscoroutinefunction(route.endpoint)  # type: ignore[attr-defined]


def test_page_renders_run_one_at_a_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    from fastapi.testclient import TestClient
    from api_fixtures import fake_runner
    from run_fixtures import R_COMPLY, make_run
    from spec_review.api.main import create_app
    settings = api_settings(tmp_path)
    make_run(settings.runs_dir, make_package(tmp_path))
    now, peak, guard = [0], [0], threading.Lock()
    real = render.dpi_within_budget

    def watched(*a, **k):  # type: ignore[no-untyped-def]
        with guard:
            now[0] += 1
            peak[0] = max(peak[0], now[0])
        time.sleep(0.05)
        with guard:
            now[0] -= 1
        return real(*a, **k)

    monkeypatch.setattr(render, "dpi_within_budget", watched)
    client = TestClient(create_app(settings, runner=fake_runner))
    results: list[int] = []
    threads = [threading.Thread(target=lambda: results.append(
        client.get("/runs/run1/page/specs/1.png", params={"req_id": R_COMPLY}).status_code)) for _ in range(4)]
    [t.start() for t in threads]
    [t.join(20) for t in threads]
    assert results == [200] * 4 and peak[0] == 1
