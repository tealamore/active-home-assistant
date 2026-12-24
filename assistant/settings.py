"""Key/value preferences stored in the `settings` table as JSON."""
from __future__ import annotations

from datetime import time
from typing import Any

from psycopg.types.json import Jsonb

from .timeutil import parse_clock

# Every number that can be changed without touching code: a row in the settings table with
# the same key replaces the default here.
NUMBERS = {
    "undo_seconds": 30,                  # to take back a completion before Asana hears of it
    "running_minutes": 120,              # how long a machine you started is left alone, like the dishwasher
    "explore_percent": 10,               # how often the rules do something else on purpose
}


async def number(conn, key: str) -> int:
    """A setting from NUMBERS. A value that isn't a sensible number counts as not set."""
    value = await get(conn, key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1_000_000:
        return NUMBERS[key]
    return int(value)


async def get(conn, key: str, default: Any = None) -> Any:
    cur = await conn.execute("SELECT value FROM settings WHERE key = %s", (key,))
    row = await cur.fetchone()
    return default if row is None else row["value"]


async def put(conn, key: str, value: Any) -> None:
    await conn.execute(
        "INSERT INTO settings (key, value) VALUES (%s, %s)"
        " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (key, Jsonb(value)),
    )


async def quiet_hours(conn) -> tuple[time, time]:
    q = await get(conn, "quiet_hours") or {}
    start = parse_clock(q.get("start", "")) or time(22, 30)
    end = parse_clock(q.get("end", "")) or time(8, 30)
    return start, end


async def rest_until(conn):
    from datetime import datetime
    raw = await get(conn, "rest_until")
    return datetime.fromisoformat(raw) if raw else None


async def resting(conn, now) -> bool:
    until = await rest_until(conn)
    return until is not None and until > now
