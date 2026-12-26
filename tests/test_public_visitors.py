"""Who a visitor is without an account, and what each one may still do today (open upload, 2026-12-25).

Nobody signs in, so the network address is all there is. It is never stored: the ledger keeps a keyed hash that
changes every day.
"""

import json
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from spec_review.public.limits import Limits
from spec_review.public.status import ReviewStatus, write_status
from spec_review.public.visitors import Ledger, Refused, client_address

NOW = datetime(2026, 12, 25, 15, 0, tzinfo=UTC)
KEY = "v" * 64


def ledger(tmp_path: Path, **limits: int) -> Ledger:
    return Ledger(tmp_path / "visitors", tmp_path / "published", KEY, Limits(**limits))  # type: ignore[arg-type]


def _status(tmp_path: Path, token: str, state: str, now: datetime = NOW, counts: bool = True) -> None:
    write_status(tmp_path / "published", token, ReviewStatus(state=state, title="x", files=["a.pdf"], pages=1, created=now,  # type: ignore[arg-type]
                                                            updated=now, expires=now + timedelta(days=7), counts=counts))


def _review(book: Ledger, tmp_path: Path, visitor: str, state: str, counts: bool = True) -> str:
    """One upload that the engine took."""
    book.start_upload(visitor, NOW)
    token = secrets.token_hex(16)
    _status(tmp_path, token, state, counts=counts)
    book.finish_upload(visitor, token, NOW)
    return token


def _download(book: Ledger, visitor: str, size: int, now: datetime = NOW, sent: int | None = None) -> None:
    book.start_download(visitor, "download", size, now)
    book.finish_download(visitor, "download", size, size if sent is None else sent, now)


# ---- the address ----

@pytest.mark.parametrize(("forwarded", "peer", "address"), [
    ("203.0.113.7", "10.0.0.4", "203.0.113.7"),
    ("6.6.6.6, 203.0.113.7", "10.0.0.4", "203.0.113.7"),  # what a visitor sends comes first: only the last is ours
    # Security review, 2026-12-25: with these, what the visitor had sent was believed. Now they all share one visitor's limits.
    ("6.6.6.6, 100.100.0.12", "10.0.0.4", "unknown"), ("6.6.6.6, unknown", "10.0.0.4", "unknown"),
    ("6.6.6.6, 10.1.2.3, 127.0.0.1", "10.0.0.4", "unknown"), ("6.6.6.6,", "10.0.0.4", "unknown"),
    ("203.0.113.7:51234", "10.0.0.4", "203.0.113.7"), ("garbage, 203.0.113.7", "10.0.0.4", "203.0.113.7"),
    ("2001:db8:1:2:3:4:5:6", "10.0.0.4", "2001:db8:1:2::/64"),  # one home has a whole /64
    ("[2001:db8:1:2:3:4:5:6]:443", "10.0.0.4", "2001:db8:1:2::/64"),
    ("::ffff:203.0.113.7", "10.0.0.4", "203.0.113.7"),
    (None, "203.0.113.9", "203.0.113.9"), ("", "203.0.113.9", "203.0.113.9"), ("10.0.0.1", "10.0.0.4", "unknown"),
    (None, None, "unknown"), ("garbage", "testclient", "unknown")])
def test_only_the_address_the_platform_added_counts(forwarded: str | None, peer: str | None, address: str) -> None:
    assert client_address(forwarded, peer) == address


def test_a_visitor_is_a_hash_that_changes_every_day_and_needs_the_key(tmp_path: Path) -> None:
    book = ledger(tmp_path)
    today = book.visitor("203.0.113.7", NOW)
    assert today == book.visitor("203.0.113.7", NOW + timedelta(hours=8)) != book.visitor("203.0.113.8", NOW)
    assert today != book.visitor("203.0.113.7", NOW + timedelta(hours=9))  # after midnight, UTC
    assert today != Ledger(tmp_path / "v", tmp_path / "p", "w" * 64, Limits()).visitor("203.0.113.7", NOW)
    assert "203" not in today and len(today) == 32


def test_the_ledger_needs_a_real_key(tmp_path: Path) -> None:
    for key in ("", "short", " " * 64):
        with pytest.raises(ValueError, match="32"):
            Ledger(tmp_path, tmp_path, key, Limits())


# ---- uploads ----

def test_two_reviews_a_day_and_then_no_more(tmp_path: Path) -> None:
    book, me = ledger(tmp_path), "me"
    assert book.reviews_left(me, NOW) == 2
    _review(book, tmp_path, me, "done")
    _review(book, tmp_path, me, "done")
    assert book.reviews_left(me, NOW) == 0
    with pytest.raises(Refused, match="2 reviews.*tomorrow|2 reviews.*00:00 UTC"):
        book.start_upload(me, NOW)
    book.start_upload("someone else", NOW)
    book.start_upload(me, NOW + timedelta(days=1))  # the ids change at midnight too; the counts start again anyway


def test_a_review_that_failed_for_nothing_gives_its_place_back(tmp_path: Path) -> None:
    book = ledger(tmp_path)
    for _ in range(3):
        _review(book, tmp_path, "me", "failed", counts=False)
    assert book.reviews_left("me", NOW) == 2


def test_a_failed_review_that_was_paid_for_keeps_its_place(tmp_path: Path) -> None:
    """Security review, 2026-12-25: a page too tall for a picture failed the review after its model calls were paid, and
    the visitor got the place back. Four of those from one address used up everybody's budget for the day."""
    book = ledger(tmp_path)
    for left in (1, 0):
        _review(book, tmp_path, "me", "failed")
        assert book.reviews_left("me", NOW) == left
    with pytest.raises(Refused, match="2 reviews"):
        book.start_upload("me", NOW)


def test_a_review_that_went_quiet_gives_its_place_back_too(tmp_path: Path) -> None:
    book = ledger(tmp_path)
    _review(book, tmp_path, "me", "running")
    later = NOW + timedelta(minutes=6)  # the engine stopped writing: it reads as failed
    book.start_upload("me", later)
    assert book.reviews_left("me", later) == 1  # the one being sent right now


@pytest.mark.parametrize("state", ["queued", "running"])
def test_one_review_at_a_time(tmp_path: Path, state: str) -> None:
    book = ledger(tmp_path)
    token = _review(book, tmp_path, "me", state)
    with pytest.raises(Refused, match="still"):
        book.start_upload("me", NOW)
    _status(tmp_path, token, "done")
    book.start_upload("me", NOW)


def test_two_uploads_at_the_same_moment_count_as_two(tmp_path: Path) -> None:
    book = ledger(tmp_path)
    book.start_upload("me", NOW)
    with pytest.raises(Refused, match="still"):  # the first has no status yet: it is on its way
        book.start_upload("me", NOW)


def test_an_upload_the_engine_refused_costs_a_try_and_not_a_review(tmp_path: Path) -> None:
    book = ledger(tmp_path, tries_per_visitor=3)
    for _ in range(3):
        book.start_upload("me", NOW)
        book.finish_upload("me", None, NOW)
        assert book.reviews_left("me", NOW) == 2
    with pytest.raises(Refused, match="3"):
        book.start_upload("me", NOW)


def test_an_upload_whose_answer_got_lost_counts_once_its_review_shows_up(tmp_path: Path) -> None:
    book, token = ledger(tmp_path), "c" * 32
    book.start_upload("me", NOW)
    book.finish_upload("me", token, NOW)
    assert book.reviews_left("me", NOW) == 2
    _status(tmp_path, token, "running")
    assert book.reviews_left("me", NOW) == 1
    with pytest.raises(Refused, match="still"):
        book.start_upload("me", NOW)


def test_a_limit_names_the_connection_and_not_the_person(tmp_path: Path) -> None:
    """Review, 2026-12-25: an office or a campus shares one address, so "you have had your 2 reviews" could be said to
    somebody who never had one."""
    one = {"reviews_per_visitor": 1, "tries_per_visitor": 1, "draft_requests_per_visitor": 1, "download_mb_per_visitor": 1}
    book, refused = ledger(tmp_path, **one), []
    book.start_upload("sending", NOW)
    _review(book, tmp_path, "had one", "done")
    book.start_upload("tried once", NOW)
    book.finish_upload("tried once", None, NOW)
    book.count_drafts("drafts", NOW)
    _download(book, "downloads", 1_000_000)
    for ask in (lambda: book.start_upload("sending", NOW), lambda: book.start_upload("had one", NOW), lambda: book.start_upload("tried once", NOW),
                lambda: book.count_drafts("drafts", NOW), lambda: _download(book, "downloads", 1)):
        with pytest.raises(Refused, match="internet connection") as why:
            ask()
        refused.append(str(why.value))
    assert not [r for r in refused if "You have" in r or "Your other" in r] and "still running" in refused[0] and "1 review " in refused[1]


def test_everyone_together_has_a_daily_limit(tmp_path: Path) -> None:
    book = ledger(tmp_path, reviews=4)
    for n in range(4):
        _review(book, tmp_path, f"visitor {n}", "done")
    with pytest.raises(Refused, match="4 reviews a day from everyone"):
        book.start_upload("visitor 5", NOW)
    assert "everyone" in (book.closed("visitor 5", NOW) or "")
    book.start_upload("visitor 5", NOW + timedelta(days=1))


def test_uploads_the_engine_refused_do_not_use_up_everyones_reviews(tmp_path: Path) -> None:
    """Security review, 2026-12-25: sixty empty requests from six addresses closed uploads for everybody until midnight.
    They still have a ceiling of their own, far higher, because each one wakes the engine."""
    book = ledger(tmp_path, reviews=4, tries=20)
    for n in range(20):
        assert book.closed("honest", NOW) is None, n
        book.start_upload(f"junk {n}", NOW)
        book.finish_upload(f"junk {n}", None, NOW)
    with pytest.raises(Refused, match="more uploads today than it can look at"):
        book.start_upload("honest", NOW)


def test_asking_costs_nothing(tmp_path: Path) -> None:
    book = ledger(tmp_path, tries_per_visitor=1)
    for _ in range(5):
        assert book.closed("me", NOW) is None
    book.start_upload("me", NOW)


def test_the_counts_survive_a_restart(tmp_path: Path) -> None:
    """The gateway sleeps when nobody visits, so a limit kept in memory would be gone after five quiet minutes."""
    book = ledger(tmp_path)
    _review(book, tmp_path, "me", "done")
    _review(book, tmp_path, "me", "done")
    with pytest.raises(Refused):
        ledger(tmp_path).start_upload("me", NOW)


def test_a_damaged_ledger_closes_uploads_for_the_day(tmp_path: Path) -> None:
    """Counting from zero again would lift every limit."""
    (tmp_path / "visitors").mkdir()
    (tmp_path / "visitors" / "2026-12-25.json").write_text("{half")
    with pytest.raises(Refused, match="closed"):
        ledger(tmp_path).start_upload("me", NOW)
    ledger(tmp_path).start_upload("me", NOW + timedelta(days=1))


def test_a_ledger_that_cannot_be_written_refuses_the_upload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from spec_review.public import visitors as module
    book = ledger(tmp_path)
    monkeypatch.setattr(module, "write_atomic", lambda *a: (_ for _ in ()).throw(OSError("read-only")))
    with pytest.raises(Refused, match="closed"):
        book.start_upload("me", NOW)


def test_the_ledger_holds_no_address(tmp_path: Path) -> None:
    book = ledger(tmp_path)
    book.start_upload(book.visitor("203.0.113.7", NOW), NOW)
    text = (tmp_path / "visitors" / "2026-12-25.json").read_text()
    assert "203.0.113" not in text and json.loads(text)["day"] == "2026-12-25"


def test_old_ledgers_are_deleted_and_nothing_else(tmp_path: Path) -> None:
    folder = tmp_path / "visitors"
    folder.mkdir()
    for name in ("2026-12-10.json", "2026-12-20.json", "notes.txt", "2026-12-10.json.bak"):
        (folder / name).write_text("{}")
    ledger(tmp_path).start_upload("me", NOW)
    assert {p.name for p in folder.iterdir()} == {"2026-12-20.json", "2026-12-25.json", "notes.txt", "2026-12-10.json.bak"}


def test_an_old_ledger_that_cannot_be_deleted_does_not_close_uploads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The share can refuse a delete for a moment, and that is no reason to turn a visitor away."""
    folder = tmp_path / "visitors"
    folder.mkdir()
    (folder / "2026-11-01.json").write_text("{}")

    def refuse(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError(13, "the share said no")
    monkeypatch.setattr(Path, "unlink", refuse)
    book = ledger(tmp_path)
    assert book.closed(book.visitor("203.0.113.5", NOW), NOW) is None
    assert (folder / "2026-11-01.json").exists()


# ---- downloads and drafts ----

def test_downloads_have_a_limit_for_one_and_for_all(tmp_path: Path) -> None:
    book = ledger(tmp_path, download_mb_per_visitor=1, download_mb=2)
    _download(book, "me", 900_000)
    with pytest.raises(Refused, match="downloaded"):
        _download(book, "me", 200_000)
    _download(book, "you", 900_000)
    with pytest.raises(Refused, match="everyone"):
        _download(book, "they", 900_000)
    _download(book, "me", 900_000, NOW + timedelta(days=1))


def test_what_did_not_go_out_does_not_count(tmp_path: Path) -> None:
    """Security review, 2026-12-25: 222 requests that received 3 KB in all closed everybody's downloads for the day."""
    book = ledger(tmp_path, download_mb_per_visitor=1, download_mb=2)
    for n in range(50):
        _download(book, f"visitor {n % 3}", 900_000, sent=1)
    _download(book, "me", 900_000)


def test_two_downloads_at_once_do_not_share_the_same_room(tmp_path: Path) -> None:
    book = ledger(tmp_path, download_mb_per_visitor=1)
    book.start_download("me", "download", 600_000, NOW)
    with pytest.raises(Refused):
        book.start_download("me", "download", 600_000, NOW)
    book.finish_download("me", "download", 600_000, 0, NOW)  # the first was broken off at once
    _download(book, "me", 600_000)


def test_reviews_stay_open_when_the_files_are_used_up(tmp_path: Path) -> None:
    book = ledger(tmp_path, download_mb_per_visitor=1, download_mb=1, view_mb_per_visitor=1, view_mb=2)
    _download(book, "me", 1_000_000)
    for who in ("me", "you"):
        with pytest.raises(Refused, match="the review itself stays open"):
            _download(book, who, 1)
        book.start_download(who, "view", 1_000_000, NOW)
        book.finish_download(who, "view", 1_000_000, 1_000_000, NOW)
    with pytest.raises(Refused, match="internet connection has opened 1 MB"):
        book.start_download("me", "view", 1, NOW)
    with pytest.raises(Refused, match="for everyone"):
        book.start_download("they", "view", 1, NOW)


def test_downloads_are_saved_now_and_then_and_not_at_every_page(tmp_path: Path) -> None:
    book, path = ledger(tmp_path), tmp_path / "visitors" / "2026-12-25.json"

    def saved() -> tuple[int, int]:
        day = json.loads(path.read_text())
        return day["downloaded"]["me"], day["sent"]["download"]
    for n in range(50):
        _download(book, "me", 10, NOW + timedelta(milliseconds=n))
    assert saved() == (10, 10)  # the first one; a review opens dozens of pages
    _download(book, "me", 10, NOW + timedelta(seconds=30))
    assert saved() == (510, 510)
    _download(book, "me", 10, NOW + timedelta(seconds=31))
    book.save()
    assert saved() == (520, 520)


def test_a_flood_of_addresses_cannot_fill_the_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from spec_review.public import visitors as module
    monkeypatch.setattr(module, "MOST_VISITORS", 3)
    book = ledger(tmp_path)
    for n in range(3):
        _download(book, f"v{n}", 1)
    with pytest.raises(Refused):
        _download(book, "v4", 1)
    _download(book, "v1", 1)
    _download(book, "v1", 1, sent=0)


def test_making_drafts_is_limited_too(tmp_path: Path) -> None:
    """Every request for drafts wakes the engine."""
    book = ledger(tmp_path, draft_requests_per_visitor=2, draft_requests=3)
    book.count_drafts("me", NOW)
    book.count_drafts("me", NOW)
    with pytest.raises(Refused, match="2"):
        book.count_drafts("me", NOW)
    book.count_drafts("you", NOW)
    with pytest.raises(Refused, match="everyone"):
        book.count_drafts("they", NOW)


def test_a_ledger_that_could_not_be_read_for_a_moment_opens_uploads_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """It is on a network share. One refused read used to close uploads until midnight."""
    first = ledger(tmp_path)
    visitor = first.visitor("203.0.113.7", NOW)
    _review(first, tmp_path, visitor, "done")
    real, refuse = Path.read_text, [True]

    def read_text(self: Path, *args: object, **kwargs: object) -> str:
        if refuse[0] and self.parent.name == "visitors":
            raise OSError("the share is not there yet")
        return real(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", read_text)
    book = ledger(tmp_path)  # the gateway woke up again
    assert "keep count" in (book.closed(visitor, NOW) or "")
    refuse[0] = False
    assert book.closed(visitor, NOW) is None
    assert book.reviews_left(visitor, NOW) == 1  # and it knows the review from before


def test_downloads_are_counted_while_the_ledger_cannot_be_read(tmp_path: Path) -> None:
    (tmp_path / "visitors").mkdir()
    (tmp_path / "visitors" / "2026-12-25.json").write_text("{damaged")
    book = ledger(tmp_path, download_mb_per_visitor=1)
    _download(book, "v", 900_000)
    with pytest.raises(Refused):
        _download(book, "v", 200_000)
