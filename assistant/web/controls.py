"""The app's controls: I'm free, rest, settings, status and copying Asana now."""
from __future__ import annotations

from datetime import datetime, time, timedelta

from starlette.requests import Request
from starlette.routing import Route

from .. import possible, settings, updates, views, weather
from ..bandit import shadow
from ..chore import BY_ITSELF
from ..timeutil import is_quiet, parse_clock, quiet_end
from . import fields
from .server import bad_field, read_json, route

# What the app calls each engine: bandit/shadow.py has its own names.
ENGINES = {"rules": "rules", "shadow": "shadow", "learned": "bandit"}
NAMES = {engine: name for name, engine in ENGINES.items()}


class Controls:
    def __init__(self, service):
        self.service, self.tz = service, service.tz

    async def free(self, request: Request):
        now, questions = request.app.state.now(), self.service.questions
        async with request.app.state.pool.connection() as conn:
            id = await questions.free(conn, now)
            return {"question": await questions.get(conn, id, now) if id else None}

    async def rest(self, request: Request):
        data, now = await read_json(request), request.app.state.now()
        minutes, tonight = fields.whole(data.get("minutes"), "minutes", 0, 7 * 24 * 60), data.get("tonight")
        if not (tonight is None or isinstance(tonight, bool)) or (minutes is None) == (not tonight):
            raise bad_field('Send either {"minutes": 120} or {"tonight": true}.')
        async with request.app.state.pool.connection() as conn:
            until = await _tonight_end(conn, now, self.tz) if tonight else now + timedelta(minutes=minutes)
            until = until if until > now else None
            await settings.put(conn, "rest_until", until and until.isoformat())
        return {"rest_until": views.utc(until)}

    async def change(self, request: Request):
        data = await read_json(request)
        changes = {}
        if data.get("quiet_hours") is not None:
            changes["quiet_hours"] = _quiet_hours(data["quiet_hours"])
        if data.get("nudge_engine") is not None:
            if not isinstance(data["nudge_engine"], str) or data["nudge_engine"] not in ENGINES:
                raise bad_field(f"nudge_engine must be one of: {', '.join(ENGINES)}.")
            changes["nudge_engine"] = ENGINES[data["nudge_engine"]]
        if data.get("updates") is not None:
            if data["updates"] not in ("on", "paused"):
                raise bad_field("updates must be on or paused.")
            changes["updates"] = data["updates"]
        if not changes:
            raise bad_field("Send quiet_hours, nudge_engine or updates.")
        async with request.app.state.pool.connection() as conn:
            for key, value in changes.items():
                await settings.put(conn, key, value)
            return await self._status(conn, request.app.state.now())

    async def status(self, request: Request):
        async with request.app.state.pool.connection() as conn:
            return await self._status(conn, request.app.state.now())

    async def sync(self, request: Request):
        ok = await self.service.copy.refresh(request.app.state.now())
        return {"status": "ok" if ok else "failed", "last_sync": views.utc(self.service.copy.monitor.last_success)}

    async def _status(self, conn, now: datetime) -> dict:
        start, end = await settings.quiet_hours(conn)
        rest = await settings.rest_until(conn)
        copy, monitor, phone = self.service.copy, self.service.copy.monitor, self.service.pusher.phone
        return {"rest_until": views.utc(rest) if rest and rest > now else None,
                "quiet_hours": {"start": f"{start:%H:%M}", "end": f"{end:%H:%M}"},
                "quiet_now": is_quiet(now, start, end, self.tz),
                "nudges_today": await _nudges_today(conn, now, self.tz),
                "nudge_engine": NAMES[await shadow.engine(conn)],
                "asana": {"on": copy.asana is not None, "last_sync": views.utc(monitor.last_success),
                          "failures": monitor.failures},
                "pushes": "off" if phone.firebase is None else "refused" if phone.refused else "on",
                "at_home": await possible.is_home(conn, now),
                "weather_updated_at": views.utc(await weather.last_fetch(conn)),
                "updates": "paused" if await updates.paused(conn) else "on",
                "versions": [{**v, "seen_at": views.utc(v["seen_at"])} for v in await updates.versions(conn)]}


async def _nudges_today(conn, now: datetime, tz) -> int:
    midnight = datetime.combine(now.astimezone(tz).date(), time(), tzinfo=tz)
    cur = await conn.execute("SELECT count(*) AS n FROM suggestions WHERE rule = %s AND sent_at >= %s", (BY_ITSELF, midnight))
    return (await cur.fetchone())["n"]


async def _tonight_end(conn, now: datetime, tz) -> datetime:
    """The end of the next quiet hours (tomorrow morning, normally)."""
    start, end = await settings.quiet_hours(conn)
    if is_quiet(now, start, end, tz):
        return quiet_end(now, start, end, tz)
    local = now.astimezone(tz)
    next_start = datetime.combine(local.date(), start, tzinfo=tz)
    if next_start <= local:
        next_start += timedelta(days=1)
    return quiet_end(next_start, start, end, tz)


def _quiet_hours(value) -> dict[str, str]:
    clocks: list[time | None] = [None, None]
    if isinstance(value, dict):
        clocks = [parse_clock(v) if isinstance(v, str) else None for v in (value.get("start"), value.get("end"))]
    if None in clocks or clocks[0] == clocks[1]:
        raise bad_field('quiet_hours must be two different times, like {"start": "23:00", "end": "08:00"}.')
    return {"start": f"{clocks[0]:%H:%M}", "end": f"{clocks[1]:%H:%M}"}


def routes(service) -> list[Route]:
    controls = Controls(service)
    return [route("POST", "/v1/free", "app", controls.free),
            route("PUT", "/v1/rest", "app", controls.rest),
            route("PUT", "/v1/settings", "app", controls.change),
            route("GET", "/v1/status", "app", controls.status),
            route("POST", "/v1/sync", "app", controls.sync)]
