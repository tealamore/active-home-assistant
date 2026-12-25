"""/status: rest and quiet state, nudges today, what's next, last Asana sync. Doubles as a health check."""
from __future__ import annotations

from datetime import datetime, timedelta

from .. import crossed, scheduler, settings, weather
from ..bandit import shadow
from ..bot import command, now_utc, reply
from ..timeutil import fmt_duration, is_quiet


async def status(conn, now: datetime, tz, last_sync: datetime | None, sync_failures: int,
                 workflow_lines: list[str], asana_on: bool = True, weather_on: bool = False) -> str:
    until = await settings.rest_until(conn)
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
    lines.append(await _crossed_line(conn, now))
    lines += workflow_lines
    upcoming = await scheduler.pending(conn, limit=5)
    if upcoming:
        lines.append("Next up:")
        for ev in upcoming:
            label = ev["payload"].get("label") or ev["payload"].get("name") or ev["kind"].replace("_", " ")
            lines.append(f"  - {ev['due_at'].astimezone(tz):%a %H:%M}  {label}")
    if not asana_on:
        lines.append("Asana: turned off")
    elif last_sync:
        lines.append(f"Last Asana sync: {fmt_duration(now - last_sync)} ago" if now - last_sync >= timedelta(minutes=1)
                     else "Last Asana sync: just now")
    else:
        lines.append("Last Asana sync: not yet")
    if sync_failures:
        lines.append(f"Asana sync failing: {sync_failures} in a row")
    lines.append(await _weather_line(conn, now) if weather_on else "Weather: off (no location set)")
    lines.append(await _engine_line(conn))
    return "\n".join(lines)


async def _crossed_line(conn, now: datetime) -> str:
    last = await crossed.last(conn)
    if last is None:
        return "Last crossed off: nothing yet"
    age = max(now - last["crossed_at"], timedelta())   # Asana's clock can be a little ahead of ours
    return f"Last crossed off: {last['name'][:100]}, {fmt_duration(age)} ago"


async def _engine_line(conn) -> str:
    mode = await shadow.engine(conn)
    if mode == "rules":
        return "Nudge engine: rules"
    cur = await conn.execute("SELECT count(*) AS n FROM bandit_decisions WHERE reward IS NOT NULL")
    n = (await cur.fetchone())["n"]
    label = "learned (live)" if mode == "bandit" else "rules, learning in the background"
    return f"Nudge engine: {label}, {n} outcome{'' if n == 1 else 's'} learned"


async def _weather_line(conn, now: datetime) -> str:
    fetched = await weather.last_fetch(conn)
    if fetched is None:
        return "Weather: no forecast yet"
    age = now - fetched
    text = "Weather: updated just now" if age < timedelta(minutes=1) else f"Weather: updated {fmt_duration(age)} ago"
    return text + (" (stale, ignored)" if age > weather.STALE_AFTER else "")


@command("status", "Rest, quiet hours, what's coming up, last sync", button="Status", order=70)
async def cmd_status(update, context):
    data = context.bot_data
    monitor = data["service"].copy.monitor
    async with data["pool"].connection() as conn:
        wf_lines = [data["workflows"].describe(w) for w in await data["workflows"].open_all(conn)]
        text = await status(conn, now_utc(), data["tz"], monitor.last_success, monitor.failures, wf_lines,
                            asana_on=data["service"].copy.asana is not None,
                            weather_on=data["service"].weather is not None)
    await reply(update, context, text)
