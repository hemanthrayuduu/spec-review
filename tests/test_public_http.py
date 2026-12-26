"""The guards in front of both public apps: a key before anything is read, and a body that cannot grow past its limit."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from typing import Annotated, Any

import pytest
from fastapi import FastAPI, File, Request, UploadFile
from fastapi.testclient import TestClient

from spec_review.public.http import KEY_HEADER, BodyLimit, KeyRequired

KEY = "k" * 40
TOO_BIG = "The upload is over 1 KB."


def _app(limit: int = 1024) -> FastAPI:
    app = FastAPI()
    app.state.seen = []

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/raw")
    async def raw(request: Request) -> dict[str, int]:
        app.state.seen.append("raw")
        return {"bytes": sum([len(chunk) async for chunk in request.stream()])}

    @app.post("/form")
    def form(files: Annotated[list[UploadFile], File()]) -> dict[str, int]:
        app.state.seen.append("form")
        return {"files": len(files)}

    app.add_middleware(BodyLimit, limit=limit, message=TOO_BIG)
    app.add_middleware(KeyRequired, key=KEY)
    return app


@pytest.fixture
def client() -> TestClient:
    return TestClient(_app())


def _chunks(total: int) -> Iterator[bytes]:
    """A body sent in pieces, so there is no Content-Length to go by."""
    for _ in range(total // 256):
        yield b"x" * 256


@pytest.mark.parametrize("headers", [{}, {KEY_HEADER: ""}, {KEY_HEADER: KEY[:-1]}, {KEY_HEADER: KEY + "k"},
                                     {KEY_HEADER: "clé"}, {"Authorization": f"Bearer {KEY}"}])
def test_every_route_but_health_wants_the_key_before_it_reads_anything(client: TestClient, headers: dict[str, str]) -> None:
    raw_headers = {k: v.encode("latin-1") for k, v in headers.items()}
    reply = client.post("/raw", content=b"x", headers=raw_headers)  # type: ignore[arg-type]
    assert reply.status_code == 401 and client.app.state.seen == []  # type: ignore[attr-defined]
    assert client.get("/nothing-here", headers=raw_headers).status_code == 401  # type: ignore[arg-type]
    assert client.get("/health").status_code == 200


def test_the_right_key_gets_in(client: TestClient) -> None:
    assert client.post("/raw", content=b"x" * 10, headers={KEY_HEADER: KEY}).json() == {"bytes": 10}


def test_an_engine_without_a_real_key_does_not_start() -> None:
    for key in ("", "short", " " * 40):
        with pytest.raises(ValueError, match="32"):
            KeyRequired(_app(), key=key)


def test_a_body_at_the_limit_is_taken_and_one_byte_more_is_not(client: TestClient) -> None:
    headers = {KEY_HEADER: KEY}
    assert client.post("/raw", content=b"x" * 1024, headers=headers).json() == {"bytes": 1024}
    over = client.post("/raw", content=b"x" * 1025, headers=headers)
    assert over.status_code == 413 and over.json() == {"detail": TOO_BIG}
    assert client.app.state.seen == ["raw"]  # refused from Content-Length, before the route


def test_a_body_without_a_length_is_counted_as_it_comes(client: TestClient) -> None:
    headers = {KEY_HEADER: KEY}
    assert client.post("/raw", content=_chunks(1024), headers=headers).json() == {"bytes": 1024}
    over = client.post("/raw", content=_chunks(4096), headers=headers)
    assert over.status_code == 413 and over.json() == {"detail": TOO_BIG}


def test_a_form_that_grows_past_the_limit_is_a_413_and_not_a_parse_error(client: TestClient) -> None:
    head = b'--b\r\nContent-Disposition: form-data; name="files"; filename="a.pdf"\r\n\r\n'

    def body() -> Iterator[bytes]:
        yield head
        yield from _chunks(8192)

    reply = client.post("/form", content=body(), headers={KEY_HEADER: KEY, "Content-Type": "multipart/form-data; boundary=b"})
    assert reply.status_code == 413 and client.app.state.seen == []  # type: ignore[attr-defined]


@pytest.mark.parametrize(("length", "status"), [(b"-5", 400), (b"many", 400), (b"1e9", 400), (b"", 400), (b"9" * 5000, 413)])
def test_a_content_length_that_makes_no_sense_is_refused(length: bytes, status: int) -> None:
    """Straight at the middleware, because a client library would not send this. Python refuses to read 5,000 digits."""
    sent: list[dict[str, Any]] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        raise AssertionError("the app must not be reached")

    async def receive() -> dict[str, Any]:
        raise AssertionError("the body must not be read")

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/raw", "headers": [(b"content-length", length)]}
    asyncio.run(BodyLimit(inner, limit=10, message=TOO_BIG)(scope, receive, send))
    assert sent[0]["status"] == status


def test_a_false_content_length_does_not_get_past_the_count() -> None:
    """Servers cut the body at Content-Length, but the count does not rely on it."""
    sent: list[dict[str, Any]] = []

    async def stream() -> AsyncIterator[dict[str, Any]]:
        for _ in range(5):
            yield {"type": "http.request", "body": b"x" * 256, "more_body": True}

    parts = stream()

    async def receive() -> dict[str, Any]:
        return await anext(parts)

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    app = FastAPI()

    @app.post("/raw")
    async def raw(request: Request) -> dict[str, int]:
        return {"bytes": sum([len(chunk) async for chunk in request.stream()])}

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "path": "/raw",
             "raw_path": b"/raw", "query_string": b"", "root_path": "", "scheme": "http", "server": ("t", 80),
             "client": ("t", 1), "headers": [(b"content-length", b"10")]}
    asyncio.run(BodyLimit(app, limit=1024, message=TOO_BIG)(scope, receive, send))
    assert sent[0]["status"] == 413
