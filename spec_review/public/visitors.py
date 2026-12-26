"""What each visitor, and everyone together, may still do today.

Nobody signs in, so a visitor is a network address. It is never stored: the ledger keeps a keyed hash of the day and
the address, so nobody can tell from the file who came, or that the same person came back tomorrow. There is one file
for each UTC day, because the gateway sleeps when nobody visits and a count kept in memory would sleep with it.
"""

import hashlib
import hmac
import ipaddress
import logging
import re
import threading
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ValidationError

from spec_review.public.http import LEAST_KEY
from spec_review.public.limits import Limits
from spec_review.public.status import read_status
from spec_review.runs import write_atomic

MB = 1_000_000
KEEP_DAYS = 7
SAVE_EVERY = timedelta(seconds=10)  # between two saves of download counts: one review opens dozens of pages
MOST_VISITORS = 50_000  # different ones with downloads in a day; more is a flood, and they all share this memory
AGAIN = "after 00:00 UTC"
TOGETHER = "Everyone on the same network counts together."
CANNOT_COUNT = "Uploads are closed for now, because the service can't keep count of them. Please try again tomorrow."
_LEDGER = re.compile(r"(\d{4}-\d{2}-\d{2})\.json")
# Addresses of the platform itself, which its ingress can add after the visitor's.
_INSIDE = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "127.0.0.0/8",
                                             "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10")]
Kind = Literal["view", "download"]  # a review's page or picture, or one of its files
log = logging.getLogger("spec_review.public")


class Refused(Exception):
    """The visitor is over a limit. The message is what they read."""


def _address(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    text = text.strip()
    if m := re.fullmatch(r"\[(.+)\](?::\d+)?|(\d+\.\d+\.\d+\.\d+):\d+", text):  # with a port
        text = m.group(1) or m.group(2)
    try:
        found = ipaddress.ip_address(text)
    except ValueError:
        return None
    return found.ipv4_mapped or found if isinstance(found, ipaddress.IPv6Address) else found


def client_address(forwarded_for: str | None, peer: str | None) -> str:
    """The visitor's address: the last one in X-Forwarded-For. A visitor can send that header themselves, but the ingress
    adds the address it really sees at the end. When that one is no public address, nothing before it is believed: all
    such visitors share one visitor's limits. IPv6 counts by /64, which is what one household gets."""
    sent = bool((forwarded_for or "").strip())
    found = _address((forwarded_for or "").rsplit(",", 1)[-1] if sent else peer or "")
    if found is None or (sent and any(found in net for net in _INSIDE if net.version == found.version)):
        return "unknown"
    return str(ipaddress.ip_network(f"{found}/64", strict=False)) if found.version == 6 else str(found)


class Day(BaseModel):
    day: str
    tries: dict[str, int] = {}
    reviews: dict[str, list[str]] = {}  # the reviews the engine took or may have taken, by visitor
    drafts: dict[str, int] = {}
    viewed: dict[str, int] = {}  # bytes, by visitor
    downloaded: dict[str, int] = {}
    sent: dict[Kind, int] = {}  # bytes, to everyone together


class Ledger:
    def __init__(self, folder: Path, published: Path, key: str, limits: Limits) -> None:
        if len(key.strip()) < LEAST_KEY:
            raise ValueError(f"the visitor key needs at least {LEAST_KEY} characters")
        self._folder, self._published, self._key, self.limits = folder, published, key.encode(), limits
        self._lock = threading.Lock()
        self._day: Day | None = None
        self._readable = True
        self._saved: datetime | None = None
        self._sending: Counter[str] = Counter()  # uploads on their way to the engine, by visitor

    def visitor(self, address: str, now: datetime) -> str:
        day = now.astimezone(UTC).date().isoformat()
        return hmac.new(self._key, f"{day}|{address}".encode(), hashlib.sha256).hexdigest()[:32]

    # ---- the file of the day ----

    def _today(self, now: datetime) -> Day:
        """The counts of this day. A ledger that cannot be read is asked for again each time: the share may only have had
        a bad moment. Until it answers uploads stay closed, because counting from zero would lift every limit."""
        name = now.astimezone(UTC).date().isoformat()
        if self._day is None or self._day.day != name:
            self._day, self._readable, self._saved = Day(day=name), False, None
        if not self._readable:
            try:
                self._day = Day.model_validate_json((self._folder / f"{name}.json").read_text(encoding="utf-8"))
                self._readable = True
            except FileNotFoundError:
                self._readable = True
                self._forget(now)
            except (OSError, ValidationError) as exc:
                log.error("today's ledger cannot be read, so uploads stay closed: %s", type(exc).__name__)
        return self._day

    def _forget(self, now: datetime) -> None:
        """Delete the ledgers of days long gone. One that cannot be deleted goes on another day."""
        oldest = now.astimezone(UTC).date() - timedelta(days=KEEP_DAYS)
        try:
            for path in list(self._folder.iterdir()) if self._folder.is_dir() else []:
                if (m := _LEDGER.fullmatch(path.name)) and date.fromisoformat(m.group(1)) < oldest:
                    path.unlink(missing_ok=True)
        except (OSError, ValueError) as exc:  # ValueError: a name like 2026-99-99.json
            log.warning("an old ledger was not deleted: %s", type(exc).__name__)

    def _save(self, now: datetime | None = None) -> bool:
        assert self._day is not None
        try:
            self._folder.mkdir(parents=True, exist_ok=True)
            write_atomic(self._folder / f"{self._day.day}.json", self._day.model_dump_json())
        except OSError as exc:
            log.error("the ledger was not saved: %s", type(exc).__name__)
            return False
        self._saved = now or self._saved
        return True

    def save(self) -> None:
        """Before the gateway stops: the download counts since the last save."""
        with self._lock:
            if self._day is not None and self._readable:
                self._save()

    # ---- uploads ----

    def _used(self, visitor: str, now: datetime) -> tuple[int, int]:
        """(reviews that count today, those still being worked on). A failed one counts when its status says so, and one
        the engine never took has none. When its answer got lost, the status tells which it was."""
        found = [s for token in self._today(now).reviews.get(visitor, []) if (s := read_status(self._published, token, now))]
        sending = self._sending[visitor]
        return (sum(s.counts for s in found) + sending, sum(s.state in ("queued", "running") for s in found) + sending)

    def _why_not(self, visitor: str, now: datetime) -> str | None:
        day = self._today(now)
        if not self._readable:
            return CANNOT_COUNT
        used, active = self._used(visitor, now)
        if active:
            return "A review from your internet connection is still running. You can upload the next one when it is done."
        if used >= self.limits.reviews_per_visitor:
            most = self.limits.reviews_per_visitor
            return (f"Your internet connection has had its {most} review{'' if most == 1 else 's'} for today. {TOGETHER} You can upload "
                    f"again {AGAIN}.")
        if day.tries.get(visitor, 0) >= self.limits.tries_per_visitor:
            return (f"Your internet connection has had its {self.limits.tries_per_visitor} uploads for today, those that failed included. "
                    f"{TOGETHER} You can try again {AGAIN}.")
        if sum(map(len, day.reviews.values())) >= self.limits.reviews:
            return (f"The service takes {self.limits.reviews} reviews a day from everyone together, and today's are used up. "
                    f"Uploads open again {AGAIN}.")
        if sum(day.tries.values()) >= self.limits.tries:
            return f"The service has had more uploads today than it can look at. Uploads open again {AGAIN}."
        return None

    def closed(self, visitor: str, now: datetime) -> str | None:
        """Why this visitor cannot upload right now, or None. Asking changes nothing."""
        with self._lock:
            return self._why_not(visitor, now)

    def reviews_left(self, visitor: str, now: datetime) -> int:
        with self._lock:
            return max(0, self.limits.reviews_per_visitor - self._used(visitor, now)[0])

    def start_upload(self, visitor: str, now: datetime) -> None:
        """Count the try before its body is read. Every start needs a finish_upload."""
        with self._lock:
            if (why := self._why_not(visitor, now)) is not None:
                raise Refused(why)
            tries = self._today(now).tries
            tries[visitor] = tries.get(visitor, 0) + 1
            if not self._save(now):
                raise Refused(CANNOT_COUNT)
            self._sending[visitor] += 1

    def finish_upload(self, visitor: str, token: str | None, now: datetime) -> None:
        """token: the review the engine took, or may have taken; None when it certainly did not. Then only the try counts."""
        with self._lock:
            self._sending[visitor] -= 1
            self._sending += Counter()  # drop the zeros
            if token is not None and token not in (sent := self._today(now).reviews.setdefault(visitor, [])):
                sent.append(token)
                self._save(now)

    # ---- drafts and downloads ----

    def count_drafts(self, visitor: str, now: datetime) -> None:
        with self._lock:
            counts = self._today(now).drafts
            if counts.get(visitor, 0) >= self.limits.draft_requests_per_visitor:
                raise Refused(f"Your internet connection has had its {self.limits.draft_requests_per_visitor} sets of drafts for today. "
                              f"{TOGETHER} You can ask again {AGAIN}.")
            if sum(counts.values()) >= self.limits.draft_requests:
                raise Refused(f"The service has made as many drafts as it can today, for everyone together. It makes new ones {AGAIN}.")
            counts[visitor] = counts.get(visitor, 0) + 1
            if not self._readable or not self._save(now):
                raise Refused(CANNOT_COUNT)

    def start_download(self, visitor: str, kind: Kind, size: int, now: datetime) -> None:
        """Before that many bytes go out. The visitor's count holds all of them until finish_download says what really
        went. Everyone's total has only what went, so nobody uses it up with requests they break off."""
        view = kind == "view"
        most, together = ((self.limits.view_mb_per_visitor, self.limits.view_mb) if view else
                          (self.limits.download_mb_per_visitor, self.limits.download_mb))
        with self._lock:
            day = self._today(now)
            counts = day.viewed if view else day.downloaded
            if counts.get(visitor, 0) + size > most * MB:
                raise Refused(f"Your internet connection has {'opened' if view else 'downloaded'} {most} MB{' of reviews' if view else ''} "
                              f"today, the most for one day. {self._when_open(view)}")
            if day.sent.get(kind, 0) + size > together * MB or (visitor not in counts and len(counts) >= MOST_VISITORS):
                raise Refused(f"Today's limit for {'opening reviews' if view else 'downloads'} is used up for everyone. {self._when_open(view)}")
            counts[visitor] = counts.get(visitor, 0) + size

    @staticmethod
    def _when_open(view: bool) -> str:
        return f"They open again {AGAIN}." if view else f"The files open again {AGAIN}, and the review itself stays open."

    def finish_download(self, visitor: str, kind: Kind, size: int, sent: int, now: datetime) -> None:
        """sent: the bytes that went out of the size that start_download counted."""
        with self._lock:
            day = self._today(now)
            counts = day.viewed if kind == "view" else day.downloaded
            counts[visitor] = max(0, counts.get(visitor, 0) - size + sent)
            day.sent[kind] = day.sent.get(kind, 0) + sent
            if self._readable and (self._saved is None or now - self._saved >= SAVE_EVERY):
                self._save(now)
