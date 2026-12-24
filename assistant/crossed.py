"""The record of what gets crossed off (the `crossed_off` table).

A row is a whole task, a ticked subtask, one pomodoro taken off a repeated
subtask ("study (30x2)" becoming "study (30)"), or a workflow started or moved
along. Tasks completed here are recorded on the spot. Everything else is noticed
when a sync finds Asana's copy different from the last one (`changes`).
"""
from __future__ import annotations

from datetime import datetime, time

from psycopg.types.json import Jsonb

from .asana.parse import base_name, subtask_name

# What sync compares the new copy with. The lock makes a completion from Telegram wait
# until the sync has written its rows, rather than be overwritten unseen.
BEFORE = """
SELECT t.external_id, t.completed_at, t.synced_at,
       COALESCE((SELECT jsonb_agg(jsonb_build_object('text', s.text, 'minutes', s.minutes, 'repeats', s.repeats,
                                                     'done', s.done) ORDER BY s.position)
                 FROM subtasks s WHERE s.task_id = t.id), '[]'::jsonb) AS subtasks
FROM tasks t WHERE t.source = 'asana' AND (%(gid)s::text IS NULL OR t.external_id = %(gid)s) FOR UPDATE OF t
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


def subtask_changes(before: list[dict], after: list[dict]) -> tuple[list[dict], list[dict]]:
    """What was crossed off between two copies of one task's subtasks, as {kind, name, minutes},
    and what was put back (unticked, or given a repeat back), once for each time.

    Subtasks are matched by name without the estimate; several with the same name are paired
    in order. One that was removed, renamed or given another estimate wasn't crossed off."""
    left: dict[str, list[dict]] = {}
    for s in before:
        left.setdefault(subtask_name(s["text"]), []).append(s)
    crossed, put_back = [], []
    for new in after:
        same_name = left.get(subtask_name(new["text"]))
        if not same_name:
            continue
        old = same_name.pop(0)
        if new["minutes"] != old["minutes"] and not new["done"]:
            continue  # the estimate was edited, e.g. (30x2) to (60)
        left_before, left_now = (0 if s["done"] else s["repeats"] for s in (old, new))
        kind = "pomodoro" if old["repeats"] > 1 else "subtask"
        item = {"kind": kind, "name": old["text"], "minutes": old["minutes"]}
        # Ticking "study (30x2)" finishes both; going from (30x2) to (30) finishes one.
        crossed += [item] * (left_before - left_now)
        put_back += [item] * (left_now - left_before)
    return crossed, put_back


def _between(moment: str | None, low: datetime, high: datetime) -> datetime:
    """Asana's "last modified" as the time of a tick, if it's plausible; otherwise when we noticed."""
    if not moment:
        return high
    return min(max(datetime.fromisoformat(moment), low), high)


def changes(before: dict[str, dict], rows: list[dict], now: datetime) -> tuple[list[dict], list[str], list[dict]]:
    """Compare the last copy with the new one. Returns (newly crossed off, ids of reopened tasks,
    subtasks put back)."""
    crossed, reopened, put_back = [], [], []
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
            done, undone = subtask_changes(old["subtasks"], r["subtasks"])
            crossed += [{**c, "gid": r["gid"], "crossed_at": when} for c in done]
            put_back += [{**c, "gid": r["gid"]} for c in undone]
    return crossed, reopened, put_back


async def last_copy(conn, gid: str | None = None) -> dict[str, dict]:
    """Asana's tasks (or just one) as the last sync left them, locked until this one is done."""
    cur = await conn.execute(BEFORE, {"gid": gid})
    return {r["external_id"]: r for r in await cur.fetchall()}


async def notice(conn, before: dict[str, dict], rows: list[dict], now: datetime) -> None:
    """Record what changed since the last sync. Runs in sync's transaction, before it writes the
    new copy, so each change is seen exactly once."""
    crossed, reopened, put_back = changes(before, rows, now)
    await conn.execute(REOPENED, {"gids": reopened})
    if put_back:
        await _forget_put_back(conn, put_back)
    await conn.execute(ADD, {"rows": Jsonb(crossed), "now": now})


async def _forget_put_back(conn, put_back: list[dict]) -> None:
    """A subtask you put back wasn't done after all: take its newest row away, or finishing it again
    would count its minutes twice."""
    cur = await conn.execute(
        "SELECT id, external_id, name, minutes FROM crossed_off WHERE source = 'asana' AND external_id = ANY(%s)"
        " AND kind IN ('subtask', 'pomodoro') ORDER BY crossed_at DESC, id DESC", ([p["gid"] for p in put_back],))
    rows, ids = await cur.fetchall(), set()
    for p in put_back:
        ids.add(next((r["id"] for r in rows if r["id"] not in ids and r["minutes"] == p["minutes"]
                      and r["external_id"] == p["gid"] and subtask_name(r["name"]) == subtask_name(p["name"])), None))
    await conn.execute("DELETE FROM crossed_off WHERE id = ANY(%s)", (list(ids - {None}),))


async def record_subtasks(conn, gid: str, crossed: list[dict], put_back: list[dict], now: datetime) -> None:
    """What `subtask_changes` found in a description that was changed just now."""
    if put_back:
        await _forget_put_back(conn, [{**c, "gid": gid} for c in put_back])
    rows = [{**c, "gid": gid, "crossed_at": now.isoformat()} for c in crossed]
    await conn.execute(ADD, {"rows": Jsonb(rows), "now": now})


async def record(conn, kind: str, task: dict, name: str, minutes: int | None, crossed_at: datetime,
                 now: datetime) -> int:
    """Something completed here. Returns the row's id, for undoing it."""
    cur = await conn.execute(
        "INSERT INTO crossed_off (kind, source, external_id, name, minutes, crossed_at, noticed_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (source, external_id) WHERE kind = 'task' DO UPDATE SET crossed_at = EXCLUDED.crossed_at"
        " RETURNING id", (kind, task["source"], task["external_id"], name, minutes, crossed_at, now))
    return (await cur.fetchone())["id"]


async def forget(conn, crossed_off_id: int) -> None:
    await conn.execute("DELETE FROM crossed_off WHERE id = %s", (crossed_off_id,))


async def minutes_worked(conn, tasks: list[dict], tz) -> dict[str, int]:
    """Minutes done so far on each of these tasks, by gid: its subtasks, pomodoros and blocks, from this
    record and never from ticked boxes, which a repeating task can copy along. Tasks filed under it
    (`Category: research`, for Research) count too, from the first day it was due."""
    own = [{"gid": t["external_id"], "name": base_name(t["name"]), "since": datetime.combine(
        t["first_due_on"] or t["due_on"], time(), tzinfo=tz).isoformat() if t["due_on"] else None} for t in tasks]
    cur = await conn.execute(
        "WITH own AS (SELECT * FROM jsonb_to_recordset(%s) AS x(gid text, name text, since timestamptz))"
        " SELECT own.gid,"
        "  COALESCE((SELECT sum(c.minutes) FROM crossed_off c WHERE c.source = 'asana' AND c.external_id = own.gid"
        "            AND c.kind <> 'task'), 0)"
        # A filed task counts by its subtasks, or by its own estimate once it's completed, if that's more.
        "  + COALESCE((SELECT sum(filed.minutes) FROM ("
        "        SELECT GREATEST(sum(c.minutes) FILTER (WHERE c.kind <> 'task'),"
        "                        max(c.minutes) FILTER (WHERE c.kind = 'task')) AS minutes"
        "        FROM crossed_off c JOIN tasks f ON f.source = c.source AND f.external_id = c.external_id"
        "        WHERE f.category = own.name AND f.external_id <> own.gid AND c.crossed_at >= own.since"
        # With two Researches there's no telling which one it was for.
        "          AND (SELECT count(*) FROM own o WHERE o.name = own.name) = 1"
        "        GROUP BY f.id) filed), 0) AS minutes"
        " FROM own", (Jsonb(own),))
    return {r["gid"]: int(r["minutes"]) for r in await cur.fetchall()}


async def record_step(conn, source: int | str, name: str, now: datetime) -> None:
    """A workflow (by its id) or a machine started or moved along. The chore isn't done, but you're working on it."""
    await conn.execute(
        "INSERT INTO crossed_off (kind, source, external_id, name, crossed_at, noticed_at)"
        " VALUES ('step', 'workflow', %s, %s, %s, %s)", (str(source), name, now, now))


async def last(conn) -> dict | None:
    """The most recent thing crossed off, or None."""
    cur = await conn.execute("SELECT * FROM crossed_off ORDER BY crossed_at DESC, id DESC LIMIT 1")
    return await cur.fetchone()
