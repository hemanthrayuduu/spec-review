"""Uploads are deleted after seven days, which the site promises. What was spent stays, or the monthly cap would forget.

Every folder here is under tmp_path. The sweep takes the one folder it may delete in, and these tests check that a
link cannot lead it out of there.
"""

import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from public_fixtures import OTHER, THIRD, TOKEN, engine_settings, on_disk, send, two_pages, wait_for
from spec_review.api.spend import spent_in
from spec_review.public.status import ReviewStatus, write_status
from spec_review.public.sweep import sweep

NOW = datetime.now(UTC)
WEEK = timedelta(days=7)


@pytest.fixture
def engine_dir(tmp_path: Path) -> Path:
    folder = tmp_path / "engine"
    folder.mkdir()
    return folder


def _file(path: Path, text: str = "x", age: timedelta = timedelta(0)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    for p in (path, path.parent):
        os.utime(p, ((NOW - age).timestamp(),) * 2)
    return path


def _review(engine_dir: Path, token: str, age: timedelta, state: str = "done") -> None:
    created = NOW - age
    write_status(engine_dir / "published", token, ReviewStatus(
        state=state, title="x", files=["a.pdf"], pages=1, created=created, updated=created, expires=created + WEEK))  # type: ignore[arg-type]
    _file(engine_dir / "published" / token / "review" / "review.json", age=age)
    _file(engine_dir / "published" / token / "drafts" / "abc" / "letter.docx", age=age)
    _file(engine_dir / "uploads" / token / "plant" / "a.pdf", age=age)
    for name in ("run.json", "extract.json", "job.json"):
        _file(engine_dir / "runs" / token / name, age=age)
    _file(engine_dir / "runs" / token / "llm_calls.jsonl",
          json.dumps({"cost_usd": 1.5, "timestamp": created.isoformat()}) + "\n", age)


def _kept(engine_dir: Path, token: str) -> list[str]:
    return on_disk(*(engine_dir / name / token for name in ("published", "uploads", "runs")))


def test_a_review_is_gone_after_a_week_and_its_costs_are_not(engine_dir: Path) -> None:
    _review(engine_dir, TOKEN, WEEK + timedelta(minutes=1))
    _review(engine_dir, OTHER, WEEK - timedelta(hours=1))
    before = _kept(engine_dir, OTHER)
    assert sweep(engine_dir, WEEK, NOW) == 1
    assert _kept(engine_dir, TOKEN) == ["llm_calls.jsonl"] and _kept(engine_dir, OTHER) == before
    assert not (engine_dir / "published" / TOKEN).exists() and not (engine_dir / "uploads" / TOKEN).exists()
    assert spent_in(engine_dir / "runs", {}, "20") == 3.0  # both reviews still count in the caps
    assert sweep(engine_dir, WEEK, NOW) == 0  # and a second sweep finds nothing


def test_the_costs_go_when_no_cap_can_count_them_any_more(engine_dir: Path) -> None:
    _review(engine_dir, TOKEN, timedelta(days=40))
    _review(engine_dir, OTHER, timedelta(days=63))
    sweep(engine_dir, WEEK, NOW)
    assert _kept(engine_dir, TOKEN) == ["llm_calls.jsonl"] and not (engine_dir / "runs" / OTHER).exists()


def test_a_failed_review_is_kept_no_longer(engine_dir: Path) -> None:
    _review(engine_dir, TOKEN, WEEK, state="failed")
    assert sweep(engine_dir, WEEK, NOW) == 1 and not (engine_dir / "uploads" / TOKEN).exists()


def test_the_date_a_visitor_was_told_is_the_one_that_counts(engine_dir: Path) -> None:
    """Changing PUBLIC_KEEP_DAYS later neither cuts a review short nor keeps it longer than promised."""
    _review(engine_dir, TOKEN, timedelta(days=5))
    assert sweep(engine_dir, timedelta(days=1), NOW) == 0 and (engine_dir / "published" / TOKEN).exists()
    assert sweep(engine_dir, timedelta(days=30), NOW + timedelta(days=2)) == 1


def test_files_without_a_readable_status_do_not_stay_for_ever(engine_dir: Path) -> None:
    old, new = WEEK + timedelta(hours=1), timedelta(minutes=5)
    _file(engine_dir / "published" / TOKEN / "status.json", "{", old)
    _file(engine_dir / "uploads" / TOKEN / "a.pdf", age=old)
    _file(engine_dir / "uploads" / THIRD / "a.pdf", age=new)  # an upload on its way in: its status comes a moment later
    _file(engine_dir / "published" / OTHER / "status.json", "{", new)
    sweep(engine_dir, WEEK, NOW)
    assert not (engine_dir / "published" / TOKEN).exists() and not (engine_dir / "uploads" / TOKEN).exists()
    assert (engine_dir / "uploads" / THIRD).exists() and (engine_dir / "published" / OTHER).exists()


def test_cached_text_and_replies_go_too(engine_dir: Path) -> None:
    """They hold the words of the uploaded pages."""
    for name in ("llm", "ingest", "docintel"):
        _file(engine_dir / "cache" / name / "old.json", age=WEEK + timedelta(minutes=1))
        _file(engine_dir / "cache" / name / "new.json", age=WEEK - timedelta(minutes=1))
    sweep(engine_dir, WEEK, NOW)
    assert on_disk(engine_dir / "cache") == ["new.json"] * 3


def test_a_link_never_leads_the_sweep_out_of_its_folder(engine_dir: Path, tmp_path: Path) -> None:
    """2026-12-25: in the worktree this was written in, .cache is a link to the owner's paid replies."""
    ages = {"age": timedelta(days=99)}
    mine = [_file(tmp_path / "owner" / "llm" / "paid.json", **ages), _file(tmp_path / "owner" / "a" / "bid.pdf", **ages),
            _file(tmp_path / "owner" / TOKEN / "run.json", **ages), _file(tmp_path / "owner" / OTHER / "x.pdf", **ages)]
    (engine_dir / "cache").symlink_to(tmp_path / "owner", target_is_directory=True)
    (engine_dir / "runs").symlink_to(tmp_path / "owner", target_is_directory=True)
    (engine_dir / "uploads").mkdir()
    (engine_dir / "uploads" / TOKEN).symlink_to(tmp_path / "owner" / "a", target_is_directory=True)
    inside = _file(engine_dir / "uploads" / OTHER / "x.pdf", **ages)
    sweep(engine_dir, WEEK, NOW)
    assert all(p.is_file() for p in mine) and not inside.exists()


def test_only_reviews_are_deleted(engine_dir: Path) -> None:
    other_run = _file(engine_dir / "runs" / "20261225T184837Z" / "run.json", age=timedelta(days=99))
    budget = _file(engine_dir / "published" / "budget.json", age=timedelta(days=99))
    sweep(engine_dir, WEEK, NOW)
    assert other_run.is_file() and budget.is_file()


def test_an_empty_or_missing_folder_is_no_problem(tmp_path: Path) -> None:
    assert sweep(tmp_path / "nothing", WEEK, NOW) == 0


def test_one_folder_that_cannot_be_deleted_does_not_stop_the_rest(engine_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from spec_review.public import sweep as module
    for token in (TOKEN, OTHER):
        _review(engine_dir, token, WEEK + timedelta(hours=1))
    real = module.shutil.rmtree

    def stubborn(path: Path) -> None:
        if TOKEN in str(path):
            raise PermissionError("in use")
        real(path)

    monkeypatch.setattr(module.shutil, "rmtree", stubborn)
    assert sweep(engine_dir, WEEK, NOW) == 1
    assert (engine_dir / "published" / TOKEN).exists() and _kept(engine_dir, OTHER) == ["llm_calls.jsonl"]


def test_a_folder_that_vanishes_while_the_sweep_looks_at_it_does_not_stop_the_rest(engine_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The engine takes back a refused upload at the same time."""
    from spec_review.public import sweep as module
    _review(engine_dir, OTHER, WEEK + timedelta(hours=1))
    _file(engine_dir / "uploads" / TOKEN / "a.pdf", age=WEEK + timedelta(hours=1))
    real = module._changed

    def vanished(path: Path) -> datetime:
        if path.name == TOKEN:
            raise FileNotFoundError(path)
        return real(path)

    monkeypatch.setattr(module, "_changed", vanished)
    assert sweep(engine_dir, WEEK, NOW) == 1 and not (engine_dir / "published" / OTHER).exists()


def test_the_engine_sweeps_when_it_starts_and_goes_on_working(tmp_path: Path) -> None:
    from test_public_engine import engine
    settings = engine_settings(tmp_path)
    _review(settings.engine_dir, TOKEN, WEEK + timedelta(hours=1))
    with engine(settings) as client:
        for _ in range(300):
            if not (settings.engine_dir / "published" / TOKEN).exists():  # the last of a review to go
                break
            time.sleep(0.01)
        assert _kept(settings.engine_dir, TOKEN) == ["llm_calls.jsonl"]
        assert send(client, OTHER, ("specs.pdf", two_pages(tmp_path))).status_code == 202
        assert wait_for(settings, OTHER).state == "done"
