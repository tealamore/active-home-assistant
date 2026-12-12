"""/rest and /back: pause everything but urgent deadlines for a while."""
from __future__ import annotations

from datetime import datetime, timedelta

from .. import settings
from ..bot import CALLBACKS, Command, now_utc, reply
from ..notify import Button
from ..timeutil import is_quiet, parse_duration, quiet_end

REST_BUTTONS: list[list[Button]] = [[("1 hour", "rest:60"), ("2 hours", "rest:120"), ("Tonight", "rest:0")]]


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


async def rest_minutes(conn, minutes: int, now: datetime, tz) -> str:
    return await set_rest(conn, "tonight" if minutes == 0 else f"{minutes}m", now, tz)


async def back(conn) -> str:
    await settings.put(conn, "rest_until", None)
    return "Welcome back. Suggestions are on again."


async def cmd_rest(update, context):
    if not context.args:
        await reply(update, context, "Rest for how long?", REST_BUTTONS)
        return
    async with context.bot_data["pool"].connection() as conn:
        await reply(update, context, await set_rest(conn, " ".join(context.args), now_utc(),
                                                    context.bot_data["tz"]))


async def _cb_rest(update, context, minutes: int):
    async with context.bot_data["pool"].connection() as conn:
        text = await rest_minutes(conn, minutes, now_utc(), context.bot_data["tz"])
    await update.callback_query.edit_message_text(text)


async def cmd_back(update, context):
    async with context.bot_data["pool"].connection() as conn:
        await reply(update, context, await back(conn))


CALLBACKS["rest"] = _cb_rest

COMMANDS = [
    Command("rest", "Pause suggestions: /rest 2h or /rest tonight", cmd_rest, button="Rest"),
    Command("back", "End rest mode", cmd_back),
]
