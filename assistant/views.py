"""Text for /today, /rest, /quiet and /status. Plain functions, tested without Telegram."""
from __future__ import annotations

from datetime import datetime, timedelta

from . import scheduler, settings, tasks
from .notify import Button
from .timeutil import fmt_duration, is_quiet, parse_duration, parse_range, quiet_end

MAX_TASK_BUTTONS = 20


async def today(conn, now: datetime, tz) -> tuple[str, list[list[Button]]]:
    day = now.astimezone(tz).date()
    items = await tasks.open_due_by(conn, day)
    text = tasks.format_today(items, day)
    buttons = [[(f"✓ {t['name'][:40]}", f"tdone:{t['id']}")]
               for t in items if t["source"] == "asana"][:MAX_TASK_BUTTONS]
    if buttons:
        text += "\n\nTap a task below to complete it in Asana (you'll be asked to confirm)."
    return text, buttons


async def confirm_prompt(conn, task_id: int) -> tuple[str, list[list[Button]] | None]:
    t = await tasks.get(conn, task_id)
    if t is None or t["completed_at"] is not None:
        return "That task is already done.", None
    return f"Complete \"{t['name']}\" in Asana?", [[("Yes, complete it", f"tconf:{t['id']}"), ("Cancel", f"tno:{t['id']}")]]


# ----- rest mode -----

async def rest_until(conn) -> datetime | None:
    raw = await settings.get(conn, "rest_until")
    return datetime.fromisoformat(raw) if raw else None


async def resting(conn, now: datetime) -> bool:
    until = await rest_until(conn)
    return until is not None and until > now


async def tonight_end(conn, now: datetime, tz) -> datetime:
    """The end of the next quiet hours (tomorrow morning, normally)."""
    start, end = await settings.quiet_hours(conn)
    if is_quiet(now, start, end, tz):
        return quiet_end(now, start, end, tz)
    local = now.astimezone(tz)
    next_start = datetime.combine(local.date(), start, tzinfo=tz)
    if next_start <= local:
        next_start += timedelta(days=1)
    return quiet_end(next_start, start, end, tz)


async def set_rest(conn, text: str, now: datetime, tz) -> str:
    text = text.strip().lower()
    if text in ("tonight", "night", "evening"):
        until = await tonight_end(conn, now, tz)
    else:
        parsed = parse_duration(text)
        if parsed is None or parsed[1]:
            return "Try /rest 2h or /rest tonight."
        until = now + parsed[0]
    await settings.put(conn, "rest_until", until.isoformat())
    return f"Resting until {until.astimezone(tz):%a %H:%M}. Only urgent deadlines will get through. /back to end it early."


REST_BUTTONS: list[list[Button]] = [[("1 hour", "rest:60"), ("2 hours", "rest:120"), ("Tonight", "rest:0")]]


async def rest_minutes(conn, minutes: int, now: datetime, tz) -> str:
    return await set_rest(conn, "tonight" if minutes == 0 else f"{minutes}m", now, tz)


async def back(conn) -> str:
    await settings.put(conn, "rest_until", None)
    return "Welcome back. Suggestions are on again."


# ----- quiet hours -----

async def set_quiet(conn, text: str) -> str:
    rng = parse_range(text)
    if rng is None:
        return "Try /quiet 23:00-08:00 (24-hour times)."
    a, b = rng
    await settings.put(conn, "quiet_hours", {"start": f"{a:%H:%M}", "end": f"{b:%H:%M}"})
    return f"Quiet hours set to {a:%H:%M}–{b:%H:%M}. Timers you set still go off."


# ----- status -----

async def status(conn, now: datetime, tz, last_sync: datetime | None, sync_failures: int,
                 workflow_lines: list[str]) -> str:
    until = await rest_until(conn)
    start, end = await settings.quiet_hours(conn)
    cap = await settings.get(conn, "daily_cap", 6)
    day_start = datetime.combine(now.astimezone(tz).date(), datetime.min.time(), tzinfo=tz)
    cur = await conn.execute("SELECT count(*) AS n FROM suggestions WHERE sent_at >= %s", (day_start,))
    sent = (await cur.fetchone())["n"]
    lines = [
        f"Rest: on until {until.astimezone(tz):%a %H:%M}" if until and until > now else "Rest: off",
        f"Quiet hours: {start:%H:%M}–{end:%H:%M}" + (" (quiet now)" if is_quiet(now, start, end, tz) else ""),
        f"Nudges today: {sent} (cap {cap})",
    ]
    lines += workflow_lines
    upcoming = await scheduler.pending(conn, limit=5)
    if upcoming:
        lines.append("Next up:")
        for ev in upcoming:
            label = ev["payload"].get("label") or ev["payload"].get("name") or ev["kind"].replace("_", " ")
            lines.append(f"  • {ev['due_at'].astimezone(tz):%a %H:%M}  {label}")
    if last_sync:
        lines.append(f"Last Asana sync: {fmt_duration(now - last_sync)} ago" if now - last_sync >= timedelta(minutes=1)
                     else "Last Asana sync: just now")
    else:
        lines.append("Last Asana sync: not yet")
    if sync_failures:
        lines.append(f"Asana sync failing: {sync_failures} in a row")
    return "\n".join(lines)
