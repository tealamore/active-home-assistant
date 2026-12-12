"""/quiet: set quiet hours. Your own timers still go off during them."""
from __future__ import annotations

from telegram import ForceReply

from .. import settings
from ..bot import command, follow_up, reply
from ..timeutil import parse_range

QUIET_PROMPT = "What quiet hours? For example: 23:00-08:00"


async def set_quiet(conn, text: str) -> str:
    hours = parse_range(text)
    if hours is None:
        return "Try /quiet 23:00-08:00 (24-hour times)."
    start, end = hours
    await settings.put(conn, "quiet_hours", {"start": f"{start:%H:%M}", "end": f"{end:%H:%M}"})
    return f"Quiet hours set to {start:%H:%M}–{end:%H:%M}. Timers you set still go off."


@follow_up("quiet")
async def _set(update, context, text):
    async with context.bot_data["pool"].connection() as conn:
        await reply(update, context, await set_quiet(conn, text))


@command("quiet", "Set quiet hours, e.g. /quiet 23:00-08:00", order=60)
async def cmd_quiet(update, context):
    if not context.args:
        context.chat_data["awaiting"] = "quiet"
        await update.effective_message.reply_text(QUIET_PROMPT, reply_markup=ForceReply())
        return
    await _set(update, context, " ".join(context.args))
