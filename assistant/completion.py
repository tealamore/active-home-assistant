"""Completing a task in Asana: the bot's only write to Asana.

It only happens after you pick a task in /today and confirm. If Asana is down
the write is queued as a scheduled event and retried with exponential backoff
for about a day (scheduler.BACKOFF["asana_complete"]); you're told if it
finally fails.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from . import crossed, scheduler
from .asana.client import AsanaError

log = logging.getLogger(__name__)
KIND = "asana_complete"


async def _mark_done(conn, task_id: int, now: datetime) -> None:
    # The task first, then the record: the order a sync locks them in, or the two can block each other.
    await conn.execute("UPDATE tasks SET completed_at = %s WHERE id = %s", (now, task_id))
    await crossed.record_task(conn, task_id, now)


async def _already_queued(conn, task_id: int) -> bool:
    cur = await conn.execute(
        "SELECT 1 FROM scheduled_events WHERE kind = %s AND status = 'pending'"
        " AND (payload->>'task_id')::bigint = %s", (KIND, task_id))
    return await cur.fetchone() is not None


async def complete(conn, client, task: dict, now: datetime) -> str:
    """Try now; queue retries if Asana is temporarily unavailable."""
    if client is None:
        return "Asana is turned off, so I can't complete tasks there."
    if task["source"] != "asana":
        return "That task isn't from Asana."
    if task["completed_at"] is not None:
        return "That task is already done."
    if await _already_queued(conn, task["id"]):
        return "Already on it: I'm still retrying that one."
    try:
        await client.complete_task(task["external_id"])
    except AsanaError as e:
        if not e.transient:
            log.warning("Asana refused completion: %s", e)
            return f"Asana refused that ({e}). It's still open there."
        await scheduler.schedule(conn, KIND, now + timedelta(minutes=1), {
            "task_id": task["id"], "gid": task["external_id"], "name": task["name"]})
        return ("Asana isn't answering right now. I'll keep retrying for about a day "
                "and tell you if it doesn't go through.")
    await _mark_done(conn, task["id"], now)
    return f"Completed in Asana: {task['name']}"


def handler(client, notifier):
    """Scheduler handler for queued completions."""
    async def handle(conn, ev, late, now):
        p = ev["payload"]
        if client is None:  # queued before Asana was turned off
            await notifier.send(f"Asana is turned off, so \"{p['name']}\" wasn't completed there.")
            return
        try:
            await client.complete_task(p["gid"])
        except AsanaError as e:
            if e.transient:
                raise scheduler.Retry(str(e)) from None
            await notifier.send(f"Asana refused to complete \"{p['name']}\" ({e}). It's still open there.")
            return
        await _mark_done(conn, p["task_id"], now)
        await notifier.send(f"Asana is back. Completed: {p['name']}")
    return handle


def failed_hook(notifier):
    """Told once when a queued completion runs out of retries."""
    async def on_failed(conn, ev):
        if ev["kind"] == KIND:
            await notifier.send(
                f"I couldn't reach Asana to complete \"{ev['payload']['name']}\" after retrying for "
                "about a day. It's still open there; please complete it in Asana.")
    return on_failed
