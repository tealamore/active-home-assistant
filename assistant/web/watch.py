"""The watcher's calls. docs/web-server.md has the contract."""
from __future__ import annotations

from dataclasses import replace

from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import watcher
from . import fields
from .server import bad_field, read_json, route


def _videos(playing) -> tuple[watcher.Video, ...]:
    if playing is None:
        return ()
    if not isinstance(playing, list) or len(playing) > 50 or not all(isinstance(p, dict) for p in playing):
        raise bad_field("playing must be a list of video sites.")
    if not all(isinstance(p.get("in_front"), bool) for p in playing):
        raise bad_field("playing.in_front must be true or false.")
    return tuple(watcher.Video(fields.exact(p.get("site"), "playing.site", 253), p["in_front"],
                               fields.moment(p.get("since"), "playing.since")) for p in playing)


def _report(data: dict) -> watcher.Report:
    front = data.get("front")
    if not isinstance(front, dict) or front.get("kind") not in watcher.KINDS:
        raise bad_field(f"front.kind must be one of: {', '.join(watcher.KINDS)}.")
    if (seq := fields.whole(data.get("seq"), "seq", 0, 2**53)) is None:
        raise bad_field("seq is needed.")
    if not isinstance(stopping := data.get("stopping", False), bool):
        raise bad_field("stopping must be true or false.")
    report = watcher.Report(run_id=fields.uuid(data.get("run_id"), "run_id"), seq=seq,
                            sent_at=fields.moment(data.get("sent_at"), "sent_at"), stopping=stopping, kind=front["kind"],
                            videos=_videos(data.get("playing")),
                            idle_seconds=fields.whole(data.get("idle_seconds"), "idle_seconds", 0, 2**31 - 1) or 0)
    if report.kind != "game":
        return report   # any name that came with it is dropped here
    return replace(report, game=fields.typed(front.get("name"), "front.name"),
                   since=fields.moment(front.get("since"), "front.since"))


class Watch:
    def __init__(self, service):
        self.service = service

    async def state(self, request: Request):
        report, now = _report(await read_json(request)), request.app.state.now()
        async with request.app.state.pool.connection() as conn:
            # The key says which computer it is.
            await self.service.questions.reported(conn, request.state.device, report, now)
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
