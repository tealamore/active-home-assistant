"""A timer or a machine you started at home waits while you're out, and goes off once you're back."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from assistant import scheduler, updates, views
from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_home import is_home
from tests.test_new_day import put
from tests.test_questions import DAY, Phone, rows
from tests.test_reminders import connect
from tests.test_sessions import KINDS

MACHINES = ["timer", "workflow"]


@pytest.fixture(scope="module")
def google():
    return StubFirebase()


@pytest.fixture
async def world(conn, google):
    """3 PM on a Saturday, at home."""
    google.pushes.clear()
    google.status, google.good = 200, ""

    def tasks(asana):
        asana.add("1", "Litter (5)", "Category: home", due_on=DAY)
    async with live_world(conn, tasks, firebase=google) as w:
        w.phone, w.pushes = Phone(w), google.pushes
        await connect(w, MACHINES)   # no nudges
        w.parts.service.workflows.overrides = {}   # the live world's are 2 minutes
        await put(w, "wash_minutes", 60)
        await put(w, "dry_minutes", 60)
        await is_home(w, True)
        yield w


async def timer(world, minutes=20, label="Water") -> str:
    id = str(uuid4())
    r = await world.phone.http.post("/v1/timers", json={"id": id, "minutes": minutes, "label": label})
    assert r.status_code == 200
    return id


async def laundry(world) -> None:
    assert (await world.phone.http.post("/v1/workflows", json={"kind": "laundry"})).json()["started"]


async def passes(world, minutes: int, every: int = 10) -> None:
    for _ in range(minutes // every):
        await world.tick(minutes=every)


async def goes_out(world) -> None:
    """Well after the last timer you set."""
    await world.tick(minutes=30)
    await is_home(world, False)


async def said(world) -> list[str]:
    return [text for text, in await rows(
        world, "SELECT text FROM questions WHERE kind IN ('timer', 'workflow') ORDER BY created_at, text")]


async def running(world) -> dict:
    return (await world.phone.http.get("/v1/activity")).json()


async def answer(world, option: str) -> None:
    (q,) = [q for q in (await world.phone.http.get("/v1/questions?status=open")).json()["questions"] if q["kind"] == "workflow"]
    await world.phone.answer(q, option)


# ---------- it waits ----------

async def test_a_timer_and_a_washer_wait_until_you_are_home(world, caplog):
    caplog.set_level(logging.INFO, "assistant.scheduler")
    await laundry(world)
    await timer(world, 90)
    await goes_out(world)
    await passes(world, 180)
    now = await running(world)
    assert await said(world) == [] and world.pushes == []
    assert [now["timers"][0]["waits_for_you"], now["workflows"][0]["waits_for_you"]] == [True, True]
    assert now["workflows"][0]["text"] == "Washing"
    assert len([r for r in caplog.records if "waits until you're home" in r.message]) == 2   # said once each
    assert "Water" not in caplog.text
    await is_home(world, True)
    await world.tick(seconds=30)
    assert await said(world) == ["Timer: Water. It went off at 4:30 PM.", "Washer's done. It finished at 4:00 PM."]
    assert len(world.pushes) == 2
    now = await running(world)
    assert now["timers"] == [] and now["workflows"][0]["waits_for_you"] is False


async def test_one_started_while_you_are_out_goes_off_there(world):
    await is_home(world, False)
    await timer(world, 20, "Parking")
    await laundry(world)   # at a laundromat
    await passes(world, 60)
    assert await said(world) == ["Timer: Parking", "Washer's done."]


@pytest.mark.parametrize("at_home", [None, True])
async def test_it_goes_off_as_usual_unless_you_are_known_to_be_out(world, at_home):
    await timer(world, 20)
    await is_home(world, at_home)
    await world.tick(minutes=20)
    assert await said(world) == ["Timer: Water"]


@pytest.mark.parametrize("before, waits", [(3, False), (29, False), (30, True), (45, True)])
async def test_a_timer_set_just_before_the_phone_noticed_that_you_left(world, before, waits):
    """It may be for a parking meter. The laundry is at home whenever you start it."""
    await timer(world, 60, "Meter")
    await laundry(world)
    await passes(world, before, 1)
    await is_home(world, False)
    await passes(world, 10)
    await is_home(world, None)   # it loses track for a moment, and that isn't leaving again
    await is_home(world, False)
    await passes(world, 60, 1)
    assert await said(world) == ([] if waits else ["Timer: Meter"])


async def test_a_timer_set_after_you_left_without_a_signal(world):
    """The phone could only say it later."""
    left = world.clock.now
    await world.tick(minutes=5)
    await timer(world, 60, "Meter")
    await world.tick(minutes=15)
    await is_home(world, False, since=left)
    await passes(world, 60, 1)
    assert await said(world) == ["Timer: Meter"]


async def test_when_nobody_knew_where_you_were(world):
    """Without that, there's no telling that it can wait."""
    await is_home(world, None)
    await timer(world, 20)
    await is_home(world, False)
    await world.tick(minutes=20)
    assert await said(world) == ["Timer: Water"]


async def test_home_before_it_is_done(world):
    await laundry(world)
    await is_home(world, False)
    await passes(world, 50)
    await is_home(world, True)
    await world.tick(minutes=10)
    assert await said(world) == ["Washer's done."]


async def test_a_phone_that_went_quiet_does_not_hold_it_for_good(world):
    """By then it's 3 AM, so it waits for the end of quiet hours. By day it goes off after those 12 hours."""
    await timer(world, 40)
    await goes_out(world)
    await passes(world, 16 * 60 + 30, 30)
    assert await said(world) == []
    await world.tick(minutes=30)
    assert await said(world) == ["Timer: Water. It went off yesterday at 3:40 PM."]
    await is_home(world, True)
    await timer(world, 40)
    await goes_out(world)
    await passes(world, 11 * 60 + 30, 30)
    assert len(await said(world)) == 1
    await world.tick(minutes=30)
    assert len(await said(world)) == 2


async def test_the_next_day(world):
    await timer(world, 40)
    await world.tick(minutes=30)
    for _ in range(4):
        await is_home(world, False)
        await passes(world, 6 * 60, 60)
    await is_home(world, True)
    await world.tick(minutes=1)
    assert await said(world) == ["Timer: Water. It went off yesterday at 3:40 PM."]


async def test_many_at_once(world):
    """More than one pass takes. Something else that's due isn't stuck behind them."""
    for i in range(25):
        await timer(world, 40, f"Pot {i:02}")
    await goes_out(world)
    await timer(world, 30, "Parking")
    await passes(world, 30)
    assert await said(world) == ["Timer: Parking"]
    await is_home(world, True)
    await world.tick(seconds=30)
    await world.tick(seconds=30)
    assert len(await said(world)) == 26


async def test_a_restart_while_it_waits(world):
    """Before it's due, while it waits, and with the assistant off as you come home. It isn't late, it waited."""
    await timer(world, 90)
    await laundry(world)
    await goes_out(world)
    await world.restart()
    await passes(world, 90)
    assert await said(world) == []
    await world.restart()
    await passes(world, 30)
    assert await said(world) == []
    await is_home(world, True)
    world.clock.advance(minutes=20)
    await world.restart()
    await world.tick(seconds=30)
    assert await said(world) == ["Timer: Water. It went off at 4:30 PM.", "Washer's done. It finished at 4:00 PM."]


async def test_one_that_waits_can_be_cancelled(world):
    id = await timer(world, 40)
    await goes_out(world)
    await passes(world, 30)
    assert (await world.phone.http.delete(f"/v1/timers/{id}")).status_code == 204
    await is_home(world, True)
    await world.tick(minutes=1)
    assert await said(world) == []


# ---------- the steps after it ----------

async def test_its_reminders_wait_too(world):
    await laundry(world)
    await passes(world, 60)
    assert await said(world) == ["Washer's done."]
    await is_home(world, False)
    await passes(world, 120)
    assert await said(world) == ["Washer's done."]
    await is_home(world, True)
    await world.tick(seconds=30)
    assert await said(world) == ["Washer's done.", "Reminder: Washer's done."]
    await passes(world, 20)
    assert len(await said(world)) == 2   # the next one comes half an hour later, as usual


@pytest.mark.parametrize("option, minutes, then", [
    ("dryer", 60, "Dryer's done. It finished at 5:00 PM."),
    ("snooze", 15, "Washer's done."),
    ("hang", 120, "Time to put the laundry away.")])
async def test_what_you_said_before_you_left(world, option, minutes, then):
    await laundry(world)
    await passes(world, 60)
    await answer(world, option)
    await is_home(world, False)
    await passes(world, 180)
    assert await said(world) == ["Washer's done."]
    await is_home(world, True)
    await world.tick(seconds=30)
    assert await said(world) == ["Washer's done.", then]


async def test_started_just_before_the_phone_noticed_that_you_are_back(world):
    await is_home(world, False)
    await laundry(world)
    await is_home(world, True)
    await passes(world, 60)
    await answer(world, "dryer")   # you're there with it now
    await is_home(world, False)
    await passes(world, 120)
    assert await said(world) == ["Washer's done."]


async def test_still_going_waits_as_well(world):
    await laundry(world)
    for _ in range(3):
        await is_home(world, False)
        await passes(world, 9 * 60, 60)
        await world.rules()
    assert await said(world) == []
    await is_home(world, True)
    await world.tick(minutes=1)
    assert await said(world) == ["Washer's done. It finished yesterday at 4:00 PM."]


# ---------- coming home ----------

async def test_in_quiet_hours(world):
    """A machine that's done rings then, like one that finishes then. A reminder waits for the morning, as usual."""
    await put(world, "quiet_hours", {"start": "16:00", "end": "18:00"})
    await timer(world, 40)
    await laundry(world)
    await goes_out(world)
    await passes(world, 60)
    await is_home(world, True)   # half past 4
    await world.tick(seconds=30)
    assert await said(world) == ["Timer: Water. It went off at 3:40 PM.", "Washer's done. It finished at 4:00 PM."]
    await passes(world, 60)
    assert len(await said(world)) == 2


@pytest.mark.parametrize("answered", [False, True])
async def test_the_alarm_comes_before_the_offer(world, answered):
    """The phone says late that you came home, so the offer is due at the same moment."""
    await connect(world, [*KINDS, *MACHINES])
    await put(world, "explore_percent", 0)
    await laundry(world)
    left = world.clock.now
    await is_home(world, False)
    world.clock.advance(minutes=120)
    await is_home(world, True, since=left + timedelta(minutes=100))
    came = []
    for minute in range(1, 21):
        await world.tick(minutes=1)
        for text, in (await rows(world, "SELECT text FROM questions ORDER BY created_at"))[len(came):]:
            came.append((minute, text))
        if answered and came and minute == 3:
            await answer(world, "hang")   # a step you finish, so it says what's next
    assert came[0] == (1, "(late, server was down) Washer's done.")   # the clock jumped
    assert came[1] == ((4, "Next: Litter for 5 minutes?") if answered else (6, "Welcome home. Litter for 5 minutes?"))


async def asked_since(world, minutes: int) -> list[tuple[int, str]]:
    """Whatever comes in the next minutes, and in which one."""
    seen = {id for id, in await rows(world, "SELECT id FROM questions")}
    came = []
    for minute in range(1, minutes + 1):
        await world.tick(minutes=1)
        for id, text in await rows(world, "SELECT id, text FROM questions ORDER BY created_at"):
            if id not in seen:
                seen.add(id)
                came.append((minute, text))
    return came


async def test_the_alarm_comes_before_one_you_did_not_answer(world):
    """A nudge is asked again after 15 minutes. Not together with what waited for you."""
    world.asana.add("2", "Call mom (10)", due_on=DAY)
    await world.sync()
    await connect(world, [*KINDS, *MACHINES])
    await put(world, "explore_percent", 0)
    await laundry(world)
    await is_home(world, False)
    await passes(world, 90, 5)
    assert (await rows(world, "SELECT count(*) FROM questions WHERE kind = 'nudge'"))[0][0] > 1
    await is_home(world, True)
    came = await asked_since(world, 20)
    assert came[0] == (1, "Washer's done. It finished at 4:00 PM.")
    assert len(came) > 1 and came[1][0] >= 6


async def test_the_alarm_comes_before_what_is_next(world):
    """You crossed something off in Asana just as you came in."""
    world.asana.add("2", "Text Sam (2)", due_on=DAY)
    await world.sync()
    await connect(world, [*KINDS, *MACHINES])
    await put(world, "explore_percent", 0)
    await laundry(world)
    await is_home(world, False)
    assert (await world.phone.http.put("/v1/rest", json={"minutes": 70})).status_code == 200   # no other nudge meanwhile
    await passes(world, 70)
    world.asana.tasks["2"].update(completed=True, completed_at=world.clock.now.isoformat())
    await world.sync()
    await is_home(world, True)
    came = await asked_since(world, 8)
    assert came[0] == (1, "Washer's done. It finished at 4:00 PM.") and came[1] == (6, "Next: Litter for 5 minutes?")


# ---------- around it ----------

async def test_updates_do_not_wait_for_it(world):
    await timer(world, 40)
    await goes_out(world)

    async def in_the_way():
        async with world.pool.connection() as c:
            return await updates.in_the_way(c, world.clock.now)
    assert await in_the_way() is not None
    await world.tick(minutes=30)
    assert await in_the_way() is None


async def test_the_morning_brief_says_it_is_done(world):
    await laundry(world)
    engine = world.parts.service.workflows
    async with world.pool.connection() as c:
        wf = await engine.open_one(c, "laundry")
    assert engine.describe(wf, world.clock.now) == "Laundry: Washing, next step at 16:00."
    assert engine.describe(wf, world.clock.now + timedelta(hours=2)) == "Laundry: Washing, done at 16:00."


async def test_a_restart_can_not_make_it_late_when_it_was_due_with_the_assistant_off(world):
    """Nobody marked it as waiting then. That comes with the first look, if you're still out."""
    await timer(world, 60)
    await goes_out(world)
    world.clock.advance(minutes=60)
    await world.restart()
    await world.tick(minutes=1)
    assert await said(world) == []
    await is_home(world, True)
    await world.tick(seconds=30)
    assert await said(world) == ["Timer: Water. It went off at 4:00 PM."]


def test_only_these_wait():
    """Set times, and what you said is done, don't."""
    assert set(scheduler.WAIT_FOR_YOU) == {"timer", "wf_step", "wf_prompt", "wf_renudge"}


@pytest.mark.parametrize("hours, words", [(0, "at 12:05 PM"), (12, "yesterday at 12:05 PM"), (40, "on Saturday at 12:05 PM")])
def test_when_it_was(hours, words):
    moment = datetime(2026, 12, 12, 12, 5, tzinfo=timezone.utc)
    assert views.at_time(moment, moment + timedelta(hours=hours), timezone.utc) == words
