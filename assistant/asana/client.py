"""Minimal Asana API client: read tasks; add one; complete, move or describe one.

Requests only ever go to Asana's API, with the token in the Authorization
header. Task gids are checked to be numeric before being put in a URL.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import httpx

API = "https://app.asana.com/api/1.0"
TASK_FIELDS = ",".join([
    "name", "notes", "due_on", "due_at", "completed", "completed_at", "modified_at",
    "permalink_url", "memberships.project.name",  # project gid comes back too
])
_GID = re.compile(r"^\d{1,32}$")


class AsanaError(Exception):
    def __init__(self, message: str, transient: bool = False, status: int | None = None, reason: str = ""):
        super().__init__(message)
        self.transient = transient  # worth retrying: network trouble, 429, or a 5xx
        self.status = status        # Asana's HTTP status, if it answered
        self.reason = reason        # Asana's own words. Only for the plugin: they can quote a task.


def _status_error(status: int, what: str, reason: str = "") -> AsanaError:
    return AsanaError(f"Asana returned {status}{what}", transient=status == 429 or status >= 500,
                      status=status, reason=reason)


def _reason(response: httpx.Response) -> str:
    try:
        return "; ".join(str(e["message"]) for e in response.json()["errors"])[:500]
    except (ValueError, KeyError, TypeError):
        return ""


def _body(response: httpx.Response) -> dict:
    """Asana's answer. Anything else, like a hotel's login page or a broken proxy's, is worth another try."""
    try:
        body = response.json()
        if isinstance(body["data"], (dict, list)):
            return body
    except (ValueError, KeyError, TypeError):
        pass
    raise AsanaError("the answer wasn't from Asana", transient=True)


def check_gid(gid: str) -> str:
    if not _GID.match(str(gid)):
        raise AsanaError("invalid Asana id")
    return str(gid)


class AsanaClient:
    def __init__(self, token: str, workspace_gid: str | None = None,
                 project_gids: tuple[str, ...] = (), transport: httpx.AsyncBaseTransport | None = None):
        self._http = httpx.AsyncClient(
            base_url=API,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=30,
            transport=transport,
        )
        self.workspace_gid = check_gid(workspace_gid) if workspace_gid else None
        self.project_gids = tuple(check_gid(g) for g in project_gids)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _get(self, path: str, params: dict) -> dict:
        try:
            r = await self._http.get(path, params=params)
        except httpx.HTTPError as e:
            raise AsanaError(f"network error: {type(e).__name__}", transient=True) from None
        if r.status_code != 200:
            raise _status_error(r.status_code, f" for {path.split('?')[0]}")
        return _body(r)

    async def _paged(self, path: str, params: dict) -> list[dict]:
        out: list[dict] = []
        params = {**params, "limit": 100}  # Asana's maximum page size
        for _ in range(100):  # our own safety stop (10,000 tasks), so a bad API response can't loop forever
            body = await self._get(path, params)
            out.extend(body.get("data", []))
            nxt = (body.get("next_page") or {}).get("offset")
            if not nxt:
                return out
            params["offset"] = nxt
        raise AsanaError("too many pages")

    async def resolve_workspace(self) -> str:
        if self.workspace_gid:
            return self.workspace_gid
        body = await self._get("/users/me", {"opt_fields": "workspaces.name"})
        spaces = body.get("data", {}).get("workspaces", [])
        if len(spaces) != 1:
            listing = ", ".join(f"{w.get('name')} ({w.get('gid')})" for w in spaces)
            raise AsanaError(f"set ASANA_WORKSPACE_GID; you belong to: {listing or 'no workspaces'}")
        self.workspace_gid = check_gid(spaces[0]["gid"])
        return self.workspace_gid

    async def fetch_tasks(self, now: datetime | None = None) -> list[dict]:
        """Incomplete tasks plus those completed in the last 30 days (for Gap: checks)."""
        now = now or datetime.now(timezone.utc)
        since = (now - timedelta(days=30)).isoformat()
        common = {"opt_fields": TASK_FIELDS, "completed_since": since}
        if self.project_gids:
            tasks: dict[str, dict] = {}
            for gid in self.project_gids:
                for t in await self._paged(f"/projects/{gid}/tasks", common):
                    tasks[t["gid"]] = t
            return list(tasks.values())
        ws = await self.resolve_workspace()
        return await self._paged("/tasks", {**common, "assignee": "me", "workspace": ws})

    async def create_task(self, name: str, due_on: str) -> dict:
        """A new task assigned to you. Asking again makes another one."""
        # With ASANA_PROJECT_GIDS set, only what's in those projects is copied.
        place = {"projects": [self.project_gids[0]]} if self.project_gids else {"workspace": await self.resolve_workspace()}
        body = await self._write("POST", "/tasks", {"name": name, "due_on": due_on, "assignee": "me", **place},
                                 {"opt_fields": TASK_FIELDS})
        return body["data"]

    async def tasks_since(self, since: datetime) -> list[dict]:
        """The tasks where `create_task` puts them that are open, or were completed after `since`."""
        params = {"completed_since": since.isoformat(), "opt_fields": f"{TASK_FIELDS},created_at"}
        if self.project_gids:
            return await self._paged(f"/projects/{self.project_gids[0]}/tasks", params)
        return await self._paged("/tasks", {**params, "assignee": "me", "workspace": await self.resolve_workspace()})

    async def complete_task(self, gid: str) -> None:
        await self._put(gid, {"completed": True})

    async def get_notes(self, gid: str) -> str:
        body = await self._get(f"/tasks/{check_gid(gid)}", {"opt_fields": "notes"})
        return body.get("data", {}).get("notes") or ""

    async def reopen_task(self, gid: str) -> None:
        await self._put(gid, {"completed": False})

    async def set_notes(self, gid: str, notes: str) -> None:
        await self._put(gid, {"notes": notes})

    async def set_due_on(self, gid: str, due_on: str) -> None:
        await self._put(gid, {"due_on": due_on})

    async def set_due_at(self, gid: str, due_at: str) -> None:
        """A date and time. Asana works out the date itself."""
        await self._put(gid, {"due_at": due_at})

    async def my_open_gids(self) -> set[str]:
        """The ids of every open task assigned to you."""
        params = {"assignee": "me", "workspace": await self.resolve_workspace(), "completed_since": "now", "opt_fields": "gid"}
        return {str(t["gid"]) for t in await self._paged("/tasks", params)}

    async def my_open_tasks(self, limit: int, offset: str | None) -> dict:
        """One page of the open tasks assigned to you, as the plugin asks for them."""
        params = {"assignee": "me", "workspace": await self.resolve_workspace(), "completed_since": "now",
                  "opt_fields": "name,due_on,completed,projects.name,notes", "limit": limit}
        return await self._get("/tasks", {**params, "offset": offset} if offset else params)

    async def me(self) -> dict:
        """You, with only the workspace the assistant uses."""
        used = await self.resolve_workspace()
        data = (await self._get("/users/me", {"opt_fields": "workspaces.name"})).get("data", {})
        return {"gid": str(data.get("gid", "")), "workspaces": [
            {"gid": str(w["gid"]), "name": w.get("name", "")} for w in data.get("workspaces", []) if w["gid"] == used]}

    async def _put(self, gid: str, data: dict) -> None:
        await self._write("PUT", f"/tasks/{check_gid(gid)}", data)

    async def _write(self, method: str, path: str, data: dict, params: dict | None = None) -> dict:
        try:
            r = await self._http.request(method, path, json={"data": data}, params=params)
        except httpx.HTTPError as e:
            raise AsanaError(f"network error: {type(e).__name__}", transient=True) from None
        if r.status_code not in (200, 201):
            raise _status_error(r.status_code, "", _reason(r))
        return _body(r)   # a login page also comes with a 200
