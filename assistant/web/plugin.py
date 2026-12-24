"""The calls the Obsidian plugin (Asana Today) makes, answered in Asana's own shapes.

The plugin's API base URL points here instead of at Asana. Only the calls it makes are
answered, with only the fields it sends, and only for tasks it can see in its list, so
its key can do nothing else in Asana. Completions are saved first and sent later
(completion.py); a new due date or description goes straight on to Asana.
"""
from __future__ import annotations

import re
from datetime import date
from uuid import uuid4

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .. import completion
from ..asana.client import AsanaClient, AsanaError
from ..asana.sync import store_notes
from . import fields
from .server import ApiError, bad_field, error_response, read_json, route

FIELDS = {"gid", "name", "due_on", "completed", "projects.name", "projects.gid", "notes"}
MAX_NOTES = 65_535                                       # Asana's own limit, about
_OFFSET = re.compile(r"[A-Za-z0-9_.=+/:-]{1,2000}")      # Asana's paging token: opaque, but plain


def _query(request: Request, allowed: set[str]) -> dict[str, str]:
    pairs = request.query_params.multi_items()
    names = [name for name, _ in pairs]
    if not set(names) <= allowed or len(set(names)) != len(names):
        raise bad_field(f"Only these parameters are answered, once each: {', '.join(sorted(allowed))}.")
    return dict(pairs)


def _failed(e: AsanaError) -> Response:
    """Asana's answer when it refused something, as the plugin would have seen it. If it's the
    assistant that couldn't get in or through, that's a 502, not the plugin's fault."""
    if e.status is None or e.status in (401, 403) or e.status >= 500:
        return error_response(502, "asana_unavailable", f"{e}.")
    headers = {"Retry-After": "60"} if e.status == 429 else None
    return JSONResponse({"errors": [{"message": e.reason or str(e)}]}, e.status, headers)


def _due_on(value) -> str:
    try:
        if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
            raise ValueError
    except ValueError:
        raise bad_field("due_on must be a date like 2026-12-24.") from None
    return value


def _notes(value) -> str:
    if value == "":
        return value   # a description can be cleared
    if value is None:
        raise bad_field("notes must be text.")
    return fields.exact(value, "notes", MAX_NOTES)


class Plugin:
    def __init__(self, asana: AsanaClient | None, service):
        self.asana, self.service = asana, service
        self.listed: set[str] = set()   # tasks it was shown, which can be more than we copy (ASANA_PROJECT_GIDS)

    def _asana(self) -> AsanaClient:
        if self.asana is None:
            raise ApiError(503, "asana_off", "Asana is turned off (ASANA_ENABLED=false).")
        return self.asana

    async def me(self, request: Request):
        asana = self._asana()
        if _query(request, {"opt_fields"}).get("opt_fields", "workspaces.name") != "workspaces.name":
            raise bad_field("opt_fields can only be workspaces.name.")
        try:
            return {"data": await asana.me()}
        except AsanaError as e:
            return _failed(e)

    async def tasks(self, request: Request):
        asana = self._asana()
        q = _query(request, {"assignee", "workspace", "completed_since", "opt_fields", "limit", "offset"})
        if q.get("assignee") != "me" or q.get("completed_since") != "now":
            raise bad_field("Only assignee=me and completed_since=now are answered.")
        if not set(q.get("opt_fields", "name").split(",")) <= FIELDS:
            raise bad_field(f"opt_fields can only be: {', '.join(sorted(FIELDS))}.")
        limit = q.get("limit", "100")
        if not re.fullmatch(r"[1-9][0-9]?|100", limit):
            raise bad_field("limit must be 1 to 100.")
        if "offset" in q and not _OFFSET.fullmatch(q["offset"]):
            raise bad_field("offset must be the one from the previous page.")
        now = request.app.state.now()
        try:
            if q.get("workspace") != await asana.resolve_workspace():
                raise bad_field("That isn't the workspace the assistant uses.")
            page = await asana.my_open_tasks(int(limit), q.get("offset"))
        except AsanaError as e:
            return _failed(e)
        async with request.app.state.pool.connection() as conn:
            found = completion.apply_unsent(page.get("data", []), await completion.unsent(conn, now))
        tasks = [t for t in found if not t.get("completed")]
        self.listed |= {str(t["gid"]) for t in tasks}
        after = (page.get("next_page") or {}).get("offset")
        return {"data": [{"gid": str(t["gid"]), "name": t.get("name", ""), "due_on": t.get("due_on"),
                          "completed": False, "notes": t.get("notes") or "",
                          "projects": [{"gid": str(p.get("gid", "")), "name": p.get("name", "")}
                                       for p in t.get("projects") or []]} for t in tasks],
                "next_page": {"offset": after} if after else None}

    async def change(self, request: Request):
        asana = self._asana()
        gid = request.path_params["gid"]
        if not re.fullmatch(r"[0-9]{1,32}", gid):
            raise ApiError(404, "not_found", "There's no such task.")
        body = await read_json(request)
        data = body.get("data")
        if set(body) != {"data"} or not isinstance(data, dict) or len(data) != 1:
            raise bad_field('The body must be {"data": {...}} with one of completed, due_on or notes.')
        ((field, value),) = data.items()
        if field == "completed" and isinstance(value, bool):
            step = self._complete if value else self._undo
            args = ()
        elif field in ("due_on", "notes"):
            step, args = (self._move, (_due_on(value),)) if field == "due_on" else (self._describe, (_notes(value),))
        else:
            raise bad_field("Only completed, due_on or notes can be changed.")
        copied = await self._copied(request, gid)
        if not copied:
            await self.service.sync_once(request.app.state.now())   # it may be newer than our copy
            copied = await self._copied(request, gid)
            if not copied and gid not in self.listed:
                raise ApiError(404, "not_found", "There's no such task on your list.")
        try:
            await step(request, asana, gid, copied, *args)
        except AsanaError as e:
            return _failed(e)
        return {"data": {"gid": gid}}

    async def _copied(self, request: Request, gid: str) -> bool:
        async with request.app.state.pool.connection() as conn:
            cur = await conn.execute("SELECT 1 FROM tasks WHERE source = 'asana' AND external_id = %s", (gid,))
            return await cur.fetchone() is not None

    async def _complete(self, request: Request, asana: AsanaClient, gid: str, copied: bool) -> None:
        if copied and (await self._save(request, gid)
                       # We thought it was done, but it may have been reopened in Asana since our copy.
                       or await self.service.refresh(request.app.state.now()) and await self._save(request, gid)):
            return
        await asana.complete_task(gid)   # nothing here to save it on, so Asana has to say yes itself

    async def _save(self, request: Request, gid: str) -> bool:
        """Whether Asana will hear of it from us: now saved, or waiting to be sent already."""
        now = request.app.state.now()
        async with request.app.state.pool.connection() as conn:
            saved = await completion.save(conn, id=uuid4(), via="plugin", gid=gid, completed_at=now, now=now)
            return saved != completion.ALREADY or await completion.is_waiting(conn, gid)

    async def _undo(self, request: Request, asana: AsanaClient, gid: str, copied: bool) -> None:
        async with request.app.state.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT t.completed_at, (SELECT c.id FROM completions c WHERE c.task_gid = t.external_id"
                "  AND c.subtask IS NULL AND c.block_minutes IS NULL AND c.state <> 'undone'"
                "  ORDER BY c.received_at DESC LIMIT 1) AS id"
                " FROM tasks t WHERE t.source = 'asana' AND t.external_id = %s", (gid,))
            row = await cur.fetchone()
            if row is None:
                raise ApiError(409, "too_late", "Asana may already have that. Reopen it there.")
            if row["completed_at"] is None:
                return   # it's open already
            try:
                if row["id"] is None:   # completed in Asana itself
                    raise completion.NotCompleted("too_late", "Asana already has that. Reopen it there.")
                await completion.undo(conn, row["id"], request.app.state.now())
            except completion.NotCompleted as e:
                raise ApiError(409, "too_late", str(e)) from None

    async def _move(self, request: Request, asana: AsanaClient, gid: str, copied: bool, due_on: str) -> None:
        # Not during a sync: it may have read the old date already, and would put it back.
        async with self.service.sync_lock:
            await asana.set_due_on(gid, due_on)
            async with request.app.state.pool.connection() as conn:
                # Asana drops the time of day when it's given only a date.
                # Moving something that was due already makes it late: minutes done since then still count.
                today = request.app.state.now().astimezone(self.service.tz).date()
                await conn.execute(
                    "UPDATE tasks SET first_due_on = CASE WHEN due_on <= %(today)s AND %(to)s > due_on"
                    "   THEN COALESCE(first_due_on, due_on) WHEN %(to)s > first_due_on THEN first_due_on END,"
                    " due_on = %(to)s, due_at = NULL WHERE source = 'asana' AND external_id = %(gid)s",
                    {"today": today, "to": date.fromisoformat(due_on), "gid": gid})

    async def _describe(self, request: Request, asana: AsanaClient, gid: str, copied: bool, notes: str) -> None:
        async with self.service.sync_lock:   # as in _move; a pomodoro would even be counted twice
            await asana.set_notes(gid, notes)
            async with request.app.state.pool.connection() as conn:
                await store_notes(conn, gid, notes, request.app.state.now())


def routes(asana: AsanaClient | None, service) -> list[Route]:
    plugin = Plugin(asana, service)
    return [route("GET", "/asana/users/me", "plugin", plugin.me),
            route("GET", "/asana/tasks", "plugin", plugin.tasks),
            route("PUT", "/asana/tasks/{gid}", "plugin", plugin.change)]
