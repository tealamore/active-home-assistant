"""The real assistant with a fake Asana and a fake Telegram, for trying the app, the watcher or the
plugin against it. Nothing here can reach your accounts.

    createdb assistant_dev
    pip install -r requirements-dev.txt
    DEV_DATABASE_URL=postgresql://postgres:test@localhost:5432/assistant_dev python -m scripts.dev_server

It prints one JSON line with the address and a fresh key for each program, then serves until stopped.
API_PORT (8420) and API_HOSTS work as in .env; an Android emulator needs API_HOSTS=10.0.2.2.

The world around it is changed with calls that exist only here and need no key:

    GET /_dev             what Asana has been told, what Telegram and Google would have sent, and the time
    PUT /_dev/asana       {"status": 503, "delay": 2.5, "tasks": [{"gid": "1", "name": "Dishes (15)", ...}]}
    PUT /_dev/nudge       {"text": "Nothing crossed off since 1:30. Start laundry?"}   nudges you now
    PUT /_dev/clock       {"advance_seconds": 2700}   timers and reminders due by then go off at once

In quiet hours (10:30 PM to 8:30 AM) nothing is pushed here either, so move the clock on at night.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from assistant import db, keys, main, pick, views
from assistant.config import Config
from assistant.web import server
from tests.stubs import BOT_TOKEN, StubAsana, StubFirebase, StubTelegram

SAMPLE = [("1", "Research (120)", "Category: research\nSubtasks:\n- [ ] study (30x2)\n- [ ] read (30)"),
          ("2", "Laundry (60)", ""), ("3", "Gym (60)", ""), ("4", "Dishes (15)", ""), ("5", "Write (t 90)", "")]


class Dev:
    def __init__(self, config: Config, pool):
        self.asana, self.telegram, self.google, self.ahead = StubAsana(), StubTelegram(), StubFirebase(), timedelta()
        config = replace(config, firebase_project="fake-project", firebase_email="bot@fake-project.example",
                         firebase_key=self.google.env["FIREBASE_PRIVATE_KEY"])
        self.parts = main.assemble(config, pool, self.telegram.request(), self.asana.transport(),
                                   firebase_transport=self.google.transport())
        self.parts.api.state.now = self.parts.service.messenger.now = self.now
        self.parts.api.router.routes += [server.route("GET", "/_dev", None, self.show),
                                         server.route("PUT", "/_dev/asana", None, self.set_asana),
                                         server.route("PUT", "/_dev/nudge", None, self.nudge),
                                         server.route("PUT", "/_dev/clock", None, self.set_clock)]
        for gid, name, notes in SAMPLE:
            self.asana.add(gid, name, notes, due_on=self.now().astimezone(config.tz).date().isoformat())

    def now(self) -> datetime:
        return datetime.now(timezone.utc) + self.ahead

    async def pass_time(self) -> None:
        """What the background loops do, at this server's own time."""
        await self.parts.service.scheduler_once(self.now())
        await self.parts.service.rules_once(self.now())

    async def show(self, request):
        return {"now": self.now().isoformat(), "asana_writes": self.asana.writes, "telegram": self.telegram.texts(),
                "pushes": [m["data"] for m in self.google.pushes],
                "asana_tasks": list(self.asana.tasks.values())}

    async def set_asana(self, request):
        data = await server.read_json(request)
        self.asana.status, self.asana.delay = data.get("status", 200), data.get("delay", 0)
        for task in data.get("tasks", []):
            self.asana.add(**{"gid": "1", "name": "", **self.asana.tasks.get(str(task.get("gid")), {}), **task})
        await self.parts.service.copy.sync_once(self.now())

    async def nudge(self, request):
        data, now = await server.read_json(request), self.now()
        async with self.parts.service.pool.connection() as conn:
            unit = pick.choose((await pick.candidates(conn, now, self.parts.service.tz))[0])
            if unit is None:
                raise server.ApiError(409, "nothing_due", "The fake Asana has nothing to suggest.")
            await self.parts.service.questions.nudge(conn, unit, data.get("text") or views.phrase(unit), now,
                                                     reasons=("Nothing crossed off for 2 hours",))

    async def set_clock(self, request):
        self.ahead += timedelta(seconds=(await server.read_json(request)).get("advance_seconds", 0))
        await self.pass_time()


async def run(url: str) -> None:
    if not any(word in urlsplit(url).path for word in ("dev", "test")):
        sys.exit("DEV_DATABASE_URL must name a database with 'dev' or 'test' in it, so it can't be your real one.")
    config = Config.from_env({"TELEGRAM_TOKEN": BOT_TOKEN, "TELEGRAM_CHAT_ID": "42", "ASANA_PAT": "fake",
                              "ASANA_WORKSPACE_GID": "1", "DATABASE_URL": url,
                              "TZ": os.environ.get("TZ", "America/New_York"),
                              "API_PORT": os.environ.get("API_PORT", ""), "API_HOSTS": os.environ.get("API_HOSTS", "")})
    pool = await db.open_pool(url)
    async with pool.connection() as conn:
        await db.migrate(conn)
        made = {part: await keys.new(conn, part) for part in keys.PARTS}
    dev = Dev(config, pool)
    async with dev.parts.app:
        await dev.parts.service.copy.sync_once(dev.now())
        print(json.dumps({"address": f"http://127.0.0.1:{config.api_port}", "keys": made}), flush=True)
        await asyncio.gather(server.serve(dev.parts.api, config.api_host, config.api_port),
                             main.every(1, dev.pass_time, "dev"))


if __name__ == "__main__":
    asyncio.run(run(os.environ.get("DEV_DATABASE_URL", "")))
