"""A stranger's package is read in one process and judged in another (security review, 2026-12-25, finding 6).

A PDF parser can have a bug that nobody knows yet, and a file that uses it gets whatever its process has. So the process
that opens the PDFs has no keys, and the one with the keys never opens a PDF.
"""

import json
import pickle
from pathlib import Path
from typing import Any

import pdfplumber
import pymupdf
import pytest

from pdf_fixtures import make_pdf, make_scanned_pdf
from public_fixtures import engine_settings
from spec_review.api import job_child
from spec_review.api.spend import SpendRefused
from spec_review.models import BBox, IngestResult
from spec_review.pipeline import run_package
from spec_review.public import reader, work
from spec_review.public.reader import TextDesk, read_package, two_step_runner
from spec_review.runs import RunWriter

SPECS = ["<p>SECTION 46 61 00</p><p>MEMBRANE FILTRATION</p><p>PART 2 PRODUCTS</p><p>2.01 MEMBRANES</p>"
         "<p>A. Membranes shall carry a warranty of 7 years.</p>"]
SCANNED = "Effluent total phosphorus shall not exceed 0.1 mg/L."


class Service:
    """Document Intelligence, as the engine's own process sees it."""

    def __init__(self, problem: Exception | None = None) -> None:
        self.pages: list[bytes] = []
        self.problem = problem

    def read_page(self, pdf_bytes: bytes) -> list[tuple[str, BBox]]:
        self.pages.append(pdf_bytes)
        if self.problem is not None:
            raise self.problem
        return [(SCANNED, (72.0, 144.0, 288.0, 162.0))]


def package(tmp_path: Path, scanned: int = 0) -> Path:
    folder = tmp_path / "package"
    folder.mkdir()
    make_pdf(folder / "specs.pdf", SPECS)
    for n in range(scanned):
        make_scanned_pdf(folder / f"scan{n}.pdf", SCANNED, dpi=60)
    return folder


def nobody(text: str) -> str:
    raise AssertionError("no page needs the service")


def read(run_dir: Path) -> IngestResult:
    return IngestResult.model_validate_json((run_dir / "ingest.json").read_text())


def test_the_process_with_the_keys_never_opens_a_pdf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    found = read_package(str(package(tmp_path)), "", nobody)

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a PDF was opened by the process that has the keys")

    monkeypatch.setattr(pymupdf, "open", refuse)
    monkeypatch.setattr(pymupdf, "Document", refuse)
    monkeypatch.setattr(pdfplumber, "open", refuse)
    # With PROVIDER_OCR=azure and no key, setting up the service here would stop the run.
    settings, writer = engine_settings(tmp_path, provider_ocr="azure"), RunWriter("r1", root=tmp_path / "runs")
    out = run_package(tmp_path / "package", writer, settings, ingest=IngestResult.model_validate_json(found))
    assert ["warranty of 7 years" in c.sentence for c in out.candidates.candidates] == [True] and out.read.ingest.package_id == "package"
    assert read(writer.run_dir).blocks == out.read.ingest.blocks  # kept with the run, like any other


def test_only_the_process_that_judges_gets_the_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = engine_settings(tmp_path, job_in_subprocess=True, azure_openai_key="made-up-key", azure_docintel_key="made-up-key",
                               azure_search_key="made-up-key")
    given: dict[str, bytes] = {}
    real = job_child.run_in_child

    def watched(target: Any, args: tuple[Any, ...], on_event: Any, seconds: float, what: str) -> str:
        given[what] = pickle.dumps(args)
        return real(target, args, on_event, seconds, what)

    monkeypatch.setattr(job_child, "run_in_child", watched)
    monkeypatch.setattr(work, "run_in_child", watched)
    writer = RunWriter("r1", root=settings.runs_dir)
    two_step_runner(settings)(package(tmp_path), writer)
    assert {what: b"made-up-key" in args for what, args in given.items()} == {"read package": False, "package job": True}
    assert (writer.run_dir / "match.json").is_file()


def test_the_reader_is_given_the_package_and_no_other_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    given: dict[str, Any] = {}

    def watched(settings: Any, does: Any, *args: Any, **kwargs: Any) -> str:
        given.update(kwargs)
        return str(does(*args))

    monkeypatch.setattr(reader, "run_work", watched)
    folder = package(tmp_path)
    two_step_runner(engine_settings(tmp_path))(folder, RunWriter("r1", root=tmp_path / "runs"))
    assert [str(p) for p in given["reads"]] == [str(folder)] and not given.get("writes")


def test_a_scanned_page_gets_its_text_from_the_engine(tmp_path: Path) -> None:
    """The reading process has no key for the service, so it hands the page over and waits for its text."""
    settings, service = engine_settings(tmp_path, job_in_subprocess=True), Service()
    writer = RunWriter("r1", root=settings.runs_dir)
    two_step_runner(settings, service)(package(tmp_path, scanned=1), writer)
    ingest = read(writer.run_dir)
    assert {p.doc_id: p.status for p in ingest.pages} == {"specs": "text", "scan0": "ocr"}
    assert [b.text for b in ingest.blocks if b.doc_id == "scan0"] == [SCANNED]
    assert len(service.pages) == 1 and service.pages[0].startswith(b"%PDF")


@pytest.mark.parametrize("why", ["the service fails", "the page is too big", "the time is up"])
def test_a_page_the_service_does_not_read_is_reported_and_the_review_goes_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                             why: str) -> None:
    settings, service = engine_settings(tmp_path), Service(RuntimeError("busy") if why == "the service fails" else None)
    if why == "the page is too big":
        monkeypatch.setattr(reader, "MOST_PAGE_BYTES", 1000)
    if why == "the time is up":
        monkeypatch.setattr(reader, "OCR_SECONDS", 0.0)
    writer = RunWriter("r1", root=settings.runs_dir)
    two_step_runner(settings, service)(package(tmp_path, scanned=2), writer)
    assert {p.doc_id: p.status for p in read(writer.run_dir).pages} == {"specs": "text", "scan0": "needs_ocr", "scan1": "needs_ocr"}
    assert len(service.pages) == (2 if why == "the service fails" else 0)
    assert json.loads((writer.run_dir / "coverage.json").read_text())["needs_ocr_pages"] == ["scan0:1", "scan1:1"]


def test_the_engine_never_opens_what_the_reader_hands_over(monkeypatch: pytest.MonkeyPatch) -> None:
    """It passes the bytes on. Whatever a reader that was taken over sends, the answer is a problem and not a crash."""
    monkeypatch.setattr(pymupdf, "open", lambda *a, **k: pytest.fail("opened by the engine"))
    service = Service()
    desk = TextDesk(service)
    assert json.loads(desk.answer("JVBERi0="))["lines"] and service.pages == [b"%PDF-"]
    for nonsense in ("not base64!", "", "A" * 6_000_000):
        assert "problem" in json.loads(desk.answer(nonsense))
    assert len(service.pages) == 1


def test_a_review_has_one_time_limit_for_both_processes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """30 minutes each would hold the only worker for an hour."""
    settings = engine_settings(tmp_path, job_in_subprocess=True, job_timeout_minutes=30)
    limits: dict[str, float] = {}
    clock = [1000.0]

    def timed(target: Any, args: Any, on_event: Any, seconds: float, what: str) -> str:
        limits[what] = seconds
        clock[0] += 400  # each takes this long
        return IngestResult(package_id="package").model_dump_json()

    monkeypatch.setattr(reader, "monotonic", lambda: clock[0])
    monkeypatch.setattr(job_child, "run_in_child", timed)
    monkeypatch.setattr(work, "run_in_child", timed)
    two_step_runner(settings)(package(tmp_path), RunWriter("r1", root=settings.runs_dir))
    assert limits == {"read package": 600.0, "package job": 1400.0}


def test_nothing_is_read_when_the_money_is_used_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def used_up(*args: Any) -> float:
        raise SpendRefused(429, "used up")

    monkeypatch.setattr(reader, "run_limit", used_up)
    monkeypatch.setattr(reader, "read_package", lambda *a: pytest.fail("read for nothing"))
    with pytest.raises(SpendRefused):
        two_step_runner(engine_settings(tmp_path))(package(tmp_path), RunWriter("r1", root=tmp_path / "runs"))


def test_the_run_stops_paying_at_what_the_caps_leave(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[float] = []
    monkeypatch.setattr(reader, "run_limit", lambda folder, settings: 1.25)
    monkeypatch.setattr(reader, "run_package", lambda folder, writer, settings, **k: seen.append(settings.llm_run_limit_usd))
    two_step_runner(engine_settings(tmp_path))(package(tmp_path), RunWriter("r1", root=tmp_path / "runs"))
    assert seen == [1.25]
