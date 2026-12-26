"""A package job in a child process (review 2026-12-02, items 7 and 13).

PyMuPDF holds the GIL and a bad PDF can take gigabytes, so the pipeline runs in a spawned process (spawn works the
same on macOS and in the Linux container). The parent hears about each finished stage over a line of text, enforces the
job time limit, and survives whatever happens to the child. Stage files still go to the run folder from the child.
"""

import json
import logging
import multiprocessing
import os
import select
import time
from collections.abc import Callable, Iterator
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

from spec_review.api.confine import hide_memory
from spec_review.config import Settings
from spec_review.models import IngestResult, ReviewDecision
from spec_review.outputs.bundle import OutputsResult
from spec_review.ingest import package_pdfs
from spec_review.runs import RunWriter

MOST_BYTES = 10_000_000  # one message of a child: 40 pages of text are about 0.5 MB, and a scanned page at most 5.4
log = logging.getLogger(__name__)


class PackageTooLarge(ValueError):
    pass


def package_page_count(package_dir: Path) -> int:
    """Pages in every PDF under the folder, read from the page tree only. An unreadable PDF counts 0 here; ingest
    reports it as skipped."""
    import pymupdf
    total = 0
    for pdf in package_pdfs(package_dir):
        try:
            with pymupdf.open(pdf) as doc:
                total += doc.page_count
        except Exception:  # noqa: BLE001 - PyMuPDF raises several types for damaged files
            log.warning("page count: cannot open %s", pdf.name)
    return total


def check_page_cap(package_dir: Path, limit: int) -> None:
    pages = package_page_count(package_dir)
    if pages > limit:
        raise PackageTooLarge(f"the package has {pages} pages, over the limit of {limit} (MAX_PACKAGE_PAGES); "
                              "split it into smaller packages")


def _child(events: Any, package_dir: str, run_id: str, runs_root: str, settings: Settings, ingest: str | None) -> None:
    from spec_review.pipeline import run_package
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        hide_memory()
        if ingest is None:
            check_page_cap(Path(package_dir), settings.max_package_pages)
        writer = RunWriter(run_id, root=Path(runs_root), on_write=lambda stage: events.put(("stage", stage)))
        run_package(Path(package_dir), writer, settings, cache_dir=settings.ingest_cache_dir,
                    ingest=None if ingest is None else IngestResult.model_validate_json(ingest))
        events.put(("done", ""))
    except BaseException as exc:  # noqa: BLE001 - the parent reports it; the child must always say how it ended
        log.exception("job child for run %s failed", run_id)
        events.put(("error", f"{type(exc).__name__}: {exc}"))


class ToParent:
    """The child's end of the line. Each event is one line of JSON and never a pickle: the child may have opened a stranger's
    PDF and been taken over by it, and unpickling what it sends would run its code in the parent."""

    def __init__(self, line: Connection) -> None:
        self._line = line
        self._unread = b""

    def fileno(self) -> int:
        return self._line.fileno()

    def put(self, event: tuple[str, str]) -> None:
        data = json.dumps(event).encode() + b"\n"
        while data:
            data = data[os.write(self.fileno(), data):]

    def ask(self, text: str) -> str:
        """What the parent's on_event returns for ("ask", text): something this process may not do itself."""
        self.put(("ask", text))
        while b"\n" not in self._unread:
            part = os.read(self.fileno(), 1 << 16)
            if not part:
                raise EOFError("the parent is gone")
            self._unread += part
        answer, self._unread = self._unread.split(b"\n", 1)
        return str(json.loads(answer))


def _events(line: Connection, alive: Callable[[], bool], deadline: float, what: str) -> Iterator[tuple[str, str]]:
    """What the child sends, until it is gone. Raises TimeoutError at the deadline, however much it sends."""
    unread = b""
    while True:
        if time.monotonic() > deadline:
            raise TimeoutError
        if not line.poll(0.5):
            if alive():
                continue
            return  # it is gone, though something it started still holds the line
        if not (part := os.read(line.fileno(), 1 << 16)):
            return
        *whole, unread = (unread + part).split(b"\n")
        if len(unread) > MOST_BYTES:
            raise RuntimeError(f"the {what} process sent more than {MOST_BYTES / 1e6:.0f} MB at once")
        for event in whole:
            try:
                kind, text = json.loads(event)
            except (ValueError, TypeError):
                kind = text = None
            if not isinstance(kind, str) or not isinstance(text, str):
                raise RuntimeError(f"the {what} process sent something that is not an event")
            yield kind, text


def _answer(line: Connection, text: str, deadline: float) -> None:
    """Send the child what it asked for. One that does not read it cannot hold its parent up past the deadline."""
    data = json.dumps(text).encode() + b"\n"
    while data:
        if not select.select([], [line], [], max(deadline - time.monotonic(), 0.0))[1]:
            raise TimeoutError
        data = data[os.write(line.fileno(), data):]


def run_in_child(target: Callable[..., None], args: tuple[Any, ...], on_event: Callable[[str, str], str | None],
                 timeout_seconds: float, what: str) -> str:
    """Run target(events, *args) in a spawned process. Calls on_event(kind, text) for each event but the last one, and sends
    back what it returns when the child asks for something (ToParent.ask). Returns the text of the final ("done", text) event;
    raises the child's error, a TimeoutError past the limit, or RuntimeError if the child died without a word."""
    ours, theirs = multiprocessing.Pipe()
    os.set_blocking(ours.fileno(), False)
    proc = multiprocessing.get_context("spawn").Process(target=target, args=(ToParent(theirs), *args), daemon=True)
    deadline = time.monotonic() + timeout_seconds
    proc.start()
    theirs.close()  # the child has its own copy, so the line ends when the child does
    try:
        try:
            for kind, text in _events(ours, proc.is_alive, deadline, what):
                if kind == "done":
                    return text
                if kind == "error":
                    raise RuntimeError(text)
                answer = on_event(kind, text)
                if kind == "ask":
                    _answer(ours, answer or "", deadline)
        except ConnectionError:  # it ended with something unread on the line
            pass
        except TimeoutError:
            raise TimeoutError(f"the {what} ran over its time limit of {timeout_seconds / 60:.0f} minutes "
                               "and was stopped") from None
        proc.join(timeout=5)
        code = proc.exitcode
        hint = " (killed, probably out of memory)" if code is not None and code < 0 else ""
        raise RuntimeError(f"the {what} process ended with exit code {code}{hint}")
    finally:
        if proc.is_alive():
            proc.kill()
        proc.join(timeout=10)
        ours.close()


def subprocess_runner(settings: Settings, *, ingest: str | None = None, minutes: float | None = None
                      ) -> Callable[[Path, RunWriter], object]:
    """The pipeline in a child process, for JOB_TIMEOUT_MINUTES or less. With ingest (an IngestResult as text) the package was
    read before: this child has the keys, and does not open a PDF."""
    def run(package_dir: Path, writer: RunWriter) -> object:
        def on_event(kind: str, text: str) -> None:
            if kind == "stage" and writer.on_write is not None:
                writer.on_write(text)
        run_in_child(_child, (str(package_dir), writer.run_id, str(writer.root), settings, ingest), on_event,
                     60.0 * (settings.job_timeout_minutes if minutes is None else minutes), "package job")
        return None
    return run


def _outputs_child(events: Any, run_dir: str, decisions: dict[str, ReviewDecision]) -> None:
    from spec_review.outputs.bundle import publish_outputs
    from spec_review.review.run_view import load_run
    try:
        path = Path(run_dir)
        events.put(("done", publish_outputs(load_run(path, decisions), path / "outputs").model_dump_json()))
    except BaseException as exc:  # noqa: BLE001 - the parent reports it
        log.exception("outputs child for %s failed", run_dir)
        events.put(("error", f"{type(exc).__name__}: {exc}"))


def build_outputs_in_child(run_dir: Path, decisions: dict[str, ReviewDecision], timeout_seconds: float) -> OutputsResult:
    """The run's outputs, built in a child process so PyMuPDF's GIL hold does not freeze the API's other requests."""
    text = run_in_child(_outputs_child, (str(run_dir), decisions), lambda kind, text: None, timeout_seconds,
                        "outputs build")
    return OutputsResult.model_validate_json(text)
