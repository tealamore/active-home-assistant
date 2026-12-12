"""Key/value preferences stored in the `settings` table as JSON."""
from __future__ import annotations

from datetime import time
from typing import Any

from psycopg.types.json import Jsonb

from .timeutil import parse_clock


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
