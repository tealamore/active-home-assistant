"""The watcher's calls. docs/web-server.md has the contract."""
from __future__ import annotations

from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import watcher
from . import fields
from .server import bad_field, read_json, route


def _flag(value, name: str) -> bool:
    if not isinstance(value, bool):
        raise bad_field(f"{name} must be true or false.")
    return value


def _report(data: dict) -> watcher.Report:
    front = data.get("front")
    if not isinstance(front, dict) or front.get("kind") not in watcher.KINDS:
        raise bad_field(f"front.kind must be one of: {', '.join(watcher.KINDS)}.")
    seq = fields.whole(data.get("seq"), "seq", 0, 2**53)
    if seq is None:
        raise bad_field("seq is needed.")
    return watcher.Report(
        run_id=fields.uuid(data.get("run_id"), "run_id"), seq=seq, sent_at=fields.moment(data.get("sent_at"), "sent_at"),
        stopping=_flag(data.get("stopping", False), "stopping"), kind=front["kind"],
        # Only a game's name is wanted. Any other is dropped here, whatever the watcher sends.
        game=fields.typed(front.get("name"), "front.name") if front["kind"] == "game" else None,
        since=fields.moment(front.get("since"), "front.since"))


class Watch:
    def __init__(self, service):
        self.service = service

    async def state(self, request: Request):
        """`playing` and `idle_seconds` are for videos, which come later."""
        report, now, questions = _report(await read_json(request)), request.app.state.now(), self.service.questions
        async with request.app.state.pool.connection() as conn:
            await questions.reported(conn, request.state.device, report, now)
            version = (await watcher.wanted(conn))["version"]
        # Straight away, because the PC may be about to go off. After the reply, because Google can be slow.
        return JSONResponse({"ok": True, "settings_version": version}, background=BackgroundTask(self._push, now))

    async def _push(self, now) -> None:
        try:
            await self.service.pusher.run(now)
        except Exception as e:
            await self.service.reporter.report("a push", e)

    async def settings(self, request: Request):
        async with request.app.state.pool.connection() as conn:
            return await watcher.wanted(conn)


def routes(service) -> list[Route]:
    watch = Watch(service)
    return [route("POST", "/v1/state", "watcher", watch.state),
            route("GET", "/v1/watcher/settings", "watcher", watch.settings)]
