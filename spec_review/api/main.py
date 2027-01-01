"""The API service (spec 5, layer 2): runs packages as background jobs and serves results to the review app.

It owns the run folders, the review database, and the uploads, so the app needs nothing but HTTP.
Start it with `uv run specreview serve`.
"""

import json
import logging
import re
import shutil
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import uuid4

import pymupdf
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

from spec_review.api.jobs import JOB_FILE, Job, JobManager, Runner, degraded_reason
from spec_review.api.job_child import build_outputs_in_child, check_page_cap, subprocess_runner
from spec_review.api.keepawake import KeepAwake
from spec_review.api.spend import SpendRefused, check_spend, paid_provider, replay_key, run_limit
from spec_review.api.uploads import safe_name, slug, unique_path
from spec_review.config import SOURCES_FILE, Settings, get_settings
from spec_review.ingest import find_pdf
from spec_review.models import BidPart, CoverageReport, RejectedRecord, ReviewDecision
from spec_review.outputs.addendum_diff import after_placeholder, diff_entries
from spec_review.outputs.bundle import OutputsResult, publish_outputs
from spec_review.pipeline import PIPELINE_STAGES, run_package
from spec_review import render
from spec_review.eval.golden import load_golden
from spec_review.eval.match import match_requirements
from spec_review.eval.metrics import status_report
from spec_review.review.citations import SourceLinks, evidence_url, source_links
from spec_review.review.groups import AREA, GROUPS, flags_in, group_of, section_product_lines
from spec_review.review.run_view import CANDIDATE_PREFIX, Item, OpenCandidate, RunView, load_run, status_label
from spec_review.review.store import ExceptionContext, ReviewStore
from spec_review.runs import RunWriter, new_run_id

PAGE_DPI = 110
log = logging.getLogger(__name__)
_RUN_ID = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$")  # no leading dot: ".", ".." and hidden folders are not runs


class SampleRequest(BaseModel):
    package: str


RunStatus = Literal["done", "running", "failed", "interrupted", "incomplete", "damaged"]


class RunSummary(BaseModel):
    run_id: str
    package_id: str
    created: datetime
    requirements: int
    matched: bool
    unreviewed: int
    status: RunStatus = "done"
    error: str | None = None
    open_candidates: int = 0  # needs_engineer candidates not yet decided; they are not in `requirements`
    degraded: bool = False  # extraction groups failed
    degraded_reason: str | None = None


class EvidenceOut(BaseModel):
    evidence_id: str
    ref: str
    page: int | None
    text: str
    origin: str
    basis: str | None
    url: str | None = None  # the public source at the cited page; None for fictional documents
    page_view: bool = False  # the cited page of a document we hold (public or the synthetic data sheet) can be shown


class TextAt(BaseModel):
    text: str
    doc_id: str
    page: int


class AddendumItem(BaseModel):
    req_id: str
    source_text: str
    status_label: str


class AddendumOut(BaseModel):
    change_id: str
    addendum_id: str
    action: str
    target_section: str | None
    target_paragraph: str | None
    doc_id: str
    page: int
    source_text: str
    new_text: str | None
    applied: bool
    note: str
    before: list[TextAt]
    after: list[TextAt]
    after_placeholder: str  # what After says when no new text was found
    items: list[AddendumItem]


class ItemOut(BaseModel):
    req_id: str
    doc_id: str
    page: int
    section_number: str | None
    paragraph_path: str
    category: str
    mandatory: bool
    source_text: str
    parameter: str | None
    operator: str | None
    value: str | None
    unit: str | None
    ai_status: str | None
    ai_reason: str | None
    evidence: list[EvidenceOut]
    final_status: str | None
    status_label: str
    reviewed: bool
    reviewer: str | None
    code: str
    note: str
    uses_synthetic: bool
    from_addendum: str | None
    group: str
    area: str
    product_line: str | None
    red_flags: list[str]
    part: BidPart | None = None  # None: this review has no parts, so there is one list


class AnswerKeyItem(BaseModel):
    expected: str
    agrees: bool
    trap: int | None


class AnswerKey(BaseModel):
    """How the run's AI statuses compare with the package's dev labels, paired as the scorecard pairs them."""
    available: bool
    package_id: str | None
    labeled: int = 0
    matched: int = 0
    correct: int = 0
    accuracy_matched: float | None = None
    accuracy_all: float | None = None
    recall: float | None = None
    precision: float | None = None
    missing: int = 0  # labeled requirements this run never extracted
    items: dict[str, AnswerKeyItem] = {}


class CandidateOut(BaseModel):
    """A candidate sentence extraction left for an engineer. req_id is the key a decision is posted under."""
    candidate_id: str
    req_id: str
    reason: str
    cited: bool
    doc_id: str | None
    page: int | None
    paragraph_path: str | None
    text: str | None
    where: str  # "doc p.N, paragraph X", or the no-citation note
    final_status: str
    reviewed: bool
    reviewer: str | None
    note: str


class DismissedOut(BaseModel):
    candidate_id: str
    reason: str
    doc_id: str
    page: int
    paragraph_path: str
    text: str


class CandidatesOut(BaseModel):
    open: list[CandidateOut]
    decided: list[CandidateOut]
    dismissed_shall: list[DismissedOut]
    candidates_known: bool  # False: candidates.json is missing, so dismissed sentences could not be checked


class RunHealth(BaseModel):
    """What a reviewer needs to know about how complete the run is."""
    match_state: str
    match_notes: list[str]
    partial_rejects: list[RejectedRecord]
    coverage: CoverageReport | None
    groups_failed: int
    open_candidates: int
    degraded: bool
    degraded_reason: str | None
    draft_banner: str | None
    maybe_ours: list[str]  # water equipment filed under Other sections, "46 71 13 Gravity Thickener Equipment"


class GroupOut(BaseModel):
    group: str
    area: str
    categories: list[str]


def _item_out(it: Item, lines: dict[tuple[str, str | None], str | None], links: SourceLinks,
              held: set[str]) -> ItemOut:
    r, res, d = it.req, it.result, it.decision
    group = group_of(r.category)
    return ItemOut(req_id=r.req_id, doc_id=r.doc_id, page=r.page, section_number=r.section_number,
                   paragraph_path=r.paragraph_path, category=r.category, mandatory=r.mandatory,
                   source_text=r.source_text, parameter=r.parameter, operator=r.operator, value=r.value, unit=r.unit,
                   ai_status=res.status if res else None,
                   ai_reason=res.reason if res else None,
                   evidence=[EvidenceOut(evidence_id=e.evidence_id, ref=e.ref, page=e.page, text=e.text,
                                         origin=e.origin, basis=e.basis, url=evidence_url(e.ref, e.page, links),
                                         page_view=e.ref in held and e.page is not None)
                             for e in it.evidence],
                   final_status=it.final_status, status_label=status_label(it), reviewed=it.reviewed,
                   reviewer=d.reviewer if d else None, code=it.code, note=d.note if d else "",
                   uses_synthetic=bool(res and res.uses_synthetic), from_addendum=r.from_addendum,
                   group=group, area=AREA[group], product_line=lines.get((r.doc_id, r.section_number)),
                   red_flags=list(flags_in(r.source_text)), part=it.part)


def _candidate_out(c: OpenCandidate) -> CandidateOut:
    d = c.decision
    return CandidateOut(candidate_id=c.candidate_id, req_id=c.key, reason=c.reason, cited=c.cited, doc_id=c.doc_id,
                        page=c.page, paragraph_path=c.paragraph_path, text=c.text, where=c.where,
                        final_status=c.final_status, reviewed=d is not None, reviewer=d.reviewer if d else None,
                        note=d.note if d else "")


# Page search with ligatures expanded: a PDF may store "fi" as one glyph, so "Clarifier" would not be found.
SEARCH_FLAGS = pymupdf.TEXT_DEHYPHENATE | pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_MEDIABOX_CLIP
# Only ligatures are expanded in a quote; other symbols (m³, µm, ™) stay as the page has them.
LIGATURES = str.maketrans({"\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl",
                           "\ufb05": "st", "\ufb06": "st"})


def cited_quote(text: str) -> str:
    """The words to find on the cited page: a capability row's quoted words, or the start of a page chunk."""
    found = re.search(r'"([^"]+)"\s*$', text)
    quote = found.group(1).strip() if found else text[:80].strip()
    return quote.translate(LIGATURES)  # "inﬂuent" as stored becomes "influent", as the search reads it


def zoom_band(page: Any, hits: list[Any], margin: float = 90.0) -> Any:
    """The part of the page to show enlarged: the text's width, from a little above to a little below the hits."""
    blocks = [pymupdf.Rect(b[:4]) for b in page.get_text("blocks")]
    left = min((b.x0 for b in blocks), default=page.rect.x0) - 18
    right = max((b.x1 for b in blocks), default=page.rect.x1) + 18
    top = min(h.y0 for h in hits) - margin
    bottom = max(h.y1 for h in hits) + margin
    return pymupdf.Rect(max(left, page.rect.x0), max(top, page.rect.y0), min(right, page.rect.x1),
                        min(bottom, page.rect.y1))


def held_pdfs(root: Path) -> dict[str, Path]:
    """Source id to the PDF held for it under raw/knowledge/<id>/. Web pages saved as text have none."""
    held: dict[str, Path] = {}
    for folder in sorted(root.iterdir()) if root.is_dir() else []:
        pdf = next((f for f in sorted(folder.iterdir()) if f.suffix.lower() == ".pdf"), None) if folder.is_dir() else None
        if pdf is not None:
            held[folder.name] = pdf
    return held


def run_status(run_dir: Path, job_running: bool) -> tuple[RunStatus, str | None]:
    """done, running, failed, interrupted (still marked running, but no job here: the API stopped), or incomplete
    (no job record, as for CLI runs, and no requirements.xlsx, the pipeline's last file)."""
    job_file = run_dir / JOB_FILE
    record = json.loads(job_file.read_text()) if job_file.is_file() else {}
    recorded = record.get("status")
    status: RunStatus
    if recorded in ("done", "failed"):
        status = recorded
    elif recorded == "running":
        status = "running" if job_running else "interrupted"
    else:  # no record, or one this code did not write
        status = "done" if (run_dir / "requirements.xlsx").is_file() else "incomplete"
    return status, record.get("error")


def _damaged(folder: Path, exc: Exception) -> RunSummary:
    """A run folder whose files cannot be read still shows in the list, marked damaged, so it does not vanish."""
    try:
        created = datetime.fromtimestamp(folder.stat().st_mtime, UTC)
    except OSError:
        created = datetime.fromtimestamp(0, UTC)
    return RunSummary(run_id=folder.name, package_id="(unreadable)", created=created, requirements=0, matched=False,
                      unreviewed=0, status="damaged", error=f"{type(exc).__name__}: {exc}")


def package_runner(settings: Settings) -> Runner:
    """The pipeline as the API runs it: in a child process with a page cap and a time limit (JOB_IN_SUBPROCESS=false
    runs it in a thread of the API, with the page cap only). It stops paying at what the spend caps leave when the job
    starts. Ingest results go to INGEST_CACHE_DIR, on the file share when hosted."""
    def run(package_dir: Path, writer: RunWriter) -> object:
        limited = settings.model_copy(update={"llm_run_limit_usd": run_limit(package_dir, settings)})
        if settings.job_in_subprocess:
            return subprocess_runner(limited)(package_dir, writer)
        check_page_cap(package_dir, settings.max_package_pages)
        return run_package(package_dir, writer, limited, cache_dir=settings.ingest_cache_dir)
    return run


def create_app(settings: Settings | None = None, *, runner: Runner | None = None) -> FastAPI:
    """The app; `specreview serve` runs it with uvicorn's factory mode, so importing this module has no side effects."""
    settings = settings or get_settings()
    keepawake = KeepAwake(settings.keepalive_url, settings.keepalive_seconds) if settings.keepalive_url.strip() else None
    jobs = JobManager(settings.runs_dir, runner or package_runner(settings), keepawake=keepawake)
    store = ReviewStore(settings.review_db, settings.knowledge_dir / "review_exceptions.csv")
    app = FastAPI(title="Spec Review Copilot API", version="0.3")

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception) -> JSONResponse:
        """A JSON body with a request id, and the traceback in the log under the same id, not a plain-text 500."""
        request_id = uuid4().hex[:8]
        log.error("unhandled error %s on %s %s", request_id, request.method, request.url.path,
                  exc_info=(type(exc), exc, exc.__traceback__))
        return JSONResponse(status_code=500, content={
            "detail": f"Internal error ({type(exc).__name__}). Quote request id {request_id} when reporting it.",
            "request_id": request_id})

    try:
        links = source_links(SOURCES_FILE)
    except (OSError, ValueError) as exc:  # no source list: evidence shows without links
        log.warning("no source links: %s: %s", type(exc).__name__, exc)
        links = {}

    output_locks: dict[str, threading.Lock] = {}
    render_lock = threading.Lock()  # one PyMuPDF page render at a time: each holds the GIL and a pixmap's memory
    knowledge_pdfs = held_pdfs(settings.raw_dir / "knowledge")

    submit_lock = threading.Lock()

    def start_job(package_dir: Path, move_to: Path | None = None) -> Job:
        """Submit the package, or refuse it (HTTPException) when it would pass a spend cap. The check and the submit
        are one step, so two uploads at once cannot both fit under the same cap. An upload leaves its staging folder
        for move_to once it is accepted."""
        key = replay_key(package_dir, settings) if paid_provider(settings) else ""
        with submit_lock:
            try:
                estimate = check_spend(package_dir, settings, jobs.in_flight_estimates(), key)
            except SpendRefused as refused:
                raise HTTPException(refused.status, refused.message) from None
            return jobs.submit(package_dir.rename(move_to) if move_to else package_dir, estimate, key)

    def run_dir(run_id: str) -> Path:
        path = settings.runs_dir / run_id
        if (not _RUN_ID.match(run_id) or not path.is_dir() or path.is_symlink()
                or path.resolve().parent != settings.runs_dir.resolve()):
            raise HTTPException(404, f"no run {run_id}")
        return path

    def view(run_id: str) -> RunView:
        path = run_dir(run_id)
        if not (path / "extract.json").is_file():
            raise HTTPException(409, f"run {run_id} has no requirements yet")
        try:
            return load_run(path, store.latest(run_id))
        except (OSError, ValueError) as exc:  # a truncated or corrupt stage file: say so instead of a 500
            log.warning("run %s is damaged: %s: %s", run_id, type(exc).__name__, exc)
            raise HTTPException(422, f"run {run_id} is damaged: a stage file cannot be read") from exc

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/jobs/upload")
    def upload(files: Annotated[list[UploadFile], File()], package_name: Annotated[str, Form()]) -> Job:
        limit = settings.max_upload_mb * 1_000_000
        for f in files:
            if not (f.filename or "").lower().endswith(".pdf"):
                raise HTTPException(400, f"only PDF files are accepted, not {f.filename!r}")
        if sum(f.size or 0 for f in files) > limit:  # the size the server saw: refuse before any file is written
            raise HTTPException(413, f"the upload is over {settings.max_upload_mb} MB")
        settings.uploads_dir.mkdir(parents=True, exist_ok=True)
        unique = uuid4().hex[:8]
        staging = settings.uploads_dir / f".incoming-{unique}"  # renamed on success; removed on any failure
        staging.mkdir()
        try:
            total = 0
            for f in files:
                with unique_path(staging, safe_name(f.filename or "file.pdf")).open("wb") as out:
                    while chunk := f.file.read(1_000_000):
                        total += len(chunk)
                        if total > limit:
                            raise HTTPException(413, f"the upload is over {settings.max_upload_mb} MB")
                        out.write(chunk)
            return start_job(staging, settings.uploads_dir / f"{slug(package_name)[:40]}-{new_run_id()}-{unique}")
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    @app.post("/jobs/sample")
    def sample(req: SampleRequest) -> Job:
        root = (settings.raw_dir / "dev").resolve()
        path = (root / req.package).resolve()
        if root not in path.parents or not path.is_dir():
            raise HTTPException(400, f"{req.package!r} is not a sample package under data/raw/dev")
        return start_job(path)

    @app.get("/jobs/{job_id}")
    def job(job_id: str) -> Job:
        if (found := jobs.get(job_id)) is None:
            raise HTTPException(404, f"no job {job_id}")
        return found

    @app.get("/runs")
    def runs() -> list[RunSummary]:
        out = []
        for path in settings.runs_dir.glob("*/run.json") if settings.runs_dir.is_dir() else []:
            if path.parent.is_symlink():
                continue
            try:
                info = json.loads(path.read_text())
                extract = path.parent / "extract.json"
                parsed = json.loads(extract.read_text()) if extract.is_file() else {}
                n = len(parsed.get("requirements", []))
                latest = store.latest(info["run_id"])
                open_n = sum(d.get("outcome") == "needs_engineer"
                             and getattr(latest.get(CANDIDATE_PREFIX + d["candidate_id"]), "final_status",
                                         "needs_engineer") == "needs_engineer"
                             for d in parsed.get("dispositions", []))
                reason = degraded_reason(path.parent)
                match = path.parent / "match.json"
                matched = match.is_file() and not json.loads(match.read_text()).get("skipped", False)
                status, error = run_status(path.parent, jobs.running(info["run_id"]))
                out.append(RunSummary(run_id=info["run_id"], package_id=info["package_id"], created=info["created"],
                                      requirements=n, matched=matched,
                                      unreviewed=max(0, n - sum(not k.startswith(CANDIDATE_PREFIX) for k in latest)),
                                      status=status, error=error, open_candidates=open_n,
                                      degraded=reason is not None, degraded_reason=reason))
            except (OSError, ValueError, KeyError, TypeError) as e:  # one broken folder never empties the list
                log.warning("damaged run folder %s: %s: %s", path.parent.name, type(e).__name__, e)
                out.append(_damaged(path.parent, e))
        return sorted(out, key=lambda r: r.created, reverse=True)

    @app.get("/runs/{run_id}/stage/{stage}")
    def stage(run_id: str, stage: str) -> JSONResponse:
        path = run_dir(run_id) / f"{stage}.json"
        if stage not in PIPELINE_STAGES or not path.is_file():
            raise HTTPException(404, f"no {stage} for run {run_id}")
        return JSONResponse(json.loads(path.read_text()))

    @app.get("/runs/{run_id}/evidence/{evidence_id}/page.png")
    def evidence_png(run_id: str, evidence_id: str, zoom: bool = False) -> Response:
        e = view(run_id).evidence.get(evidence_id)
        pdf = knowledge_pdfs.get(e.ref) if e is not None else None
        if e is None or pdf is None or e.page is None:
            raise HTTPException(404, f"no cited page held for evidence {evidence_id}")
        with render_lock, pymupdf.open(pdf) as doc:
            if not 1 <= e.page <= len(doc):
                raise HTTPException(404, f"{e.ref} has {len(doc)} pages")
            pg = doc[e.page - 1]
            quote = cited_quote(e.text)
            hits: list[Any] = next((h for q in (quote, quote[:60], quote[:30])
                                    if q and (h := pg.search_for(q, flags=SEARCH_FLAGS))), [])
            for rect in hits:
                pg.draw_rect(rect + (-3, -3, 3, 3), color=(0.85, 0, 0), width=2)
            if zoom and hits:  # a band around the boxed line, at twice the resolution, to read at full width
                band = zoom_band(pg, hits)
                dpi = render.dpi_within_budget(band.width, band.height, PAGE_DPI * 2)
                png = pg.get_pixmap(dpi=dpi, clip=band).tobytes("png")
            else:
                png = pg.get_pixmap(dpi=render.dpi_within_budget(pg.rect.width, pg.rect.height, PAGE_DPI)).tobytes("png")
        return Response(png, media_type="image/png")

    @app.get("/runs/{run_id}/answer_key")
    def answer_key(run_id: str) -> AnswerKey:
        run = view(run_id)
        package = run.info.package_id if run.info else run.brief.package_id
        path = settings.golden_dir / "dev" / f"{package}.json"  # dev labels only: test labels stay with eval
        if run.match is None or run.match.skipped or not path.is_file():
            return AnswerKey(available=False, package_id=package)
        golden = load_golden(path)
        reqs = [i.req for i in run.items]
        paired = match_requirements(golden.requirements, reqs)
        status = status_report(golden, paired, reqs, run.match)
        results = {r.req_id: r for r in run.match.results}
        items: dict[str, AnswerKeyItem] = {}
        for gi, pi, _ in paired.pairs:
            g, req_id = golden.requirements[gi], reqs[pi].req_id
            if g.expected_status is not None:
                got = results.get(req_id)
                items[req_id] = AnswerKeyItem(expected=g.expected_status, trap=g.trap,
                                              agrees=got is not None and got.status == g.expected_status)
        return AnswerKey(available=True, package_id=package, labeled=status.labeled, matched=status.matched,
                         correct=status.correct, accuracy_matched=status.accuracy_matched,
                         accuracy_all=status.accuracy_all, recall=round(paired.recall, 4),
                         precision=round(paired.precision, 4), missing=status.labeled - len(items), items=items)

    @app.get("/groups")
    def groups() -> list[GroupOut]:
        return [GroupOut(group=g, area=AREA[g], categories=list(cats)) for g, cats in GROUPS.items()]

    @app.get("/runs/{run_id}/items")
    def items(run_id: str) -> list[ItemOut]:
        run = view(run_id)
        lines = section_product_lines(run.brief)
        return [_item_out(i, lines, links, set(knowledge_pdfs)) for i in run.items]

    @app.get("/runs/{run_id}/candidates")
    def candidates(run_id: str) -> CandidatesOut:
        run = view(run_id)
        return CandidatesOut(open=[_candidate_out(c) for c in run.open_candidates],
                             decided=[_candidate_out(c) for c in run.decided_candidates],
                             dismissed_shall=[DismissedOut(candidate_id=d.candidate_id, reason=d.reason,
                                                           doc_id=d.doc_id, page=d.page,
                                                           paragraph_path=d.paragraph_path, text=d.text)
                                              for d in run.dismissed_shall],
                             candidates_known=run.candidates_known)

    @app.get("/runs/{run_id}/health")
    def health_of(run_id: str) -> RunHealth:
        run = view(run_id)
        reason = degraded_reason(run_dir(run_id))
        return RunHealth(match_state=run.match_state, match_notes=run.match_notes,
                         partial_rejects=run.partial_rejects, coverage=run.coverage, groups_failed=run.groups_failed,
                         open_candidates=len(run.open_candidates), degraded=reason is not None,
                         degraded_reason=reason, draft_banner=run.draft_banner, maybe_ours=run.maybe_ours)

    @app.get("/runs/{run_id}/addenda")
    def addenda(run_id: str) -> list[AddendumOut]:
        out = []
        for e in diff_entries(view(run_id)):
            c = e.change
            out.append(AddendumOut(
                change_id=c.change_id, addendum_id=c.addendum_id, action=c.action, target_section=c.target_section,
                target_paragraph=c.target_paragraph, doc_id=c.doc_id, page=c.page, source_text=c.source_text,
                new_text=c.new_text, applied=c.applied, note=c.note,
                before=[TextAt(text=b.text, doc_id=b.doc_id, page=b.page) for b in e.before],
                after=[TextAt(text=b.text, doc_id=b.doc_id, page=b.page) for b in e.after],
                after_placeholder=after_placeholder(c.action),
                items=[AddendumItem(req_id=i.req.req_id, source_text=i.req.source_text, status_label=status_label(i))
                       for i in e.items]))
        return out

    @app.get("/runs/{run_id}/page/{doc_id:path}/{page}.png")
    def page_png(run_id: str, doc_id: str, page: int, req_id: str | None = None) -> Response:
        v = view(run_id)
        known = {i.req.doc_id for i in v.items} | {c.doc_id for c in v.addenda} | {b.doc_id for s in v.sections
                                                                                  for b in s.blocks}
        if doc_id not in known or v.info is None:
            raise HTTPException(404, f"no document {doc_id} in run {run_id}")
        pdf = find_pdf(Path(v.info.package_dir), doc_id)
        if pdf is None:
            raise HTTPException(404, f"no PDF for {doc_id} in the package folder")
        with render_lock, pymupdf.open(pdf) as doc:
            if not 1 <= page <= len(doc):
                raise HTTPException(404, f"{doc_id} has {len(doc)} pages")
            pg = doc[page - 1]
            if req_id is not None:
                req = next((i.req for i in v.items if i.req.req_id == req_id), None)
                if req is not None and req.bbox is not None and req.doc_id == doc_id and req.page == page:
                    pg.draw_rect(pymupdf.Rect(req.bbox) + (-3, -3, 3, 3), color=(0.85, 0, 0), width=2)
            png = pg.get_pixmap(dpi=render.dpi_within_budget(pg.rect.width, pg.rect.height, PAGE_DPI)).tobytes("png")
        return Response(png, media_type="image/png")

    @app.post("/runs/{run_id}/decisions")
    def decide(run_id: str, decision: ReviewDecision) -> dict[str, Any]:
        v = view(run_id)
        if decision.req_id.startswith(CANDIDATE_PREFIX):  # an open candidate: same store, namespaced key
            cand = next((c for c in v.candidates if c.key == decision.req_id), None)
            if cand is None:
                raise HTTPException(404, f"no open candidate {decision.req_id[len(CANDIDATE_PREFIX):]} in run {run_id}")
            store.save(run_id, decision, context=ExceptionContext(
                package_id=v.info.package_id if v.info else v.brief.package_id, doc_id=cand.doc_id or "(no citation)",
                page=cand.page or 0, section_number=None, paragraph_path=cand.paragraph_path or "",
                requirement=cand.text or "(text not available)", ai_status="needs_engineer (candidate)"))
            return {"saved": decision.req_id}
        try:
            it = v.item(decision.req_id)
        except KeyError:
            raise HTTPException(404, f"no requirement {decision.req_id} in run {run_id}") from None
        r = it.req
        store.save(run_id, decision, context=ExceptionContext(
            package_id=v.info.package_id if v.info else v.brief.package_id, doc_id=r.doc_id, page=r.page,
            section_number=r.section_number, paragraph_path=r.paragraph_path, requirement=r.source_text,
            ai_status=it.result.status if it.result else "not matched"))
        return {"saved": decision.req_id}

    @app.get("/runs/{run_id}/decisions/{req_id}/history")
    def history(run_id: str, req_id: str) -> list[ReviewDecision]:
        run_dir(run_id)
        return store.history(run_id, req_id)

    @app.post("/runs/{run_id}/outputs")
    def outputs(run_id: str) -> OutputsResult:
        run = view(run_id)
        folder = run_dir(run_id)
        lock = output_locks.setdefault(run_id, threading.Lock())
        if not lock.acquire(blocking=False):
            raise HTTPException(409, f"the outputs for run {run_id} are already being generated; try again shortly")
        try:
            if settings.job_in_subprocess:  # PyMuPDF holds the GIL: a big package's outputs would freeze other requests
                return build_outputs_in_child(folder, store.latest(run_id), settings.job_timeout_minutes * 60.0)
            return publish_outputs(run, folder / "outputs")
        finally:
            lock.release()

    @app.get("/runs/{run_id}/outputs/{name}")
    def download(run_id: str, name: str) -> FileResponse:
        folder = run_dir(run_id) / "outputs"
        listing = folder / "outputs.json"
        files = OutputsResult.model_validate_json(listing.read_text()).files if listing.is_file() else []
        if name not in files:
            raise HTTPException(404, f"no output {name} for run {run_id}; generate the outputs first")
        return FileResponse(folder / name, filename=name)

    return app
