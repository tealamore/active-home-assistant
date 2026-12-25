"""Completing things from the app and the plugin: a task, one subtask, or a 30-minute block.

`save` saves it first, so it counts right away and survives a restart. Asana hears of it once the
time to `undo` it is over. If Asana is down it's tried again (scheduler.BACKOFF), and never given up
on: you hear after a day that it's still waiting. Until Asana has it, `apply_unsent` keeps a sync from
bringing it back.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from . import crossed, scheduler, settings
from .asana.client import AsanaError
from .asana.parse import chunks, one_fewer, open_subtasks, parse_subtask_estimate, subtask_name, tick_subtask
from .messages import notice

log = logging.getLogger(__name__)
SEND = "completion"   # the job that sends it, once it can't be undone any more
# A sync that was already reading from Asana when a completion got there can still show it open.
SYNC_OVERLAP = timedelta(minutes=5)


async def on_failed(conn, ev: dict) -> None:
    """Told once when a completion has waited about a day."""
    if ev["kind"] != SEND:
        return
    cur = await conn.execute("SELECT COALESCE(subtask, name) AS name FROM completions WHERE id = %s"
                             " AND state = 'waiting'", (ev["payload"]["id"],))
    c = await cur.fetchone()
    if c is not None:
        await notice(conn, f"I haven't been able to complete \"{c['name']}\" in Asana for about a day. "
                           "It's saved here, and I'll keep trying.", ev["due_at"])


# ---------- completions from the app and the plugin ----------

class NotCompleted(Exception):
    """Can't be completed or undone as asked. `code` tells the caller why: unknown, not_a_block, too_late."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Saved:
    status: str                      # 'completed', 'already_completed' or 'not_found'
    undo_until: datetime | None


ALREADY = Saved("already_completed", None)
NOT_FOUND = Saved("not_found", None)   # the subtask was renamed or taken off the list, so nothing was completed


async def save(conn, *, id: UUID, via: str, gid: str, completed_at: datetime, now: datetime,
               subtask: str | None = None, block_minutes: int | None = None) -> Saved:
    """Complete a task, one subtask of it, or a block of a task like "Research (t 120)".

    The same id again gets the same answer and changes nothing. Something already completed
    gets ALREADY, and a subtask that isn't there any more NOT_FOUND."""
    left_open = 0
    async with conn.transaction():
        # The task's row is the lock: two requests at once, or a sync, go one after the other.
        cur = await conn.execute(
            "SELECT id FROM tasks WHERE source = 'asana' AND external_id = %s FOR UPDATE", (gid,))
        found = await cur.fetchone()
        cur = await conn.execute("SELECT * FROM completions WHERE id = %s", (id,))
        before = await cur.fetchone()
        if before is not None:
            return Saved("completed", before["undo_until"])
        if found is None:
            raise NotCompleted("unknown", "There's no such task.")
        cur = await conn.execute("SELECT * FROM task_list WHERE id = %s", (found["id"],))
        task = await cur.fetchone()
        if task["completed_at"] is not None:
            return ALREADY
        when = min(completed_at, now)   # a phone's clock can be ahead
        if block_minutes is not None:
            if not task["trackable"] or open_subtasks(task["subtasks"]) or block_minutes not in chunks(task["minutes"]):
                raise NotCompleted("not_a_block", "That task isn't done in blocks of that length.")
            record = await crossed.record(conn, "block", task, task["name"], block_minutes, when, now)
        elif subtask is not None:
            done = await _tick(conn, task, subtask)
            if done is None:
                there = subtask_name(subtask) in {subtask_name(s["text"]) for s in task["subtasks"]}
                return ALREADY if there else NOT_FOUND
            left_open = done["same"] - 1
            kind = "pomodoro" if done["repeats"] > 1 else "subtask"
            record = await crossed.record(conn, kind, task, subtask, done["minutes"], when, now)
        else:
            record = await crossed.record(conn, "task", task, task["name"], task["minutes"], when, now)
            await conn.execute("UPDATE tasks SET completed_at = %s WHERE id = %s", (when, task["id"]))
        undo_until = now + timedelta(seconds=await settings.number(conn, "undo_seconds"))
        await conn.execute(
            "INSERT INTO completions (id, via, task_gid, name, subtask, block_minutes, completed_at, received_at,"
            " undo_until, state, crossed_off_id, left_open)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (id, via, gid, task["name"], subtask, block_minutes, when, now, undo_until,
             "waiting" if block_minutes is None else "local", record, left_open))
        if block_minutes is None:   # a block is only ours: Asana has nowhere to keep it
            await scheduler.schedule(conn, SEND, undo_until, {
                "id": str(id), "label": f"Complete in Asana: {subtask or task['name']}"[:200]})
        return Saved("completed", undo_until)


async def is_waiting(conn, gid: str) -> bool:
    """Whether completing this whole task is still to be sent to Asana."""
    cur = await conn.execute("SELECT 1 FROM completions WHERE task_gid = %s AND state = 'waiting' AND subtask IS NULL", (gid,))
    return await cur.fetchone() is not None


async def _tick(conn, task: dict, subtask: str) -> dict | None:
    """Finish an open subtask once in our copy. Returns it as it was, or None if it isn't open."""
    cur = await conn.execute(
        "SELECT *, count(*) OVER () AS same FROM subtasks WHERE task_id = %s AND text = %s AND NOT done"
        " ORDER BY position LIMIT 1",
        (task["id"], subtask))
    row = await cur.fetchone()
    if row is None:
        return None
    where = (task["id"], row["position"])
    if row["repeats"] > 1:
        await conn.execute("UPDATE subtasks SET text = %s, repeats = repeats - 1 WHERE task_id = %s AND position = %s",
                           (one_fewer(subtask), *where))
    else:
        await conn.execute("UPDATE subtasks SET done = true WHERE task_id = %s AND position = %s", where)
    return row


async def undo(conn, id: UUID, now: datetime) -> None:
    """Take a saved completion back. Undoing it twice is fine; after `undo_until` it's too late."""
    async with conn.transaction():
        # Tasks before completions, the order `save` and sync lock them in.
        await conn.execute(
            "SELECT 1 FROM tasks t JOIN completions c ON c.task_gid = t.external_id"
            " WHERE c.id = %s AND t.source = 'asana' FOR UPDATE OF t", (id,))
        cur = await conn.execute("SELECT state FROM completions WHERE id = %s", (id,))
        row = await cur.fetchone()
        if row is None:
            raise NotCompleted("unknown", "There's no such completion.")
        if row["state"] == "undone":
            return
        cur = await conn.execute(
            # SKIP LOCKED: if it's on its way to Asana right now, it's too late.
            "SELECT * FROM completions WHERE id = %s AND state IN ('waiting', 'local') AND undo_until >= %s"
            " FOR UPDATE SKIP LOCKED", (id, now))
        c = await cur.fetchone()
        if c is None:
            raise NotCompleted("too_late", "Asana may already have that. Reopen it there.")
        if c["subtask"] is not None and await _done_again_since(conn, c):
            raise NotCompleted("too_late", "You finished the same one again after this. Undo that first.")
        # The job to send it finds nothing waiting, and ends by itself. Cancelling it here could clash with it.
        await conn.execute("UPDATE completions SET state = 'undone', crossed_off_id = NULL WHERE id = %s", (id,))
        if c["crossed_off_id"] is not None:
            await crossed.forget(conn, c["crossed_off_id"])
        if c["subtask"] is not None:
            await _untick(conn, c["task_gid"], c["subtask"])
        elif c["block_minutes"] is None:
            await conn.execute("UPDATE tasks SET completed_at = NULL WHERE source = 'asana' AND external_id = %s",
                               (c["task_gid"],))
        # If it came from a deadline's reminder, the later ones for that task are wanted again.
        await conn.execute("UPDATE suggestions s SET response = 'none', responded_at = NULL FROM answers a JOIN questions q"
                           " ON q.id = a.question_id WHERE a.id = %s AND s.id = q.suggestion_id AND s.response = 'done'", (id,))


async def _done_again_since(conn, c: dict) -> bool:
    """Whether a later pomodoro of the same subtask was finished: "study (30)" after "study (30x2)"."""
    cur = await conn.execute(
        "SELECT subtask FROM completions WHERE task_gid = %s AND subtask IS NOT NULL AND state IN ('waiting', 'sent')"
        " AND (received_at, crossed_off_id) > (%s, %s)", (c["task_gid"], c["received_at"], c["crossed_off_id"]))
    return any(subtask_name(r["subtask"]) == subtask_name(c["subtask"]) for r in await cur.fetchall())


async def _untick(conn, gid: str, subtask: str) -> None:
    """Put a subtask back as it was. If something else changed it since, the next sync settles it."""
    _, repeats = parse_subtask_estimate(subtask)
    fewer = one_fewer(subtask) if repeats > 1 else None   # what finishing it once turned it into
    await conn.execute(
        "UPDATE subtasks s SET text = %(was)s, done = false,"
        " repeats = CASE WHEN s.text = %(was)s THEN s.repeats ELSE s.repeats + 1 END"
        " FROM tasks t WHERE t.id = s.task_id AND t.source = 'asana' AND t.external_id = %(gid)s"
        " AND s.position = (SELECT min(position) FROM subtasks o WHERE o.task_id = t.id"
        "                   AND ((o.text = %(was)s AND o.done) OR (o.text = %(fewer)s AND NOT o.done)))",
        {"was": subtask, "fewer": fewer, "gid": gid})


async def _fail(conn, id: str) -> str:
    """Asana won't have it. The next sync puts it back on your list, as Asana still shows it open."""
    cur = await conn.execute(
        "UPDATE completions SET state = 'failed' WHERE id = %s RETURNING COALESCE(subtask, name) AS name", (id,))
    return (await cur.fetchone())["name"]


def send_handler(client):
    """Scheduler handler: tell Asana about a saved completion. Doing it twice (after a crash between
    Asana's answer and ours being saved) changes nothing: the task is already completed, or the
    subtask no longer reads as it did."""
    async def handle(conn, ev, late, now):
        cur = await conn.execute("SELECT * FROM completions WHERE id = %s AND state = 'waiting' FOR UPDATE",
                                 (ev["payload"]["id"],))
        c = await cur.fetchone()
        if c is None:
            return
        # "study (30)" can't be ticked before "study (30x2)" has become that.
        cur = await conn.execute(
            "SELECT 1 FROM completions WHERE task_gid = %s AND state = 'waiting' AND id <> %s"
            " AND (received_at, crossed_off_id) < (%s, %s) LIMIT 1",
            (c["task_gid"], c["id"], c["received_at"], c["crossed_off_id"]))
        if client is not None and await cur.fetchone() is not None:
            raise scheduler.Retry("an earlier one for this task hasn't been sent yet")
        if client is None:
            await notice(conn, f"Asana is turned off, so \"{await _fail(conn, c['id'])}\" wasn't completed there.", now)
            return
        try:
            if c["subtask"] is None:
                await client.complete_task(c["task_gid"])
            else:
                # Read again right before writing, to keep whatever else changed in the description.
                notes = tick_subtask(await client.get_notes(c["task_gid"]), c["subtask"], c["left_open"])
                if notes is not None:
                    await client.set_notes(c["task_gid"], notes)
        except AsanaError as e:
            if e.transient:
                raise scheduler.Retry(str(e)) from None
            await notice(conn, f"Asana refused to complete \"{await _fail(conn, c['id'])}\" ({e}). It's still open there.", now)
            return
        await conn.execute("UPDATE completions SET state = 'sent', sent_at = %s WHERE id = %s", (now, c["id"]))
    return handle


async def unsent(conn, now: datetime) -> list[dict]:
    """Completions that a copy of Asana read at `now` may not show yet, oldest first."""
    cur = await conn.execute(
        "SELECT task_gid, subtask, left_open, completed_at FROM completions"
        " WHERE state = 'waiting' OR (state = 'sent' AND sent_at >= %s) ORDER BY received_at, crossed_off_id",
        (now - SYNC_OVERLAP,))
    return await cur.fetchall()


def apply_unsent(tasks: list[dict], unsent: list[dict]) -> list[dict]:
    """Asana's tasks as they'll look once it has heard about these completions."""
    by_gid = {str(t.get("gid")): dict(t) for t in tasks} if unsent else {}
    for c in unsent:
        task = by_gid.get(c["task_gid"])
        if task is None:
            continue
        if c["subtask"] is not None:
            task["notes"] = tick_subtask(task.get("notes"), c["subtask"], c["left_open"]) or task.get("notes")
        elif not task.get("completed"):
            task.update(completed=True, completed_at=c["completed_at"].isoformat())
    return list(by_gid.values()) if unsent else tasks
