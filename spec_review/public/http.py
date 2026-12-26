"""Guards both public apps put in front of their routes, as plain ASGI layers, so they act before a body is read."""

import hmac
import json
from collections.abc import Collection

from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

KEY_HEADER = "X-Engine-Key"
LEAST_KEY = 32  # characters; the deploy script makes 64
# Everything the gateway serves was made from a stranger's PDF. If a browser opens it as a page of its own, it may
# load nothing, run nothing, and tell no other site where it was.
SAFE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; sandbox",
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex, nofollow, noarchive",
    "Cross-Origin-Resource-Policy": "cross-origin", "Strict-Transport-Security": "max-age=31536000"}


def _header(scope: Scope, name: str) -> bytes | None:
    wanted = name.lower().encode()
    return next((value for key, value in scope["headers"] if key.lower() == wanted), None)


async def _refuse(send: Send, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                            (b"connection", b"close")]})  # the rest of the body is not wanted
    await send({"type": "http.response.body", "body": body})


class KeyRequired:
    """401 unless the request carries the engine's key. Only the gateway has it: other apps in the same environment
    can reach the engine's address too."""

    def __init__(self, app: ASGIApp, key: str, open_paths: Collection[str] = ("/health",)) -> None:
        if len(key.strip()) < LEAST_KEY:
            raise ValueError(f"the engine key needs at least {LEAST_KEY} characters (ENGINE_KEY)")
        self.app, self.key, self.open_paths = app, key.encode(), frozenset(open_paths)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] not in self.open_paths:
            if not hmac.compare_digest(_header(scope, KEY_HEADER) or b"", self.key):
                return await _refuse(send, 401, "This service answers only its own gateway.")
        await self.app(scope, receive, send)


class BodyLimit:
    """413 for a body over the limit: from Content-Length before a byte is read, and by counting, for a body that
    does not say its length."""

    def __init__(self, app: ASGIApp, limit: int, message: str) -> None:
        self.app, self.limit, self.message = app, limit, message

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        length = _header(scope, "content-length")
        if length is not None and not length.isdigit():
            return await _refuse(send, 400, "Content-Length is not a number.")
        if length is not None and (len(length) > 15 or int(length) > self.limit):
            return await _refuse(send, 413, self.message)
        received = 0

        async def counted() -> Message:
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > self.limit:  # FastAPI passes this class on as it is; any other error becomes "bad form"
                raise HTTPException(413, self.message)
            return message

        await self.app(scope, counted, send)


class SafeHeaders:
    """SAFE_HEADERS on every answer, and no caching unless the route asked for it."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.headers = [(k.lower().encode(), v.encode()) for k, v in SAFE_HEADERS.items()]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                own = list(message.get("headers", []))
                if not any(k.lower() == b"cache-control" for k, _ in own):
                    own.append((b"cache-control", b"no-store"))
                message = message | {"headers": own + self.headers}
            await send(message)

        await self.app(scope, receive, with_headers if scope["type"] == "http" else send)
