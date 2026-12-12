"""Copy Asana tasks into the local `tasks` table."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import psycopg

from . import parse
from .client import AsanaClient

UPSERT = """
INSERT INTO tasks (source, external_id, name, projects, due_on, due_at, completed_at, url,
                   synced_at, minutes, trackable, category, subtasks, pick_options,
                   blocked, early_ok, gap_days)
VALUES ('asana', %(gid)s, %(name)s, %(projects)s, %(due_on)s, %(due_at)s, %(completed_at)s,
        %(url)s, %(now)s, %(minutes)s, %(trackable)s, %(category)s, %(subtasks)s,
        %(pick_options)s, %(blocked)s, %(early_ok)s, %(gap_days)s)
ON CONFLICT (source, external_id) DO UPDATE SET
    name = EXCLUDED.name, projects = EXCLUDED.projects, due_on = EXCLUDED.due_on,
    due_at = EXCLUDED.due_at, completed_at = EXCLUDED.completed_at, url = EXCLUDED.url,
    synced_at = EXCLUDED.synced_at, minutes = EXCLUDED.minutes, trackable = EXCLUDED.trackable,
    category = EXCLUDED.category, subtasks = EXCLUDED.subtasks,
    pick_options = EXCLUDED.pick_options, blocked = EXCLUDED.blocked,
    early_ok = EXCLUDED.early_ok, gap_days = EXCLUDED.gap_days
"""


def to_row(task: dict, now: datetime) -> dict:
    name = (task.get("name") or "").strip()
    est = parse.parse_estimate(name)
    desc = parse.parse_description(task.get("notes"))
    completed_at = task.get("completed_at")
    if task.get("completed") and not completed_at:
        completed_at = now.isoformat()
    projects = [
        (m.get("project") or {}).get("name")
        for m in task.get("memberships") or []
    ]
    return {
        "gid": str(task["gid"]),
        "name": name,
        "projects": [p for p in projects if p],
        "due_on": task.get("due_on"),
        "due_at": task.get("due_at"),
        "completed_at": completed_at if task.get("completed") else None,
        "url": task.get("permalink_url"),
        "now": now,
        "minutes": est.minutes,
        "trackable": est.trackable,
        "category": desc.category,
        "subtasks": json.dumps([s.as_dict() for s in desc.subtasks]),
        "pick_options": desc.pick_options,
        "blocked": parse.is_blocked(desc),
        "early_ok": desc.early_ok,
        "gap_days": desc.gap_days,
    }


async def sync(conn: psycopg.AsyncConnection, client: AsanaClient, now: datetime | None = None) -> int:
    """Fetch, then replace the Asana rows in one transaction. Returns the number of tasks."""
    now = now or datetime.now(timezone.utc)
    tasks = await client.fetch_tasks(now)  # raises before touching the DB if Asana fails
    rows = [to_row(t, now) for t in tasks if t.get("gid")]
    async with conn.transaction():
        async with conn.cursor() as cur:
            if rows:
                await cur.executemany(UPSERT, rows)
            # Anything not returned was deleted, unassigned, or completed over 30 days ago.
            await cur.execute(
                "DELETE FROM tasks WHERE source = 'asana' AND NOT (external_id = ANY(%s))",
                ([r["gid"] for r in rows],),
            )
    return len(rows)


class SyncMonitor:
    """One warning after 3 failures in a row, and one message when it recovers."""

    THRESHOLD = 3

    def __init__(self) -> None:
        self.failures = 0
        self.warned = False
        self.last_success: datetime | None = None

    def success(self, now: datetime) -> str | None:
        self.failures = 0
        self.last_success = now
        if self.warned:
            self.warned = False
            return "Asana sync recovered."
        return None

    def failure(self, error: Exception) -> str | None:
        self.failures += 1
        if self.failures >= self.THRESHOLD and not self.warned:
            self.warned = True
            return f"Asana sync has failed {self.failures} times in a row: {error}"
        return None
