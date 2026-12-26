"""The public engine: takes a stranger's package from the gateway, runs the pipeline, and publishes the review.

It has the AI keys and spends the owner's money, so it is never on the internet: its ingress is internal, only the
gateway has its key, and the review app's routes do not exist here. Everything it writes is under ENGINE_DIR. Of that,
published/ is what the gateway serves: a status for each review, the finished review, and budget.json.

    uvicorn spec_review.public.engine:app --factory --port 8000 --no-access-log
"""

import hashlib
import json
import logging
import re
import shutil
import tempfile
import threading
import time
import unicodedata
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from uuid import uuid4

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from spec_review.api import confine
from spec_review.api.jobs import JobManager, Runner
from spec_review.api.keepawake import KeepAwake
from spec_review.api.spend import SpendRefused, check_spend, logged_cost, paid_provider, replay_key, spent_in
from spec_review.api.uploads import safe_name, slug, unique_path
from spec_review.config import Settings, get_settings
from spec_review.knowledge.company import load_company
from spec_review.models import MatchStatus, ReviewDecision
from spec_review.public.export import ReviewInfo
from spec_review.public.folders import PUBLISHED, in_own_folder
from spec_review.public.http import LEAST_KEY, BodyLimit, KeyRequired
from spec_review.public.limits import FORM_ROOM, NOTE_CHARS, Limits
from spec_review.public.reader import two_step_runner
from spec_review.public.status import Budget, ReviewStatus, is_token, read_status, write_budget
from spec_review.public.sweep import sweep
from spec_review.public.work import (DECISIONS, DRAFTING, DRAFTS_FILE, FILE_REPORTS, INSPECTING, PUBLISHING, STEPS, Drafts,
                                     NoAnswer, NoUsableAnswer, StatusBoard, draft_files, fail_left_over, inspect_files,
                                     judged_so_far, nothing_answered, publish_review, requirements_found, run_work)
from spec_review.runs import RunWriter

SWEEP_EVERY = 6 * 3600.0  # seconds
HEARTBEAT = 20.0  # seconds between two writes of an active status; the gateway waits 5 minutes for one
PATIENCE = 180.0  # seconds: files that take longer to read than this cost the visitor the review, even one that fails
LEAST_FREE = 2_000_000_000  # bytes on the share: reviews under way and the gateway's counts need some
MAX_TITLE = 80
VISITOR = "Site visitor"
CAPS = ("spend_cap_run_usd", "spend_cap_daily_usd", "spend_cap_monthly_usd")
log = logging.getLogger("spec_review.public")


class Decision(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    status: MatchStatus
    note: str = Field(default="", max_length=NOTE_CHARS)


class Decisions(BaseModel):
    decisions: list[Decision] = Field(max_length=2000)


def _prices(settings: Settings) -> list[str]:
    """The settings that say what a call costs. The judge has its own when it is a model of its own."""
    kinds = ("llm_price", "llm_judge_price") if settings.azure_openai_judge_deployment else ("llm_price",)
    return [f"{kind}_{way}_per_mtok" for kind in kinds for way in ("input", "output")]


def check_safe(settings: Settings) -> None:
    """Raises ValueError unless this engine may take work from strangers."""
    if len(settings.engine_key.get_secret_value().strip()) < LEAST_KEY:
        raise ValueError(f"the public engine needs ENGINE_KEY, {LEAST_KEY} characters or more, which its gateway sends")
    company = load_company(settings.knowledge_dir)
    if company is None or not company.fictional:
        raise ValueError("the public engine runs only with a fictional company's pack: set KNOWLEDGE_DIR to a folder "
                         "under data/packs/")
    off = [name.upper() for name in CAPS if not getattr(settings, name)]
    if paid_provider(settings) and off:
        raise ValueError(f"the public engine does not run paid models without its caps: set {', '.join(off)}")
    if settings.provider_llm == "azure" and (unpriced := [name.upper() for name in _prices(settings) if not getattr(settings, name)]):
        raise ValueError(f"the caps count what each call costs, so the public engine needs the prices: set {', '.join(unpriced)}")


def plain_title(text: str, first_file: str) -> str:
    """One line of visible text: no control characters, and none that turn the text around."""
    seen = "".join(" " if c.isspace() else c for c in text if c.isspace() or unicodedata.category(c)[0] != "C")
    return " ".join(seen.split())[:MAX_TITLE].strip() or Path(first_file).stem


def plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def budget_message(budget: Budget, now: datetime, pages: int, at_most: int) -> str:
    when, left = budget.fits_from(now, pages), budget.pages_now(now, at_most)
    if when is None:  # another review took the money in this very moment
        return "The budget for model calls is nearly used up. Please try again later."
    date = f"{when.day} {when:%B}, 00:00 UTC"
    if left == 0:
        return f"The budget for model calls is used up. Uploads open again on {date}."
    return (f"The budget for model calls covers {left} more page{'' if left == 1 else 's'} for now, and this upload has "
            f"{pages}. Upload fewer pages, or come back after {date}.")


def failure_message(exc: BaseException, counts: bool) -> str:
    """What a visitor reads. The reason itself is in the owner's log, because it can name files and folders."""
    if isinstance(exc, SpendRefused):
        why = ("The budget for model calls ran out while this review waited, so it did not start. The upload page says when "
               "uploads open again.")
    elif isinstance(exc, NoAnswer):
        why = "The model service did not answer, so there is no review. Please try again later."
    elif isinstance(exc, NoUsableAnswer):
        why = "The model's answers about this package could not be used, so there is no review. Fewer pages may get through."
    elif isinstance(exc, TimeoutError):
        why = "This package took too long to read, so the review was stopped. A smaller one may get through."
    else:
        why = "Something went wrong while this package was read, so there is no review. Please try again, or try fewer pages."
    return f"{why} It {'still counts' if counts else 'does not count'} as one of your reviews for today."


def create_engine(settings: Settings | None = None, *, limits: Limits | None = None, runner: Runner | None = None,
                  heartbeat: float = HEARTBEAT) -> FastAPI:
    settings, limits = in_own_folder(settings or get_settings()), limits or Limits()
    check_safe(settings)
    published = settings.engine_dir / PUBLISHED
    board = StatusBoard(published)
    pipeline = runner or two_step_runner(settings)
    submit_lock, drafts_lock, inspect_lock = threading.Lock(), threading.Lock(), threading.Lock()

    def folders_of(token: str) -> dict[str, list[Path]]:
        """What a process that works on this review may reach."""
        return {"reads": [settings.runs_dir / token, settings.uploads_dir / token], "writes": [published / token]}

    def save_budget(finished: Collection[str] = ()) -> None:
        """For the gateway, which tells visitors how many pages the budget still takes. finished: runs whose job is
        ending right now, so what they really cost counts and not their estimate."""
        try:
            write_budget(published, budget_now(finished))
        except OSError as exc:
            log.warning("budget.json was not saved: %s", type(exc).__name__)

    def budget_now(finished: Collection[str] = ()) -> Budget:
        now, paid = datetime.now(UTC), paid_provider(settings)
        in_flight = {k: v for k, v in jobs.in_flight_estimates().items() if k not in finished}
        day, month = now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")
        return Budget(day=day, month=month, usd_per_page=settings.estimated_cost_per_page_usd,
                      day_usd=round(spent_in(settings.runs_dir, in_flight, day), 4) if paid else 0.0,
                      month_usd=round(spent_in(settings.runs_dir, in_flight, month), 4) if paid else 0.0,
                      day_cap=settings.spend_cap_daily_usd if paid else 0.0,
                      month_cap=settings.spend_cap_monthly_usd if paid else 0.0)

    def review(package_dir: Path, writer: RunWriter) -> None:
        """The pipeline with its steps on the status file, then the finished review published for the gateway."""
        token, told, started = writer.run_id, writer.on_write, time.monotonic()
        read_in: float | None = None  # seconds until the text was read. What comes after is the model's time

        def on_write(stage: str) -> None:
            nonlocal read_in
            if told is not None:
                told(stage)
            if stage == "candidates":
                read_in = time.monotonic() - started
            board.stage_written(token, stage, requirements_found(writer.run_dir) if stage == "extract" else None)

        writer.on_write = on_write
        try:
            board.update(token, state="running", ahead=0, step=STEPS[0])
            pipeline(package_dir, writer)
            if nothing_answered(writer.run_dir):
                raise NoUsableAnswer if logged_cost(writer.run_dir) else NoAnswer
            status = board.get(token)
            assert status is not None
            info = ReviewInfo(slug=token, title=status.title, kind="upload",
                              about=f"Uploaded by a visitor on {status.created.day} {status.created:%B %Y}: "
                                    f"{', '.join(status.files)}. {plural(status.pages, 'page')}.")
            total = run_work(settings, publish_review, str(writer.run_dir), info.model_dump_json(),
                             str(published / token / "review"), allowed=PUBLISHING, **folders_of(token))
            board.update(token, state="done", step="", steps_done=len(STEPS), checked=None, requirements=int(total))
        except BaseException as exc:
            # A failed review is free only when it cost nothing. Free ones could be sent all day, and close the service.
            busy = read_in if read_in is not None else time.monotonic() - started
            counts = logged_cost(writer.run_dir) > 0 or busy > PATIENCE
            board.update(token, state="failed", step="", checked=None, counts=counts, message=failure_message(exc, counts))
            raise  # the job manager logs it
        finally:
            save_budget({token})

    keepawake = KeepAwake(settings.keepalive_url, settings.keepalive_seconds) if settings.keepalive_url.strip() else None
    jobs = JobManager(settings.runs_dir, review, keepawake=keepawake)
    pulse = KeepAwake("the status files", heartbeat, name="status-heartbeat",
                      ping=lambda _: board.beat(jobs.ahead, lambda token: judged_so_far(settings.runs_dir / token)))

    def start() -> None:
        published.mkdir(parents=True, exist_ok=True)
        if cut_off := fail_left_over(published, settings.runs_dir):
            log.warning("%s cut off by a restart", plural(cut_off, "review"))
        save_budget()

    def keep_house(stop: threading.Event) -> None:
        """Delete what is past its date, now and every few hours. Hosted, the engine sleeps when nobody uploads, so
        the platform also wakes it once a day."""
        while True:
            try:
                if gone := sweep(settings.engine_dir, timedelta(days=limits.keep_days), datetime.now(UTC)):
                    log.info("%s deleted, as promised", plural(gone, "expired review"))
            except Exception:  # noqa: BLE001 - an odd file must not end the sweeps
                log.exception("the sweep failed; the next one tries again")
            if stop.wait(SWEEP_EVERY):
                return

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await run_in_threadpool(start)
        stop = threading.Event()
        threading.Thread(target=keep_house, args=(stop,), name="sweep", daemon=True).start()
        yield
        stop.set()

    app = FastAPI(title="Spec Review Copilot, public engine", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None,
                  redirect_slashes=False)
    app.add_middleware(BodyLimit, limit=limits.upload_mb * 1_000_000 + FORM_ROOM,
                       message=f"The files are over {limits.upload_mb} MB together.")
    app.add_middleware(KeyRequired, key=settings.engine_key.get_secret_value())

    @app.exception_handler(RequestValidationError)
    async def unreadable(request: Request, exc: RequestValidationError) -> JSONResponse:
        drafts_wanted = request.url.path.endswith("/drafts")
        return JSONResponse(status_code=400, content={"detail": (
            "These decisions can't be read. Each needs a requirement of this review, one of its verdicts, and a note of "
            f"at most {NOTE_CHARS:,} characters.") if drafts_wanted else f"Upload 1 to {limits.files} PDF files."})

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception) -> JSONResponse:
        error_id = uuid4().hex[:8]
        log.error("unhandled error %s", error_id, exc_info=(type(exc), exc, exc.__traceback__))
        return JSONResponse(status_code=500, content={"detail": f"Something went wrong here. The owner can look it up as {error_id}."})

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    def refuse_when_full() -> None:
        if jobs.in_queue() > limits.waiting:
            raise HTTPException(429, "Other visitors' reviews are running and waiting. Please try again in about 15 minutes.")

    def refuse_without_room() -> None:
        """On a full share the gateway could not save its counts, and it would close for everyone."""
        settings.engine_dir.mkdir(parents=True, exist_ok=True)
        if (free := shutil.disk_usage(settings.engine_dir).free) < LEAST_FREE:
            log.error("the storage has %.1f GB left, so nothing new is taken until reviews expire", free / 1e9)
            raise HTTPException(429, "The storage for reviews is full for now. Old reviews are deleted every day, so please try again tomorrow.")

    def save(files: list[UploadFile], folder: Path) -> list[str]:
        """The uploaded files in the folder under safe names, which it returns in the order they were sent."""
        names, total = [], 0
        for f in files:
            sent_as = plain_title(re.split(r"[\\/]", f.filename or "")[-1], "A file")
            path = unique_path(folder, safe_name(f.filename or "file.pdf"))
            head = f.file.read(8)
            if not sent_as.lower().endswith(".pdf") or not head.startswith(b"%PDF-"):
                raise HTTPException(400, f"{sent_as} isn't a PDF.")
            with path.open("wb") as out:
                out.write(head)
                shutil.copyfileobj(f.file, out)
            total += path.stat().st_size
            if total > limits.upload_mb * 1_000_000:
                raise HTTPException(413, f"The files are over {limits.upload_mb} MB together.")
            names.append(path.name)
        return names

    def count_pages(folder: Path) -> int:
        try:
            with inspect_lock:  # each is a process with memory of its own
                found = run_work(settings, inspect_files, str(folder), allowed=INSPECTING, reads=[folder])
        except (TimeoutError, RuntimeError) as exc:
            log.warning("an upload could not be counted: %s", exc)
            raise HTTPException(400, "These files can't be opened. They may be damaged, or far larger inside than they look.") from None
        reports = FILE_REPORTS.validate_json(found)
        if bad := next((r for r in reports if r.problem), None):
            raise HTTPException(400, f"{bad.name} {bad.problem}")
        pages = sum(r.pages for r in reports)
        if pages > limits.pages:
            raise HTTPException(400, f"This upload has {plural(pages, 'page')}, and a review takes at most {limits.pages}. "
                                     "Upload the sections you want checked.")
        return pages

    @app.post("/public/reviews/{token}", status_code=202)
    def submit(token: str, files: Annotated[list[UploadFile], File()], title: Annotated[str, Form()] = "") -> ReviewStatus:
        if not is_token(token):
            raise HTTPException(404, "There is no such review.")
        refuse_when_full()
        refuse_without_room()
        if not 1 <= len(files) <= limits.files:
            raise HTTPException(400, f"Upload at most {limits.files} files.")
        with tempfile.TemporaryDirectory(prefix="upload-") as tmp:  # a refused upload never reaches the share
            names = [f.filename or "file.pdf" for f in files]
            package = Path(tmp) / slug(plain_title(title, safe_name(names[0])))[:40]
            package.mkdir()
            names = save(files, package)
            pages = count_pages(package)
            key = replay_key(package, settings) if paid_provider(settings) else ""
            now = datetime.now(UTC)
            status = ReviewStatus(state="queued", title=plain_title(title, names[0]), files=names, pages=pages, created=now,
                                  updated=now, expires=now + timedelta(days=limits.keep_days), steps_total=len(STEPS))
            with submit_lock:  # the checks and the submit are one step, so two uploads cannot share the last place
                refuse_when_full()
                if (published / token).exists():
                    raise HTTPException(409, "This review exists already.")
                try:
                    estimate = check_spend(package, settings, jobs.in_flight_estimates(), key, pages=pages)
                except SpendRefused as refused:
                    if refused.status == 400:
                        raise HTTPException(400, f"This upload has {plural(pages, 'page')}, more than one review's budget "
                                                 "covers. Upload fewer pages.") from None
                    raise HTTPException(429, budget_message(budget_now(), now, pages, limits.pages)) from None
                kept = settings.uploads_dir / token
                status = status.model_copy(update={"ahead": jobs.in_queue()})
                try:
                    shutil.copytree(package, kept / package.name)
                    board.open(token, status)
                    jobs.submit(kept / package.name, estimate, key, run_id=token)
                except BaseException:
                    board.drop(token)
                    shutil.rmtree(kept, ignore_errors=True)
                    raise
        pulse.start(board.busy)
        save_budget()
        return board.get(token) or status

    @app.post("/public/reviews/{token}/drafts")
    def drafts(token: str, body: Decisions) -> Drafts:
        """The outputs with the visitor's decisions in them. Nothing is stored as anyone's decision: the files are
        made once and kept as long as the review."""
        status = read_status(published, token, datetime.now(UTC))
        if status is None:
            raise HTTPException(404, "There is no such review. It may have been deleted after "
                                     f"{plural(limits.keep_days, 'day')}.")
        if status.state != "done":
            raise HTTPException(409, "This review isn't finished, so there is nothing to draft yet.")
        review_file = published / token / "review" / "review.json"
        known = {i["id"] for i in json.loads(review_file.read_text(encoding="utf-8"))["items"]}
        wanted = sorted((d.id, d.status, d.note) for d in body.decisions)
        if len({i for i, _, _ in wanted}) != len(wanted) or not {i for i, _, _ in wanted} <= known:
            raise HTTPException(400, "These decisions don't match this review.")
        folder = published / token / "drafts"
        target = folder / hashlib.sha256(json.dumps(wanted).encode()).hexdigest()[:16]
        with drafts_lock:  # one at a time: each build opens the PDFs again
            if (target / DRAFTS_FILE).is_file():
                return Drafts.model_validate_json((target / DRAFTS_FILE).read_text(encoding="utf-8"))
            if folder.is_dir() and sum(not p.name.startswith(".") for p in folder.iterdir()) >= limits.drafts:
                raise HTTPException(429, f"This review already has {limits.drafts} sets of drafts, which is the most it can have.")
            refuse_without_room()
            decisions = [ReviewDecision(req_id=i, final_status=s, note=n, reviewer=VISITOR) for i, s, n in wanted]
            return Drafts.model_validate_json(run_work(
                settings, draft_files, str(settings.runs_dir / token), DECISIONS.dump_json(decisions).decode(), str(target),
                allowed=DRAFTING, **folders_of(token)))

    return app


def app() -> FastAPI:
    """For uvicorn --factory."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = get_settings()
    confine.hide_keys()
    return create_engine(settings)
