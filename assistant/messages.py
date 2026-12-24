"""Plain messages, like Asana not answering or a completion that failed: to the app if it can show
them, and to Telegram if not."""
from __future__ import annotations

import logging
from datetime import datetime, timezone

log = logging.getLogger(__name__)


class Messenger:
    """Takes a Notifier's place where a message has no buttons."""

    def __init__(self, telegram, pool, questions):
        self.telegram, self.pool, self.questions = telegram, pool, questions
        self.now = lambda: datetime.now(timezone.utc)

    async def send(self, text: str) -> None:
        try:
            async with self.pool.connection() as conn:
                if await self.questions.shown_by_app(conn, "notice"):
                    await self.questions.ask(conn, "notice", None, text, self.now())
                    return
        except Exception as e:   # the database may be what this message is about
            log.warning("couldn't put a message in the app: %s", type(e).__name__)
        await self.telegram.send(text)
