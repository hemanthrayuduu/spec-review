"""A stranger's package is read in one process and judged in another (security review, 2026-12-25).

The process that opens the PDFs has no keys (spec_review/api/confine.py). What it finds goes on as text, and the process with
the keys never opens a PDF. A scanned page needs Document Intelligence, which has a key too, so the reading process hands the
page to the engine and gets its text back.
"""

import base64
import json
import logging
from collections.abc import Callable
from pathlib import Path
from time import monotonic

from spec_review.api.job_child import subprocess_runner
from spec_review.api.jobs import Runner
from spec_review.api.spend import run_limit
from spec_review.config import Settings
from spec_review.ingest import ingest_package
from spec_review.ingest.azure_docintel import DocIntelError, PageReader, docintel_from_settings
from spec_review.ingest.pdf_local import find_tessdata
from spec_review.models import BBox, IngestResult
from spec_review.pipeline import run_package
from spec_review.public.work import READING, run_work
from spec_review.runs import RunWriter

MOST_PAGE_BYTES = 4_000_000  # the free tier of Document Intelligence takes no larger file
OCR_SECONDS = 300.0  # for the scanned pages of one package together. A page takes a few seconds
log = logging.getLogger("spec_review.public")


class _AskTheEngine:
    """The reading process's side of TextDesk."""

    def __init__(self, ask: Callable[[str], str]) -> None:
        self._ask = ask

    def read_page(self, pdf_bytes: bytes) -> list[tuple[str, BBox]]:
        if len(pdf_bytes) > MOST_PAGE_BYTES:
            raise DocIntelError(f"the page is over {MOST_PAGE_BYTES / 1e6:.0f} MB")
        answer = json.loads(self._ask(base64.b64encode(pdf_bytes).decode()))
        if "problem" in answer:
            raise DocIntelError(answer["problem"])
        return [(text, (x0, y0, x1, y1)) for text, (x0, y0, x1, y1) in answer["lines"]]


class TextDesk:
    """Where the engine answers for the scanned pages of one package. It passes a page on as bytes and never opens it."""

    def __init__(self, service: PageReader) -> None:
        self._service = service
        self._until = monotonic() + OCR_SECONDS

    def answer(self, page: str) -> str:
        """{"lines": ...} or {"problem": ...}: a page that cannot be read is reported, and the review goes on."""
        try:
            data = base64.b64decode(page, validate=True)
            if not 0 < len(data) <= MOST_PAGE_BYTES:
                raise DocIntelError("the page is empty or too big")
            if monotonic() >= self._until:
                raise DocIntelError("the scanned pages of this package took too long")
            return json.dumps({"lines": self._service.read_page(data)})
        except Exception as exc:  # noqa: BLE001 - one page never stops the review
            log.warning("a scanned page was not read: %s", exc)
            return json.dumps({"problem": str(exc) or type(exc).__name__})


def read_package(folder: str, tessdata: str, ask: Callable[[str], str] | None = None) -> str:
    """The package's text as an IngestResult. For run_work, which gives it ask when the engine answers for scanned pages."""
    return ingest_package(Path(folder), tessdata=Path(tessdata) if tessdata else None, cache_dir=None,
                          docintel=_AskTheEngine(ask) if ask else None).model_dump_json()


def two_step_runner(settings: Settings, service: PageReader | None = None) -> Runner:
    """The pipeline for a package from a stranger. It stops paying at what the spend caps leave when it starts."""
    service = service or docintel_from_settings(settings)

    def run(package_dir: Path, writer: RunWriter) -> object:
        limited = settings.model_copy(update={"llm_run_limit_usd": run_limit(package_dir, settings)})
        started = monotonic()
        text = run_work(settings, read_package, str(package_dir), str(find_tessdata(settings.tessdata_prefix) or ""),
                        allowed=READING, reads=[package_dir], answer=TextDesk(service).answer if service else None)
        found = IngestResult.model_validate_json(text)
        if not settings.job_in_subprocess:
            return run_package(package_dir, writer, limited, ingest=found)
        left = settings.job_timeout_minutes - (monotonic() - started) / 60
        return subprocess_runner(limited, ingest=text, minutes=left)(package_dir, writer)
    return run
