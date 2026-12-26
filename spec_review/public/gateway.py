"""The gateway: the only part of the public service on the internet.

It decides who may still upload today, passes an upload on to the engine, and serves what the engine published. It has
no AI keys and opens no PDF, and it reads the published folder without being able to write to it. Anyone can keep an
app like this awake, so it is also the small one: the engine sleeps until an upload gets this far.

    uvicorn spec_review.public.gateway:app --factory --port 8080 --no-access-log --no-server-header

Access logs stay off, because a review's address is all it takes to open the review.
"""

import asyncio
import logging
import re
import tempfile
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from starlette.concurrency import run_in_threadpool
from starlette.middleware.cors import CORSMiddleware
from starlette.types import Message, Receive, Scope, Send

from spec_review.public.http import KEY_HEADER, LEAST_KEY, BodyLimit, SafeHeaders
from spec_review.public.limits import FORM_ROOM, NOTE_CHARS, Limits
from spec_review.public.status import ReviewStatus, is_token, read_budget, read_status
from spec_review.public.visitors import Kind, Ledger, Refused, client_address

UPLOAD_SECONDS = 180.0  # for the visitor to send the files
WAKE_SECONDS = 120.0  # for the engine to start: seconds as a rule, and a minute when its machine has to get the image first
ENGINE_SECONDS = 200.0  # for the engine to take the files. The platform cuts the visitor off at 240, and then the site looks for the review
AT_ONCE = 8  # uploads being received at the same time: each has a file on this small container's disk
DECISIONS_BYTES = 5_000_000
ASK_AGAIN = (502, 503, 504)  # the platform's own answers when it does not reach the engine
TRIES = 4
NOT_ANSWERING = "The review service isn't answering right now, so nothing was started. Please try again in a few minutes."
_FILE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,200}")
_MADE = re.compile(r"[0-9a-f]{16}")
_SITE = re.compile(r"https?://[A-Za-z0-9.-]+(:\d+)?")
TYPES = {".jpg": "image/jpeg", ".pdf": "application/pdf", ".md": "text/markdown; charset=utf-8",  # no .json: those are notes
         ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
         ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
log = logging.getLogger("spec_review.public")


class Unsure(Exception):
    """The engine got the request and no answer came back, so nobody here knows whether it did the work."""


class WholeFile(FileResponse):
    """A file that goes out as a whole, never a part someone asks for, and that says how much of it went: the visitor
    can leave halfway."""

    def __init__(self, path: Path, went: Callable[[int], None], **options: Any) -> None:
        super().__init__(path, **options)
        self.headers["accept-ranges"] = "none"
        self._went = went

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        bytes_out = 0

        async def counted(message: Message) -> None:
            nonlocal bytes_out
            bytes_out += len(message.get("body", b""))  # before it goes: whoever leaves in this moment has it already
            await send(message)

        headers = [(name, value) for name, value in scope["headers"] if name.lower() != b"range"]
        try:
            await super().__call__(scope | {"headers": headers, "extensions": {}}, receive, counted)
        finally:
            self._went(bytes_out)


class GatewaySettings(BaseSettings):
    """From GATEWAY_* environment variables. None of the engine's settings, and above all none of its keys, are here."""
    model_config = SettingsConfigDict(env_prefix="GATEWAY_", env_ignore_empty=True, extra="ignore")

    engine_url: str = ""
    engine_key: SecretStr = SecretStr("")
    visitor_key: SecretStr = SecretStr("")  # keys the hashes in the ledger; a new one starts everyone's day again
    sites: str = ""  # who may send uploads: the site's address, or several with commas between
    published_dir: Path = Path("/published")  # the engine's published folder, mounted read-only
    visitors_dir: Path = Path("/visitors")

    def allowed_sites(self) -> list[str]:
        return [s.strip().rstrip("/") for s in self.sites.split(",") if s.strip()]


def check_complete(settings: GatewaySettings) -> None:
    sites = settings.allowed_sites()
    if not sites or not all(_SITE.fullmatch(s) for s in sites):
        raise ValueError("GATEWAY_SITES needs the address of the site, for example https://example.netlify.app")
    if not settings.engine_url.startswith(("http://", "https://")):
        raise ValueError("GATEWAY_ENGINE_URL needs the engine's address")
    if len(settings.engine_key.get_secret_value().strip()) < LEAST_KEY:
        raise ValueError(f"GATEWAY_ENGINE_KEY needs {LEAST_KEY} characters or more")


async def _in_parts(body: IO[bytes]) -> AsyncIterator[bytes]:
    body.seek(0)
    while part := body.read(256_000):
        yield part


def create_gateway(settings: GatewaySettings | None = None, *, limits: Limits | None = None,
                   transport: httpx.AsyncBaseTransport | None = None, retry_wait: float = 3.0,
                   wake_seconds: float = WAKE_SECONDS) -> FastAPI:
    settings, limits = settings or GatewaySettings(), limits or Limits()
    check_complete(settings)
    sites, published = settings.allowed_sites(), settings.published_dir
    ledger = Ledger(settings.visitors_dir, published, settings.visitor_key.get_secret_value(), limits)
    engine = httpx.AsyncClient(base_url=settings.engine_url, transport=transport, follow_redirects=False, trust_env=False,
                               headers={KEY_HEADER: settings.engine_key.get_secret_value()},
                               timeout=httpx.Timeout(ENGINE_SECONDS, connect=30.0))
    receiving = asyncio.Semaphore(AT_ONCE)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        ledger.save()
        await engine.aclose()

    app = FastAPI(title="Spec Review Copilot, public gateway", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None,
                  redirect_slashes=False)
    app.add_middleware(BodyLimit, limit=limits.upload_mb * 1_000_000 + FORM_ROOM,
                       message=f"The files are over {limits.upload_mb} MB together.")
    app.add_middleware(SafeHeaders)
    app.add_middleware(CORSMiddleware, allow_origins=sites, allow_methods=["GET", "POST"], allow_headers=["Content-Type"],
                       max_age=3600)  # last, so it is outermost and the site can read refusals too

    @app.exception_handler(Refused)
    async def refused(_: Request, why: Refused) -> JSONResponse:
        return JSONResponse(status_code=429, content={"detail": str(why)})

    # ---- who is asking, and what is open ----

    def visitor_of(request: Request, now: datetime) -> str:
        forwarded = ",".join(request.headers.getlist("x-forwarded-for"))
        return ledger.visitor(client_address(forwarded, request.client.host if request.client else None), now)

    def only_from_the_site(request: Request) -> None:
        """A browser says which site a request comes from, so no other site can use its visitors to upload here."""
        if request.headers.get("origin") not in sites:
            raise HTTPException(403, "Uploads come from the Spec Review Copilot site.")

    def pages_open(now: datetime) -> tuple[int, str | None]:
        """The largest package the budget takes now, and what to tell the visitor when that is less than usual."""
        budget = read_budget(published)
        if budget is None:
            return limits.pages, None
        pages, when = budget.pages_now(now, limits.pages), budget.reopens(now)
        if when is not None:
            return 0, f"The budget for model calls is used up. Uploads open again on {when.day} {when:%B}, 00:00 UTC."
        if pages < limits.pages:
            return pages, (f"The budget for model calls is nearly used up, so a review can have at most {pages} "
                           f"page{'' if pages == 1 else 's'} for now.")
        return pages, None

    def find(token: str) -> ReviewStatus:
        status = read_status(published, token, datetime.now(UTC))
        if status is None:
            raise HTTPException(404, f"There is no such review. Reviews are deleted after {limits.keep_days} days.")
        return status

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/limits")
    def limits_now(request: Request) -> dict[str, Any]:
        now = datetime.now(UTC)
        visitor = visitor_of(request, now)
        pages, message = pages_open(now)
        closed = None if pages == 0 else ledger.closed(visitor, now)
        return {"open": pages > 0 and closed is None, "message": closed or message, "pages": pages, "files": limits.files,
                "upload_mb": limits.upload_mb, "keep_days": limits.keep_days, "reviews_a_day": limits.reviews_per_visitor,
                "reviews_left": ledger.reviews_left(visitor, now), "note_chars": NOTE_CHARS}

    # ---- to the engine ----

    async def awake() -> bool:
        """Whether the engine is up. It sleeps when nobody uploads, so it is asked until it answers."""
        clock = asyncio.get_running_loop().time
        end = clock() + wake_seconds
        while True:
            try:
                if (await engine.get("/health", timeout=60.0)).status_code == 200:
                    return True
            except httpx.HTTPError as exc:
                log.info("the engine is still waking up: %s", type(exc).__name__)
            if clock() >= end:
                return False
            await asyncio.sleep(retry_wait)

    async def ask(path: str, content: Callable[[], Any], headers: dict[str, str], settled: Callable[[], bool] = lambda: False
                  ) -> httpx.Response | None:
        """The engine's answer, or None when it certainly did nothing. Raises Unsure when it may have. settled: whether
        the work is there although the answer got lost."""
        if not await awake():
            return None
        unsure = False
        for attempt in range(1, TRIES + 1):
            try:
                reply = await engine.post(path, content=content(), headers=headers)
                if reply.status_code not in ASK_AGAIN:
                    return reply
                unsure |= reply.status_code != 503  # that one says there was nobody to pass it on to
                log.warning("the engine was not reached: HTTP %s", reply.status_code)
            except httpx.HTTPError as exc:
                unsure |= not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
                log.warning("the engine did not answer: %s", type(exc).__name__)
                if isinstance(exc, httpx.ReadTimeout):
                    break
            if await run_in_threadpool(settled):
                break
            if attempt < TRIES:
                await asyncio.sleep(retry_wait * attempt)
        if unsure:
            raise Unsure
        return None

    def passed_on(reply: httpx.Response | None, otherwise: str) -> HTTPException:
        """The engine's own words when they are meant for a visitor, and a plain sentence for everything else."""
        if reply is not None and reply.status_code in (400, 404, 409, 413, 429):
            try:
                detail = reply.json()["detail"]
                if isinstance(detail, str):
                    return HTTPException(reply.status_code, detail)
            except (ValueError, KeyError, TypeError):
                pass
        log.error("the engine failed: %s", "no answer" if reply is None else f"HTTP {reply.status_code}")
        return HTTPException(502, otherwise)

    async def receive(request: Request, body: IO[bytes]) -> int:
        try:
            async with asyncio.timeout(UPLOAD_SECONDS):
                async for part in request.stream():
                    body.write(part)
        except TimeoutError:
            raise HTTPException(408, f"The upload took longer than {UPLOAD_SECONDS / 60:.0f} minutes, so it was stopped.") from None
        return body.tell()

    async def hand_over(token: str, body: IO[bytes], size: int, content_type: str) -> dict[str, Any]:
        """The review's first status, once the engine has taken it."""
        reply, unsure = None, False
        try:
            reply = await ask(f"/public/reviews/{token}", lambda: _in_parts(body),
                              {"Content-Type": content_type, "Content-Length": str(size)},
                              settled=lambda: read_status(published, token, datetime.now(UTC)) is not None)
        except Unsure:
            unsure = True
        if reply is not None and reply.status_code == 202:
            return dict(reply.json())
        status = await run_in_threadpool(read_status, published, token, datetime.now(UTC))
        if status is not None:  # it started, and only the answer got lost
            return dict(status.model_dump(mode="json"))
        if unsure:  # no sentence on purpose: then the site looks for the review, as it does when a connection drops
            raise HTTPException(504, {"unconfirmed": True})
        raise passed_on(reply, NOT_ANSWERING)

    @app.post("/reviews/{token}", status_code=202)
    async def upload(token: str, request: Request) -> dict[str, Any]:
        """The browser makes the address up, 128 random bits, so it can still find its review when this answer is lost
        on the way."""
        only_from_the_site(request)
        now = datetime.now(UTC)
        if not is_token(token):
            raise HTTPException(404, "There is no such review.")
        if await run_in_threadpool(read_status, published, token, now) is not None:
            raise HTTPException(409, "This review exists already.")
        visitor = visitor_of(request, now)
        pages, message = await run_in_threadpool(pages_open, now)
        if pages == 0:
            raise HTTPException(429, message)
        if receiving.locked():
            raise HTTPException(503, "Several visitors are uploading right now. Please try again in a minute.")
        async with receiving:
            await run_in_threadpool(ledger.start_upload, visitor, now)
            taken = None
            waking = asyncio.create_task(awake())  # the engine needs some seconds, and so do the files
            try:
                with tempfile.TemporaryFile() as body:
                    size = await receive(request, body)
                    taken = token  # unless the engine says no. A visitor who leaves now may have started a review
                    return await hand_over(token, body, size, request.headers.get("content-type", ""))
            except HTTPException as refusal:
                if refusal.status_code != 504:  # that one says nobody knows
                    taken = None
                raise
            finally:
                waking.cancel()
                ledger.finish_upload(visitor, taken, now)  # not in a thread: it must also happen when the visitor left

    @app.post("/reviews/{token}/drafts")
    async def drafts(token: str, request: Request) -> dict[str, Any]:
        only_from_the_site(request)
        now = datetime.now(UTC)
        status = await run_in_threadpool(find, token)
        if status.state != "done":
            raise HTTPException(409, "This review isn't finished, so there is nothing to draft yet.")
        if receiving.locked():
            raise HTTPException(503, "The service is busy right now. Please try again in a minute.")
        async with receiving:
            await run_in_threadpool(ledger.count_drafts, visitor_of(request, now), now)
            with tempfile.TemporaryFile() as body:
                size = await receive(request, body)
                if size > DECISIONS_BYTES:
                    raise HTTPException(413, "These are more decisions than one review can have.")
                try:
                    reply = await ask(f"/public/reviews/{token}/drafts", lambda: _in_parts(body),
                                      {"Content-Type": "application/json", "Content-Length": str(size)})
                except Unsure:
                    reply = None
        if reply is None or reply.status_code != 200:
            raise passed_on(reply, "The drafts could not be made right now. Please try again in a few minutes.")
        return dict(reply.json())

    # ---- what the engine published ----

    def serve(request: Request, path: Path, media_type: str | None, kind: Kind = "view") -> FileResponse:
        """A published file. A link is not followed, whether it stands for the file or for one of its folders."""
        if media_type is None or not path.is_file() or path.resolve() != published.resolve() / path.relative_to(published):
            raise HTTPException(404, "There is no such file.")
        now, size = datetime.now(UTC), path.stat().st_size
        visitor = visitor_of(request, now)
        ledger.start_download(visitor, kind, size, now)
        return WholeFile(path, lambda sent: ledger.finish_download(visitor, kind, size, sent, datetime.now(UTC)), media_type=media_type,
                         filename=path.name if kind == "download" else None, headers={"Cache-Control": "private, max-age=3600"})

    def named(request: Request, folder: Path, name: str, kind: Kind = "view") -> FileResponse:
        if not _FILE.fullmatch(name):
            raise HTTPException(404, "There is no such file.")
        return serve(request, folder / name, TYPES.get(Path(name).suffix), kind)

    def finished(token: str) -> Path:
        if find(token).state != "done":
            raise HTTPException(404, "This review isn't finished yet.")
        return published / token

    @app.get("/reviews/{token}")
    def status(token: str) -> ReviewStatus:
        return find(token)

    @app.get("/reviews/{token}/review.json")
    def review(token: str, request: Request) -> FileResponse:
        return serve(request, finished(token) / "review" / "review.json", "application/json")

    @app.get("/reviews/{token}/pages/{name}")
    def page(token: str, name: str, request: Request) -> FileResponse:
        return named(request, finished(token) / "review" / "pages", name)

    @app.get("/reviews/{token}/outputs/{name}")
    def output(token: str, name: str, request: Request) -> FileResponse:
        return named(request, finished(token) / "review" / "outputs", name, "download")

    @app.get("/reviews/{token}/drafts/{made}/{name}")
    def draft(token: str, made: str, name: str, request: Request) -> FileResponse:
        folder = finished(token) / "drafts"
        if not _MADE.fullmatch(made):
            raise HTTPException(404, "There is no such file.")
        return named(request, folder / made, name, "download")

    return app


def app() -> FastAPI:
    """For uvicorn --factory."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # it logs addresses, and those open reviews
    return create_gateway()
