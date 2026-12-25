"""Routing, keys and errors for every call.

A call belongs to one program (`part`), and only that program's key opens it: no
key or a wrong one gets 401, another program's gets 403. Errors always look like
{"error": {"code": "...", "message": "..."}}. Clients retry a 5xx and never a 4xx
(except 429, after Retry-After), so a handler raises ApiError only for a request
that can't succeed as it is. docs/web-server.md says what this protects against.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import socket
import time
from collections.abc import Awaitable, Callable, Hashable
from datetime import datetime, timezone
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send
from uvicorn.protocols.http.h11_impl import H11Protocol

from .. import keys

log = logging.getLogger(__name__)

MAX_BODY = 256 * 1024
BODY_SECONDS = 10             # a body that takes longer to arrive is given up on
MAX_CONNECTIONS = 50          # at once; more get a 503
QUIET_SECONDS = 10            # a connection that makes no call for this long is closed
CALL_SECONDS = 120            # and so is one whose call takes this long. Asana can take a while.
CALLS_PER_MINUTE = 600        # per program: far above normal use, it only stops a runaway loop
WRONG_KEYS_PER_MINUTE = 20
LOCAL_HOSTS = ("127.0.0.1", "localhost")
# Where Obsidian itself runs (desktop, iOS, Android). A website's origin is never one of these.
APP_ORIGINS = ("app://obsidian.md", "capacitor://localhost", "http://localhost")
# handler(request) -> what to send as JSON, None for an empty 204, or a Response as is.
Handler = Callable[[Request], Awaitable[Any]]


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def bad_field(message: str) -> ApiError:
    return ApiError(400, "bad_field", message)


def error_response(status: int, code: str, message: str) -> JSONResponse:
    headers = {401: {"WWW-Authenticate": "Bearer"}, 429: {"Retry-After": "60"}}.get(status)
    return JSONResponse({"error": {"code": code, "message": message}}, status, headers)


class Limiter:
    """At most `per_minute` calls a minute for each caller, refilled steadily."""

    def __init__(self, per_minute: int, clock=time.monotonic):
        self.per_minute, self.clock = per_minute, clock
        self._left: dict[Hashable, tuple[float, float]] = {}   # caller -> (calls left, as of when)

    def allow(self, caller: Hashable) -> bool:
        now = self.clock()
        left, since = self._left.get(caller, (self.per_minute, now))
        left = min(self.per_minute, left + (now - since) * self.per_minute / 60)
        allowed = left >= 1
        self._left[caller] = (left - 1 if allowed else left, now)
        return allowed


class LocalOnly:
    """Keep websites out, before anything else runs.

    A page in your browser can send requests to 127.0.0.1. The browser marks those with the page's
    Origin or, for a plain GET like an image, only with Sec-Fetch-Site. A page can also point its own
    domain at 127.0.0.1, which shows in the Host header."""

    def __init__(self, app: ASGIApp, hosts: tuple[str, ...]):
        self.app, self.hosts = app, {h.casefold() for h in (*LOCAL_HOSTS, *hosts)}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return   # no WebSockets here
        headers = Request(scope).headers
        host = headers.get("host", "").casefold()
        name, _, port = host.rpartition(":")
        origins = headers.getlist("origin")
        if (name if name and port.isdigit() else host) not in self.hosts:
            response = error_response(403, "bad_host", "This address isn't one of the assistant's. See API_HOSTS.")
        elif (any(origin not in APP_ORIGINS for origin in origins)
              or (not origins and headers.get("sec-fetch-site") in ("cross-site", "same-site"))):
            response = error_response(403, "bad_origin", "Websites can't call the assistant.")
        else:
            return await self.app(scope, receive, send)
        await response(scope, receive, send)


async def _authorize(request: Request, part: str) -> None:
    scheme, _, key = request.headers.get("authorization", "").partition(" ")
    owner = None
    if scheme.lower() == "bearer" and key.strip():
        async with request.app.state.pool.connection() as conn:
            owner = await keys.owner(conn, key.strip())
    if owner is None:
        # The right key still gets in while someone is guessing, so guessing can't lock you out.
        if not request.app.state.wrong_keys.allow("all"):
            raise ApiError(429, "slow_down", "Too many wrong keys. Try again in a minute.")
        raise ApiError(401, "bad_key", "Missing or wrong key.")
    if not request.app.state.calls.allow(owner):
        raise ApiError(429, "slow_down", "Too many calls. Try again in a minute.")
    if owner[0] != part:
        raise ApiError(403, "wrong_part", f"The {owner[0]}'s key can't be used here.")
    request.state.device = owner[1]


def _sound(value: Any) -> bool:
    """Python reads more than can be stored or sent back: NaN, 1e999 as infinity, NUL characters
    (which Postgres refuses) and halves of a character. Clients would retry the 500 forever."""
    if isinstance(value, str):
        return "\0" not in value and not any("\ud800" <= c <= "\udfff" for c in value)
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_sound(k) and _sound(v) for k, v in value.items())
    return not isinstance(value, list) or all(map(_sound, value))


async def read_json(request: Request) -> dict:
    """The body as an object, holding only values that are safe to store. Counted while it arrives, since Content-Length can be missing or wrong."""
    body = bytearray()
    try:
        async with asyncio.timeout(BODY_SECONDS):
            async for chunk in request.stream():
                body += chunk
                if len(body) > MAX_BODY:
                    raise ApiError(413, "too_large", "The body is over 256 KB.")
    except TimeoutError:
        raise ApiError(408, "too_slow", "The body took too long to arrive.") from None
    try:
        data = json.loads(body)
        sound = isinstance(data, dict) and _sound(data)
    except (ValueError, RecursionError):
        sound = False
    if not sound:
        raise bad_field("The body must be a JSON object, with ordinary text and numbers.")
    return data


def route(method: str, path: str, part: str | None, handler: Handler) -> Route:
    """One call. `part` is the program that may make it, or None if it needs no key."""
    async def endpoint(request: Request) -> Response:
        try:
            if part is not None:
                await _authorize(request, part)
            result = await handler(request)
            if isinstance(result, Response):
                return result
            return Response(status_code=204) if result is None else JSONResponse(result)
        except ApiError as e:
            return error_response(e.status, e.code, e.message)
        except ClientDisconnect:
            return Response(status_code=400)  # nobody is there to read it
        except Exception as e:
            # Only the path's pattern is reported: a real path can hold an id.
            await request.app.state.reporter.report(f"the web call {method} {path}", e)
            return error_response(500, "internal", "Something went wrong here. Try again.")
    return Route(path, endpoint, methods=[method])


async def _http_error(request: Request, exc: HTTPException) -> Response:
    code = {404: "not_found", 405: "wrong_method"}.get(exc.status_code, "bad_request")
    return error_response(exc.status_code, code, str(exc.detail))


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


async def health(request: Request) -> dict:
    return {"ok": True, "version": request.app.state.version}


def build_api(pool, reporter, routes: list[Route] = (), hosts: tuple[str, ...] = (), version: int = 0) -> Starlette:
    """`hosts` are names the assistant is reached by, besides this machine's own."""
    api = Starlette(routes=[route("GET", "/v1/health", None, health), *routes],
                    middleware=[Middleware(LocalOnly, hosts=hosts)],
                    exception_handlers={HTTPException: _http_error})
    api.router.redirect_slashes = False   # /v1/health/ is a 404, not a redirect built from the Host header
    api.state.pool, api.state.reporter, api.state.now = pool, reporter, now_utc
    api.state.version = version
    api.state.calls, api.state.wrong_keys = Limiter(CALLS_PER_MINUTE), Limiter(WRONG_KEYS_PER_MINUTE)
    return api


class Connection(H11Protocol):
    """Closes a connection that goes quiet. uvicorn waits forever for the first call, and for the rest
    of a body it no longer needs, so a few dozen silent connections would keep everyone else out."""

    def connection_made(self, transport) -> None:
        super().connection_made(transport)
        self._call, self._since = None, self.loop.time()
        self._look()

    def _look(self) -> None:
        if self.transport.is_closing():
            return
        now = self.loop.time()
        if self.cycle is not self._call:
            self._call, self._since = self.cycle, now   # it made a call since the last look
        answering = self.cycle is not None and not self.cycle.response_complete
        if answering:   # a download says when its last piece went out
            self._since = max(self._since, self.cycle.scope.get("moved_at", 0))
        if now - self._since < (CALL_SECONDS if answering else QUIET_SECONDS):
            self.loop.call_later(QUIET_SECONDS / 4, self._look)
        else:
            self.transport.abort()   # not close(), which waits for a reader that may never read


async def serve(api: Starlette, host: str, port: int) -> None:
    """Answer calls until the process is told to stop. A port that's taken raises OSError, so the
    caller can report it and try again while Telegram and the timers carry on."""
    sock = socket.create_server((host, port))
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)   # otherwise every reply waits 40 ms for the end of itself
    config = uvicorn.Config(api, http=Connection, log_config=None, access_log=False, server_header=False,
                            timeout_graceful_shutdown=5, lifespan="off", ws="none", proxy_headers=False,
                            limit_concurrency=MAX_CONNECTIONS)
    log.info("web server listening on %s:%s", *sock.getsockname()[:2])
    try:
        await uvicorn.Server(config).serve(sockets=[sock])
    finally:
        sock.close()
