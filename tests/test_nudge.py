"""Nudges when nothing's getting crossed off: when they come, what they say, and what holds them back.
The phone reads them over real HTTP, and the pushes go to a stand-in for Google."""
from __future__ import annotations

import random
from collections import Counter
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from assistant import crossed, nudge, settings
from assistant.bandit.model import LinearTS
from assistant.nudge import Clock
from assistant.pick import Unit
from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_app_calls import complete, connect
from tests.test_questions import Phone, add_tasks, labels, rows

CHI = ZoneInfo("America/Chicago")
MORNING = datetime(2026, 12, 12, 14, 30, tzinfo=timezone.utc)   # Saturday 8:30 in Chicago, when quiet hours end


@pytest.fixture
async def world(conn):
    async with live_world(conn, add_tasks, start=MORNING, firebase=StubFirebase()) as w:
        w.phone, w.seen = Phone(w), set()
        await connect(w)
        await put(w, "explore_percent", 0)
        # Only the 90 minutes here. Asking again and what's next are in test_whats_next.py.
        await put(w, "nudge_again_minutes", 100_000)
        await put(w, "next_within_minutes", 0)
        yield w


async def put(world, key, value):
    async with world.pool.connection() as c:
        await settings.put(c, key, value)


async def times(world, minutes: int, step: int = 1) -> list[tuple[str, str]]:
    """Let time pass as the 30-second loop would, answering nothing. Returns (when, text) of each new nudge."""
    seen, came = world.seen, []
    for _ in range(minutes // step):
        await world.tick(minutes=step)
        for id, text in await rows(world, "SELECT id, text FROM questions WHERE kind = 'nudge' AND show_at <= %s"
                                          " ORDER BY show_at", world.clock.now):
            if id not in seen:
                seen.add(id)
                came.append((f"{world.clock.now.astimezone(CHI):%H:%M}", text))
    return came


# ---------- when ----------

@pytest.mark.parametrize("waited,step", [(0, None), (44.9, None), (45, 45), (89, 45), (90, 90), (149, 90), (150, 150),
                                         (209, 150), (210, 210), (600, 570)])
def test_the_steps(waited, step):
    assert Clock(MORNING, None).step(MORNING + timedelta(minutes=waited), 45, 90, 60) == step


async def test_one_comes_after_90_minutes_and_it_is_laundry_not_the_gym(world):
    assert await times(world, 89) == []
    assert await times(world, 1) == [("10:00", "Nothing crossed off for a while. Start laundry?")]
    q = await world.phone.current()
    assert labels(q) == ["Laundry"]
    assert q["reasons"] == ["Nothing crossed off for at least 1.5 hours", "Laundry runs by itself once it's started"]
    assert [p["data"]["id"] for p in world.firebase.pushes] == [q["id"]]


async def test_crossing_something_off_starts_the_clock_again(world):
    await times(world, 80, 10)
    await complete(world, task_gid="4")   # 9:50
    assert await times(world, 89) == []
    assert await times(world, 1) == [("11:20", "Nothing crossed off since 9:50. Start laundry?")]


async def test_a_pomodoro_in_obsidian_counts(world):
    await times(world, 85, 5)
    r = await world.http["plugin"].put("/asana/tasks/3", json={"data": {
        "notes": "Subtasks:\n- [ ] study (30)\n- [ ] read (30)"}})
    assert r.status_code == 200
    assert await times(world, 89) == []


async def test_it_looks_at_asana_right_before_nudging(world):
    """Something ticked off in Asana itself a minute ago, which our copy doesn't know yet."""
    await times(world, 85, 5)
    world.asana.tasks["4"].update(completed=True, completed_at=world.clock.now.isoformat())
    assert await times(world, 89) == []
    assert (await times(world, 1))[0][1].startswith("Nothing crossed off since 9:55.")


async def test_it_asks_asana_once_for_each_decision(world):
    def reads():
        return sum(r.method == "GET" and r.url.path.endswith("/tasks") for r in world.asana.requests)
    before = reads()
    await times(world, 60)
    assert reads() == before + 1   # at 45 minutes


async def test_with_asana_down_it_still_nudges(world):
    world.asana.status = 503
    assert [t for t, _ in await times(world, 95, 5)] == ["10:00"]


async def test_ignored_ones_go_away_and_the_next_comes_90_minutes_later(world):
    came = await times(world, 15 * 60, 5)   # until 23:30, an hour into quiet hours
    assert [t for t, _ in came] == ["10:00", "11:30", "13:00", "14:30", "16:00", "17:30", "19:00", "20:30", "22:00"]
    assert await world.phone.current() is None


async def test_a_new_day_starts_a_new_count(world):
    async def today():
        return (await world.phone.http.get("/v1/status")).json()["nudges_today"]
    assert len(await times(world, 10 * 60, 5)) == await today() == 6
    for task in world.asana.tasks.values():
        task["due_on"] = "2026-12-13"
    await world.sync()
    world.clock.now = MORNING + timedelta(days=1)
    assert [t for t, _ in await times(world, 100, 5)] == ["10:00"] and await today() == 1


async def test_after_the_pc_was_off_there_is_one_not_a_backlog(world):
    await world.tick(hours=6)
    assert await rows(world, "SELECT count(*) FROM questions") == [(1,)]
    assert await times(world, 60, 1) == [("14:31", "Nothing crossed off for a while. Start laundry?")]


@pytest.mark.parametrize("day", ["2026-03-08", "2026-11-01"])   # clocks go forward, and back, at 2 AM
async def test_the_days_the_clocks_change(world, day):
    for task in world.asana.tasks.values():
        task["due_on"] = day
    world.clock.now = datetime.fromisoformat(f"{day}T05:30:00+00:00")
    await world.sync()
    assert [t for t, _ in await times(world, 12 * 60, 5)][0] == "10:00"


# ---------- what holds it back ----------

async def test_turned_off(world):
    await put(world, "nudges", 0)
    assert await times(world, 6 * 60, 5) == []
    assert (await world.phone.http.post("/v1/free")).json()["question"] is not None   # you asked
    await world.phone.answer(await world.phone.current(), "not_this")
    await times(world, 5)
    await put(world, "nudges", 1)
    assert len(await times(world, 95, 5)) == 1


async def test_quiet_hours(world):
    world.clock.now = MORNING - timedelta(hours=3)
    assert await times(world, 3 * 60 + 85, 5) == []


async def test_a_rest_and_90_minutes_after_it(world):
    await put(world, "rest_until", (MORNING + timedelta(hours=2)).isoformat())
    assert [t for t, _ in await times(world, 4 * 60, 5)] == ["12:00"]


@pytest.mark.parametrize("option,back", [("out", "12:00"), ("tired", "13:00"), ("not_today", "11:30"), ("hungry", "10:30")])
async def test_your_answer_holds_it(world, option, back):
    await times(world, 90, 10)
    await world.phone.answer(await world.phone.answer(await world.phone.current(), "not_this"), option)
    assert [t for t, _ in await times(world, 5 * 60, 5)][0] == back


async def test_a_chore_in_progress(world):
    await times(world, 90, 10)
    await world.phone.answer(await world.phone.current(), "doing")
    await times(world, 55, 5)
    assert await rows(world, "SELECT count(*) FROM questions WHERE kind = 'nudge'") == [(1,)]


async def test_a_snoozed_one_does_not_get_company(world):
    await put(world, "nudge_gap_minutes", 1)
    await put(world, "nudge_minutes", 5)
    await put(world, "first_look_minutes", 5)
    await times(world, 5)
    await world.phone.answer(await world.phone.current(), "snooze")
    assert await times(world, 14) == []
    assert [text for _, text in await times(world, 1)] == ["Laundry?"]


async def test_no_phone_no_nudge_but_reminders_wait_in_the_app(world):
    async with world.pool.connection() as c:
        await c.execute("DELETE FROM phone")
    for _ in range(8):
        await world.tick(minutes=50)
        await world.rules()
    kinds = {k for k, in await rows(world, "SELECT kind FROM questions")}
    assert "nudge" not in kinds and "brief" in kinds


async def test_nothing_due(world):
    world.asana.tasks.clear()
    await world.sync()
    assert await times(world, 5 * 60, 5) == []


# ---------- choosing and logging ----------

async def test_every_decision_is_logged_waiting_too(world):
    await times(world, 95, 5)
    log = await rows(world, "SELECT action, mode, chance FROM nudge_log ORDER BY made_at")
    assert log == [("wait", "shadow", 1.0), ("send", "shadow", 1.0)]


async def test_each_decision_knows_how_many_came_before_it(world):
    """Not counting itself, and in the morning brief's company."""
    await put(world, "nudge_lasts_minutes", 30)   # so that none is still waiting for an answer at the next look
    await world.rules()
    await times(world, 4 * 60 + 35, 5)
    log = await rows(world, "SELECT d.action, max(value_num) FILTER (WHERE name = 'nudges_today') AS sent,"
                            " max(value_num) FILTER (WHERE name = 'minutes_since_nudge') AS since FROM bandit_decisions d"
                            " JOIN bandit_context c ON c.decision_id = d.id WHERE d.model = 'timing' GROUP BY d.id ORDER BY d.id")
    assert log == [("wait", 0, None), ("send", 0, None), ("wait", 1, 45), ("send", 1, 90), ("wait", 2, 45), ("send", 2, 90)]


async def test_trying_things_on_purpose(world, monkeypatch):
    """With the rules' odds at 50 to 50, it nudges at 45 minutes some of the time, and the log has the chance."""
    await put(world, "explore_percent", 100)
    rng = random.Random(3)
    monkeypatch.setattr("assistant.decide.random.Random", lambda: rng)
    came = await times(world, 13 * 60, 5)
    log = await rows(world, "SELECT action, chance FROM nudge_log")
    assert {a for a, _ in log} == {"send", "wait"} and {round(c, 2) for _, c in log} == {0.5}
    assert any("Start laundry" not in text for _, text in came)
    gaps = [datetime.strptime(b, "%H:%M") - datetime.strptime(a, "%H:%M") for (a, _), (b, _) in zip(came, came[1:])]
    assert min(gaps) >= timedelta(minutes=45)


async def test_a_pomodoro_done_after_a_nudge_is_a_success(world):
    for gid in "124":
        world.asana.tasks[gid]["completed"] = True
    await world.sync()
    async with world.pool.connection() as c:   # Asana gave no time for those, so they'd count from now
        await c.execute("DELETE FROM crossed_off")
    await times(world, 90, 10)
    doing = await world.phone.answer(await world.phone.current(), "doing")
    await world.phone.answer(doing, "completed")
    await world.tick(hours=4)
    first = "SELECT outcome FROM bandit_decisions WHERE suggestion_id = (SELECT min(suggestion_id) FROM bandit_decisions)"
    assert await rows(world, first) == [("completed",), ("completed",)]   # when to nudge, and which task


async def test_a_broken_model_does_not_stop_the_nudge(world, monkeypatch):
    await put(world, "nudge_engine", "bandit")

    async def broken(*args):
        raise RuntimeError("no model")
    monkeypatch.setattr(world.parts.service.bandit, "decide", broken)
    assert [t for t, _ in await times(world, 90, 5)] == ["10:00"]


async def test_the_models_decide_when_they_are_on(world):
    await put(world, "nudge_engine", "bandit")
    await times(world, 10 * 60, 5)
    log = await rows(world, "SELECT DISTINCT mode FROM nudge_log")
    assert log == [("live",)]


async def test_eager_models_still_obey_the_limits(world):
    """A timing model certain that every moment is perfect, for two days."""
    world.asana.add("40", "Dust (10)", due_on="2026-12-13")
    await world.sync()
    await put(world, "nudge_engine", "bandit")
    bandit = world.parts.service.bandit
    async with world.pool.connection() as c:
        learner = (await bandit.ensure_loaded(c, world.clock.now))["timing"]
    names = learner.encoder.names()
    learner.model = LinearTS(np.array([2.0 if n == "bias" else 0.0 for n in names]), np.full(len(names), 1e6))
    await times(world, 2 * 24 * 60, 5)
    sent = [at for at, in await rows(world, "SELECT sent_at FROM suggestions WHERE rule = 'nudge' ORDER BY sent_at")]
    days = Counter(at.astimezone(CHI).date() for at in sent)
    assert len(days) >= 2 and max(days.values()) > 6   # there was a limit of 6
    assert all(time(8, 30) <= at.astimezone(CHI).time() < time(22, 30) for at in sent)
    assert all(b - a >= timedelta(minutes=45) for a, b in zip(sent, sent[1:]))


async def test_asana_changes_while_deciding(world, monkeypatch):
    """Crossed off between the first look and the copy from Asana: no nudge."""
    copy = world.parts.service.nudger.copy_asana

    async def copied(now):
        await copy(now)
        await complete(world, task_gid="4")
    await times(world, 85, 5)
    monkeypatch.setattr(world.parts.service.nudger, "copy_asana", copied)
    await world.tick(minutes=5)
    assert await rows(world, "SELECT count(*) FROM questions") == [(0,)]


@pytest.mark.parametrize("minutes,said", [(20, "20 minutes"), (45, "45 minutes"), (60, "an hour"), (90, "1.5 hours"),
                                          (118, "2 hours"), (610, "10 hours")])
def test_how_long_it_says(minutes, said):
    assert nudge._since(minutes) == said


async def test_a_completion_from_the_future_does_not_stop_the_clock(world):
    async with world.pool.connection() as c:
        await crossed.record_step(c, 1, "laundry", MORNING + timedelta(days=2))
        assert (await nudge.clock(c, MORNING, CHI)).started == MORNING


def test_a_waiting_machine_is_the_reason():
    unit = Unit({"external_id": "1"}, "Switch laundry (5)", 1.0, 5, "switch laundry", self_running=True, later_step=True)
    assert nudge.words(unit, True, Clock(MORNING - timedelta(minutes=90), None), MORNING, CHI) == (
        "Nothing crossed off for a while. Switch laundry?",
        ["Nothing crossed off for at least 1.5 hours", "The machine is waiting for it"])
