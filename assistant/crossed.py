"""The record of what gets crossed off (the `crossed_off` table).

A row is a whole task, a ticked subtask, one pomodoro taken off a repeated
subtask ("study (30x2)" becoming "study (30)"), or a workflow started or moved
along. Tasks completed here are recorded on the spot. Everything else is noticed
when a sync finds Asana's copy different from the last one (`changes`).
"""
from __future__ import annotations

from datetime import datetime

from psycopg.types.json import Jsonb

from .asana.parse import subtask_name

# What sync compares the new copy with. The lock makes a completion from Telegram wait
# until the sync has written its rows, rather than be overwritten unseen.
BEFORE = """
SELECT t.external_id, t.completed_at, t.synced_at,
       COALESCE((SELECT jsonb_agg(jsonb_build_object('text', s.text, 'minutes', s.minutes, 'repeats', s.repeats,
                                                     'done', s.done) ORDER BY s.position)
                 FROM subtasks s WHERE s.task_id = t.id), '[]'::jsonb) AS subtasks
FROM tasks t WHERE t.source = 'asana' FOR UPDATE OF t
"""

ADD = """
INSERT INTO crossed_off (kind, source, external_id, name, minutes, crossed_at, noticed_at)
SELECT kind, 'asana', gid, name, minutes, crossed_at, %(now)s
FROM jsonb_to_recordset(%(rows)s) AS x(kind text, gid text, name text, minutes int, crossed_at timestamptz)
ON CONFLICT (source, external_id) WHERE kind = 'task' DO UPDATE SET crossed_at = EXCLUDED.crossed_at
"""

REOPENED = """
DELETE FROM crossed_off WHERE kind = 'task' AND source = 'asana' AND external_id = ANY(%(gids)s)
"""


def subtask_changes(before: list[dict], after: list[dict]) -> list[dict]:
    """What was crossed off between two copies of one task's subtasks, as {kind, name, minutes}.

    Subtasks are matched by name without the estimate; several with the same name are paired
    in order. One that was removed, renamed or given another estimate wasn't crossed off."""
    left: dict[str, list[dict]] = {}
    for s in before:
        left.setdefault(subtask_name(s["text"]), []).append(s)
    out = []
    for new in after:
        same_name = left.get(subtask_name(new["text"]))
        if not same_name:
            continue
        old = same_name.pop(0)
        if old["done"]:
            continue
        # Ticking "study (30x2)" finishes both; going from (30x2) to (30) finishes one.
        finished = old["repeats"] if new["done"] else old["repeats"] - new["repeats"]
        if not new["done"] and new["minutes"] != old["minutes"]:
            continue  # the estimate was edited, e.g. (30x2) to (60)
        kind = "pomodoro" if old["repeats"] > 1 else "subtask"
        out += [{"kind": kind, "name": old["text"], "minutes": old["minutes"]}] * finished
    return out


def _between(moment: str | None, low: datetime, high: datetime) -> datetime:
    """Asana's "last modified" as the time of a tick, if it's plausible; otherwise when we noticed."""
    if not moment:
        return high
    return min(max(datetime.fromisoformat(moment), low), high)


def changes(before: dict[str, dict], rows: list[dict], now: datetime) -> tuple[list[dict], list[str]]:
    """Compare the last copy with the new one. Returns (newly crossed off, ids of reopened tasks)."""
    crossed, reopened = [], []
    for r in rows:
        old = before.get(r["gid"])
        was_done = old is not None and old["completed_at"] is not None
        if r["completed_at"] and not was_done:
            crossed.append({"kind": "task", "gid": r["gid"], "name": r["name"], "minutes": r["minutes"],
                            "crossed_at": r["completed_at"]})
        elif was_done and not r["completed_at"]:
            reopened.append(r["gid"])
        if old is not None:  # with no earlier copy there's no telling when a subtask was ticked
            when = _between(r["modified_at"], old["synced_at"], now).isoformat()
            crossed += [{**c, "gid": r["gid"], "crossed_at": when}
                        for c in subtask_changes(old["subtasks"], r["subtasks"])]
    return crossed, reopened


async def notice(conn, rows: list[dict], now: datetime) -> None:
    """Record what changed since the last sync. Runs in sync's transaction, before it writes the
    new copy, so each change is seen exactly once."""
    cur = await conn.execute(BEFORE)
    crossed, reopened = changes({r["external_id"]: r for r in await cur.fetchall()}, rows, now)
    await conn.execute(REOPENED, {"gids": reopened})
    await conn.execute(ADD, {"rows": Jsonb(crossed), "now": now})


async def record_task(conn, task_id: int, now: datetime) -> None:
    """A task completed here, just now."""
    await conn.execute(
        "INSERT INTO crossed_off (kind, source, external_id, name, minutes, crossed_at, noticed_at)"
        " SELECT 'task', source, external_id, name, minutes, %s, %s FROM tasks WHERE id = %s"
        " ON CONFLICT (source, external_id) WHERE kind = 'task' DO NOTHING", (now, now, task_id))


async def record_step(conn, workflow_id: int, name: str, now: datetime) -> None:
    """A workflow started or moved along. The chore isn't done, but you're working on it."""
    await conn.execute(
        "INSERT INTO crossed_off (kind, source, external_id, name, crossed_at, noticed_at)"
        " VALUES ('step', 'workflow', %s, %s, %s, %s)", (str(workflow_id), name, now, now))


async def last(conn) -> dict | None:
    """The most recent thing crossed off, or None."""
    cur = await conn.execute("SELECT * FROM crossed_off ORDER BY crossed_at DESC, id DESC LIMIT 1")
    return await cur.fetchone()
