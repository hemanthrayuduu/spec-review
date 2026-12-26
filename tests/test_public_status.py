"""What the engine writes and the gateway reads (open upload, 2026-12-25): a review's status, and what is left of the
owner's budget. Nobody signs in, so these files are all a visitor ever learns about the service."""

import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from spec_review.public.limits import Limits
from spec_review.public.status import (STALE_AFTER, Budget, ReviewStatus, is_token, read_budget, read_status,
                                       write_budget, write_status)

NOW = datetime(2026, 12, 25, 15, 0, tzinfo=UTC)
TOKEN = "0123456789abcdef0123456789abcdef"


def status(**changes: object) -> ReviewStatus:
    fields: dict[str, object] = {"state": "running", "title": "Plant upgrade", "files": ["specs.pdf"], "pages": 12,
                                 "created": NOW, "updated": NOW, "expires": NOW + timedelta(days=7)}
    return ReviewStatus(**(fields | changes))  # type: ignore[arg-type]


def budget(**changes: object) -> Budget:
    fields: dict[str, object] = {"day": "2026-12-25", "month": "2026-12", "day_usd": 0.0, "month_usd": 0.0,
                                 "day_cap": 10.0, "month_cap": 20.0, "usd_per_page": 0.05}
    return Budget(**(fields | changes))  # type: ignore[arg-type]


def test_an_address_is_128_bits_in_hex_and_nothing_else_is_one() -> None:
    assert is_token(TOKEN) and is_token("0" * 32)
    for wrong in ("", "abc", TOKEN.upper(), TOKEN + "0", TOKEN[:-1], TOKEN[:-1] + "/", "../" + TOKEN[3:], TOKEN + "\n"):
        assert not is_token(wrong), repr(wrong)


def test_a_status_survives_the_share(tmp_path: Path) -> None:
    write_status(tmp_path, TOKEN, status(step="Reading the pages", ahead=1))
    found = read_status(tmp_path, TOKEN, NOW)
    assert found == status(step="Reading the pages", ahead=1)
    assert [p.name for p in (tmp_path / TOKEN).iterdir()] == ["status.json"]  # no temporary file is left


@pytest.mark.parametrize("token", [TOKEN, "../secrets", "", "latest"])
def test_a_review_that_is_not_there_is_none(tmp_path: Path, token: str) -> None:
    assert read_status(tmp_path, token, NOW) is None


def test_a_damaged_status_is_none(tmp_path: Path) -> None:
    (tmp_path / TOKEN).mkdir()
    (tmp_path / TOKEN / "status.json").write_text('{"state": "runn')
    assert read_status(tmp_path, TOKEN, NOW) is None


def test_an_expired_review_cannot_be_read_even_while_its_files_are_still_there(tmp_path: Path) -> None:
    write_status(tmp_path, TOKEN, status(state="done"))
    assert read_status(tmp_path, TOKEN, NOW + timedelta(days=7) - timedelta(seconds=1)) is not None
    assert read_status(tmp_path, TOKEN, NOW + timedelta(days=7)) is None


@pytest.mark.parametrize("state", ["queued", "running"])
def test_a_review_nobody_works_on_any_more_reads_as_failed(tmp_path: Path, state: str) -> None:
    """The engine rewrites an active status every few seconds. When it stops, the engine is gone."""
    write_status(tmp_path, TOKEN, status(state=state))
    assert read_status(tmp_path, TOKEN, NOW + STALE_AFTER).state == state  # type: ignore[union-attr]
    late = read_status(tmp_path, TOKEN, NOW + STALE_AFTER + timedelta(seconds=1))
    assert late is not None and late.state == "failed" and "upload" in (late.message or "")
    assert not late.counts  # nobody knows yet what it cost: the engine settles that when it starts again


def test_a_finished_review_never_goes_stale(tmp_path: Path) -> None:
    write_status(tmp_path, TOKEN, status(state="done", requirements=40))
    found = read_status(tmp_path, TOKEN, NOW + timedelta(days=3))
    assert found is not None and found.state == "done" and found.requirements == 40


def test_the_limits_are_the_ones_in_the_plan() -> None:
    limits = Limits()
    assert (limits.files, limits.upload_mb, limits.pages) == (5, 25, 40)
    assert (limits.reviews_per_visitor, limits.tries_per_visitor, limits.draft_requests_per_visitor) == (2, 10, 10)
    assert (limits.reviews, limits.tries, limits.draft_requests, limits.waiting) == (60, 300, 200, 2)
    assert (limits.view_mb_per_visitor, limits.download_mb_per_visitor, limits.view_mb, limits.download_mb) == (100, 150, 2000, 2000)
    assert limits.keep_days == 7


def test_an_environment_variable_changes_a_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PUBLIC_REVIEWS_PER_VISITOR", "1")
    monkeypatch.setenv("PUBLIC_PAGES", "")  # blank means the default, as everywhere else
    assert (Limits().reviews_per_visitor, Limits().pages) == (1, 40)


def test_a_full_budget_takes_a_full_package(tmp_path: Path) -> None:
    assert budget().pages_now(NOW, 40) == 40 and budget().reopens(NOW) is None


def test_the_smaller_of_the_two_caps_decides() -> None:
    assert budget(day_usd=9.0).pages_now(NOW, 40) == 20  # $1.00 left today, 5 cents a page
    assert budget(month_usd=19.5).pages_now(NOW, 40) == 10
    assert budget(day_usd=9.0, month_usd=19.5).pages_now(NOW, 40) == 10


def test_a_used_up_day_reopens_at_midnight_and_a_used_up_month_on_the_first() -> None:
    assert budget(day_usd=9.99).pages_now(NOW, 40) == 0
    assert budget(day_usd=9.99).reopens(NOW) == datetime(2026, 12, 26, tzinfo=UTC)
    assert budget(day_usd=9.99, month_usd=20.0).reopens(NOW) == datetime(2027, 1, 1, tzinfo=UTC)


def test_a_package_that_is_too_big_for_today_may_fit_tomorrow_or_next_month() -> None:
    tomorrow, next_month = datetime(2026, 12, 26, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)
    today_is_short = budget(day_usd=9.0)  # room for 20 pages today, 400 this month
    assert today_is_short.fits_from(NOW, 20) is None and today_is_short.fits_from(NOW, 21) == tomorrow
    month_is_short = budget(day_usd=9.0, month_usd=19.5)  # 10 pages left this month: tomorrow does not help
    assert month_is_short.fits_from(NOW, 40) == next_month and month_is_short.fits_from(NOW, 10) is None
    assert budget(day_usd=9.99, month_usd=19.0).fits_from(NOW, 20) == tomorrow


def test_yesterdays_numbers_do_not_count_today() -> None:
    """The engine sleeps when nobody uploads, so the file can be from an earlier day or month."""
    old = budget(day="2026-12-24", day_usd=10.0, month_usd=12.0)
    assert old.pages_now(NOW, 40) == 40
    assert budget(day="2026-11-30", month="2026-11", day_usd=10.0, month_usd=20.0).pages_now(NOW, 40) == 40


def test_a_cap_of_zero_is_off() -> None:
    assert budget(day_cap=0.0, month_cap=0.0, day_usd=99.0, month_usd=99.0).pages_now(NOW, 40) == 40


def test_the_budget_file_is_optional(tmp_path: Path) -> None:
    assert read_budget(tmp_path) is None  # before the engine's first start: the engine refuses what it must
    write_budget(tmp_path, budget(day_usd=2.5))
    assert read_budget(tmp_path) == budget(day_usd=2.5)
    (tmp_path / "budget.json").write_text("{")
    assert read_budget(tmp_path) is None


def test_the_shared_files_load_no_pdf_or_model_code() -> None:
    """The gateway faces the internet, so its image has none of the packages that parse PDFs or hold AI keys."""
    code = ("import sys, spec_review.public.status, spec_review.public.limits;"
            "print([m for m in ('pymupdf','pdfplumber','openai','streamlit','numpy','fastapi') if m in sys.modules])")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"
