"""What the public engine does with one upload: check its files, report each step, publish the finished review, and
draft files from a visitor's decisions.

The uploads come from strangers, so everything that opens a PDF is a function of its own that run_work puts in a child
process: without keys, within its own folders, and with limits on its time and memory. They take and return text.
"""

import json
import logging
import shutil
import tempfile
import threading
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

from pydantic import BaseModel, TypeAdapter

from spec_review.api.confine import limit_this_process, only_these_folders
from spec_review.api.job_child import run_in_child
from spec_review.api.spend import logged_cost
from spec_review.config import Settings
from spec_review.models import ReviewDecision
from spec_review.public.folders import move_in
from spec_review.public.status import STATUS_FILE, STOPPED, ReviewStatus, is_token, write_status

STEPS = ("Reading the pages", "Finding the sections", "Listing every requirement", "Building the brief",
         "Checking each requirement against the product data", "Drafting the outputs")
JUDGING = 4  # the step that takes longest, so it shows a count
# The step that starts once a stage file is written. "coverage" is missing on purpose: it is written early and again
# at the end.
_STARTS = {"run": 0, "ingest": 1, "candidates": 2, "extract": 3, "brief": 4, "match": 5}
DRAFTS_FILE = "drafts.json"
log = logging.getLogger("spec_review.public")


class StatusBoard:
    """The status files of the reviews this engine is working on. A write the share refuses is tried again at the
    next heartbeat, so a finished review never stays "running"."""

    def __init__(self, published: Path) -> None:
        self._published = published
        self._lock = threading.Lock()
        self._open: dict[str, ReviewStatus] = {}  # queued, running, or finished but not saved yet

    def open(self, token: str, status: ReviewStatus) -> None:
        """Raises when the share refuses it: the upload is then refused too."""
        with self._lock:
            write_status(self._published, token, status)
            self._open[token] = status

    def drop(self, token: str) -> None:
        with self._lock:
            self._open.pop(token, None)
        shutil.rmtree(self._published / token, ignore_errors=True)

    def get(self, token: str) -> ReviewStatus | None:
        with self._lock:
            return self._open.get(token)

    def update(self, token: str, **changes: Any) -> None:
        with self._lock:
            status = self._open.get(token)
            if status is None:
                return
            status = self._open[token] = status.model_copy(update=changes | {"updated": datetime.now(UTC)})
            try:
                write_status(self._published, token, status)
            except OSError as exc:
                log.warning("a status file was not saved and is tried again soon: %s", type(exc).__name__)
                return
            if status.state in ("done", "failed"):
                del self._open[token]

    def stage_written(self, token: str, stage: str, requirements: int | None = None) -> None:
        """Move on to the step this stage starts, never back."""
        status, step = self.get(token), _STARTS.get(stage)
        if status is None or step is None or step <= status.steps_done:
            return
        found = {} if requirements is None else {"requirements": requirements}
        self.update(token, steps_done=step, step=STEPS[step], **found)

    def beat(self, ahead: Callable[[str], int], judged: Callable[[str], int]) -> None:
        """Every open status again, with the time: the gateway takes one that has gone quiet for a dead engine."""
        with self._lock:
            waiting = list(self._open.items())
        for token, status in waiting:
            changes: dict[str, Any] = {}
            if status.state == "queued":
                changes["ahead"] = ahead(token)
            elif status.state == "running" and status.steps_done == JUDGING:
                changes["checked"] = judged(token)
            self.update(token, **changes)

    def busy(self) -> bool:
        with self._lock:
            return bool(self._open)


def fail_left_over(published: Path, runs_dir: Path) -> int:
    """At the start nothing runs yet, so a review still marked active was cut off by a restart. It counts as one of the
    visitor's when the model had been paid for it."""
    count = 0
    for path in published.glob(f"*/{STATUS_FILE}"):
        if not is_token(path.parent.name):
            continue
        try:
            status = ReviewStatus.model_validate_json(path.read_text(encoding="utf-8"))
            if status.state in ("queued", "running"):
                write_status(published, path.parent.name, status.model_copy(
                    update={"state": "failed", "message": STOPPED, "updated": datetime.now(UTC),
                            "counts": logged_cost(runs_dir / path.parent.name) > 0}))
                count += 1
        except (OSError, ValueError) as exc:  # the gateway calls it stale after a few minutes anyway
            log.warning("a left-over status file could not be settled: %s", type(exc).__name__)
    return count


def judged_so_far(run_dir: Path) -> int:
    """Judge calls in the run's log, which the pipeline writes as the replies come in."""
    count = 0
    try:
        for line in (run_dir / "llm_calls.jsonl").read_text(encoding="utf-8").splitlines():
            try:
                count += str(json.loads(line).get("prompt_id", "")).startswith("judge")
            except (ValueError, AttributeError):
                continue  # the line being written right now
    except OSError:
        pass
    return count


def requirements_found(run_dir: Path) -> int | None:
    try:
        return len(json.loads((run_dir / "extract.json").read_text(encoding="utf-8"))["requirements"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


class NoAnswer(RuntimeError):
    """The model service was down for the whole of a review."""


class NoUsableAnswer(RuntimeError):
    """The model answered and was paid, and not one reply could be used."""


def nothing_answered(run_dir: Path) -> bool:
    """Whether every part of the text ended as a failed model call: no reply at all, or one that was cut off or made no
    sense. The pipeline goes on after those, so it would leave a finished review with nothing in it, which says nothing
    about the package."""
    try:
        found = json.loads((run_dir / "verify.json").read_text(encoding="utf-8"))
        return bool(found["groups_total"]) and found["groups_failed"] == found["groups_total"]
    except (OSError, ValueError, KeyError, TypeError):
        return False


# ---- the parts that open a visitor's PDFs ----

class FileReport(BaseModel):
    name: str
    pages: int = 0
    problem: str | None = None


FILE_REPORTS = TypeAdapter(list[FileReport])
DECISIONS = TypeAdapter(list[ReviewDecision])


def inspect_files(folder: str) -> str:
    """FILE_REPORTS for the PDFs in the folder: how many pages each has, or why it cannot be reviewed."""
    import pymupdf

    from spec_review.ingest import package_pdfs
    reports = []
    for path in package_pdfs(Path(folder)):
        report = FileReport(name=path.name)
        try:
            with pymupdf.open(path, filetype="pdf") as doc:
                if doc.needs_pass and not doc.authenticate(""):
                    report.problem = "is locked with a password. Upload a copy without one."
                elif doc.page_count == 0:
                    report.problem = "has no pages."
                else:
                    report.pages = doc.page_count
        except Exception as exc:  # noqa: BLE001 - PyMuPDF raises several types for damaged files
            log.info("an uploaded file was refused: %s", type(exc).__name__)
            report.problem = "can't be opened. It may be damaged."
        reports.append(report)
    return FILE_REPORTS.dump_json(reports).decode()


def publish_review(run_dir: str, info: str, target: str) -> str:
    """The finished run as the site shows it; returns the number of requirements."""
    from spec_review.public.export import ReviewInfo, write_review
    from spec_review.review.run_view import load_run
    view = load_run(Path(run_dir), {})
    write_review(view, ReviewInfo.model_validate_json(info), Path(target), run_dir=Path(run_dir))
    return str(len(view.items))


class DraftFile(BaseModel):
    file: str
    bytes: int


class Drafts(BaseModel):
    id: str
    files: list[DraftFile]
    decided: int
    of: int
    draft: str | None  # what is still open, as printed on the files; None when every item has a decision


def draft_files(run_dir: str, decisions: str, target: str) -> str:
    """Every output with the visitor's decisions in it, built aside and moved in whole; returns Drafts."""
    from spec_review.outputs.bundle import write_outputs
    from spec_review.public.export import check_fictional
    from spec_review.review.run_view import load_run
    view = load_run(Path(run_dir), {d.req_id: d for d in DECISIONS.validate_json(decisions)})
    check_fictional(view)
    folder = Path(target)
    folder.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".making-", dir=folder.parent))
    try:
        names = [n for n in write_outputs(view, tmp).files if (tmp / n).is_file()]
        made = Drafts(id=folder.name, files=[DraftFile(file=n, bytes=(tmp / n).stat().st_size) for n in names],
                      decided=len(view.items) - view.unreviewed, of=len(view.items), draft=view.draft_banner)
        (tmp / DRAFTS_FILE).write_text(made.model_dump_json(), encoding="utf-8")
        tmp.chmod(0o755)
        move_in(tmp, folder)
        return made.model_dump_json()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class Allowance(NamedTuple):
    """What a process that opens a stranger's PDF may use."""

    minutes: float
    memory_mb: int
    file_mb: int = 100  # the largest file it may write


INSPECTING = Allowance(minutes=0.5, memory_mb=300)
READING = Allowance(minutes=10, memory_mb=900)
PUBLISHING = Allowance(minutes=10, memory_mb=900)  # never beside READING: one review at a time
DRAFTING = Allowance(minutes=3, memory_mb=500)


def _child(events: Any, asks: bool, allowed: Allowance, reads: list[str], writes: list[str], scratch: str,
           work: Callable[..., str], *args: str) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        tempfile.tempdir = scratch
        limit_this_process(allowed.memory_mb, allowed.file_mb)
        only_these_folders(reads, [*writes, scratch])
        events.put(("done", work(*args, events.ask) if asks else work(*args)))
    except BaseException as exc:  # noqa: BLE001 - the parent reports it; the child must always say how it ended
        log.exception("%s failed", work.__name__)
        events.put(("error", f"{type(exc).__name__}: {exc}"))


def run_work(settings: Settings, work: Callable[..., str], *args: str, allowed: Allowance, reads: Sequence[Path | str] = (),
             writes: Sequence[Path | str] = (), answer: Callable[[str], str] | None = None) -> str:
    """work(*args) in a child process with these limits, which reaches only the folders named here, or in this process with
    JOB_IN_SUBPROCESS=false (tests). With answer, work gets one more argument: a function that asks this process for something."""
    if not settings.job_in_subprocess:
        return work(*args, answer) if answer else work(*args)
    with tempfile.TemporaryDirectory(prefix="work-") as scratch:
        return run_in_child(_child, (answer is not None, allowed, [str(p) for p in reads], [str(p) for p in writes], scratch, work, *args),
                            lambda kind, text: answer(text) if answer and kind == "ask" else None,
                            allowed.minutes * 60.0, work.__name__.replace("_", " "))
