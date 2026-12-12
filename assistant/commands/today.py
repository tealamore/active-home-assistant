"""/today: overdue and due-today tasks; tap one to complete it in Asana (after a confirm)."""
from __future__ import annotations

from datetime import datetime

from .. import completion, tasks
from ..bot import callback, command, now_utc, reply
from ..notify import Button, keyboard

MAX_TASK_BUTTONS = 20


STALE_NOTE = "(Couldn't reach Asana just now, so this is from the last sync. See /status.)"


async def today(conn, now: datetime, tz, can_complete: bool = True) -> tuple[str, list[list[Button]]]:
    day = now.astimezone(tz).date()
    items = await tasks.open_due_by(conn, day)
    text = tasks.format_today(items, day)
    buttons = [[(f"Complete: {t['name'][:40]}", f"tdone:{t['id']}")]
               for t in items if can_complete and t["source"] == "asana"][:MAX_TASK_BUTTONS]
    if buttons:
        text += "\n\nTap a task below to complete it in Asana (you'll be asked to confirm)."
    return text, buttons


async def confirm_prompt(conn, task_id: int) -> tuple[str, list[list[Button]] | None]:
    t = await tasks.get(conn, task_id)
    if t is None or t["completed_at"] is not None:
        return "That task is already done.", None
    return f"Complete \"{t['name']}\" in Asana?", [[("Yes, complete it", f"tconf:{t['id']}"), ("Cancel", f"tno:{t['id']}")]]


@command("today", "Today's and overdue tasks", button="Today", order=10)
async def cmd_today(update, context):
    asana_on = context.bot_data.get("asana") is not None
    # While Asana is the source of truth, pull from it first. Off: show what we have.
    fresh = await context.bot_data["refresh"]() if asana_on else True
    async with context.bot_data["pool"].connection() as conn:
        text, buttons = await today(conn, now_utc(), context.bot_data["tz"], can_complete=asana_on)
    if not fresh:
        text = f"{STALE_NOTE}\n\n{text}"
    await reply(update, context, text, buttons)


@callback("tdone")
async def _cb_pick(update, context, task_id: int):
    """Tapping a task only asks; it never writes to Asana."""
    async with context.bot_data["pool"].connection() as conn:
        text, buttons = await confirm_prompt(conn, task_id)
    await update.effective_message.reply_text(text, reply_markup=keyboard(buttons))


@callback("tconf")
async def _cb_confirm(update, context, task_id: int):
    """The only path in the bot that writes to Asana."""
    async with context.bot_data["pool"].connection() as conn:
        async with conn.transaction():
            task = await tasks.get(conn, task_id)
            text = ("That task is gone." if task is None else
                    await completion.complete(conn, context.bot_data["asana"], task, now_utc()))
    await update.callback_query.edit_message_text(text)


@callback("tno")
async def _cb_cancel(update, context, task_id: int):
    await update.callback_query.edit_message_text("OK, left it open.")
