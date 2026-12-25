"""End-to-end tests: the app wired exactly as main.run() wires it, against a real
Postgres, with only Telegram's and Asana's HTTP replaced by stubs (tests/stubs.py).

Updates go through Application.process_update, so the chat lock, routing,
handlers and error handler all run. Background work is driven by calling the
same Service methods the loops call, at chosen times, instead of sleeping.
Each test follows a step of the spec's acceptance demo, or tries to break one.
"""
from __future__ import annotations

import importlib
import pkgutil
from datetime import datetime, timedelta, timezone

import pytest

import assistant.commands
from assistant import bot, db, main
from assistant.config import Config
from tests.conftest import TEST_DB
from tests.stubs import BOT_TOKEN, CHAT_ID, STRANGER_ID, StubAsana, StubTelegram

# Saturday 15:00 in Chicago: outside quiet hours, inside R4's 13:00-21:00 window.
START = datetime(2026, 12, 12, 21, 0, tzinfo=timezone.utc)


class Clock:
    """The time every handler sees. Commands read bot.now_utc, so patch it everywhere it's imported."""

    def __init__(self, monkeypatch, now: datetime):
        self.now = now
        modules = [bot] + [importlib.import_module(f"assistant.commands.{m.name}")
                           for m in pkgutil.iter_modules(assistant.commands.__path__)]
        for module in modules:
            if hasattr(module, "now_utc"):
                monkeypatch.setattr(module, "now_utc", lambda: self.now)

    def advance(self, **delta) -> datetime:
        self.now += timedelta(**delta)
        return self.now


class World:
    """One running copy of the app. restart() builds a fresh one on the same database."""

    def __init__(self, pool, clock: Clock, env: dict):
        self.pool, self.clock, self.env = pool, clock, env
        self.telegram, self.asana = StubTelegram(), StubAsana()
        self.firebase = None  # a StubFirebase, when a test sets one up (with its env)
        self.weather = None  # an httpx.MockTransport for Open-Meteo, when a test sets a location

    async def start(self):
        config = Config.from_env(self.env)
        self.parts = main.assemble(config, self.pool, self.telegram.request(), self.asana.transport(),
                                   weather_transport=self.weather,
                                   firebase_transport=self.firebase and self.firebase.transport())
        self.app = self.parts.app
        await self.app.initialize()
        await main.start_app(self.app)
        return self

    async def stop(self):
        await self.app.stop()
        await self.app.shutdown()
        if self.parts.asana is not None:
            await self.parts.asana.aclose()
        if self.parts.service.weather is not None:
            await self.parts.service.weather.aclose()
        if self.parts.service.pusher.phone.firebase is not None:
            await self.parts.service.pusher.phone.firebase.aclose()

    async def restart(self):
        await self.stop()
        return await self.start()

    async def say(self, text: str, chat_id: int = CHAT_ID):
        await self.app.process_update(self.telegram.text_update(self.app.bot, text, chat_id))

    async def tap(self, data: str, chat_id: int = CHAT_ID):
        await self.app.process_update(self.telegram.tap_update(self.app.bot, data, chat_id))

    async def tap_label(self, label: str):
        """Tap a button on the most recent message that has it, like a person would."""
        for message in reversed(self.telegram.sent):
            buttons = self.telegram.buttons(message)
            if label in buttons:
                return await self.tap(buttons[label])
        raise AssertionError(f"no button {label!r} in {self.telegram.texts()}")

    async def tick(self, **delta) -> int:
        """Move the clock, then run the scheduler once, as its 30-second loop would."""
        return await self.parts.service.scheduler_once(self.clock.advance(**delta))

    async def rules(self):
        return await self.parts.service.rules_once(self.clock.now)

    async def sync(self):
        return await self.parts.service.copy.sync_once(self.clock.now)

    def replies(self) -> list[str]:
        return self.telegram.texts()


ENV = {"TELEGRAM_TOKEN": BOT_TOKEN, "TELEGRAM_CHAT_ID": str(CHAT_ID), "ASANA_PAT": "pat",
       "ASANA_WORKSPACE_GID": "1", "DATABASE_URL": "unused", "TZ": "America/Chicago",
       "WASH_MINUTES": "2", "DRY_MINUTES": "2"}


@pytest.fixture
async def world(conn, monkeypatch):
    await conn.commit()
    pool = await db.open_pool(TEST_DB)
    w = await World(pool, Clock(monkeypatch, START), ENV).start()
    yield w
    await w.stop()
    await pool.close()


# 1. /start works from your chat; anyone else is ignored.

async def test_start_and_menu(world):
    assert {c["command"] for c in world.telegram.commands} >= {"start", "today", "laundry", "timer", "free"}
    await world.say("/start")
    assert "connected" in world.replies()[-1]
    keyboard = world.telegram.last()["reply_markup"]["keyboard"]
    assert [b["text"] if isinstance(b, dict) else b for row in keyboard for b in row][:3] == \
        ["Today", "Laundry", "I'm free"]


async def test_strangers_get_nothing(world):
    await world.say("/start", chat_id=STRANGER_ID)
    await world.say("/today", chat_id=STRANGER_ID)
    await world.tap("tconf:1", chat_id=STRANGER_ID)  # a forged "complete" tap
    assert world.telegram.sent == [] and world.asana.completed == []


# 2. /today matches Asana, and completing goes through a confirmation.

async def test_today_syncs_then_completes_only_after_confirm(world):
    world.asana.add("11", "Mow back (20)", "Category: outside", due_on="2026-12-12")
    world.asana.add("12", "Call dentist (10)", due_on="2026-12-12")
    world.asana.add("13", "Tomorrow thing (5)", due_on="2026-12-13")

    await world.say("/today")
    text = world.replies()[-1]
    assert "Mow back (20)" in text and "Call dentist (10)" in text and "Tomorrow thing" not in text

    await world.tap_label("Complete: Mow back (20)")
    assert world.replies()[-1] == 'Complete "Mow back (20)" in Asana?' and world.asana.completed == []
    await world.tap_label("Yes, complete it")
    assert world.asana.completed == ["11"]
    assert world.telegram.edits[-1]["text"] == "Completed in Asana: Mow back (20)"

    world.asana.tasks["11"]["completed_at"] = START.isoformat()  # as Asana reports it on the next sync
    await world.say("/today")
    assert "Mow back" not in world.replies()[-1].split("Tap a task")[0]


async def test_today_when_asana_is_down_says_so_and_still_answers(world):
    world.asana.add("11", "Mow back (20)", due_on="2026-12-12")
    await world.sync()
    world.asana.status = 503
    await world.say("/today")
    assert world.replies()[-1].startswith("(Couldn't reach Asana") and "Mow back (20)" in world.replies()[-1]


async def test_completion_while_asana_is_down_is_retried_until_it_lands(world):
    world.asana.add("11", "Mow back (20)", due_on="2026-12-12")
    await world.say("/today")
    world.asana.status = 503
    await world.tap_label("Complete: Mow back (20)")
    await world.tap_label("Yes, complete it")
    assert "keep retrying" in world.telegram.edits[-1]["text"] and world.asana.completed == []

    await world.tap_label("Yes, complete it")  # an impatient second tap doesn't queue a second write
    assert "Already on it" in world.telegram.edits[-1]["text"]

    await world.tick(minutes=1)  # still down: backs off
    world.asana.status = 200
    await world.tick(minutes=5)
    assert world.asana.completed == ["11"] and world.replies()[-1] == "Asana is back. Completed: Mow back (20)"


# 3. Laundry, start to finish, by tapping the buttons it sends.

async def test_laundry_flow(world):
    await world.say("/laundry")
    await world.tick(minutes=2)
    assert world.replies()[-1].startswith("Washer's done")
    await world.tap_label("Moved to dryer")
    await world.tick(minutes=2)
    assert world.replies()[-1].startswith("Dryer's done")
    await world.tap_label("Got them out")
    await world.tick(hours=2)
    assert world.replies()[-1] == "Time to put the laundry away."
    await world.tap_label("Put away")
    await world.say("/today")
    assert "Laundry" not in world.replies()[-1]


async def test_old_laundry_button_does_nothing(world):
    await world.say("/laundry")
    await world.tick(minutes=2)
    old = world.telegram.buttons(world.telegram.last())["Moved to dryer"]
    await world.tap(old)
    await world.tap(old)  # the same button again, after the step moved on
    assert world.telegram.edits[-1]["text"] == "That button is out of date."


# 4 and 5. Timers survive a restart, and fire late (marked) after downtime.

async def test_timer_survives_restart(world):
    await world.say("/timer 3m test")
    await world.restart()
    await world.tick(minutes=3)
    assert world.replies()[-1] == "Timer: test"


async def test_timer_fires_marked_late_after_downtime(world):
    # Demo step 5: stop the stack, wait until 5 minutes past the timer, start it.
    await world.say("/timer 3m test")
    await world.stop()
    world.clock.advance(minutes=8)
    await world.start()
    await world.tick(seconds=0)
    assert world.replies()[-1] == "(late, server was down) Timer: test"


async def test_timer_send_failure_is_retried(world):
    await world.say("/timer 1m tea")
    world.telegram.fail_sends = 1
    await world.tick(minutes=1)
    assert "Timer: tea" not in world.replies()
    await world.tick(minutes=1)
    assert world.replies()[-1] == "Timer: tea"


# 6 and 7. Nudges: Dismiss stops them, Done never touches Asana, Snooze brings it back.

async def due_in(world, gid: str, name: str, hours: float):
    world.asana.add(gid, name, due_at=(world.clock.now + timedelta(hours=hours)).isoformat(),
                    due_on=(world.clock.now + timedelta(hours=hours)).date().isoformat())
    await world.sync()


async def test_deadline_nudge_dismiss_and_done(world):
    await due_in(world, "21", "Pay rent (5)", 2)
    await world.rules()
    assert "Pay rent (5)" in world.replies()[-1]
    await world.tap_label("Dismiss")
    sent = len(world.telegram.sent)
    world.clock.advance(hours=1, minutes=10)  # into the 1h window
    await world.rules()
    assert len(world.telegram.sent) == sent  # dismissed: nothing more

    await due_in(world, "22", "Renew tags (5)", 2)
    await world.rules()
    await world.tap_label("Done")
    assert world.asana.completed == [] and world.asana.tasks["22"]["completed"] is False


async def test_snooze_brings_the_nudge_back(world):
    await due_in(world, "21", "Pay rent (5)", 2.5)
    await world.rules()
    await world.tap_label("Snooze 1h")
    before = len(world.telegram.sent)
    await world.tick(minutes=59)
    assert len(world.telegram.sent) == before
    await world.tick(minutes=2)
    assert "Pay rent (5)" in world.replies()[-1]


# 8, 9, 10. Rest, quiet hours, daily cap.

async def test_rest_blocks_suggestions_but_not_critical_deadlines(world):
    world.asana.add("31", "Water plants (5)", "Category: home", due_on="2026-12-12")
    await world.sync()
    await world.say("/rest 2h")
    sent = len(world.telegram.sent)
    await world.rules()
    assert len(world.telegram.sent) == sent  # no opportunistic suggestion while resting
    await due_in(world, "32", "Pay rent (5)", 2)
    await world.rules()
    assert "Pay rent (5)" in world.replies()[-1]


async def test_quiet_hours_silence_rules_but_not_timers(world):
    await world.say("/quiet 14:00-16:00")  # it's 15:00
    await due_in(world, "41", "Pay rent (5)", 2)
    world.asana.add("42", "Water plants (5)", "Category: home", due_on="2026-12-12")
    await world.sync()
    await world.say("/timer 1m tea")
    sent = len(world.telegram.sent)
    await world.rules()
    assert len(world.telegram.sent) == sent
    assert not any("Unexpected error" in t for t in world.replies())   # nothing went to the error reporter
    await world.tick(minutes=1)
    assert world.replies()[-1] == "Timer: tea"


async def test_daily_cap(world):
    async with world.pool.connection() as conn:
        await conn.execute("UPDATE settings SET value = '2' WHERE key = 'daily_cap'")
    for i in range(4):
        world.asana.add(str(50 + i), f"Chore {i} (5)", "Category: home", due_on="2026-12-12")
    await world.sync()
    sent = []
    for _ in range(4):
        before = len(world.telegram.sent)
        await world.rules()
        sent.append(len(world.telegram.sent) - before)
        world.clock.advance(minutes=46)  # past the 45-min spacing, still before the 18:00 critical nudges
    assert sent == [1, 1, 0, 0]  # four due-today nudges are waiting; the cap lets two through


# 11. Left alone with a home task due today: at least one suggestion, at most two.

async def test_unprompted_suggestions_over_an_afternoon(world):
    world.asana.add("61", "Water plants (5)", "Category: home", due_on="2026-12-12")
    world.asana.add("62", "Sweep (10)", "Category: home", due_on="2026-12-12")
    await world.sync()
    world.clock.now = datetime(2026, 12, 12, 19, 0, tzinfo=timezone.utc)  # 13:00 Chicago
    suggestions = 0
    while world.clock.now < datetime(2026, 12, 13, 3, 0, tzinfo=timezone.utc):  # 21:00
        before = len(world.telegram.sent)
        await world.rules()
        suggestions += sum("Pick another" in world.telegram.buttons(m) for m in world.telegram.sent[before:])
        world.clock.advance(minutes=5)
    assert 1 <= suggestions <= 2


# Trying to break it.

async def test_garbage_input_gets_help_not_a_crash(world):
    for text in ["hello", "/timer", "/timer 99999999h x", "/rest banana", "/quiet 25:00-26:00", "x" * 5000]:
        await world.say(text)
    replies = world.replies()
    assert replies and not any(r.startswith("Something went wrong") for r in replies)


async def test_forged_and_malformed_buttons_are_ignored(world):
    for data in ["tconf:999999", "tconf:abc", "tconf:1:2:3:4", "nope:1", "tconf:-1", "wf:1:1:1", "x" * 64, ""]:
        await world.tap(data)
    assert world.asana.completed == []
    assert not any(t.startswith("Something went wrong") for t in world.replies())


async def test_a_handler_crash_is_reported_and_answered(world, monkeypatch):
    from assistant.commands import status

    async def boom(*a, **k):
        raise RuntimeError("secret detail postgres://u:pw@h")

    monkeypatch.setattr(status, "status", boom)
    await world.say("/status")
    texts = world.replies()
    assert any(t.startswith("Unexpected error in a Telegram command: RuntimeError") for t in texts)
    assert texts[-1].startswith("Something went wrong") and not any("pw@h" in t for t in texts)


async def test_a_slow_tick_is_not_marked_late(world):
    await world.say("/timer 3m tea")
    await world.tick(minutes=4, seconds=59)  # within 5 minutes of due: a normal, if slow, tick
    assert world.replies()[-1] == "Timer: tea"


# Weather: fetched by its own loop, shown in /status, and never a reason to message you.

async def test_weather_forecast_flow(conn, monkeypatch):
    import httpx

    from assistant import weather
    from tests.test_weather import forecast

    await conn.commit()
    pool = await db.open_pool(TEST_DB)
    clock = Clock(monkeypatch, START)
    w = World(pool, clock, {**ENV, "LATITUDE": "41.878", "LONGITUDE": "-87.63"})
    up = {"ok": True}
    requests = []

    def open_meteo(request):
        requests.append(request)
        if not up["ok"]:
            return httpx.Response(503)
        return httpx.Response(200, json=forecast(start=clock.now.replace(minute=0), prob=lambda i: 60))

    w.weather = httpx.MockTransport(open_meteo)
    await w.start()
    try:
        loops = main.background_loops(w.parts.service, None)
        assert len(loops) == 4  # scheduler, rules, sync, weather
        for coro in loops:
            coro.close()  # built, never started
        assert await w.parts.service.weather_once(clock.now)
        assert dict(requests[0].url.params)["latitude"] == "41.88"
        await w.say("/status")
        assert w.replies()[-1].splitlines()[-2] == "Weather: updated just now"
        async with pool.connection() as c:
            assert (await weather.outlook(c, clock.now)).precip_prob == 0.6

        # Open-Meteo goes down for 4 hours: no message to you, and the forecast is ignored as stale.
        up["ok"] = False
        sent_before = len(w.telegram.sent)
        for _ in range(4):
            assert not await w.parts.service.weather_once(clock.advance(hours=1))
        assert len(w.telegram.sent) == sent_before
        await w.say("/status")
        assert w.replies()[-1].splitlines()[-2] == "Weather: updated 4h ago (stale, ignored)"

        # A restart keeps the stored forecast; the first fetch after recovery makes it fresh again.
        up["ok"] = True
        await w.restart()
        assert await w.parts.service.weather_once(clock.now)
        async with pool.connection() as c:
            assert (await weather.outlook(c, clock.now)).fresh
    finally:
        await w.stop()
        await pool.close()


async def test_no_location_means_no_weather_requests(world):
    assert world.parts.service.weather is None
    assert not await world.parts.service.weather_once(world.clock.now)
    await world.say("/status")
    assert world.replies()[-1].splitlines()[-2] == "Weather: off (no location set)"


# Shadow mode: the rules decide, the learned models log and learn, and nothing visible changes.

async def test_shadow_mode_logs_and_learns_from_a_suggestion(world):
    from assistant.bandit import shadow

    world.asana.add("71", "Mow back (20)", "Category: outside", due_on="2026-12-14")
    await world.sync()
    await world.rules()
    nudge = world.telegram.sent[-1]
    assert "Got a few minutes?" in nudge["text"]   # the rules' suggestion, unchanged

    async with world.pool.connection() as c:
        cur = await c.execute("SELECT model, mode, outcome FROM bandit_decisions ORDER BY id")
        assert await cur.fetchall() == [{"model": "choice", "mode": "shadow", "outcome": None},
                                        {"model": "timing", "mode": "shadow", "outcome": None}]

    # Restart before answering: the models load from the database and the tap still counts, once.
    await world.restart()
    await world.tap_label("Done")
    await world.tap_label("Done")
    async with world.pool.connection() as c:
        cur = await c.execute("SELECT outcome, reward FROM bandit_decisions ORDER BY id")
        assert await cur.fetchall() == [{"outcome": "done", "reward": 1.0}, {"outcome": "done", "reward": 1.0}]
        cur = await c.execute("SELECT model, n_updates FROM bandit_models ORDER BY model")
        assert await cur.fetchall() == [{"model": "choice", "n_updates": 1}, {"model": "timing", "n_updates": 1}]

    # The end-of-window event fires later and changes nothing; no extra messages to you.
    sent = len(world.telegram.sent)
    await world.tick(hours=3, minutes=20)
    async with world.pool.connection() as c:
        cur = await c.execute("SELECT status FROM scheduled_events WHERE kind = %s", (shadow.EVENT,))
        assert (await cur.fetchone())["status"] == "done"
        cur = await c.execute("SELECT n_updates FROM bandit_models WHERE model = 'timing'")
        assert (await cur.fetchone())["n_updates"] == 1
    assert len(world.telegram.sent) == sent
    assert not any("Unexpected error" in t for t in world.replies())   # nothing went to the error reporter


# The record of what gets crossed off, as /status shows it.

async def test_a_pomodoro_finished_in_obsidian_shows_as_crossed_off(world):
    world.asana.add("81", "Research (120)", "Subtasks:\n- [ ] study (30x2)", due_on="2026-12-12")
    await world.sync()
    await world.say("/status")
    assert "Last crossed off: nothing yet" in world.replies()[-1]

    finished = world.clock.advance(minutes=5)   # the plugin rewrites the description when you finish one
    world.asana.tasks["81"].update(notes="Subtasks:\n- [ ] study (30)", modified_at=finished.isoformat())
    world.clock.advance(minutes=5)
    await world.sync()
    await world.restart()
    world.clock.advance(minutes=20)
    await world.say("/status")
    assert "Last crossed off: study (30x2), 25m ago" in world.replies()[-1]

    await world.say("/laundry")
    await world.say("/status")
    assert "Last crossed off: laundry: started, 0m ago" in world.replies()[-1]


# ---------- chores that run by themselves ----------

async def suggested(world) -> str:
    await world.say("/free")
    return world.telegram.texts()[-1]


async def test_the_dishwasher_is_left_alone_while_it_runs(world):
    day = world.clock.now.date().isoformat()
    world.asana.tasks.clear()
    world.asana.add("51", "Dishes (15)", due_on=day)
    world.asana.add("52", "Unload dishwasher (5)", due_on=day)
    world.asana.add("53", "Load dishwasher (5)", due_on=day)
    world.asana.add("54", "Gym (60)", due_on=day)
    await world.sync()
    assert await suggested(world) in ("Got a few minutes? Dishes (15)", "Got a few minutes? Load dishwasher (5)")
    await world.tap_label("It's running")
    assert world.telegram.edits[-1]["text"].startswith("Got it. I'll leave the dishwasher alone until 17:00.")
    assert await suggested(world) == "Got a few minutes? Gym (60)"   # not even for another task about it
    assert "It's running" not in world.telegram.buttons(world.telegram.sent[-1])
    world.clock.advance(hours=2)
    assert await suggested(world) != "Got a few minutes? Gym (60)"
    await world.say("/status")
    assert "Last crossed off: dishwasher: started, 2h ago" in world.telegram.texts()[-1]


async def test_a_load_of_laundry_from_a_suggestion_to_folding(world):
    day = world.clock.now.date().isoformat()
    world.asana.tasks.clear()
    world.asana.add("61", "Laundry (35)", "Subtasks:\n- [ ] wash (10)\n- [ ] switch (5)\n- [ ] fold (20)", due_on=day)
    await world.sync()
    assert await suggested(world) == "Got a few minutes? Laundry (35) › wash (10)"
    await world.tap_label("It's running")
    assert world.telegram.edits[-1]["text"].startswith("Started. Laundry: Washing, next step at")
    assert await suggested(world) == "Nothing to suggest right now. Enjoy the free time!"   # not "switch" yet
    await world.tick(minutes=2)
    assert await suggested(world) == "Got a few minutes? Laundry (35) › switch (5)"
    await world.tap_label("Moved to dryer")
    assert await suggested(world) == "Nothing to suggest right now. Enjoy the free time!"
    await world.tick(minutes=2)
    assert await suggested(world) == "Got a few minutes? Laundry (35) › fold (20)"


async def test_its_running_for_a_task_that_is_gone(world):
    day = world.clock.now.date().isoformat()
    world.asana.add("71", "Dishes (15)", due_on=day)
    await world.sync()
    await suggested(world)
    async with world.pool.connection() as c:
        await c.execute("DELETE FROM tasks")
    await world.tap_label("It's running")
    assert world.telegram.edits[-1]["text"] == "That nudge is gone."
