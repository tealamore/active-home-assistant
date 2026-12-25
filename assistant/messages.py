"""Plain messages in the app, like Asana not answering or a completion that failed."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from uuid import uuid4

log = logging.getLogger(__name__)


async def notice(conn, text: str, now: datetime, push: bool = True) -> None:
    """Something you have to hear. It waits in the app until you've seen it, and saying it again
    takes the place of the one that's still waiting."""
    await conn.execute("UPDATE questions SET status = 'replaced' WHERE status = 'open' AND kind = 'notice' AND text = %s", (text,))
    await conn.execute("INSERT INTO questions (id, kind, alert, text, name, created_at, show_at, told_at)"
                       " VALUES (%s, 'notice', 'normal', %s, '', %s, %s, %s)", (uuid4(), text, now, now, None if push else now))


class Messenger:
    """For the parts that have no database connection of their own."""

    def __init__(self, pool):
        self.pool = pool
        self.now = lambda: datetime.now(timezone.utc)

    async def send(self, text: str) -> None:
        try:
            async with self.pool.connection() as conn:
                await notice(conn, text, self.now())
        except Exception as e:   # the database may be what this message is about
            log.warning("couldn't put a message in the app: %s", type(e).__name__)
