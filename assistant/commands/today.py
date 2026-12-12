"""/today: overdue and due-today tasks, plus open workflows and timers; tap a task to
complete it in Asana (after a confirm)."""
from __future__ import annotations

from datetime import datetime

from .. import completion, scheduler, tasks
from ..bot import callback, command, now_utc, reply
from ..notify import Button, keyboard

MAX_TASK_BUTTONS = 20


STALE_NOTE = "(Couldn't reach Asana just now, so this is from the last sync. See /status.)"


async def in_progress(conn, tz, workflow_lines: list[str]) -> str:
    """Open workflows and running timers, so /today shows everything that's going on."""
    timers = await scheduler.pending(conn, kind="timer")
    lines = [f"- {line}" for line in workflow_lines]
    lines += [f"- Timer at {t['due_at'].astimezone(tz):%H:%M}: {t['payload'].get('label', 'Timer')}" for t in timers]
    return "In progress\n" + "\n".join(lines) if lines else ""


async def today(conn, now: datetime, tz, can_complete: bool = True,
                workflow_lines: list[str] | None = None) -> tuple[str, list[list[Button]]]:
    day = now.astimezone(tz).date()
    items = await tasks.open_due_by(conn, day)
    text = tasks.format_today(items, day)
    running = await in_progress(conn, tz, workflow_lines or [])
    if running:
        text += f"\n\n{running}"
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
    engine = context.bot_data.get("workflows")
    async with context.bot_data["pool"].connection() as conn:
        workflow_lines = [engine.describe(w) for w in await engine.open_all(conn)] if engine else []
        text, buttons = await today(conn, now_utc(), context.bot_data["tz"], can_complete=asana_on,
                                    workflow_lines=workflow_lines)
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
