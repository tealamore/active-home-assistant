"""/quiet: set quiet hours. Your own timers still go off during them."""
from __future__ import annotations

from telegram import ForceReply

from .. import settings
from ..bot import FOLLOW_UPS, Command, reply
from ..timeutil import parse_range

QUIET_PROMPT = "What quiet hours? For example: 23:00-08:00"


async def set_quiet(conn, text: str) -> str:
    rng = parse_range(text)
    if rng is None:
        return "Try /quiet 23:00-08:00 (24-hour times)."
    a, b = rng
    await settings.put(conn, "quiet_hours", {"start": f"{a:%H:%M}", "end": f"{b:%H:%M}"})
    return f"Quiet hours set to {a:%H:%M}–{b:%H:%M}. Timers you set still go off."


async def _set(update, context, text):
    async with context.bot_data["pool"].connection() as conn:
        await reply(update, context, await set_quiet(conn, text))


async def cmd_quiet(update, context):
    if not context.args:
        context.chat_data["awaiting"] = "quiet"
        await update.effective_message.reply_text(QUIET_PROMPT, reply_markup=ForceReply())
        return
    await _set(update, context, " ".join(context.args))


FOLLOW_UPS["quiet"] = _set

COMMAND = Command("quiet", "Set quiet hours, e.g. /quiet 23:00-08:00", cmd_quiet)
