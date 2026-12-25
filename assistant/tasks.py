"""Reading and moving tasks in our copy."""
from __future__ import annotations

import hashlib
from datetime import date, datetime, timezone

PINNED_PROJECT = "Static Day"


async def open_due_by(conn, day: date) -> list[dict]:
    """Open tasks due on or before `day` (so overdue ones too)."""
    cur = await conn.execute(
        "SELECT * FROM task_list WHERE completed_at IS NULL AND due_on <= %s ORDER BY due_on, name", (day,))
    return await cur.fetchall()


async def get(conn, task_id: int) -> dict | None:
    cur = await conn.execute("SELECT * FROM task_list WHERE id = %s", (task_id,))
    return await cur.fetchone()


async def by_gid(conn, gid: str) -> dict | None:
    cur = await conn.execute("SELECT * FROM task_list WHERE source = 'asana' AND external_id = %s", (gid,))
    return await cur.fetchone()


async def moved(conn, gid: str, to: date, due_at: datetime | None, today: date) -> None:
    """A task has a new due date in Asana: keep our copy the same. Moving one that was due already
    makes it late, and the minutes done since its first date still count."""
    await conn.execute(
        "UPDATE tasks SET first_due_on = CASE WHEN due_on <= %(today)s AND %(to)s > due_on THEN COALESCE(first_due_on, due_on)"
        "   WHEN %(to)s > first_due_on THEN first_due_on END, due_on = %(to)s, due_at = %(due_at)s"
        " WHERE source = 'asana' AND external_id = %(gid)s", {"today": today, "to": to, "due_at": due_at, "gid": gid})


async def reschedule(conn, asana, task: dict, to: date, today: date, tz) -> None:
    """Move a task to another day, in Asana and in our copy. One due at a set time keeps that time,
    which giving Asana only a date would drop."""
    gid, due_at = task["external_id"], None
    if task["due_at"] is None:
        await asana.set_due_on(gid, to.isoformat())
    else:
        due_at = datetime.combine(to, task["due_at"].astimezone(tz).time(), tzinfo=tz)
        await asana.set_due_at(gid, due_at.astimezone(timezone.utc).isoformat())
    await moved(conn, gid, to, due_at, today)


def is_pinned(task: dict, pinned: str = PINNED_PROJECT) -> bool:
    return bool(pinned) and any(p.casefold() == pinned.casefold() for p in task["projects"])


def daily_choice(task: dict, day: date) -> str | None:
    """Today's pick from a `Pick one:` list. Stable for the day, changes the next day."""
    options = task["pick_options"]
    if not options:
        return None
    h = hashlib.sha256(f"{task['id']}:{day.isoformat()}".encode()).digest()
    return options[int.from_bytes(h[:4], "big") % len(options)]
