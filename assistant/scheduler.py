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
    """Raised by a handler when the failure is temporary, like Asana being down."""


# Minutes to wait after each failed attempt; when the list runs out the event is failed.
DEFAULT_BACKOFF = [1, 2, 5, 10]  # 5 attempts over ~18 minutes
BACKOFF: dict[str, list[int]] = {
    # Asana writes back off exponentially for about a day before giving up.
    "completion": [1, 2, 4, 8, 16, 32, 60, 120, 240, 480, 720],
}
# This is never given up on: something you completed. Once the list runs out it goes on every hour, and
# `on_failed` hears of it once.
KEEP_TRYING = ("completion",)
HOURLY = timedelta(hours=1)
# 5 minutes or more past due means the server was down: the loop ticks every 30s.
LATE_AFTER = timedelta(minutes=5)
LATE_PREFIX = "(late, server was down) "
# These wait while you're out, if what they're about was started at home: a timer, or a machine and its reminders.
WAIT_FOR_YOU = ("timer", "wf_step", "wf_prompt", "wf_renudge")
FROM_HOME = "from_home"   # in the payload: you were home when it was started
HELD = "held"             # in the payload: it was due while you were out
RODE = "rode"             # in the payload: it was due while you were in a car
SET_AT = "set_at"         # in a timer's payload
# In a car these wait, wherever they were started. The rest asks nothing of you.
WAIT_FOR_THE_RIDE = (*WAIT_FOR_YOU, "nudge_again")
# Your phone notices a few minutes late that you left. A timer you set this long before that may be for where you are,
# like a parking meter, so it doesn't wait.
AS_YOU_LEFT = timedelta(minutes=30)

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


async def left_home(conn, at: datetime) -> None:
    """Your phone says that you went out, and when it noticed."""
    await conn.execute(
        "UPDATE scheduled_events SET payload = payload - %s WHERE status = 'pending' AND kind = 'timer'"
        " AND (payload->>%s)::timestamptz > %s", (FROM_HOME, SET_AT, at - AS_YOU_LEFT))


async def _hold(conn, now: datetime) -> None:
    """You're out. What's due and was started at home stays pending until you aren't."""
    cur = await conn.execute(
        "UPDATE scheduled_events SET payload = payload || %s WHERE status = 'pending' AND due_at <= %s AND kind = ANY(%s)"
        " AND payload ? %s AND NOT payload ? %s RETURNING id",
        (Jsonb({HELD: True}), now, list(WAIT_FOR_YOU), FROM_HOME, HELD))
    for row in await cur.fetchall():
        log.info("event %s waits until you're home", row["id"])


async def _hold_for_the_ride(conn, now: datetime) -> None:
    cur = await conn.execute(
        "UPDATE scheduled_events SET payload = payload || %s WHERE status = 'pending' AND due_at <= %s AND kind = ANY(%s)"
        " AND NOT payload ? %s RETURNING id", (Jsonb({RODE: True}), now, list(WAIT_FOR_THE_RIDE), RODE))
    for row in await cur.fetchall():
        log.info("event %s waits until you've stopped", row["id"])


def waited(event: dict) -> bool:
    """Whether it was due while you were out or in a car."""
    return HELD in event["payload"] or RODE in event["payload"]


async def tick(conn, handlers: dict[str, Handler], now: datetime, tz: ZoneInfo,
               on_failed: FailedHook | None = None, reporter=None, home: bool | None = None, riding: bool = False) -> int:
    """Run due events. Returns how many fired. `home` is whether you're home, or None when nobody knows, and `riding`
    whether you're in a car."""
    fired = 0
    async with conn.transaction():
        if home is False:
            await _hold(conn, now)
        if riding:
            await _hold_for_the_ride(conn, now)
        q_start, q_end = await settings.quiet_hours(conn)
        quiet = is_quiet(now, q_start, q_end, tz)
        # When the phone loses track of you, what waited isn't lost, but it's no reason to wake you.
        waits = home is False or (home is None and quiet)
        cur = await conn.execute(
            "SELECT * FROM scheduled_events WHERE status = 'pending' AND due_at <= %s AND NOT (%s AND payload ? %s)"
            " AND NOT (%s AND kind = ANY(%s)) ORDER BY due_at, id LIMIT 20 FOR UPDATE SKIP LOCKED",
            (now, waits, HELD, riding, list(WAIT_FOR_THE_RIDE)),
        )
        events = await cur.fetchall()
        if not events:
            return 0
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
            late = now - ev["due_at"] >= LATE_AFTER and not waited(ev)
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
