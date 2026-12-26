"""Copy Asana tasks into the local `tasks` table."""
from __future__ import annotations

from datetime import datetime, timezone

import psycopg
from psycopg.types.json import Jsonb

from .. import completion, crossed
from . import parse
from .client import AsanaClient

# The whole batch goes to Postgres as one JSON parameter and is written with
# set-based statements, so a sync is a fixed 14 statements whatever the task count.
# `EXCLUDED` is Postgres's name for the row that hit the conflict, i.e. the new values.
REMOVE_GONE = """
-- Anything not returned was deleted, unassigned, or completed over 30 days ago.
DELETE FROM tasks WHERE source = 'asana' AND external_id <> ALL(%(gids)s::text[])
    -- Asana's list can take a moment to show a task that was just added.
    AND external_id NOT IN (SELECT task_gid FROM added_tasks WHERE sent_at >= %(just_now)s)
"""

UPSERT_TASKS = """
WITH incoming AS (
    SELECT * FROM jsonb_to_recordset(%(rows)s) AS x(
        gid text, name text, due_on date, due_at timestamptz, completed_at timestamptz, url text,
        minutes int, trackable boolean, category text, blocked boolean, early_ok boolean, gap_days int,
        bump_ok boolean, at_home boolean, name_key text)
)
INSERT INTO tasks (source, external_id, name, due_on, due_at, completed_at, url, synced_at,
                   minutes, trackable, category, blocked, early_ok, gap_days, bump_ok, at_home, guessed_category)
SELECT 'asana', gid, name, due_on, due_at, completed_at, url, %(now)s,
       minutes, trackable, category, blocked, early_ok, gap_days, bump_ok, at_home,
       -- Looked up only for uncategorized tasks; the lookup is by primary key.
       CASE WHEN category IS NULL THEN (SELECT l.category FROM category_log l WHERE l.name_key = incoming.name_key) END
FROM incoming
ON CONFLICT (source, external_id) DO UPDATE SET
    name = EXCLUDED.name, due_on = EXCLUDED.due_on, due_at = EXCLUDED.due_at,
    -- LEAST: one completed here late (your phone was offline) keeps the time you tapped.
    completed_at = CASE WHEN EXCLUDED.completed_at IS NOT NULL
                        THEN LEAST(tasks.completed_at, EXCLUDED.completed_at) END,
    url = EXCLUDED.url, synced_at = EXCLUDED.synced_at,
    minutes = EXCLUDED.minutes, trackable = EXCLUDED.trackable, category = EXCLUDED.category,
    blocked = EXCLUDED.blocked,
    early_ok = EXCLUDED.early_ok, gap_days = EXCLUDED.gap_days, bump_ok = EXCLUDED.bump_ok,
    at_home = EXCLUDED.at_home,
    -- You gave it a new date yourself, back to where it was or earlier: it's no longer late.
    first_due_on = CASE WHEN EXCLUDED.due_on > tasks.first_due_on THEN tasks.first_due_on END,
    -- Keep the first guess; a real category clears it.
    guessed_category = CASE WHEN EXCLUDED.category IS NOT NULL THEN NULL
                            ELSE COALESCE(tasks.guessed_category, EXCLUDED.guessed_category) END
"""

UPSERT_PROJECTS = """
INSERT INTO projects (source, external_id, name)
SELECT DISTINCT ON (gid) 'asana', gid, name FROM jsonb_to_recordset(%(projects)s) AS x(gid text, name text)
ON CONFLICT (source, external_id) DO UPDATE SET name = EXCLUDED.name
"""

# Subtasks and pick options are owned by their task: replace them wholesale.
REPLACE_CHILDREN = [
    "DELETE FROM subtasks s USING tasks t WHERE t.id = s.task_id AND t.source = 'asana'",
    """
    INSERT INTO subtasks (task_id, position, text, minutes, done, blocked, repeats)
    SELECT t.id, x.position, x.text, x.minutes, x.done, x.blocked, x.repeats
    FROM jsonb_to_recordset(%(subtasks)s)
         AS x(task_gid text, position int, text text, minutes int, done boolean, blocked boolean,
              repeats int)
    JOIN tasks t ON t.source = 'asana' AND t.external_id = x.task_gid
    """,
    "DELETE FROM task_pick_options o USING tasks t WHERE t.id = o.task_id AND t.source = 'asana'",
    """
    INSERT INTO task_pick_options (task_id, position, option)
    SELECT t.id, x.position, x.option
    FROM jsonb_to_recordset(%(options)s) AS x(task_gid text, position int, option text)
    JOIN tasks t ON t.source = 'asana' AND t.external_id = x.task_gid
    """,
]

REPLACE_LINKS = [
    "DELETE FROM task_projects tp USING tasks t WHERE t.id = tp.task_id AND t.source = 'asana'",
    """
    INSERT INTO task_projects (task_id, project_id)
    SELECT DISTINCT t.id, p.id
    FROM jsonb_to_recordset(%(links)s) AS x(task_gid text, project_gid text)
    JOIN tasks t ON t.source = 'asana' AND t.external_id = x.task_gid
    JOIN projects p ON p.source = 'asana' AND p.external_id = x.project_gid
    """,
]


# Remember the latest category for each task name, for guessing on repeats.
# Runs before UPSERT_TASKS, so a repeat in the same batch can already use it.
LOG_CATEGORIES = """
INSERT INTO category_log (name_key, category, seen_at)
SELECT name_key, category, %(now)s FROM jsonb_to_recordset(%(log)s) AS x(name_key text, category text)
ON CONFLICT (name_key) DO UPDATE SET category = EXCLUDED.category, seen_at = EXCLUDED.seen_at
"""


def category_log(rows: list[dict]) -> list[dict]:
    """One entry per name; if two tasks share a name, the later one in the batch wins."""
    latest = {r["name_key"]: r["category"] for r in rows if r["category"]}
    return [{"name_key": k, "category": c} for k, c in latest.items() if k]


def to_row(task: dict, now: datetime) -> dict:
    name = (task.get("name") or "").strip()
    est = parse.parse_estimate(name)
    desc = parse.parse_description(task.get("notes"))
    completed_at = task.get("completed_at")
    if task.get("completed") and not completed_at:
        completed_at = now.isoformat()
    projects = [m.get("project") or {} for m in task.get("memberships") or []]
    return {
        "gid": str(task["gid"]),
        "name": name,
        "name_key": parse.base_name(name),
        "projects": [{"gid": str(p["gid"]), "name": p.get("name") or ""} for p in projects if p.get("gid")],
        "due_on": task.get("due_on"),
        "due_at": task.get("due_at"),
        "completed_at": completed_at if task.get("completed") else None,
        "modified_at": task.get("modified_at"),
        "url": task.get("permalink_url"),
        "minutes": est.minutes,
        "trackable": est.trackable,
        "category": desc.category,
        "subtasks": [s.as_dict() for s in desc.subtasks],
        "pick_options": desc.pick_options,
        "blocked": parse.is_blocked(desc),
        "early_ok": desc.early_ok,
        "gap_days": desc.gap_days,
        "bump_ok": desc.bump_ok,
        "at_home": desc.at_home,
    }


async def sync(conn: psycopg.AsyncConnection, client: AsanaClient, now: datetime | None = None) -> int:
    """Fetch, then replace the Asana rows in one transaction. Returns the number of tasks."""
    now = now or datetime.now(timezone.utc)
    tasks = await client.fetch_tasks(now)  # raises before touching the DB if Asana fails
    async with conn.transaction():
        before = await crossed.last_copy(conn)
        # Asana doesn't know yet about what's waiting to be sent, so its copy must not undo that.
        tasks = completion.apply_unsent(tasks, await completion.unsent(conn, now))
        rows = [to_row(t, now) for t in tasks if t.get("gid")]
        await crossed.notice(conn, before, rows, now)
        await _write(conn, rows, now)
    return len(rows)


async def _write(conn: psycopg.AsyncConnection, rows: list[dict], now: datetime) -> None:
    projects = [p for r in rows for p in r["projects"]]
    links = [{"task_gid": r["gid"], "project_gid": p["gid"]} for r in rows for p in r["projects"]]
    subtasks = [{"task_gid": r["gid"], "position": i, **s} for r in rows for i, s in enumerate(r["subtasks"])]
    options = [{"task_gid": r["gid"], "position": i, "option": o}
               for r in rows for i, o in enumerate(r["pick_options"])]
    await conn.execute(LOG_CATEGORIES, {"log": Jsonb(category_log(rows)), "now": now})
    await conn.execute(REMOVE_GONE, {"gids": [r["gid"] for r in rows], "just_now": now - completion.SYNC_OVERLAP})
    await _upsert(conn, rows, now)
    await conn.execute(UPSERT_PROJECTS, {"projects": Jsonb(projects)})
    await conn.execute(REPLACE_LINKS[0])
    await conn.execute(REPLACE_LINKS[1], {"links": Jsonb(links)})
    await conn.execute(REPLACE_CHILDREN[0])
    await conn.execute(REPLACE_CHILDREN[1], {"subtasks": Jsonb(subtasks)})
    await conn.execute(REPLACE_CHILDREN[2])
    await conn.execute(REPLACE_CHILDREN[3], {"options": Jsonb(options)})


async def _upsert(conn: psycopg.AsyncConnection, rows: list[dict], now: datetime) -> None:
    not_columns = ("projects", "subtasks", "pick_options", "modified_at")
    await conn.execute(UPSERT_TASKS, {"rows": Jsonb([{k: v for k, v in r.items() if k not in not_columns}
                                                      for r in rows]), "now": now})


async def store_new(conn: psycopg.AsyncConnection, task: dict, now: datetime) -> None:
    """A task that was just added to Asana through us, so that it's on the list right away. The next
    sync adds the rest, like its project."""
    await _upsert(conn, [to_row(task, now)], now)


async def store_notes(conn: psycopg.AsyncConnection, gid: str, notes: str, now: datetime) -> None:
    """A description that was just saved in Asana through us: keep our copy the same, and record
    what it crossed off, as the next sync would have."""
    async with conn.transaction():
        before = await crossed.last_copy(conn, gid)
        if gid not in before:
            return   # not a task we copy
        (task,) = completion.apply_unsent([{"gid": gid, "notes": notes}], await completion.unsent(conn, now))
        row = to_row(task, now)
        await crossed.record_subtasks(conn, gid, *crossed.subtask_changes(before[gid]["subtasks"], row["subtasks"]), now)
        cur = await conn.execute(
            "UPDATE tasks SET category = %(category)s, blocked = %(blocked)s, early_ok = %(early_ok)s,"
            " gap_days = %(gap_days)s, bump_ok = %(bump_ok)s, at_home = %(at_home)s, guessed_category = CASE WHEN %(category)s::text IS NULL THEN guessed_category END"
            " WHERE source = 'asana' AND external_id = %(gid)s RETURNING id",
            {k: row[k] for k in ("gid", "category", "blocked", "early_ok", "gap_days", "bump_ok", "at_home")})
        task_id = (await cur.fetchone())["id"]
        await conn.execute("DELETE FROM subtasks WHERE task_id = %s", (task_id,))
        await conn.execute("DELETE FROM task_pick_options WHERE task_id = %s", (task_id,))
        await conn.execute(REPLACE_CHILDREN[1], {"subtasks": Jsonb(
            [{"task_gid": gid, "position": i, **s} for i, s in enumerate(row["subtasks"])])})
        await conn.execute(REPLACE_CHILDREN[3], {"options": Jsonb(
            [{"task_gid": gid, "position": i, "option": o} for i, o in enumerate(row["pick_options"])])})


class SyncMonitor:
    """One warning after 3 failures in a row, and one message when it recovers."""

    THRESHOLD = 3

    def __init__(self, label: str = "Asana sync") -> None:
        self.label = label
        self.failures = 0
        self.warned = False
        self.last_success: datetime | None = None

    def success(self, now: datetime) -> str | None:
        self.failures = 0
        self.last_success = now
        if self.warned:
            self.warned = False
            return f"{self.label} recovered."
        return None

    def failure(self, error: Exception) -> str | None:
        self.failures += 1
        if self.failures >= self.THRESHOLD and not self.warned:
            self.warned = True
            return f"{self.label} has failed {self.failures} times in a row: {error}"
        return None
