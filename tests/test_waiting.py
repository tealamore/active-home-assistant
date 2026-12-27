"""After "I want to shower" and the other answers, nothing else asks you for anything until you're ready."""
from __future__ import annotations

import re
from datetime import timedelta

import pytest

from assistant import settings
from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_app_calls import connect
from tests.test_questions import DAY, Phone, nudge, rows
from tests.test_sessions import Computer

EVENING = "2 tasks are left today (65 minutes)."


@pytest.fixture
async def world(conn):
    """5:50 PM, 10 minutes before the evening reminder."""
    def tasks(asana):
        asana.add("1", "Gym (60)", due_on=DAY)
        asana.add("2", "Litter (5)", due_on=DAY)

    async with live_world(conn, tasks, firebase=StubFirebase()) as w:
        w.phone = Phone(w)
        await connect(w)
        async with w.pool.connection() as c:
            await settings.put(c, "nudge_gap_minutes", 1)   # so that this isn't what holds the next one back
            await settings.put(c, "nudge_minutes", 5)
            await settings.put(c, "first_look_minutes", 5)
            await settings.put(c, "explore_percent", 0)
        w.clock.advance(hours=2, minutes=50)
        yield w


async def came(world, minutes: int) -> list[tuple[str, str]]:
    """Let time pass as the loops would. Returns the kind and text of what's new and showing."""
    before = await rows(world, "SELECT id FROM questions WHERE show_at <= %s", world.clock.now)
    for _ in range(minutes):
        await world.tick(minutes=1)
        await world.rules()
    new = await rows(world, "SELECT id, kind, text FROM questions WHERE show_at <= %s ORDER BY show_at", world.clock.now)
    return [(kind, text) for id, kind, text in new if (id,) not in before]


async def in_the_way(world, option: str, **fields) -> dict | None:
    q = await world.phone.answer(await nudge(world, "Gym"), "not_this")
    return await world.phone.answer(q, option, **fields)


async def test_shower_first_and_then_nothing_until_you_are_done(world):
    first = await in_the_way(world, "shower")
    assert first["text"] == "Shower first."
    assert await came(world, 20) == []
    then = await world.phone.answer(first, "done")
    assert then["text"] == "Gym now, or in 1 or 2 hours?"
    assert await came(world, 5) == []   # it's waiting for your answer
    doing = await world.phone.answer(then, "now")
    assert await came(world, 20) == []
    await world.phone.answer(doing, "stop")
    assert ("brief", EVENING) in await came(world, 1)


@pytest.mark.parametrize("option, minutes", [("shower", 60), ("other", 60), ("hungry", 30), ("tired", 180), ("out", 120),
                                             ("not_today", 90)])
async def test_each_answer_holds_everything_off(world, option, minutes):
    """For as long as it says, even if you never come back to it."""
    await in_the_way(world, option, **({"text": "Dishes"} if option == "other" else {}))
    assert [text for kind, text in await came(world, minutes - 1) if kind != "tiny_task"] == []
    assert await came(world, 6) != []


async def test_a_nudge_at_once_still_waits(world):
    """0 minutes is allowed: a nudge as soon as nothing holds it back."""
    await world.phone.answer(await world.phone.answer(await nudge(world, "Gym"), "doing"), "completed")
    async with world.pool.connection() as c:
        await settings.put(c, "first_look_minutes", 0)
        await settings.put(c, "nudge_minutes", 0)
        await settings.hold(c, world.clock.now + timedelta(minutes=30), "out")
    assert await came(world, 29) == []
    assert "nudge" in [kind for kind, _ in await came(world, 3)]


async def test_doing_a_chore_holds_everything_off_too(world):
    doing = await world.phone.answer(await nudge(world, "Gym"), "doing")
    assert await came(world, 50) == []
    assert (await world.phone.answer(doing, "completed"))["text"] == "Next: Litter for 5 minutes?"
    assert await came(world, 4) == []   # they don't land together
    assert await came(world, 1) == [("brief", "1 task is left today (5 minutes).")]


async def test_a_nudge_you_snoozed_waits_for_your_shower(world):
    await world.phone.answer(await nudge(world, "Litter"), "snooze")   # for 15 minutes
    first = await in_the_way(world, "shower")
    assert await came(world, 40) == []
    await world.phone.answer(await world.phone.answer(first, "done"), "120")
    assert ("nudge", "Litter?") in await came(world, 25)


async def test_only_the_last_hour_before_a_set_time_gets_through(world):
    for gid, name, hours in (("3", "Call the bank", 2.5), ("4", "Hand in the essay", 0.9)):
        due = world.clock.now + timedelta(hours=hours)
        world.asana.add(gid, name, due_on=DAY, due_at=due.isoformat())
    await world.sync()
    await in_the_way(world, "shower")
    assert await came(world, 59) == [("deadline", "Due at Sat 18:44: Hand in the essay")]


async def test_a_deadline_you_snoozed_waits_as_well(world):
    due = world.clock.now + timedelta(hours=2.9)
    world.asana.add("3", "Call the bank", due_on=DAY, due_at=due.isoformat())
    await world.sync()
    await world.rules()
    (q,) = [q for q in (await world.phone.http.get("/v1/questions?status=open")).json()["questions"] if q["kind"] == "deadline"]
    await world.phone.answer(q, "snooze")   # for an hour
    await came(world, 55)
    first = await in_the_way(world, "shower")
    assert await came(world, 30) == []
    await world.phone.answer(first, "done")
    assert "Due at Sat 20:44: Call the bank" in [text for _, text in await came(world, 61)]


@pytest.mark.parametrize("option, minutes", [("out", 120), ("tired", 180)])   # until 10 minutes before its time, or 50 after
async def test_a_deadline_you_snoozed_does_not_come_after_a_later_one(world, option, minutes):
    due = world.clock.now + timedelta(hours=3)
    world.asana.add("3", "Call the bank", due_on=DAY, due_at=due.isoformat())
    await world.sync()
    await world.rules()
    (q,) = [q for q in (await world.phone.http.get("/v1/questions?status=open")).json()["questions"] if q["kind"] == "deadline"]
    await world.phone.answer(q, "snooze")
    await came(world, 50)
    await in_the_way(world, option)
    assert [kind for kind, _ in await came(world, minutes - 1)].count("deadline") == 1   # the one an hour before
    assert "deadline" not in [kind for kind, _ in await came(world, 5)]


async def test_the_last_hour_can_be_snoozed_past_the_time(world):
    due = world.clock.now + timedelta(minutes=50)
    world.asana.add("3", "Call the bank", due_on=DAY, due_at=due.isoformat())
    await world.sync()
    await world.rules()
    (q,) = [q for q in (await world.phone.http.get("/v1/questions?status=open")).json()["questions"] if q["kind"] == "deadline"]
    await world.phone.answer(q, "snooze")
    assert "deadline" in [kind for kind, _ in await came(world, 61)]


async def test_a_game_left_open_does_not_stop_the_evening_reminder(world):
    """Nobody's there: three rings go by, and it stops ringing."""
    async with world.pool.connection() as c:
        for key in ("how_long_lasts", "check_in", "ring", "ring_again", "snooze", "second_snooze"):
            await settings.put(c, f"{key}_minutes", 1)
    pc = Computer(world, world.http["watcher"])
    await pc.open()
    kinds = []
    for minute in range(40):
        kinds += [kind for kind, _ in await came(world, 1)]
        await pc.report()
        if minute == 8:   # a minute before 6 PM
            assert await rows(world, "SELECT muted FROM sessions") == [(True,)]
    assert kinds.count("brief") == 1


async def test_the_day_is_not_added_up_in_the_shower(world):
    world.asana.add("3", "Paint the house (700)", due_on="2026-12-13")
    world.asana.add("4", "Gym (60)", due_on="2026-12-13")
    await world.sync()
    world.clock.advance(hours=17, minutes=5)   # 10:55 the next morning
    first = await in_the_way(world, "shower")
    assert [kind for kind, _ in await came(world, 20)] == ["brief"]
    await world.phone.answer(await world.phone.answer(first, "done"), "120")
    assert "morning" in [kind for kind, _ in await came(world, 1)]


async def test_the_log_says_what_was_asked_answered_and_held_back(world, caplog):
    """In lines you can read, and without your tasks' names, since you may paste them somewhere."""
    caplog.set_level("INFO")
    async with world.pool.connection() as c:
        await settings.put(c, "nudge_gap_minutes", 240)
    await world.tick(minutes=1)
    asked = await world.phone.current()
    task = asked["tasks"][0]["gid"]   # it picks at random
    first = await world.phone.answer(await world.phone.answer(asked, "not_this"), "shower")
    await came(world, 20)
    await world.phone.answer(first, "done")
    await came(world, 61)

    def clock(minutes):
        return f"{(start + timedelta(minutes=minutes)).astimezone():%H:%M}"
    start = world.clock.now - timedelta(minutes=81)
    lines = [re.sub(r" [0-9a-f]{8}\b", "", r.getMessage()) for r in caplog.records
             if r.name in ("assistant.nudge", "assistant.questions")]
    assert lines == [
        f"nudge asked about task {task}: nothing crossed off for 9 hours, and it's number 1 today",
        f"blocked_by asked about task {task}",
        f"nudge answered: not_this. Nothing else asks before {clock(1)}",
        "in_progress asked",
        f"blocked_by answered: shower. Nothing else asks before {clock(60)}",
        f"a nudge is due, but it waits for: your last answer, until {clock(60)}",
        f"after_blocker asked about task {task}",
        f"in_progress answered: done. Nothing else asks before {clock(80)}",
        f"a nudge is due, but it waits for: your last answer, until {clock(80)}",
        "after_blocker ran out without an answer",
        "a nudge is due, but it waits for: too soon after the last one",
        "brief asked"]
    assert not any(name in caplog.text for name in ("Gym", "Litter"))
