"""The watcher's calls. docs/web-server.md has the contract."""
from __future__ import annotations

from dataclasses import replace

from starlette.requests import Request
from starlette.routing import Route

from .. import watcher
from . import fields
from .server import bad_field, read_json, route


def _report(data: dict) -> watcher.Report:
    front = data.get("front")
    if not isinstance(front, dict) or front.get("kind") not in watcher.KINDS:
        raise bad_field(f"front.kind must be one of: {', '.join(watcher.KINDS)}.")
    if (seq := fields.whole(data.get("seq"), "seq", 0, 2**53)) is None:
        raise bad_field("seq is needed.")
    if not isinstance(stopping := data.get("stopping", False), bool):
        raise bad_field("stopping must be true or false.")
    report = watcher.Report(run_id=fields.uuid(data.get("run_id"), "run_id"), seq=seq,
                            sent_at=fields.moment(data.get("sent_at"), "sent_at"), stopping=stopping, kind=front["kind"])
    if report.kind != "game":
        return report   # any name that came with it is dropped here
    return replace(report, game=fields.typed(front.get("name"), "front.name"),
                   since=fields.moment(front.get("since"), "front.since"))


async def state(request: Request):
    """`playing` and `idle_seconds` are for videos, which come later."""
    report, now = _report(await read_json(request)), request.app.state.now()
    async with request.app.state.pool.connection() as conn:
        # The key says which computer it is.
        await watcher.save(conn, request.state.device, report, now)
        return {"ok": True, "settings_version": (await watcher.wanted(conn))["version"]}


async def settings(request: Request):
    async with request.app.state.pool.connection() as conn:
        return await watcher.wanted(conn)


def routes() -> list[Route]:
    return [route("POST", "/v1/state", "watcher", state),
            route("GET", "/v1/watcher/settings", "watcher", settings)]
