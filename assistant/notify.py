"""Sending messages to the one configured chat.

Messages are always sent as plain text (no Markdown/HTML parse mode), so task
names from Asana can't inject formatting or links.
"""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

from .scheduler import Retry

# A button is (label, callback_data) or (label, {"url": ...}).
Button = tuple[str, "str | dict"]


class SendError(Retry):
    pass


def keyboard(rows: list[list[Button]] | None) -> InlineKeyboardMarkup | None:
    if not rows:
        return None
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label, url=data["url"]) if isinstance(data, dict)
         else InlineKeyboardButton(label, callback_data=data) for label, data in row]
        for row in rows
    ])


class Notifier:
    def __init__(self, bot, chat_id: int):
        self.bot = bot
        self.chat_id = chat_id

    async def send(self, text: str, buttons: list[list[Button]] | None = None) -> int:
        try:
            msg = await self.bot.send_message(self.chat_id, text, reply_markup=keyboard(buttons))
        except TelegramError as e:
            raise SendError(type(e).__name__) from None
        return msg.message_id
