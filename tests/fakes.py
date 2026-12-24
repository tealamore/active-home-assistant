"""Small stand-ins for Telegram and the connection pool."""
from contextlib import asynccontextmanager
from types import SimpleNamespace

from assistant.notify import SendError


class FakePool:
    def __init__(self, conn):
        self.conn = conn

    @asynccontextmanager
    async def connection(self):
        yield self.conn


class FakeNotifier:
    def __init__(self):
        self.sent = []
        self.down = False

    async def send(self, text, buttons=None):
        if self.down:
            raise SendError("Telegram is down")
        self.sent.append((text, buttons))
        return len(self.sent)

    def last_buttons(self):
        return {label: data for row in self.sent[-1][1] for label, data in row}


class FakeMessage:
    def __init__(self, text=""):
        self.text = text
        self.replies = []

    async def reply_text(self, text, reply_markup=None):
        self.replies.append((text, reply_markup))


class FakeQuery:
    def __init__(self, data):
        self.data = data
        self.answered = False
        self.edits = []

    async def answer(self):
        self.answered = True

    async def edit_message_text(self, text, reply_markup=None):
        self.edits.append((text, reply_markup))


def make_update(text="", data=None, chat_id=42):
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_message=FakeMessage(text),
        callback_query=FakeQuery(data) if data is not None else None,
    )


def make_context(bot_data, args=None):
    return SimpleNamespace(bot_data={"keyboard": None, "chat_id": 42, **bot_data}, chat_data={}, args=args or [])


def replies(update):
    return [t for t, _ in update.effective_message.replies]
