"""In a moving car nothing asks for you. What was due waits until you've stopped.

Your phone notices, and says only that. It can't tell driving from riding along, so a bus counts too. When it never
says that you've stopped, a ride counts as over after 4 hours (`ride_longest_minutes`).

Timers, the laundry and reminders then come right away, with one sound for all of them. Nudges wait another 10 minutes
(`after_ride_minutes`), so that they don't land while you're getting out, or at a short stop.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from . import settings

LOOK_AGAIN = timedelta(minutes=1)


async def told(conn, riding: bool, since: datetime, now: datetime) -> None:
    await conn.execute(
        "INSERT INTO ride AS r (riding, since, holding) VALUES (%s, %s, %s) ON CONFLICT (only_one) DO UPDATE SET"
        " riding = EXCLUDED.riding, since = EXCLUDED.since, holding = r.holding OR EXCLUDED.holding",
        (riding, min(since, now), riding))


async def _longest(conn) -> timedelta:
    return timedelta(minutes=await settings.number(conn, "ride_longest_minutes"))


async def riding(conn, now: datetime) -> bool:
    cur = await conn.execute("SELECT 1 FROM ride WHERE riding AND since > %s", (now - await _longest(conn),))
    return await cur.fetchone() is not None


async def quiet_until(conn, now: datetime) -> datetime | None:
    """When a nudge may come, or null for now. Nobody knows when a ride ends, so during one it's a minute from now."""
    if await riding(conn, now):
        return now + LOOK_AGAIN
    cur = await conn.execute("SELECT CASE WHEN riding THEN since + %s ELSE since END AS over FROM ride", (await _longest(conn),))
    row = await cur.fetchone()
    until = row and row["over"] + timedelta(minutes=await settings.number(conn, "after_ride_minutes"))
    return until if until and until > now else None


async def holding(conn) -> bool:
    """From when a ride begins until the first pass after it."""
    cur = await conn.execute("SELECT 1 FROM ride WHERE holding")
    return await cur.fetchone() is not None


async def let_go(conn, now: datetime) -> bool:
    """True once after each ride."""
    cur = await conn.execute("UPDATE ride SET holding = false WHERE holding AND NOT (riding AND since > %s) RETURNING 1",
                             (now - await _longest(conn),))
    return await cur.fetchone() is not None
