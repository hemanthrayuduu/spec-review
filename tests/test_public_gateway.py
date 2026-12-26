"""The gateway (open upload, 2026-12-25): the only part of the service on the internet.

It has no AI keys and opens no PDF. It decides who may still upload today, passes an upload on, and serves what the
engine published. Most of these tests run it against the real engine app, in the same process.
"""

import asyncio
import json
import re
import secrets
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from public_fixtures import KEY, OTHER, TOKEN, engine_settings, on_disk, published, review_runner, two_pages, wait_for
from run_fixtures import R_COMPLY
from spec_review.config import Settings
from spec_review.public.engine import create_engine
from spec_review.public.gateway import GatewaySettings, create_gateway
from spec_review.public.limits import Limits
from spec_review.public.status import Budget, ReviewStatus, write_budget, write_status

SITE = "https://spec-review-copilot.netlify.app"
ME, YOU = {"X-Forwarded-For": "203.0.113.7"}, {"X-Forwarded-For": "203.0.113.8"}
NOW = datetime.now(UTC)


def gateway_settings(tmp_path: Path, **changes: Any) -> GatewaySettings:
    fields: dict[str, Any] = {"engine_url": "http://engine", "engine_key": KEY, "visitor_key": "v" * 64, "sites": SITE,
                              "published_dir": tmp_path / "engine" / "published", "visitors_dir": tmp_path / "visitors"}
    return GatewaySettings(**(fields | changes))


class Service:
    """The gateway in front of the real engine, or of a stand-in that answers as told."""

    def __init__(self, tmp_path: Path, runner: Any = review_runner, answer: Callable[[httpx.Request], httpx.Response] | None = None,
                 **limits: int) -> None:
        self.asked: list[httpx.Request] = []
        self.settings: Settings = engine_settings(tmp_path)
        self.pdf = two_pages(tmp_path)
        if answer is None:
            engine = create_engine(self.settings, limits=Limits(**limits), runner=runner, heartbeat=0.02)  # type: ignore[arg-type]
            transport: httpx.AsyncBaseTransport = httpx.ASGITransport(app=engine)
        else:
            async def handle(request: httpx.Request) -> httpx.Response:
                await request.aread()
                self.asked.append(request)
                return answer(request)
            transport = httpx.MockTransport(handle)
        app = create_gateway(gateway_settings(tmp_path), limits=Limits(**limits), transport=transport, retry_wait=0.0, wake_seconds=0.2)  # type: ignore[arg-type]
        self.web = TestClient(app, raise_server_exceptions=False)

    def upload(self, *files: tuple[str, bytes], who: dict[str, str] = ME, origin: str | None = SITE, title: str = "Plant",
               token: str | None = None) -> httpx.Response:
        headers = who | ({"Origin": origin} if origin else {})
        self.token = token or secrets.token_hex(16)
        return self.web.post(f"/reviews/{self.token}", data={"title": title}, headers=headers,
                             files=[("files", (n, d, "application/pdf")) for n, d in files or [("specs.pdf", self.pdf)]])

    def reviewed(self) -> str:
        assert self.upload().status_code == 202
        assert wait_for(self.settings, self.token).state == "done"
        return self.token


@pytest.fixture
def service(tmp_path: Path) -> Service:
    return Service(tmp_path)


# ---- the whole way ----

def test_an_upload_goes_all_the_way_to_a_readable_review(service: Service) -> None:
    sent = service.upload()
    assert sent.status_code == 202, sent.text
    token = service.token
    assert sent.json()["pages"] == 2 and sent.json()["state"] in ("queued", "running", "done")
    wait_for(service.settings, token, "done")
    status = service.web.get(f"/reviews/{token}").json()
    assert status["state"] == "done" and status["requirements"] == 3
    review = service.web.get(f"/reviews/{token}/review.json").json()
    assert review["total"] == 3 and review["kind"] == "upload"
    page = service.web.get(f"/reviews/{token}/{review['pages'][0]['src']}")
    assert page.status_code == 200 and page.headers["content-type"] == "image/jpeg" and page.content[:2] == b"\xff\xd8"
    for made in review["outputs"]:
        got = service.web.get(f"/reviews/{token}/{made['file']}")
        assert got.status_code == 200 and len(got.content) == made["bytes"]
        assert got.headers["content-disposition"].startswith("attachment"), made["file"]


def test_an_address_is_used_once(service: Service) -> None:
    """The browser makes the address up, so it can find its review when the answer is lost on the way."""
    token = service.reviewed()
    before = service.web.get("/limits", headers=ME).json()["reviews_left"]
    for who in (ME, YOU):
        again = service.upload(token=token, who=who)
        assert again.status_code == 409 and "exists already" in again.json()["detail"]
    assert service.web.get("/limits", headers=ME).json()["reviews_left"] == before


@pytest.mark.parametrize("token", ["1", "f" * 31, "f" * 33, "F" * 32, "g" * 32, "%2e%2e", "..%2f" + "f" * 29, "f" * 31 + "%0a"])
def test_an_address_that_could_be_guessed_or_is_no_address_is_refused(tmp_path: Path, token: str) -> None:
    service = Service(tmp_path, answer=lambda r: httpx.Response(200))
    assert service.upload(token=token).status_code in (404, 405) and service.asked == []


def test_drafts_go_through_and_open(service: Service) -> None:
    token = service.reviewed()
    made = service.web.post(f"/reviews/{token}/drafts", headers=ME | {"Origin": SITE},
                            json={"decisions": [{"id": R_COMPLY, "status": "deviation", "note": "5 mm"}]})
    assert made.status_code == 200, made.text
    for f in made.json()["files"]:
        got = service.web.get(f"/reviews/{token}/drafts/{made.json()['id']}/{f['file']}")
        assert got.status_code == 200 and len(got.content) == f["bytes"]
    assert (published(service.settings) / token / "drafts" / made.json()["id"] / "drafts.json").is_file()
    for notes in ("drafts.json", "Drafts.json"):  # the engine's own, and the share in Azure does not tell capitals apart
        assert service.web.get(f"/reviews/{token}/drafts/{made.json()['id']}/{notes}").status_code == 404


def test_what_the_engine_refuses_reaches_the_visitor_as_it_is(service: Service) -> None:
    reply = service.upload(("notes.txt", b"hello"))
    assert reply.status_code == 400 and reply.json()["detail"] == "notes.txt isn't a PDF."
    assert service.web.get("/limits", headers=ME).json()["reviews_left"] == 2  # it cost a try, not a review


# ---- who may upload ----

def test_the_site_learns_the_limits(service: Service) -> None:
    got = service.web.get("/limits", headers=ME).json()
    assert got == {"open": True, "message": None, "pages": 40, "files": 5, "upload_mb": 25, "keep_days": 7,
                   "reviews_a_day": 2, "reviews_left": 2, "note_chars": 2000}


def test_a_visitor_gets_two_reviews_and_somebody_else_still_gets_theirs(tmp_path: Path) -> None:
    service = Service(tmp_path)
    service.reviewed()
    service.reviewed()
    third = service.upload()
    assert third.status_code == 429 and "2 reviews" in third.json()["detail"]
    limits = service.web.get("/limits", headers=ME).json()
    assert not limits["open"] and limits["reviews_left"] == 0 and "2 reviews" in limits["message"]
    assert service.web.get("/limits", headers=YOU).json()["open"] and service.upload(who=YOU).status_code == 202


def test_junk_from_a_few_addresses_does_not_close_uploads_for_everyone(tmp_path: Path) -> None:
    """Security review, 2026-12-25: reproduced with 60 empty requests in 0.2 seconds."""
    service = Service(tmp_path, reviews=3)
    for n in range(12):
        assert service.upload(("notes.txt", b"hello"), who={"X-Forwarded-For": f"198.51.100.{n % 4}"}).status_code == 400
    assert service.upload().status_code == 202


def test_a_made_up_address_does_not_make_a_new_visitor(tmp_path: Path) -> None:
    service = Service(tmp_path, reviews_per_visitor=1)
    service.reviewed()
    for forged in ("6.6.6.6, 203.0.113.7", "1.1.1.1, 2.2.2.2, 203.0.113.7", "203.0.113.99,203.0.113.7"):
        assert service.upload(who={"X-Forwarded-For": forged}).status_code == 429, forged


def test_the_header_sent_twice_is_read_to_the_end(tmp_path: Path) -> None:
    service = Service(tmp_path, reviews_per_visitor=1)
    service.reviewed()
    twice = [("X-Forwarded-For", "6.6.6.6"), ("X-Forwarded-For", "203.0.113.7")]
    assert service.web.get("/limits", headers=twice).json()["reviews_left"] == 0  # type: ignore[arg-type]


def test_one_review_at_a_time(tmp_path: Path) -> None:
    go = threading.Event()

    def runner(package_dir: Path, writer: Any) -> None:
        assert go.wait(10)
        review_runner(package_dir, writer)

    service = Service(tmp_path, runner)
    try:
        assert service.upload().status_code == 202
        first = service.token
        second = service.upload()
        assert second.status_code == 429 and "still running" in second.json()["detail"]
        assert service.web.get(f"/reviews/{first}").json()["state"] in ("queued", "running")
        assert service.web.get(f"/reviews/{first}/review.json").status_code == 404  # nothing half-made is served
    finally:
        go.set()
    wait_for(service.settings, first, "done")
    assert service.upload().status_code == 202


@pytest.mark.parametrize("origin", [None, "https://evil.example", "https://spec-review-copilot.netlify.app.evil.example",
                                    "http://spec-review-copilot.netlify.app", "null"])
def test_only_the_site_may_send_uploads_and_ask_for_drafts(service: Service, origin: str | None) -> None:
    reply = service.upload(origin=origin)
    assert reply.status_code == 403 and "access-control-allow-origin" not in reply.headers
    headers = ME | ({"Origin": origin} if origin else {})
    assert service.web.post(f"/reviews/{TOKEN}/drafts", json={"decisions": []}, headers=headers).status_code == 403
    assert service.web.get("/limits", headers=ME).json()["reviews_left"] == 2


def test_the_site_can_read_the_answers_even_when_they_are_refusals(tmp_path: Path) -> None:
    service = Service(tmp_path, upload_mb=1, reviews_per_visitor=0)
    big = service.upload(("a.pdf", b"%PDF-" + b"x" * 1_200_000))
    assert big.status_code == 413 and "1 MB" in big.json()["detail"]
    for reply in (big, service.upload(), service.web.get(f"/reviews/{TOKEN}", headers={"Origin": SITE})):
        assert reply.status_code in (404, 413, 429) and reply.headers["access-control-allow-origin"] == SITE
    before = service.web.options(f"/reviews/{TOKEN}", headers={"Origin": SITE, "Access-Control-Request-Method": "POST"})
    assert before.status_code == 200 and before.headers["access-control-allow-origin"] == SITE
    assert "access-control-allow-origin" not in service.web.get("/limits", headers={"Origin": "https://evil.example"}).headers


def test_the_counts_come_before_the_body(tmp_path: Path) -> None:
    """A visitor over the limit does not get to send 25 MB first, and nothing reaches the engine."""
    service = Service(tmp_path, answer=lambda request: httpx.Response(500), tries_per_visitor=1)
    service.upload()
    asked = len(service.asked)

    def body() -> Iterator[bytes]:
        raise AssertionError("the body was read")
        yield b""

    reply = service.web.post(f"/reviews/{TOKEN}", content=body(), headers=ME | {"Origin": SITE, "Content-Type": "multipart/form-data; boundary=b"})
    assert reply.status_code == 429 and len(service.asked) == asked


def test_when_the_budget_is_used_up_uploads_are_closed_with_a_date(tmp_path: Path) -> None:
    service = Service(tmp_path, answer=lambda request: httpx.Response(500))
    budget = Budget(day=f"{NOW:%Y-%m-%d}", month=f"{NOW:%Y-%m}", day_usd=10.0, month_usd=10.0, day_cap=10.0, month_cap=20.0, usd_per_page=0.05)
    write_budget(published(service.settings), budget)
    limits = service.web.get("/limits", headers=ME).json()
    tomorrow = NOW + timedelta(days=1)
    assert not limits["open"] and limits["pages"] == 0 and f"{tomorrow.day} {tomorrow:%B}" in limits["message"]
    reply = service.upload()
    assert reply.status_code == 429 and reply.json()["detail"] == limits["message"] and service.asked == []
    write_budget(published(service.settings), budget.model_copy(update={"day_usd": 9.0}))
    limits = service.web.get("/limits", headers=ME).json()
    assert limits["open"] and limits["pages"] == 20 and "20 pages" in limits["message"]  # open, and it says for how much


# ---- visitors who leave, or send very slowly ----

async def _raw(service: Service, *receives: Any, who: bytes = b"203.0.113.7") -> tuple[int | None, str]:
    """An upload whose body arrives as told: bytes, a pause in seconds, or None when the visitor leaves."""
    steps, sent = iter(receives), []

    async def receive() -> dict[str, Any]:
        step = next(steps)
        if isinstance(step, float):
            await asyncio.sleep(step)
            step = next(steps)
        return {"type": "http.disconnect"} if step is None else {"type": "http.request", "body": step, "more_body": True}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "path": f"/reviews/{TOKEN}", "raw_path": f"/reviews/{TOKEN}".encode(),
             "query_string": b"", "root_path": "", "scheme": "https", "server": ("gateway", 443), "client": ("10.0.0.4", 1),
             "headers": [(b"x-forwarded-for", who), (b"origin", SITE.encode()), (b"content-type", b"multipart/form-data; boundary=b")]}
    try:
        await service.web.app(scope, receive, send)  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001 - nobody is there to read an answer
        pass
    status = next((m["status"] for m in sent if m["type"] == "http.response.start"), None)
    return status, b"".join(m.get("body", b"") for m in sent).decode()


def test_a_visitor_who_leaves_in_the_middle_can_come_back(tmp_path: Path) -> None:
    service = Service(tmp_path, answer=lambda r: httpx.Response(200))
    asyncio.run(_raw(service, b"--b\r\n", None))
    assert [r for r in service.asked if r.method == "POST"] == []
    limits = service.web.get("/limits", headers=ME).json()
    assert limits["open"] and limits["reviews_left"] == 2  # not "your other review is still running"


def test_an_upload_that_takes_for_ever_is_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from spec_review.public import gateway as module
    monkeypatch.setattr(module, "UPLOAD_SECONDS", 0.05)
    service = Service(tmp_path, answer=lambda r: httpx.Response(200))
    status, text = asyncio.run(_raw(service, b"--b\r\n", 5.0, None))
    assert status == 408 and "longer than" in text
    assert service.web.get("/limits", headers=ME).json()["reviews_left"] == 2


def test_only_a_few_uploads_are_received_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from spec_review.public import gateway as module
    monkeypatch.setattr(module, "AT_ONCE", 1)
    service = Service(tmp_path, answer=lambda r: httpx.Response(200), tries_per_visitor=1)

    async def one_after_the_other() -> tuple[int | None, str]:
        slow = asyncio.create_task(_raw(service, b"--b\r\n", 0.3, None, who=b"203.0.113.8"))
        await asyncio.sleep(0.1)
        second = await _raw(service, b"--b\r\n", None)
        await slow
        return second

    status, text = asyncio.run(one_after_the_other())
    assert status == 503 and "try again" in text.lower()
    assert service.web.get("/limits", headers=ME).json()["open"]  # being turned away at the door costs no try


def test_a_few_slow_senders_do_not_keep_the_others_out(tmp_path: Path) -> None:
    """Security review, 2026-12-25: three of them held every place there was, for three minutes each."""
    service = Service(tmp_path, answer=lambda r: httpx.Response(200))

    async def among_slow_ones() -> tuple[int | None, str]:
        slow = [asyncio.create_task(_raw(service, b"--b\r\n", 0.4, None, who=f"198.51.100.{n}".encode())) for n in range(6)]
        await asyncio.sleep(0.1)
        mine = await _raw(service, b"--b\r\n", None)
        await asyncio.gather(*slow)
        return mine

    status, _ = asyncio.run(among_slow_ones())
    assert status != 503


# ---- when the engine does not answer ----

def test_the_engine_gets_the_key_and_the_files_and_nothing_about_the_visitor(tmp_path: Path) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200)
        return httpx.Response(202, json=json.loads(ReviewStatus(state="queued", title="x", files=["a.pdf"], pages=1, created=NOW,
                                                                updated=NOW, expires=NOW).model_dump_json()))
    service = Service(tmp_path, answer=answer)
    assert service.upload(who=ME | {"Cookie": "a=b", "Authorization": "Bearer x"}).status_code == 202
    token = service.token
    [request] = [r for r in service.asked if r.method == "POST"]
    assert request.url.path == f"/public/reviews/{token}" and request.headers["x-engine-key"] == KEY
    assert service.pdf in request.content and int(request.headers["content-length"]) == len(request.content)
    assert not {"x-forwarded-for", "cookie", "authorization", "origin"} & set(request.headers)


def test_an_engine_that_needs_a_minute_to_start_still_gets_the_files(tmp_path: Path) -> None:
    """Review, 2026-12-25: the gateway gave up after four tries in 18 seconds. An engine whose machine is new needs longer
    than that, so the first upload of a day could have failed."""
    asked = 0

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        asked += request.method == "GET"
        up = asked > 12
        return httpx.Response(503) if not up else httpx.Response(200) if request.method == "GET" else httpx.Response(202, json={"state": "queued"})
    service = Service(tmp_path, answer=answer)
    assert service.upload().status_code == 202
    assert len([r for r in service.asked if r.method == "POST"]) == 1  # the files go out once, to an engine that is there


def test_an_engine_that_never_starts_gets_no_files_and_the_visitor_is_told(tmp_path: Path) -> None:
    service = Service(tmp_path, answer=lambda r: httpx.Response(503))
    reply = service.upload()
    assert reply.status_code == 502 and "nothing was started" in reply.json()["detail"]
    assert [r for r in service.asked if r.method == "POST"] == []


@pytest.mark.parametrize("lost", [httpx.ReadTimeout("timed out"), httpx.RemoteProtocolError("closed"), httpx.Response(504)])
def test_when_nobody_knows_whether_it_started_the_site_is_not_told_that_it_did_not(tmp_path: Path, lost: Any) -> None:
    """Review, 2026-12-25: "nothing was started" was a guess, and it made the site forget the address of a review that was
    running. An answer without a sentence makes the site look for the review itself (site/upload.js, tookIt)."""
    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200)
        if isinstance(lost, httpx.Response):
            return lost
        raise lost
    service = Service(tmp_path, answer=answer)
    reply = service.upload()
    assert reply.status_code == 504 and not isinstance(reply.json().get("detail"), str)
    assert service.web.get("/limits", headers=ME).json()["reviews_left"] == 2  # it may never show up
    write_status(published(service.settings), service.token, ReviewStatus(
        state="done", title="x", files=["a.pdf"], pages=1, created=NOW, updated=NOW, expires=NOW + timedelta(days=7)))
    assert service.web.get("/limits", headers=ME).json()["reviews_left"] == 1  # it did


def test_an_engine_that_is_waking_up_is_asked_again(tmp_path: Path) -> None:
    replies = iter([httpx.Response(503), httpx.Response(502), httpx.Response(202, json={"state": "queued"})])
    service = Service(tmp_path, answer=lambda r: next(replies) if r.method == "POST" else httpx.Response(200))
    assert service.upload().status_code == 202
    posts = [r for r in service.asked if r.method == "POST"]
    assert len(posts) == 3 and len({r.url.path for r in posts}) == 1 and all(service.pdf in r.content for r in posts)


@pytest.mark.parametrize("answer", [
    lambda r: httpx.Response(500, json={"detail": "Something went wrong here. The owner can look it up as 1a2b."}),
    lambda r: httpx.Response(401, json={"detail": "This service answers only its own gateway."}),
    lambda r: httpx.Response(503, text="upstream connect error at 10.0.0.9"),
    lambda r: (_ for _ in ()).throw(httpx.ConnectError("connection refused to engine.internal")),
    lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("timed out"))])
def test_an_engine_in_trouble_is_a_plain_sentence_and_costs_no_review(tmp_path: Path, answer: Any) -> None:
    service = Service(tmp_path, answer=answer)
    reply = service.upload()
    assert reply.status_code == 502 and "try again" in reply.json()["detail"].lower()
    assert not re.search(r"engine|gateway|10\.0|internal|1a2b", reply.text)
    assert service.web.get("/limits", headers=ME).json()["reviews_left"] == 2


def test_a_review_that_started_although_the_answer_got_lost_is_not_lost(tmp_path: Path) -> None:
    """The visitor would pay for it with one of their two reviews and never see it."""
    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            write_status(tmp_path / "engine" / "published", request.url.path.rsplit("/", 1)[1], ReviewStatus(
                state="queued", title="Plant", files=["specs.pdf"], pages=2, created=NOW, updated=datetime.now(UTC), expires=NOW + timedelta(days=7)))
            raise httpx.ReadTimeout("timed out")
        return httpx.Response(200)
    service = Service(tmp_path, answer=answer)
    reply = service.upload()
    assert reply.status_code == 202 and reply.json()["title"] == "Plant"
    assert service.web.get(f"/reviews/{service.token}").status_code == 200


def test_drafts_from_an_engine_in_trouble(tmp_path: Path) -> None:
    service = Service(tmp_path, answer=lambda r: httpx.Response(500, json={"detail": "secret"}))
    write_status(published(service.settings), TOKEN, ReviewStatus(state="done", title="x", files=["a.pdf"], pages=1, created=NOW, updated=NOW,
                                                                  expires=NOW + timedelta(days=7)))
    reply = service.web.post(f"/reviews/{TOKEN}/drafts", json={"decisions": []}, headers=ME | {"Origin": SITE})
    assert reply.status_code == 502 and "secret" not in reply.text


def test_drafts_for_a_review_that_is_not_there_do_not_wake_the_engine(tmp_path: Path) -> None:
    service = Service(tmp_path, answer=lambda r: httpx.Response(200, json={}))
    for token in (TOKEN, "nope", "..%2f" + TOKEN):
        assert service.web.post(f"/reviews/{token}/drafts", json={"decisions": []}, headers=ME | {"Origin": SITE}).status_code == 404
    assert service.asked == []


def test_a_huge_list_of_decisions_is_refused(service: Service) -> None:
    token = service.reviewed()
    reply = service.web.post(f"/reviews/{token}/drafts", content=b"[" + b" " * 5_000_001, headers=ME | {"Origin": SITE, "Content-Type": "application/json"})
    assert reply.status_code == 413


# ---- what can be read, and what cannot ----

@pytest.mark.parametrize("path", [
    "", "/status.json", "/review/review.json", "/", "/pages/", "/pages/%2e%2e", "/pages/%2e%2e%2freview.json", "/pages/..%2f..%2f..%2fbudget.json",
    "/outputs/%2e%2e%2f%2e%2e%2fstatus.json", "/outputs/.hidden", "/outputs/a%00.pdf", "/drafts", "/drafts/abc", "/drafts/%2e%2e/review.json",
    "/drafts/0123456789abcdef/drafts.json", "/pages/C:%5cwindows", "/outputs/outputs.json",
    "/outputs/.hidden.pdf", "/outputs/..%5cup.pdf"])  # a file still being written, and a step up on a Windows share
def test_only_the_files_of_a_review_can_be_read(service: Service, path: str) -> None:
    token = service.reviewed()
    for name in (".hidden", ".hidden.pdf", "outputs.json", "..\\up.pdf"):
        (published(service.settings) / token / "review" / "outputs" / name).write_text("{}")
    reply = service.web.get(f"/reviews/{token}{path}")
    assert (reply.status_code == 200 and "state" in reply.json()) if path == "" else reply.status_code in (404, 405), path


def test_a_link_among_the_files_is_not_followed(service: Service, tmp_path: Path) -> None:
    token = service.reviewed()
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "secret.pdf").write_text("secret")
    folder = published(service.settings) / token
    (folder / "review" / "outputs" / "real.pdf").write_text("a real one")
    (folder / "review" / "outputs" / "secret.pdf").symlink_to(tmp_path / "private" / "secret.pdf")
    (folder / "drafts").mkdir(exist_ok=True)
    (folder / "drafts" / ("0" * 16)).symlink_to(tmp_path / "private", target_is_directory=True)
    assert service.web.get(f"/reviews/{token}/outputs/real.pdf").status_code == 200
    assert service.web.get(f"/reviews/{token}/outputs/secret.pdf").status_code == 404
    assert service.web.get(f"/reviews/{token}/drafts/{'0' * 16}/secret.pdf").status_code == 404


@pytest.mark.parametrize("state", ["queued", "running", "failed"])
def test_the_files_of_an_unfinished_review_stay_closed(service: Service, state: str) -> None:
    """They are written before the review is called done, and a review that failed may have left half of them."""
    token = service.reviewed()
    path = published(service.settings) / token / "status.json"
    status = ReviewStatus.model_validate_json(path.read_text())
    path.write_text(status.model_copy(update={"state": state, "updated": datetime.now(UTC)}).model_dump_json())
    for part in ("/review.json", "/outputs/compliance_matrix.xlsx"):
        reply = service.web.get(f"/reviews/{token}{part}")
        assert reply.status_code == 404 and "finished" in reply.json()["detail"]


def test_reviews_cannot_be_listed_or_guessed(service: Service) -> None:
    service.reviewed()
    for path in ("/", "/reviews", "/reviews/", f"/reviews/{OTHER}", "/reviews/budget.json", "/budget.json", "/docs", "/openapi.json", "/public/reviews"):
        assert service.web.get(path).status_code in (404, 405), path


def test_an_expired_review_is_gone_even_before_the_sweep(service: Service) -> None:
    token = service.reviewed()
    path = published(service.settings) / token / "status.json"
    status = ReviewStatus.model_validate_json(path.read_text())
    path.write_text(status.model_copy(update={"expires": datetime.now(UTC)}).model_dump_json())
    for part in ("", "/review.json", "/outputs/compliance_matrix.xlsx"):
        reply = service.web.get(f"/reviews/{token}{part}")
        assert reply.status_code == 404 and "deleted" in reply.json()["detail"]


def test_downloads_stop_at_the_limit(tmp_path: Path) -> None:
    service = Service(tmp_path, download_mb_per_visitor=1)
    token = service.reviewed()
    big = published(service.settings) / token / "review" / "outputs" / "compliance_matrix.xlsx"
    big.write_bytes(b"x" * 700_000)
    get = lambda who: service.web.get(f"/reviews/{token}/outputs/compliance_matrix.xlsx", headers=who).status_code  # noqa: E731
    assert [get(ME), get(ME), get(YOU)] == [200, 429, 200]


def _matrix(service: Service, token: str, size: int) -> str:
    """The address of a file of this size in the review."""
    (published(service.settings) / token / "review" / "outputs" / "compliance_matrix.xlsx").write_bytes(b"x" * size)
    return f"/reviews/{token}/outputs/compliance_matrix.xlsx"


def test_a_part_of_a_file_cannot_be_asked_for(service: Service) -> None:
    """A range of one byte used to count as the whole file. Now the whole file goes out, so the count is true."""
    path = _matrix(service, service.reviewed(), 300_000)
    for ask in ({"Range": "bytes=0-0"}, {"Range": "bytes=0-0,5-6"}, {"Range": "bytes=0-0", "If-Range": "x"}, {}):
        got = service.web.get(path, headers=ME | ask)
        assert got.status_code == 200 and len(got.content) == 300_000 and got.headers["accept-ranges"] == "none", ask


async def _breaks_off(service: Service, path: str, who: bytes) -> int:
    """A download the visitor breaks off at its first part. Returns the bytes that went out."""
    left, got = asyncio.Event(), 0

    async def receive() -> dict[str, Any]:
        await left.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        nonlocal got
        got += len(message.get("body", b""))
        if message["type"] == "http.response.body":
            left.set()
            await asyncio.sleep(0.01)

    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "GET", "path": path,
             "raw_path": path.encode(), "query_string": b"", "root_path": "", "scheme": "https", "server": ("gateway", 443), "client": ("10.0.0.4", 1),
             "headers": [(b"x-forwarded-for", who)]}
    await service.web.app(scope, receive, send)  # type: ignore[arg-type]
    return got


def test_a_download_that_is_broken_off_counts_for_what_went_out(tmp_path: Path) -> None:
    service = Service(tmp_path, download_mb=3, download_mb_per_visitor=2)
    path = _matrix(service, service.reviewed(), 1_900_000)
    for n in range(8):
        assert 0 < asyncio.run(_breaks_off(service, path, b"198.51.100.1")) < 140_000, n
    assert service.web.get(path, headers=ME).status_code == 200
    assert service.web.get(path, headers=YOU).status_code == 429  # that one went out whole


def test_when_the_files_are_used_up_the_review_stays_open(tmp_path: Path) -> None:
    service = Service(tmp_path, download_mb=1)
    token = service.reviewed()
    path = _matrix(service, token, 1_000_000)  # all there is, to the byte
    assert [service.web.get(path, headers=who).status_code for who in (YOU, ME)] == [200, 429]
    review = service.web.get(f"/reviews/{token}/review.json", headers=ME)
    assert review.status_code == 200
    assert service.web.get(f"/reviews/{token}/{review.json()['pages'][0]['src']}", headers=ME).status_code == 200


def test_every_answer_is_safe_to_open(service: Service) -> None:
    """The files come from strangers' PDFs, on an address of ours: a browser must never run anything in them."""
    token = service.reviewed()
    for path in ("/health", "/limits", f"/reviews/{token}", f"/reviews/{token}/review.json", f"/reviews/{token}/outputs/clarification_questions.md", "/nothing"):
        h = service.web.get(path).headers
        assert h["x-content-type-options"] == "nosniff" and "default-src 'none'" in h["content-security-policy"], path
        assert "sandbox" in h["content-security-policy"] and h["referrer-policy"] == "no-referrer", path
        assert "noindex" in h["x-robots-tag"] and "server" not in h, path
    assert service.web.get(f"/reviews/{token}").headers["cache-control"] == "no-store"
    assert "text/html" not in service.web.get(f"/reviews/{token}/outputs/clarification_questions.md").headers["content-type"]


# ---- the image it runs in ----

def test_the_gateway_loads_no_pdf_model_or_spreadsheet_code() -> None:
    code = ("import sys, spec_review.public.gateway;"
            "print([m for m in ('pymupdf','pdfplumber','openai','streamlit','numpy','openpyxl','docx','spec_review.config') if m in sys.modules])")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


@pytest.mark.parametrize("changes", [{"engine_key": "short"}, {"visitor_key": ""}, {"sites": ""}, {"sites": "*"}, {"engine_url": ""}])
def test_it_does_not_start_half_configured(tmp_path: Path, changes: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        create_gateway(gateway_settings(tmp_path, **changes))


def test_nothing_about_a_visitor_is_logged(service: Service, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(0, logger="spec_review.public"), caplog.at_level(0, logger="httpx"):
        token = service.reviewed()
        service.upload(("notes.txt", b"hello"))
    mine = [r.getMessage() for r in caplog.records if r.name.startswith("spec_review.public")]
    assert not [m for m in mine if token in m or "203.0.113" in m]
    assert on_disk(service.settings.uploads_dir / token) == ["specs.pdf"]
