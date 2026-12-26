"""Review 2026-12-02 item 9: a per-run cap and a daily cap, enforced only when a paid provider is active."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from api_fixtures import api_settings, fake_runner
from pdf_fixtures import make_pdf
from spec_review.api import main as main_module
from spec_review.api import spend as spend_module
from spec_review.api.main import create_app
from spec_review.api.spend import logged_cost, run_limit, spent_today
from spec_review.config import Settings
from spec_review.runs import RunWriter


def _client(tmp_path: Path, **overrides: object) -> tuple[TestClient, Settings]:
    settings = api_settings(tmp_path).model_copy(update=overrides)
    return TestClient(create_app(settings, runner=fake_runner)), settings


def _pdf(tmp_path: Path, pages: int) -> bytes:
    path = make_pdf(tmp_path / "up.pdf", [f"<p>page {i}</p>" for i in range(pages)])
    return path.read_bytes()


def _upload(client: TestClient, data: bytes):  # type: ignore[no-untyped-def]
    return client.post("/jobs/upload", data={"package_name": "p"}, files=[("files", ("a.pdf", data, "application/pdf"))])


def _log_call(runs_dir: Path, run_id: str, cost: float, when: datetime) -> None:
    folder = runs_dir / run_id
    folder.mkdir(parents=True, exist_ok=True)
    line = {"prompt_id": "x", "provider": "azure", "model": "m", "input_tokens": 1, "output_tokens": 1,
            "latency_ms": 1.0, "cost_usd": cost, "ok": True, "timestamp": when.isoformat(), "cached": False}
    with (folder / "llm_calls.jsonl").open("a") as f:
        f.write(json.dumps(line) + "\n")


def test_defaults_are_the_owners_caps() -> None:
    """Owner, 2026-12-24: $10 a day and $20 a month. A run can use at most a day's money."""
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert (s.spend_cap_run_usd, s.spend_cap_daily_usd, s.spend_cap_monthly_usd) == (10.0, 10.0, 20.0)
    assert s.provider_llm == "mock"


def test_a_package_over_the_per_run_cap_is_refused_before_anything_is_kept(tmp_path: Path) -> None:
    client, settings = _client(tmp_path, provider_llm="azure", spend_cap_run_usd=1.0, estimated_cost_per_page_usd=0.5)
    r = _upload(client, _pdf(tmp_path, 3))  # 3 pages x $0.50 = $1.50 > $1.00
    assert r.status_code == 400
    assert "per-run cap of $1.00" in r.json()["detail"] and "$1.50" in r.json()["detail"]
    assert list(settings.uploads_dir.iterdir()) == []
    assert _upload(client, _pdf(tmp_path, 2)).status_code == 200  # $1.00 is not over the cap


def test_nothing_is_refused_in_mock_mode(tmp_path: Path) -> None:
    client, _ = _client(tmp_path, spend_cap_run_usd=0.01, spend_cap_daily_usd=0.01, estimated_cost_per_page_usd=9.0)
    assert _upload(client, _pdf(tmp_path, 3)).status_code == 200


def test_a_zero_cap_is_off(tmp_path: Path) -> None:
    client, _ = _client(tmp_path, provider_llm="azure", spend_cap_run_usd=0.0, spend_cap_daily_usd=0.0,
                        spend_cap_monthly_usd=0.0,
                        estimated_cost_per_page_usd=9.0)
    assert _upload(client, _pdf(tmp_path, 3)).status_code == 200


def test_new_jobs_stop_when_todays_total_would_pass_the_daily_cap(tmp_path: Path) -> None:
    client, settings = _client(tmp_path, provider_llm="azure", spend_cap_daily_usd=10.0, spend_cap_monthly_usd=0.0,
                               estimated_cost_per_page_usd=1.0)
    now = datetime.now(UTC)
    _log_call(settings.runs_dir, "old", 500.0, now - timedelta(days=1))  # yesterday does not count
    _log_call(settings.runs_dir, "today", 8.0, now)
    r = _upload(client, _pdf(tmp_path, 3))  # 8 + 3 > 10
    assert r.status_code == 429 and "daily cap of $10.00" in r.json()["detail"] and "$8.00" in r.json()["detail"]
    assert _upload(client, _pdf(tmp_path, 2)).status_code == 200  # 8 + 2 = 10, not over


def test_a_job_in_flight_counts_at_its_estimate(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _log_call(runs, "busy", 1.0, datetime.now(UTC))
    assert spent_today(runs, {"busy": 6.0}) == 6.0  # the estimate, not the $1 logged so far
    assert spent_today(runs, {"busy": 0.5}) == 1.0  # logged so far, once it passes the estimate
    assert logged_cost(runs / "busy") == 1.0 and logged_cost(runs / "missing") == 0.0


def test_the_sample_route_is_capped_too(tmp_path: Path) -> None:
    client, settings = _client(tmp_path, provider_llm="azure", spend_cap_run_usd=1.0, estimated_cost_per_page_usd=2.0,
                               raw_dir=tmp_path / "raw")
    pkg = tmp_path / "raw" / "dev" / "pk"
    pkg.mkdir(parents=True)
    make_pdf(pkg / "a.pdf", ["<p>x</p>"])
    r = client.post("/jobs/sample", json={"package": "pk"})
    assert r.status_code == 400 and "per-run cap" in r.json()["detail"]


def test_new_jobs_stop_when_this_months_total_would_pass_the_monthly_cap(tmp_path: Path) -> None:
    """The live demo runs on a $100 student credit, so a busy month stops new jobs until the next one."""
    client, settings = _client(tmp_path, provider_llm="azure", spend_cap_daily_usd=0.0, spend_cap_monthly_usd=20.0,
                               estimated_cost_per_page_usd=1.0)
    now = datetime.now(UTC)
    _log_call(settings.runs_dir, "last-month", 500.0, now - timedelta(days=40))  # another month: not counted
    _log_call(settings.runs_dir, "first-of-month", 18.0, now.replace(day=1, hour=0, minute=1))
    r = _upload(client, _pdf(tmp_path, 3))  # 18 + 3 > 20
    assert r.status_code == 429 and "monthly cap of $20.00" in r.json()["detail"] and "$18.00" in r.json()["detail"]
    assert "next month" in r.json()["detail"]
    assert _upload(client, _pdf(tmp_path, 2)).status_code == 200  # 18 + 2 = 20, not over


def test_two_uploads_at_once_cannot_both_pass_the_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Branch review, 2026-12-24: the check and the submit were apart, so two tabs could each see $0 in flight."""
    release = threading.Event()
    settings = api_settings(tmp_path).model_copy(update={
        "provider_llm": "azure", "spend_cap_daily_usd": 10.0, "estimated_cost_per_page_usd": 3.0})
    client = TestClient(create_app(settings, runner=lambda package, writer: release.wait(20)))
    both_checking = threading.Barrier(2)
    count = spend_module.package_page_count

    def slow_count(package_dir: Path) -> int:
        try:  # without a lock both requests meet here, before either job is submitted
            both_checking.wait(1.0)
        except threading.BrokenBarrierError:
            pass
        return count(package_dir)

    monkeypatch.setattr(spend_module, "package_page_count", slow_count)
    packages = [_pdf(tmp_path, 3), _pdf(tmp_path, 2)]  # $9 and $6: either fits the $10 day, not both
    try:
        with ThreadPoolExecutor(2) as pool:
            codes = sorted(r.status_code for r in pool.map(lambda data: _upload(client, data), packages))
    finally:
        release.set()
    assert codes == [200, 429]


def _wait(client: TestClient, response) -> None:  # type: ignore[no-untyped-def]
    assert response.status_code == 200, response.text
    for _ in range(100):
        if client.get(f"/jobs/{response.json()['job_id']}").json()["status"] in ("done", "failed"):
            return
        time.sleep(0.05)
    raise AssertionError("the job did not finish")


def _finished(package: Path, writer: RunWriter, *, groups_failed: int = 0, skipped: bool = False) -> None:
    """A run that got through every stage, as far as the spend check looks."""
    fake_runner(package, writer)
    (writer.run_dir / "verify.json").write_text(json.dumps({"groups_failed": groups_failed}))
    (writer.run_dir / "match.json").write_text(json.dumps({"skipped": skipped, "failed": False, "results": []}))


def _paid_client(tmp_path: Path, **kw: Any) -> tuple[TestClient, Settings]:
    settings = api_settings(tmp_path).model_copy(update={
        "provider_llm": "azure", "spend_cap_daily_usd": 10.0, "spend_cap_monthly_usd": 0.0,
        "estimated_cost_per_page_usd": 3.0})
    return TestClient(create_app(settings, runner=lambda p, w: _finished(p, w, **kw))), settings


def test_a_package_already_paid_for_is_free_to_run_again(tmp_path: Path) -> None:
    """Its replies are cached, so the cap must not refuse it: after one big bid, the Lakeview sample was refused for
    the rest of the day although it costs nothing (branch review, 2026-12-24)."""
    client, settings = _paid_client(tmp_path)
    data = _pdf(tmp_path, 3)  # $9.00
    _wait(client, _upload(client, data))
    _log_call(settings.runs_dir, "today", 8.0, datetime.now(UTC))
    again = _upload(client, data)
    assert again.status_code == 200 and again.json()["estimated_cost_usd"] == 0.0
    other = _upload(client, _pdf(tmp_path, 2))  # $6.00 more: other PDFs are not covered by it
    assert other.status_code == 429


@pytest.mark.parametrize("unfinished", [{"groups_failed": 2}, {"skipped": True}])
def test_a_run_that_missed_calls_does_not_make_the_next_one_free(tmp_path: Path, unfinished: dict[str, Any]) -> None:
    client, settings = _paid_client(tmp_path, **unfinished)
    data = _pdf(tmp_path, 3)
    _wait(client, _upload(client, data))
    _log_call(settings.runs_dir, "today", 8.0, datetime.now(UTC))
    assert _upload(client, data).status_code == 429  # the calls it missed would still be paid for


def test_the_replay_key_changes_with_anything_that_changes_the_calls(tmp_path: Path) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    make_pdf(pkg / "a.pdf", ["<p>one</p>"])
    base = api_settings(tmp_path)
    key = spend_module.replay_key(pkg, base)
    assert key == spend_module.replay_key(pkg, base)
    for change in ({"judge_votes": 3}, {"azure_openai_judge_deployment": "other"}, {"provider_search": "azure"}):
        assert spend_module.replay_key(pkg, base.model_copy(update=change)) != key, change
    base.knowledge_dir.mkdir(parents=True, exist_ok=True)
    (base.knowledge_dir / "capabilities.csv").write_text("a new row")
    with_rows = spend_module.replay_key(pkg, base)
    make_pdf(pkg / "a.pdf", ["<p>two</p>"])
    assert len({key, with_rows, spend_module.replay_key(pkg, base)}) == 3


# Open upload, 2026-12-25: the estimate decides who gets in, and the run itself stops paying at what is left

def _limits(tmp_path: Path, **overrides: object) -> Settings:
    return api_settings(tmp_path).model_copy(update={"provider_llm": "azure", "spend_cap_run_usd": 3.0,
                                                     "spend_cap_daily_usd": 10.0, "spend_cap_monthly_usd": 20.0} | overrides)


def _package(tmp_path: Path) -> Path:
    make_pdf(tmp_path / "bid" / "a.pdf", ["<p>x</p>"])
    return tmp_path / "bid"


def test_a_run_may_spend_the_least_of_its_cap_the_days_rest_and_the_months_rest(tmp_path: Path) -> None:
    settings, package, now = _limits(tmp_path), _package(tmp_path), datetime.now(UTC)
    assert run_limit(package, settings) == 3.0
    _log_call(settings.runs_dir, "today", 8.5, now)
    assert run_limit(package, settings) == pytest.approx(1.5)  # what is left of the day
    assert run_limit(package, settings.model_copy(update={"spend_cap_monthly_usd": 9.0})) == pytest.approx(0.5)
    assert run_limit(package, settings.model_copy(update={"spend_cap_run_usd": 0.0})) == pytest.approx(1.5)  # 0 is off


def test_a_mock_run_has_no_limit_and_neither_has_one_with_every_cap_off(tmp_path: Path) -> None:
    package = _package(tmp_path)
    assert run_limit(package, _limits(tmp_path, provider_llm="mock")) == 0.0
    off = {"spend_cap_run_usd": 0.0, "spend_cap_daily_usd": 0.0, "spend_cap_monthly_usd": 0.0}
    assert run_limit(package, _limits(tmp_path, **off)) == 0.0


def test_a_job_whose_money_went_while_it_waited_is_refused(tmp_path: Path) -> None:
    settings, package = _limits(tmp_path), _package(tmp_path)
    _log_call(settings.runs_dir, "today", 9.99, datetime.now(UTC))
    with pytest.raises(spend_module.SpendRefused, match="used up while this package waited"):
        run_limit(package, settings)


def test_a_package_already_paid_for_still_runs_with_nothing_left(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings, package = _limits(tmp_path), _package(tmp_path)
    _log_call(settings.runs_dir, "today", 12.0, datetime.now(UTC))
    monkeypatch.setattr(spend_module, "already_paid", lambda runs_dir, key: True)
    assert run_limit(package, settings) == 0.01  # its replies are cached: a new question still stops it


def test_every_job_runs_under_its_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _limits(tmp_path)
    _log_call(settings.runs_dir, "today", 9.0, datetime.now(UTC))
    seen: list[float] = []
    monkeypatch.setattr(main_module, "run_package", lambda p, w, s, **k: seen.append(s.llm_run_limit_usd))
    main_module.package_runner(settings)(_package(tmp_path), RunWriter("r1", root=settings.runs_dir))
    assert seen == [pytest.approx(1.0)]


def test_a_job_in_a_child_process_gets_the_same_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[float] = []
    monkeypatch.setattr(main_module, "subprocess_runner", lambda s: lambda p, w: seen.append(s.llm_run_limit_usd))
    main_module.package_runner(_limits(tmp_path, job_in_subprocess=True))(_package(tmp_path), RunWriter("r1", root=tmp_path))
    assert seen == [3.0]
