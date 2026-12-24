"""Durable timers: every future reminder is a row in `scheduled_events`.

A tick claims due rows with FOR UPDATE SKIP LOCKED, runs each handler, and
marks the row done in the same transaction, so a crash mid-send just means the
event fires on the next tick. Anything that came due while the server was down
fires on the first tick after start.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from . import settings
from .timeutil import is_quiet, quiet_end

log = logging.getLogger(__name__)

class Retry(Exception):
    """Raised by a handler when the failure is temporary (Telegram or Asana down)."""


# Minutes to wait after each failed attempt; when the list runs out the event is failed.
DEFAULT_BACKOFF = [1, 2, 5, 10]  # 5 attempts over ~18 minutes
BACKOFF: dict[str, list[int]] = {
    # Asana writes back off exponentially for about a day before giving up.
    "asana_complete": [1, 2, 4, 8, 16, 32, 60, 120, 240, 480, 720],
    "completion": [1, 2, 4, 8, 16, 32, 60, 120, 240, 480, 720],
    "message": [1, 2, 5, 10, 30, 60],
}
# These are never given up on: something you completed, and news that you have to hear. Once the list
# runs out they go on every hour, and `on_failed` hears of it once.
KEEP_TRYING = ("completion", "message")
HOURLY = timedelta(hours=1)
# 5 minutes or more past due means the server was down: the loop ticks every 30s.
LATE_AFTER = timedelta(minutes=5)
LATE_PREFIX = "(late, server was down) "

# handler(conn, event_row, late, now) -> None; raise Retry to try again later.
Handler = Callable[[object, dict, bool, datetime], Awaitable[None]]
# on_failed(conn, event_row) -> None: called once when an event gives up after retries.
FailedHook = Callable[[object, dict], Awaitable[None]]


async def schedule(conn, kind: str, due_at: datetime, payload: dict | None = None,
                   workflow_id: int | None = None) -> int:
    cur = await conn.execute(
        "INSERT INTO scheduled_events (kind, due_at, payload, workflow_id)"
        " VALUES (%s, %s, %s, %s) RETURNING id",
        (kind, due_at, Jsonb(payload or {}), workflow_id),
    )
    return (await cur.fetchone())["id"]


async def cancel(conn, event_id: int, kind: str | None = None) -> bool:
    cur = await conn.execute(
        "UPDATE scheduled_events SET status = 'cancelled'"
        " WHERE id = %s AND status = 'pending' AND (%s::text IS NULL OR kind = %s) RETURNING id",
        (event_id, kind, kind),
    )
    return await cur.fetchone() is not None


async def pending(conn, kind: str | None = None, limit: int = 50) -> list[dict]:
    cur = await conn.execute(
        "SELECT * FROM scheduled_events WHERE status = 'pending'"
        " AND (%s::text IS NULL OR kind = %s) ORDER BY due_at LIMIT %s",
        (kind, kind, limit),
    )
    return await cur.fetchall()


async def tick(conn, handlers: dict[str, Handler], now: datetime, tz: ZoneInfo,
               on_failed: FailedHook | None = None, reporter=None) -> int:
    """Run due events. Returns how many fired."""
    fired = 0
    async with conn.transaction():
        cur = await conn.execute(
            "SELECT * FROM scheduled_events WHERE status = 'pending' AND due_at <= %s"
            " ORDER BY due_at, id LIMIT 20 FOR UPDATE SKIP LOCKED",
            (now,),
        )
        events = await cur.fetchall()
        if not events:
            return 0
        q_start, q_end = await settings.quiet_hours(conn)
        quiet = is_quiet(now, q_start, q_end, tz)
        for ev in events:
            if ev["payload"].get("follow_up") and quiet:
                # Follow-up reminders wait for the end of quiet hours; explicit timers don't.
                await _update(conn, ev["id"], due_at=quiet_end(now, q_start, q_end, tz))
                continue
            handler = handlers.get(ev["kind"])
            if handler is None:
                log.error("no handler for event kind %r (id %s)", ev["kind"], ev["id"])
                await _update(conn, ev["id"], status="failed")
                continue
            late = now - ev["due_at"] >= LATE_AFTER
            try:
                async with conn.transaction():  # savepoint: a failing handler can't poison the rest
                    await handler(conn, ev, late, now)
            except Retry as e:
                attempts = ev["attempts"] + 1
                backoff = BACKOFF.get(ev["kind"], DEFAULT_BACKOFF)
                if attempts > len(backoff) and ev["kind"] not in KEEP_TRYING:
                    log.error("event %s (%s) failed after %s attempts: %s", ev["id"], ev["kind"], attempts, e)
                    await _update(conn, ev["id"], status="failed", attempts=attempts)
                    await _report_failure(conn, on_failed, ev)
                else:
                    retry = now + (timedelta(minutes=backoff[attempts - 1]) if attempts <= len(backoff) else HOURLY)
                    log.warning("event %s (%s) attempt %s failed, retrying at %s: %s",
                                ev["id"], ev["kind"], attempts, retry, e)
                    await _update(conn, ev["id"], due_at=retry, attempts=attempts)
                    if attempts == len(backoff) + 1:
                        await _report_failure(conn, on_failed, ev)
                continue
            except Exception as e:
                log.exception("event %s (%s) handler crashed", ev["id"], ev["kind"])
                if ev["kind"] in KEEP_TRYING:
                    await _update(conn, ev["id"], due_at=now + HOURLY, attempts=ev["attempts"] + 1)
                else:
                    await _update(conn, ev["id"], status="failed", attempts=ev["attempts"] + 1)
                if reporter is not None:
                    await reporter.report(f"the {ev['kind']} event", e)
                continue
            await _update(conn, ev["id"], status="done")
            fired += 1
    return fired


async def _report_failure(conn, on_failed: FailedHook | None, ev: dict) -> None:
    if on_failed is None:
        return
    try:
        async with conn.transaction():
            await on_failed(conn, ev)
    except Exception:
        log.exception("couldn't report failure of event %s", ev["id"])


async def _update(conn, event_id: int, **fields) -> None:
    cols = ", ".join(f"{k} = %({k})s" for k in fields)  # keys are fixed by the callers above
    await conn.execute(f"UPDATE scheduled_events SET {cols} WHERE id = %(id)s", {**fields, "id": event_id})
