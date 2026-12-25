"""Handing out new versions, and the updater's calls. docs/web-server.md has the contract."""
from __future__ import annotations

import asyncio

from starlette.requests import Request
from starlette.responses import StreamingResponse
from starlette.routing import Route

from .. import updates, views
from .server import LOCAL_HOSTS, ApiError, bad_field, read_json, route

ADDON_ID = "pc-watcher-tabs@tealamore"
CHUNK = 64 * 1024
TYPES = {"app": "application/vnd.android.package-archive", "watcher": "application/zip", "addon": "application/x-xpinstall"}


def _version(text: str) -> int | None:
    """A version in an address."""
    return updates.number(int(text)) if text.isascii() and text.isdigit() and len(text) < 11 else None


async def _file(build: updates.Build, part: str, request: Request) -> StreamingResponse:
    """The build, a piece at a time."""
    async def pieces():
        with build.file.open("rb") as f:
            while piece := await asyncio.to_thread(f.read, CHUNK):
                # A slow phone may take minutes. The server gives up only once nothing gets through.
                request.scope["moved_at"] = asyncio.get_running_loop().time()
                yield piece
    return StreamingResponse(pieces(), media_type=TYPES[part], headers={"Content-Length": str(build.size)})


class Updates:
    def __init__(self, builds: updates.Builds, service):
        self.builds, self.service = builds, service

    async def _newest(self, part: str, paused: bool) -> updates.Build | None:
        return None if paused else await asyncio.to_thread(self.builds.newest, part)

    def offer(self, part: str):
        async def newest(request: Request):
            have = request.query_params.get("have")
            # 0 is one that you installed by hand.
            if have is not None and (have := 0 if have == "0" else _version(have)) is None:
                raise bad_field("have must be a version number.")
            async with request.app.state.pool.connection() as conn:
                if have is not None:
                    await updates.saw(conn, part, request.state.device, have, request.app.state.now())
                paused = await updates.paused(conn)
            build = await self._newest(part, paused)
            if build is None or build.version <= (have or 0):
                return {"version": None}
            return {"version": build.version, "sha256": build.sha256, "size": build.size}
        return newest

    def file(self, part: str):
        async def send(request: Request):
            version = _version(request.path_params["version"])
            build = version and await asyncio.to_thread(self.builds.get, part, version)
            if not build:
                raise ApiError(404, "not_found", "There's no such version.")
            return await _file(build, part, request)
        return send

    async def for_firefox(self, request: Request):
        """Mozilla's update list. An empty one means there's nothing new."""
        async with request.app.state.pool.connection() as conn:
            paused = await updates.paused(conn)
        build = await self._newest("addon", paused)
        found = []
        if build is not None:
            host = request.headers["host"]   # one of ours: anything else was refused already
            scheme = "http" if host.partition(":")[0] in LOCAL_HOSTS else "https"
            found = [{"version": f"1.0.{build.version}", "update_hash": f"sha256:{build.sha256}",
                      "update_link": f"{scheme}://{host}/updates/addon/{build.version}.xpi"}]
        return {"addons": {ADDON_ID: {"updates": found}}}

    async def restart_ok(self, request: Request):
        now = request.app.state.now()
        async with request.app.state.pool.connection() as conn:
            if await updates.paused(conn):
                return {"ok": False, "after": None}
            after = await updates.in_the_way(conn, now)
        return {"ok": True} if after is None else {"ok": False, "after": views.utc(after)}

    async def result(self, request: Request):
        data = await read_json(request)
        part, version, status = data.get("part"), updates.number(data.get("version")), data.get("status")
        if part not in updates.PARTS:
            raise bad_field(f"part must be one of: {', '.join(updates.PARTS)}.")
        if version is None or status not in ("updated", "rolled_back", "failed"):
            raise bad_field("version must be a version number, and status updated, rolled_back or failed.")
        async with request.app.state.pool.connection() as conn:
            news = await updates.result(conn, part, version, status, request.app.state.now(), late=data.get("late") is True)
        if news is not None:
            await self.service.tell(news)


def routes(builds: updates.Builds, service) -> list[Route]:
    calls = Updates(builds, service)
    return [*(r for part in ("app", "watcher") for r in (
                route("GET", f"/v1/updates/{part}", part, calls.offer(part)),
                route("GET", f"/v1/updates/{part}/{{version}}/file", part, calls.file(part)))),
            route("GET", "/updates/addon.json", None, calls.for_firefox),
            route("GET", "/updates/addon/{version}.xpi", None, calls.file("addon")),
            route("GET", "/v1/restart-ok", "updater", calls.restart_ok),
            route("POST", "/v1/updates/result", "updater", calls.result)]
