"""Plain messages in the app, like Asana not answering or a completion that failed."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

log = logging.getLogger(__name__)


async def notice(conn, text: str, now: datetime, push: bool = True, alert: str = "normal", lasts: timedelta | None = None) -> UUID:
    """Something you have to hear. It waits in the app until you've seen it, unless it only `lasts` a while, and
    saying it again takes the place of the one that's still waiting."""
    id = uuid4()
    await conn.execute("UPDATE questions SET status = 'replaced' WHERE status = 'open' AND kind = 'notice' AND text = %s", (text,))
    await conn.execute("INSERT INTO questions (id, kind, alert, text, name, created_at, show_at, expires_at, told_at)"
                       " VALUES (%s, 'notice', %s, %s, '', %s, %s, %s, %s)",
                       (id, alert, text, now, now, lasts and now + lasts, None if push else now))
    return id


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
