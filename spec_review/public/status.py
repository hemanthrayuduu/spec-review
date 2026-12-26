"""What the engine and the gateway share through the file share: a review's address, its status, and the budget left.

The engine writes these files and the gateway only reads them. Nothing here may import PDF or model code: the gateway
faces the internet, and its image has none.
"""

import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, TypeVar

from pydantic import BaseModel, ValidationError

from spec_review.runs import write_atomic

STATUS_FILE = "status.json"
BUDGET_FILE = "budget.json"
STALE_AFTER = timedelta(minutes=5)  # the engine rewrites an active status far more often than this
STOPPED = "This review stopped before it was finished, because the service restarted. Please upload the files again."
_TOKEN = re.compile(r"[0-9a-f]{32}")
M = TypeVar("M", bound=BaseModel)
log = logging.getLogger(__name__)


def is_token(text: str) -> bool:
    """A review's address: 128 random bits, made up by the visitor's browser (site/upload.js). Whoever has it can open
    the review, and nobody can guess it."""
    return _TOKEN.fullmatch(text) is not None


class ReviewStatus(BaseModel):
    state: Literal["queued", "running", "done", "failed"]
    title: str
    files: list[str]
    pages: int
    created: datetime
    updated: datetime
    expires: datetime
    ahead: int = 0  # reviews before this one in the queue
    step: str = ""  # what is happening now, in plain words
    steps_done: int = 0
    steps_total: int = 0
    checked: int | None = None  # requirements judged so far, while that step runs
    requirements: int | None = None
    message: str | None = None  # why it failed and what to do
    counts: bool = True  # as one of the visitor's reviews; one that failed before it cost anything gives its place back


class Budget(BaseModel):
    """Money spent on model calls, as the engine last wrote it. Days and months are UTC; a cap of 0 is off."""
    day: str  # 2026-12-25
    month: str  # 2026-12
    day_usd: float
    month_usd: float
    day_cap: float
    month_cap: float
    usd_per_page: float

    def _room(self, now: datetime) -> tuple[float, float]:
        """Dollars left today and this month. Numbers from an earlier day or month no longer count."""
        now = now.astimezone(UTC)
        today = self.day_usd if self.day == now.strftime("%Y-%m-%d") else 0.0
        month = self.month_usd if self.month == now.strftime("%Y-%m") else 0.0
        return (self.day_cap - today if self.day_cap else float("inf"),
                self.month_cap - month if self.month_cap else float("inf"))

    def _pages(self, dollars: float, at_most: int) -> int:
        if self.usd_per_page <= 0 or dollars == float("inf"):
            return at_most
        return max(0, min(at_most, int(dollars / self.usd_per_page + 1e-9)))

    def pages_now(self, now: datetime, at_most: int) -> int:
        """The largest package the budget still takes; 0 when uploads are closed."""
        return self._pages(min(self._room(now)), at_most)

    def fits_from(self, now: datetime, pages: int) -> datetime | None:
        """When a package of this many pages fits the budget again: midnight or the first of the month, UTC. None
        when it fits now."""
        now = now.astimezone(UTC)
        day, month = self._room(now)
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if self._pages(month, pages) < pages:
            return (midnight.replace(day=1) + timedelta(days=32)).replace(day=1)
        return midnight + timedelta(days=1) if self._pages(day, pages) < pages else None

    def reopens(self, now: datetime) -> datetime | None:
        """When uploads open again; None while they are open."""
        return self.fits_from(now, 1)


def _read(path: Path, model: type[M]) -> M | None:
    try:
        return model.model_validate_json(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValidationError) as exc:
        log.warning("cannot read %s: %s", path.name, type(exc).__name__)  # no path: it holds the review's address
        return None


def write_status(published: Path, token: str, status: ReviewStatus) -> None:
    folder = published / token
    folder.mkdir(parents=True, exist_ok=True)
    write_atomic(folder / STATUS_FILE, status.model_dump_json())


def read_status(published: Path, token: str, now: datetime) -> ReviewStatus | None:
    """The review's status as of now, or None when there is no such review or its time is up. An active review whose
    engine has gone quiet reads as failed, so nobody waits for something that will not come. What it cost is known
    when the engine starts again (work.fail_left_over); until then it does not count."""
    status = _read(published / token / STATUS_FILE, ReviewStatus) if is_token(token) else None
    if status is None or now >= status.expires:
        return None
    if status.state in ("queued", "running") and now - status.updated > STALE_AFTER:
        return status.model_copy(update={"state": "failed", "message": STOPPED, "counts": False})
    return status


def write_budget(published: Path, budget: Budget) -> None:
    published.mkdir(parents=True, exist_ok=True)
    write_atomic(published / BUDGET_FILE, budget.model_dump_json())


def read_budget(published: Path) -> Budget | None:
    """None when the engine has not written it yet. The engine checks the real numbers at every upload anyway."""
    return _read(published / BUDGET_FILE, Budget)
