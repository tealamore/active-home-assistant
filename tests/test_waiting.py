"""Nothing asks for anything by itself: what may still come, a whole day with a lot on it, and what waits after "I want
to shower" and the other answers."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest

from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_app_calls import connect
from tests.test_questions import DAY, Phone, nudge, rows


@pytest.fixture
async def world(conn):
    """5:50 PM on a Saturday."""
    def tasks(asana):
        asana.add("1", "Gym (60)", due_on=DAY)
        asana.add("2", "Litter (5)", due_on=DAY)

    async with live_world(conn, tasks, firebase=StubFirebase()) as w:
        w.phone = Phone(w)
        await connect(w)
        w.clock.advance(hours=2, minutes=50)
        yield w


async def came(world, minutes: int, step: int = 1) -> list[tuple[str, str]]:
    """Let time pass as the loops would. Returns the kind and text of what's new and showing."""
    before = await rows(world, "SELECT id FROM questions WHERE show_at <= %s", world.clock.now)
    for _ in range(minutes // step):
        await world.tick(minutes=step)
        await world.rules()
    new = await rows(world, "SELECT id, kind, text FROM questions WHERE show_at <= %s ORDER BY show_at", world.clock.now)
    return [(kind, text) for id, kind, text in new if (id,) not in before]


async def in_the_way(world, option: str, **fields) -> dict | None:
    q = await world.phone.answer(await nudge(world, "Gym"), "not_this")
    return await world.phone.answer(q, option, **fields)


# ---------- nothing by itself ----------

async def test_two_days_with_a_lot_on_them(world):
    """Set times, late tasks, far too much for one day, nothing crossed off, and coming home. None of it is brought up."""
    tomorrow = "2026-12-13"
    for i, hours in enumerate((0.5, 2, 4, 20, 26)):
        due = world.clock.now + timedelta(hours=hours)
        world.asana.add(f"1{i}", f"Set time {i} (10)", due_on=due.date().isoformat(), due_at=due.isoformat())
    for i in range(12):
        world.asana.add(f"2{i}", f"Late {i} (30)", due_on="2026-12-11")
        world.asana.add(f"3{i}", f"Tomorrow {i} (90)", due_on=tomorrow)
    await world.sync()
    async def whereabouts(at_home):
        body = {"at_home": at_home, "since": world.clock.now.strftime("%Y-%m-%dT%H:%M:%SZ")}
        assert (await world.phone.http.put("/v1/home", json=body)).status_code < 300
    world.clock.now = datetime(2026, 12, 12, 14, 0, tzinfo=timezone.utc)   # 8 AM, before quiet hours end
    await whereabouts(False)
    assert await came(world, 8 * 60, step=5) == []
    await whereabouts(True)
    assert await came(world, 40 * 60, step=5) == []
    assert world.firebase.pushes == [] and world.asana.writes == []


async def test_finishing_something_brings_nothing(world):
    doing = await world.phone.answer(await nudge(world, "Gym"), "doing")
    assert await world.phone.answer(doing, "completed") is None
    assert await came(world, 120) == []


@pytest.mark.parametrize("option", ["another", "dismiss"])
async def test_no_answer_brings_another_one_later(world, option):
    q = (await world.phone.http.post("/v1/free")).json()["question"]
    await world.phone.answer(q, option)
    assert [text for kind, text in await came(world, 180) if kind != "notice"] == []


# ---------- what you said is in the way ----------

async def test_shower_first_and_then_nothing_until_you_are_done(world):
    first = await in_the_way(world, "shower")
    assert first["text"] == "Shower first."
    assert await came(world, 20) == []
    then = await world.phone.answer(first, "done")
    assert then["text"] == "Gym now, or in 1 or 2 hours?"
    doing = await world.phone.answer(then, "now")
    assert await came(world, 20) == []
    await world.phone.answer(doing, "stop")
    assert await came(world, 60) == []


@pytest.mark.parametrize("option, minutes", [("shower", 60), ("hungry", 30), ("tired", 180), ("out", 120), ("not_today", 90)])
async def test_a_load_thats_a_day_old_waits_for_it(world, option, minutes):
    """Even if you never come back to it. That a game's notification doesn't come then is in test_sessions.py."""
    async with world.pool.connection() as c:
        await c.execute("INSERT INTO workflows (kind, state, started_at, data) VALUES ('laundry', 'washing', %s, '{\"seq\": 1}')",
                        (world.clock.now - timedelta(hours=25),))
    await in_the_way(world, option)
    assert [text for kind, text in await came(world, minutes - 1) if kind != "tiny_task"] == []
    assert "Your laundry has been open for over a day. Still going?" in [text for _, text in await came(world, 2)]


async def test_a_nudge_you_snoozed_waits_for_your_shower(world):
    await world.phone.answer(await nudge(world, "Litter"), "snooze")   # for 15 minutes
    first = await in_the_way(world, "shower")
    assert await came(world, 40) == []
    await world.phone.answer(await world.phone.answer(first, "done"), "120")
    assert ("nudge", "Litter?") in await came(world, 25)


async def test_the_log_says_what_was_asked_and_answered(world, caplog):
    """In lines you can read, and without your tasks' names, since you may paste them somewhere."""
    caplog.set_level("INFO")
    start = world.clock.now
    asked = (await world.phone.http.post("/v1/free")).json()["question"]
    task = asked["tasks"][0]["gid"]   # it picks at random
    first = await world.phone.answer(await world.phone.answer(asked, "not_this"), "shower")
    await came(world, 20)
    await world.phone.answer(first, "done")
    await came(world, 61)

    def clock(minutes):
        return f"{(start + timedelta(minutes=minutes)).astimezone():%H:%M}"
    lines = [re.sub(r" [0-9a-f]{8}\b", "", r.getMessage()) for r in caplog.records if r.name == "assistant.questions"]
    assert lines == [
        f"nudge asked about task {task}: you're free",
        f"blocked_by asked about task {task}",
        f"nudge answered: not_this. Nothing else asks before {clock(1)}",
        "in_progress asked",
        f"blocked_by answered: shower. Nothing else asks before {clock(60)}",
        f"after_blocker asked about task {task}",
        f"in_progress answered: done. Nothing else asks before {clock(80)}",
        "after_blocker ran out without an answer"]
    assert not any(name in caplog.text for name in ("Gym", "Litter"))
