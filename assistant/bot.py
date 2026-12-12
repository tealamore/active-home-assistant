"""Telegram wiring: the chat lock, the keyboard, and routing to commands.

Each command lives in its own module under assistant/commands/. This file only
holds what they share.

Only the configured chat is served. A gate handler runs before everything
else and silently drops updates from any other chat, so strangers who find
the bot get no reply at all.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable

from telegram import BotCommand, ReplyKeyboardMarkup, Update
from telegram.ext import (Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, TypeHandler, filters)

from .notify import Button, keyboard

log = logging.getLogger(__name__)

# Filled in by the @command, @callback and @follow_up decorators below, when
# assistant/commands/ is imported.
COMMANDS: list["Command"] = []
# Inline button callbacks: prefix -> handler(update, context, *numbers)
CALLBACKS: dict[str, Callable] = {}
# Button data is a short prefix plus one to three numbers, e.g. "tcancel:12" or
# "wf:7:3:0" (workflow 7, step 3, button 0). Anything else is ignored, so a
# forged button can't smuggle in arbitrary text.
_CALLBACK = re.compile(r"^([a-z_]{1,20})((?::\d{1,18}){1,3})$")
# Text answers to a follow-up question ("How long?"): state name -> handler(update, context, text)
FOLLOW_UPS: dict[str, Callable] = {}

HELP = "I only understand the buttons and commands for now. Tap the menu to see them."
ERROR_REPLY = "Something went wrong on my side. I've logged it and sent you the details."


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Command:
    name: str
    description: str
    handler: Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]]
    button: str | None = None  # label on the persistent keyboard, if any
    order: int = 100           # position in the menu and on the keyboard


def command(name: str, description: str, button: str | None = None, order: int = 100):
    """Register a function as a /command. The menu and keyboard are built from these."""
    def register(fn):
        if any(c.name == name for c in COMMANDS):
            raise ValueError(f"/{name} is registered twice")
        COMMANDS.append(Command(name, description, fn, button, order))
        return fn
    return register


def callback(prefix: str):
    """Register a handler for inline buttons whose data starts with `prefix:`."""
    def register(fn):
        if prefix in CALLBACKS:
            raise ValueError(f"callback {prefix!r} is registered twice")
        CALLBACKS[prefix] = fn
        return fn
    return register


def follow_up(state: str):
    """Register a handler for the text answer to a question like "How long?"."""
    def register(fn):
        FOLLOW_UPS[state] = fn
        return fn
    return register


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


async def on_callback(update: Update, context):
    q = update.callback_query
    await q.answer()
    m = _CALLBACK.match(q.data or "")
    handler = CALLBACKS.get(m.group(1)) if m else None
    if handler is None:
        log.warning("unknown callback data")
        return
    # ":7:3:0" -> (7, 3, 0): the numbers after the prefix, passed to the handler as arguments.
    numbers = [int(n) for n in m.group(2).lstrip(":").split(":")]
    await handler(update, context, *numbers)


def error_handler(reporter):
    """The catch-all for anything a command raises: report it, and tell the chat."""
    async def on_error(update, context) -> None:
        await reporter.report("a Telegram command", context.error)
        message = getattr(update, "effective_message", None)
        if message is not None:
            try:
                await message.reply_text(ERROR_REPLY)
            except Exception:
                log.warning("couldn't send the error reply")
    return on_error


def build_app(token: str, chat_id: int, commands: list[Command], bot_data: dict,
              reporter=None, request=None) -> Application:
    """`request` swaps Telegram's HTTP layer; the integration tests pass one that talks to a stub."""
    async def post_init(app: Application) -> None:
        await app.bot.set_my_commands([BotCommand(c.name, c.description) for c in commands])

    builder = Application.builder().token(token).post_init(post_init)
    if request is not None:
        builder = builder.request(request).get_updates_request(request)
    app = builder.build()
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
            await reply(update, context, HELP)

    app.add_handler(TypeHandler(Update, gate), group=-1)
    for c in commands:
        app.add_handler(CommandHandler(c.name, c.handler))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    if reporter is not None:
        app.add_error_handler(error_handler(reporter))
    return app
