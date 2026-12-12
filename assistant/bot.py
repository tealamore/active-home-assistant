"""Telegram interface: commands, the button keyboard, and inline buttons.

Only the configured chat is served. A gate handler runs before everything
else and silently drops updates from any other chat, so strangers who find
the bot get no reply at all.

Command logic lives in small functions that take a DB connection and return
text, so it can be tested without Telegram.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable

from telegram import BotCommand, ForceReply, ReplyKeyboardMarkup, Update
from telegram.ext import (Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, TypeHandler, filters)

from . import completion, rules, scheduler, tasks, views
from .notify import Button, keyboard
from .timeutil import fmt_duration, parse_duration

log = logging.getLogger(__name__)

TIMER_PROMPT = "How long? For example: 20m water the plants"
MAX_LABEL = 200

# Inline button callbacks: prefix -> handler(update, context, *int_args)
# Callback data is `prefix:n[:n[:n]]`; anything else is ignored.
CALLBACKS: dict[str, Callable] = {}
# Text answers to a follow-up question ("How long?"): state name -> handler(update, context, text)
FOLLOW_UPS: dict[str, Callable] = {}
_CALLBACK = re.compile(r"^([a-z_]{1,20})((?::\d{1,18}){1,3})$")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


# ---------- command logic (testable) ----------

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
        lines.append(f"• {r['due_at'].astimezone(tz):%a %H:%M}  {label}")
        buttons.append([(f"Cancel: {label[:30]}", f"tcancel:{r['id']}")])
    return "\n".join(lines), buttons


async def cancel_timer(conn, event_id: int) -> str:
    return "Timer cancelled." if await scheduler.cancel(conn, event_id, kind="timer") else "That timer already finished."


def timer_handler(notifier):
    async def handle(conn, event: dict, late: bool, now: datetime) -> None:
        text = f"⏰ {event['payload'].get('label', 'Timer')}"
        await notifier.send((scheduler.LATE_PREFIX if late else "") + text)
    return handle


# ---------- Telegram wiring ----------

@dataclass
class Command:
    name: str
    description: str
    handler: Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]]
    button: str | None = None  # label on the persistent keyboard, if any


async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat is None or chat.id != context.bot_data["chat_id"]:
        log.warning("ignored update from unauthorized chat")
        raise ApplicationHandlerStop


def reply_keyboard(commands: list[Command]) -> ReplyKeyboardMarkup:
    labels = [c.button for c in commands if c.button]
    rows = [labels[i:i + 3] for i in range(0, len(labels), 3)]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)


async def reply(update: Update, context, text: str, buttons: list[list[Button]] | None = None) -> None:
    markup = keyboard(buttons) if buttons else context.bot_data["keyboard"]
    await update.effective_message.reply_text(text, reply_markup=markup)


async def cmd_start(update, context):
    await reply(update, context, "Hi! I'm connected to this chat. Use the buttons below or the menu.")


async def cmd_timer(update, context):
    text = " ".join(context.args or [])
    if not text:
        context.chat_data["awaiting"] = "timer"
        await update.effective_message.reply_text(TIMER_PROMPT, reply_markup=ForceReply())
        return
    async with context.bot_data["pool"].connection() as conn:
        await reply(update, context, await start_timer(conn, text, now_utc(), context.bot_data["tz"]))


async def cmd_timers(update, context):
    async with context.bot_data["pool"].connection() as conn:
        text, buttons = await list_timers(conn, context.bot_data["tz"])
    await reply(update, context, text, buttons)


async def cmd_sync(update, context):
    await reply(update, context, await context.bot_data["sync_now"]())


async def cmd_laundry(update, context):
    async with context.bot_data["pool"].connection() as conn:
        async with conn.transaction():
            text, buttons = await context.bot_data["workflows"].start(conn, "laundry", now_utc())
    await reply(update, context, text, buttons)


async def _cb_workflow(update, context, workflow_id: int, seq: int = -1, index: int = -1):
    async with context.bot_data["pool"].connection() as conn:
        async with conn.transaction():
            text = await context.bot_data["workflows"].press(conn, workflow_id, seq, index, now_utc())
    await update.callback_query.edit_message_text(text)

CALLBACKS["wf"] = _cb_workflow


# ----- /today and completing in Asana -----

async def cmd_today(update, context):
    async with context.bot_data["pool"].connection() as conn:
        text, buttons = await views.today(conn, now_utc(), context.bot_data["tz"])
    await reply(update, context, text, buttons)


async def _cb_task_pick(update, context, task_id: int):
    async with context.bot_data["pool"].connection() as conn:
        text, buttons = await views.confirm_prompt(conn, task_id)
    await update.effective_message.reply_text(text, reply_markup=keyboard(buttons))


async def _cb_task_confirm(update, context, task_id: int):
    async with context.bot_data["pool"].connection() as conn:
        async with conn.transaction():
            task = await tasks.get(conn, task_id)
            text = ("That task is gone." if task is None else
                    await completion.complete(conn, context.bot_data["asana"], task, now_utc()))
    await update.callback_query.edit_message_text(text)


async def _cb_task_cancel(update, context, task_id: int):
    await update.callback_query.edit_message_text("OK, left it open.")

CALLBACKS.update(tdone=_cb_task_pick, tconf=_cb_task_confirm, tno=_cb_task_cancel)


# ----- rest, quiet hours, status -----

async def cmd_rest(update, context):
    if not context.args:
        await reply(update, context, "Rest for how long?", views.REST_BUTTONS)
        return
    async with context.bot_data["pool"].connection() as conn:
        await reply(update, context, await views.set_rest(conn, " ".join(context.args), now_utc(),
                                                          context.bot_data["tz"]))


async def _cb_rest(update, context, minutes: int):
    async with context.bot_data["pool"].connection() as conn:
        text = await views.rest_minutes(conn, minutes, now_utc(), context.bot_data["tz"])
    await update.callback_query.edit_message_text(text)

CALLBACKS["rest"] = _cb_rest


async def cmd_back(update, context):
    async with context.bot_data["pool"].connection() as conn:
        await reply(update, context, await views.back(conn))


QUIET_PROMPT = "What quiet hours? For example: 23:00-08:00"


async def _quiet_follow_up(update, context, text):
    async with context.bot_data["pool"].connection() as conn:
        await reply(update, context, await views.set_quiet(conn, text))

FOLLOW_UPS["quiet"] = _quiet_follow_up


async def cmd_quiet(update, context):
    if not context.args:
        context.chat_data["awaiting"] = "quiet"
        await update.effective_message.reply_text(QUIET_PROMPT, reply_markup=ForceReply())
        return
    await _quiet_follow_up(update, context, " ".join(context.args))


async def cmd_status(update, context):
    data = context.bot_data
    monitor = data["service"].monitor
    async with data["pool"].connection() as conn:
        wf_lines = [data["workflows"].describe(w) for w in await data["workflows"].open_all(conn)]
        text = await views.status(conn, now_utc(), data["tz"], monitor.last_success, monitor.failures, wf_lines)
    await reply(update, context, text)


# ----- I'm free, and the buttons on nudges -----

async def cmd_free(update, context):
    async with context.bot_data["pool"].connection() as conn:
        text = await rules.free(conn, context.bot_data["notifier"], now_utc(), context.bot_data["tz"])
    if text:
        await reply(update, context, text)


def _nudge_response(action):
    async def handle(update, context, sid: int):
        async with context.bot_data["pool"].connection() as conn:
            async with conn.transaction():
                text = await rules.respond(conn, sid, action, now_utc(), context.bot_data["tz"])
        await update.callback_query.edit_message_text(text)
    return handle


async def _cb_pick_another(update, context, sid: int):
    async with context.bot_data["pool"].connection() as conn:
        text = await rules.pick_another(conn, context.bot_data["notifier"], sid, now_utc(),
                                        context.bot_data["tz"])
    await update.callback_query.edit_message_text(text)

CALLBACKS.update(sdone=_nudge_response("done"), ssnz=_nudge_response("snooze"),
                 sdis=_nudge_response("dismiss"), another=_cb_pick_another)


def core_commands() -> list[Command]:
    # Keyboard buttons appear in this order: Today, Laundry, I'm free, Rest, Timers, Status.
    return [
        Command("start", "Check the bot is connected", cmd_start),
        Command("today", "Today's and overdue tasks", cmd_today, button="Today"),
        Command("laundry", "Start laundry, or see where it's at", cmd_laundry, button="Laundry"),
        Command("free", "I have time now: suggest something", cmd_free, button="I'm free"),
        Command("rest", "Pause suggestions: /rest 2h or /rest tonight", cmd_rest, button="Rest"),
        Command("back", "End rest mode", cmd_back),
        Command("timer", "Set a timer, e.g. /timer 20m water the plants", cmd_timer),
        Command("timers", "List timers, with Cancel buttons", cmd_timers, button="Timers"),
        Command("quiet", "Set quiet hours, e.g. /quiet 23:00-08:00", cmd_quiet),
        Command("status", "Rest, quiet hours, what's coming up, last sync", cmd_status, button="Status"),
        Command("sync", "Sync Asana now", cmd_sync),
    ]



async def _timer_follow_up(update, context, text):
    async with context.bot_data["pool"].connection() as conn:
        await reply(update, context, await start_timer(conn, text, now_utc(), context.bot_data["tz"]))

FOLLOW_UPS["timer"] = _timer_follow_up



async def _cb_timer_cancel(update, context, event_id: int):
    async with context.bot_data["pool"].connection() as conn:
        text = await cancel_timer(conn, event_id)
    await update.callback_query.edit_message_text(text)

CALLBACKS["tcancel"] = _cb_timer_cancel


async def on_callback(update: Update, context):
    q = update.callback_query
    await q.answer()
    m = _CALLBACK.match(q.data or "")
    handler = CALLBACKS.get(m.group(1)) if m else None
    if handler is None:
        log.warning("unknown callback data")
        return
    await handler(update, context, *(int(n) for n in m.group(2)[1:].split(":")))


def build_app(token: str, chat_id: int, commands: list[Command], bot_data: dict) -> Application:
    async def post_init(app: Application) -> None:
        await app.bot.set_my_commands([BotCommand(c.name, c.description) for c in commands])

    app = Application.builder().token(token).post_init(post_init).build()
    app.bot_data.update(bot_data, chat_id=chat_id, keyboard=reply_keyboard(commands))
    by_button = {c.button: c.handler for c in commands if c.button}

    async def on_text(update: Update, context):
        text = (update.effective_message.text or "").strip()
        awaiting = context.chat_data.pop("awaiting", None)
        if awaiting in FOLLOW_UPS:
            await FOLLOW_UPS[awaiting](update, context, text)
        elif text in by_button:
            context.args = []
            await by_button[text](update, context)
        else:
            await reply(update, context, "I only understand the buttons and commands for now. Tap the menu to see them.")

    app.add_handler(TypeHandler(Update, gate), group=-1)
    for c in commands:
        app.add_handler(CommandHandler(c.name, c.handler))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    return app
