"""Small stand-ins for sending messages and the connection pool."""
from contextlib import asynccontextmanager
from dataclasses import fields
from zoneinfo import ZoneInfo

from assistant import main


class FakePool:
    def __init__(self, conn):
        self.conn = conn

    @asynccontextmanager
    async def connection(self):
        yield self.conn


class FakeMessenger:
    def __init__(self):
        self.sent = []

    async def send(self, text):
        self.sent.append(text)


class Idle:
    """A part of the service that has nothing to do: whatever it's asked, the answer is None."""

    def __getattr__(self, name):
        async def nothing(*args, **kw):
            return None
        return nothing


def make_service(conn, **parts) -> main.Service:
    """A Service with only the parts that a test needs."""
    idle = {f.name: Idle() for f in fields(main.Service) if f.name != "location"}
    return main.Service(**{**idle, "pool": FakePool(conn), "tz": ZoneInfo("America/Chicago"), "handlers": {},
                           "weather": None, **parts})


async def asked(conn, kind=None, status="open") -> list[str]:
    """The texts of the questions in the app, oldest first."""
    cur = await conn.execute("SELECT text FROM questions WHERE (%s::text IS NULL OR kind = %s) AND status = %s"
                             " ORDER BY created_at, text", (kind, kind, status))
    return [q["text"] for q in await cur.fetchall()]
