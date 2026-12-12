"""/timer and /timers: durable one-off timers, with Cancel buttons."""
from __future__ import annotations

from datetime import datetime

from telegram import ForceReply

from .. import scheduler
from ..bot import CALLBACKS, FOLLOW_UPS, Command, now_utc, reply
from ..notify import Button
from ..timeutil import fmt_duration, parse_duration

TIMER_PROMPT = "How long? For example: 20m water the plants"
MAX_LABEL = 200


async def start_timer(conn, text: str, now: datetime, tz) -> str:
    parsed = parse_duration(text)
    if parsed is None:
        return f"I couldn't read a duration there. {TIMER_PROMPT}"
    delta, label = parsed
    label = label[:MAX_LABEL] or "Timer"
    due = now + delta
    await scheduler.schedule(conn, "timer", due, {"label": label})
    return f"Timer set: {label}, in {fmt_duration(delta)} (at {due.astimezone(tz):%H:%M})."


async def list_timers(conn, tz) -> tuple[str, list[list[Button]]]:
    rows = await scheduler.pending(conn, kind="timer")
    if not rows:
        return "No timers running.", []
    lines = ["Timers:"]
    buttons = []
    for r in rows:
        label = r["payload"].get("label", "Timer")
        lines.append(f"- {r['due_at'].astimezone(tz):%a %H:%M}  {label}")
        buttons.append([(f"Cancel: {label[:30]}", f"tcancel:{r['id']}")])
    return "\n".join(lines), buttons


async def cancel_timer(conn, event_id: int) -> str:
    return "Timer cancelled." if await scheduler.cancel(conn, event_id, kind="timer") else "That timer already finished."


def timer_handler(notifier):
    """Scheduler handler: the timer went off."""
    async def handle(conn, event: dict, late: bool, now: datetime) -> None:
        text = f"Timer: {event['payload'].get('label', 'Timer')}"
        await notifier.send((scheduler.LATE_PREFIX if late else "") + text)
    return handle


async def cmd_timer(update, context):
    text = " ".join(context.args or [])
    if not text:
        context.chat_data["awaiting"] = "timer"
        await update.effective_message.reply_text(TIMER_PROMPT, reply_markup=ForceReply())
        return
    await _set(update, context, text)


async def _set(update, context, text):
    async with context.bot_data["pool"].connection() as conn:
        await reply(update, context, await start_timer(conn, text, now_utc(), context.bot_data["tz"]))


async def cmd_timers(update, context):
    async with context.bot_data["pool"].connection() as conn:
        text, buttons = await list_timers(conn, context.bot_data["tz"])
    await reply(update, context, text, buttons)


async def _cb_cancel(update, context, event_id: int):
    async with context.bot_data["pool"].connection() as conn:
        text = await cancel_timer(conn, event_id)
    await update.callback_query.edit_message_text(text)


FOLLOW_UPS["timer"] = _set
CALLBACKS["tcancel"] = _cb_cancel

COMMANDS = [
    Command("timer", "Set a timer, e.g. /timer 20m water the plants", cmd_timer),
    Command("timers", "List timers, with Cancel buttons", cmd_timers, button="Timers"),
]
