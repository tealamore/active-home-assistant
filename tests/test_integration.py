"""End-to-end tests: the assistant wired exactly as main.run() wires it, against a real
Postgres, with only the HTTP of the services it calls replaced by stubs (tests/stubs.py).

Background work is driven by calling the same Service methods the loops call, at chosen
times, instead of sleeping. The app's own calls are tested over a real port with tests/live.py.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest

from assistant import db, main, scheduler, settings, weather
from assistant.config import Config
from assistant.questions import Answer
from tests.conftest import TEST_DB
from tests.fakes import asked
from tests.stubs import StubAsana
from tests.test_weather import forecast

# Saturday 15:00 in Chicago: outside quiet hours.
START = datetime(2026, 12, 12, 21, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def advance(self, **delta) -> datetime:
        self.now += timedelta(**delta)
        return self.now


class World:
    """One running copy of the assistant. restart() builds a fresh one on the same database."""

    def __init__(self, pool, clock: Clock, env: dict):
        self.pool, self.clock, self.env = pool, clock, env
        self.asana = StubAsana()
        self.asana.now = lambda: self.clock.now
        self.firebase = None  # a StubFirebase, when a test sets one up (with its env)
        self.weather = None  # an httpx.MockTransport for Open-Meteo, when a test sets a location

    async def start(self):
        self.parts = main.assemble(Config.from_env(self.env), self.pool, self.asana.transport(), self.weather,
                                   self.firebase and self.firebase.transport())
        self.parts.service.messenger.now = lambda: self.clock.now
        return self

    async def stop(self):
        for client in (self.parts.asana, self.parts.service.weather, self.parts.service.pusher.phone.firebase):
            if client is not None:
                await client.aclose()

    async def restart(self):
        await self.stop()
        return await self.start()

    async def tick(self, **delta) -> int:
        """Move the clock, then run the scheduler once, as its 30-second loop would."""
        return await self.parts.service.scheduler_once(self.clock.advance(**delta))

    async def rules(self):
        return await self.parts.service.rules_once(self.clock.now)

    async def sync(self):
        return await self.parts.service.copy.sync_once(self.clock.now)

    async def asked(self, kind=None) -> list[str]:
        """What's open in the app, oldest first."""
        async with self.pool.connection() as conn:
            return await asked(conn, kind)


ENV = {"ASANA_PAT": "pat", "ASANA_WORKSPACE_GID": "1", "DATABASE_URL": "unused", "TZ": "America/Chicago",
       "WASH_MINUTES": "2", "DRY_MINUTES": "2"}


@pytest.fixture
async def world(conn):
    await conn.commit()
    pool = await db.open_pool(TEST_DB)
    w = await World(pool, Clock(START), ENV).start()
    yield w
    await w.stop()
    await pool.close()


async def put(world, key, value):
    async with world.pool.connection() as conn:
        await settings.put(conn, key, value)


# ---------- timers ----------

async def timer(world, label, minutes):
    async with world.pool.connection() as conn:
        await scheduler.schedule(conn, "timer", world.clock.now + timedelta(minutes=minutes), {"id": str(uuid4()), "label": label})


async def test_a_timer_survives_a_restart(world):
    await timer(world, "test", 3)
    await world.restart()
    await world.tick(minutes=3)
    assert await world.asked() == ["Timer: test"]


async def test_a_timer_that_ran_out_while_the_pc_was_off_says_so(world):
    await timer(world, "test", 3)
    await world.stop()
    world.clock.advance(minutes=8)
    await world.start()
    await world.tick(seconds=0)
    assert await world.asked() == ["(late, server was down) Timer: test"]


async def test_a_slow_tick_is_not_marked_late(world):
    await timer(world, "tea", 3)
    await world.tick(minutes=4, seconds=59)  # within 5 minutes of due: a normal, if slow, tick
    assert await world.asked() == ["Timer: tea"]


# ---------- rest, quiet hours and the daily cap ----------

async def due_in(world, gid: str, name: str, hours: float):
    at = world.clock.now + timedelta(hours=hours)
    world.asana.add(gid, name, due_at=at.isoformat(), due_on=at.date().isoformat())
    await world.sync()


async def test_rest_lets_only_critical_deadlines_through(world):
    world.asana.add("31", "Water plants (5)", due_on="2026-12-12")
    await world.sync()
    await put(world, "rest_until", (START + timedelta(hours=2)).isoformat())
    await world.rules()
    assert await world.asked() == []
    await due_in(world, "32", "Pay rent (5)", 2)
    await world.rules()
    assert await world.asked() == ["Due at Sat 17:00: Pay rent"]


async def test_quiet_hours_silence_reminders_but_not_timers(world):
    await put(world, "quiet_hours", {"start": "14:00", "end": "16:00"})
    await due_in(world, "41", "Pay rent (5)", 2)
    await timer(world, "tea", 1)
    await world.rules()
    assert await world.asked() == []
    await world.tick(minutes=1)
    assert await world.asked() == ["Timer: tea"]


async def test_the_daily_cap(world):
    await put(world, "daily_cap", 2)
    for i in range(4):
        world.asana.add(str(50 + i), f"Chore {i} (5)", due_on="2026-12-12")
    await world.sync()
    counts = []
    for _ in range(4):
        await world.rules()
        counts.append(len(await world.asked("deadline")))
        world.clock.advance(minutes=46)  # past the 45-min spacing, still before the 18:00 critical ones
    assert counts == [1, 2, 2, 2]


# ---------- weather: fetched by its own loop, and never a reason to message you ----------

async def test_the_forecast(conn):
    await conn.commit()
    pool = await db.open_pool(TEST_DB)
    clock = Clock(START)
    w = World(pool, clock, {**ENV, "LATITUDE": "41.878", "LONGITUDE": "-87.63"})
    up = {"ok": True}
    requests = []

    def open_meteo(request):
        requests.append(request)
        if not up["ok"]:
            return httpx.Response(503)
        return httpx.Response(200, json=forecast(start=clock.now.replace(minute=0), prob=lambda i: 60))

    async def outlook():
        async with pool.connection() as c:
            return await weather.outlook(c, clock.now)

    w.weather = httpx.MockTransport(open_meteo)
    await w.start()
    try:
        loops = main.background_loops(w.parts.service, None)
        assert len(loops) == 4  # scheduler, rules, sync, weather
        for coro in loops:
            coro.close()  # built, never started
        assert await w.parts.service.weather_once(clock.now)
        assert dict(requests[0].url.params)["latitude"] == "41.88"
        assert (await outlook()).precip_prob == 0.6

        # Open-Meteo goes down for 4 hours: no message to you, and the forecast is ignored as stale.
        up["ok"] = False
        for _ in range(4):
            assert not await w.parts.service.weather_once(clock.advance(hours=1))
        assert await w.asked() == [] and not (await outlook()).fresh

        # A restart keeps the stored forecast; the first fetch after recovery makes it fresh again.
        up["ok"] = True
        await w.restart()
        assert await w.parts.service.weather_once(clock.now)
        assert (await outlook()).fresh
    finally:
        await w.stop()
        await pool.close()


async def test_no_location_means_no_weather_requests(world):
    assert world.parts.service.weather is None
    assert not await world.parts.service.weather_once(world.clock.now)


# ---------- the learned models ----------

async def test_an_answer_after_a_restart_is_learned_from_once(world):
    world.asana.add("71", "Mow back (20)", "Category: outside", due_on="2026-12-14")
    await world.sync()
    async with world.pool.connection() as c:
        id = await world.parts.service.questions.free(c, world.clock.now)
    await world.restart()   # the models load from the database
    for _ in range(2):
        async with world.pool.connection() as c:
            await world.parts.service.questions.answer(c, id, Answer(uuid4(), "snooze", world.clock.now), world.clock.now)
    async with world.pool.connection() as c:
        cur = await c.execute("SELECT mode, outcome FROM bandit_decisions")
        assert await cur.fetchall() == [{"mode": "shadow", "outcome": "snoozed"}]
        cur = await c.execute("SELECT model, n_updates FROM bandit_models WHERE n_updates > 0")
        assert await cur.fetchall() == [{"model": "choice", "n_updates": 1}]
    await world.tick(hours=3, minutes=20)   # the end of the window changes nothing
    async with world.pool.connection() as c:
        cur = await c.execute("SELECT status FROM scheduled_events WHERE kind = 'bandit_reward'")
        assert await cur.fetchall() == [{"status": "done"}]
        cur = await c.execute("SELECT sum(n_updates) AS n FROM bandit_models")
        assert (await cur.fetchone())["n"] == 1
    assert await world.asked("notice") == []


# ---------- after Telegram ----------

async def test_old_telegram_settings_do_no_harm():
    """They can stay in .env: nothing reads them, whatever they say."""
    config = Config.from_env({**ENV, "TELEGRAM_TOKEN": "123:old-secret", "TELEGRAM_CHAT_ID": "not a number"})
    assert config == Config.from_env(ENV) and "old-secret" not in repr(config)
