"""A timer or a machine you started at home waits while you're out, and goes off once you're back."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from assistant import scheduler, settings, updates, views
from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_home import is_home
from tests.test_new_day import put
from tests.test_questions import DAY, UTC, Phone, rows
from tests.test_reminders import connect
from tests.test_sessions import KINDS, Computer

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
    await timer(world, 20, "Pasta")
    await laundry(world)   # at a laundromat
    await passes(world, 60)
    assert await said(world) == ["Timer: Pasta", "Washer's done."]


@pytest.mark.parametrize("at_home", [None, True])
async def test_it_goes_off_as_usual_unless_you_are_known_to_be_out(world, at_home):
    await timer(world, 20)
    await is_home(world, at_home)
    await world.tick(minutes=20)
    assert await said(world) == ["Timer: Water"]


@pytest.mark.parametrize("before", [0, 1, 29, 45])
async def test_a_timer_set_just_before_you_leave_waits_too(world, before):
    """Whatever you set at home is for when you're home, also in the last minute."""
    await timer(world, 60)
    await laundry(world)
    await passes(world, before, 1)
    await is_home(world, False)
    await passes(world, 10)
    await is_home(world, None)   # it loses track for a moment, and that isn't leaving again
    await is_home(world, False)
    await passes(world, 60, 1)
    assert await said(world) == [] and world.pushes == []
    await is_home(world, True)
    await world.tick(seconds=30)
    assert await said(world) == ["Timer: Water. It went off at 4:00 PM.", "Washer's done. It finished at 4:00 PM."]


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
    await timer(world, 30, "Pasta")
    await passes(world, 30)
    assert await said(world) == ["Timer: Pasta"]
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


async def test_coming_home_brings_only_what_waited_for_you(world):
    await connect(world, [*KINDS, *MACHINES])
    await laundry(world)
    await timer(world, 90)
    await goes_out(world)
    await passes(world, 90, 5)
    assert await said(world) == [] and world.pushes == []
    await is_home(world, True)
    await passes(world, 25)
    assert await said(world) == ["Timer: Water. It went off at 4:30 PM.", "Washer's done. It finished at 4:00 PM."]
    assert await rows(world, "SELECT count(*) FROM questions WHERE kind = 'nudge'") == [(0,)]


# ---------- a chore you started at home ----------

async def start(world, gid="1") -> dict:
    r = await world.phone.http.post("/v1/starts", json={
        "id": str(uuid4()), "task_gid": gid, "subtask": None, "block_minutes": None, "started_at": world.clock.now.strftime(UTC)})
    assert r.status_code == 200, r.text
    return r.json()["question"]


async def machine_runs(world) -> None:
    """You start the dishwasher and say so. Two hours, unless you hear otherwise."""
    world.asana.add("9", "Dishes (10)", due_on=DAY)
    await world.sync()
    assert await world.phone.answer(await start(world, "9"), "running") is None


async def chore_said(world) -> list[tuple]:
    """What's been asked about it, as the phone is told."""
    pushed = [p["data"]["id"] for p in world.pushes if p["data"]["type"] == "question"]
    return [tuple(r) for r in await rows(world, "SELECT text, alert FROM questions WHERE id::text = ANY(%s) ORDER BY created_at", pushed)]


STILL = ("Still on Litter?", "normal")
DISHES = ("Dishes should be done by now.", "normal")


@pytest.fixture
async def chores(world):
    await connect(world, [*KINDS, *MACHINES])
    return world


async def test_still_on_it_waits_until_you_are_home(chores):
    q = await start(chores)
    await is_home(chores, False)
    await passes(chores, 300)
    assert await chore_said(chores) == []
    assert (await chores.phone.current())["id"] == q["id"]   # it still says what you're doing
    await is_home(chores, True)
    await chores.tick(seconds=30)
    assert await chore_said(chores) == [STILL]
    for _ in range(40):
        await chores.tick(minutes=1)
    assert await chore_said(chores) == [STILL, STILL]   # once more, and then it lets go of it
    assert await chores.phone.current() is None


async def test_the_second_time_waits_too(chores):
    await start(chores)
    await chores.tick(minutes=10)
    assert await chore_said(chores) == [STILL]
    await is_home(chores, False)
    await passes(chores, 120)
    assert await chore_said(chores) == [STILL]
    await is_home(chores, True)
    await chores.tick(seconds=30)
    assert await chore_said(chores) == [STILL, STILL]


async def test_still_going_while_you_are_out_is_still_about_home(chores):
    await start(chores)
    await chores.tick(minutes=10)
    await is_home(chores, False)
    await chores.phone.answer(await chores.phone.current(), "going")
    await passes(chores, 60)
    assert await chore_said(chores) == [STILL]
    await is_home(chores, True)
    await chores.tick(seconds=30)
    assert await chore_said(chores) == [STILL, STILL]


async def test_done_by_now_waits_until_you_are_home(chores):
    await machine_runs(chores)
    await goes_out(chores)
    await passes(chores, 180)
    listed = (await chores.phone.http.get("/v1/questions?status=open")).json()["questions"]
    assert (await chore_said(chores), await chores.phone.current(), listed) == ([], None, [])
    await Computer(chores, chores.http["watcher"]).report()   # this pushes too
    assert await chore_said(chores) == []
    await is_home(chores, True)
    await chores.tick(seconds=30)
    assert await chore_said(chores) == [DISHES]
    await passes(chores, 60)
    assert await chore_said(chores) == [DISHES]


async def test_one_you_were_told_about_stays_in_the_app(chores):
    await machine_runs(chores)
    await chores.tick(minutes=121)
    assert await chore_said(chores) == [DISHES]
    await is_home(chores, False)
    await passes(chores, 60)
    assert (await chores.phone.current())["text"] == DISHES[0] and await chore_said(chores) == [DISHES]


@pytest.mark.parametrize("known", [False, None])
async def test_what_you_start_somewhere_else_asks_there(chores, known):
    await is_home(chores, known)
    await start(chores)
    await is_home(chores, False)
    await chores.tick(minutes=10)
    assert await chore_said(chores) == [STILL]


async def test_a_machine_you_start_while_nobody_knows_where_you_are(chores):
    await is_home(chores, None)
    await machine_runs(chores)
    await is_home(chores, False)
    await chores.tick(minutes=121)
    assert await chore_said(chores) == [DISHES]


async def test_done_somewhere_else_meanwhile(chores):
    """You complete both in Asana while you're out."""
    await machine_runs(chores)
    await start(chores)
    await is_home(chores, False)
    await passes(chores, 180)
    for gid in ("1", "9"):
        chores.asana.tasks[gid]["completed"] = True
    await chores.sync()
    await is_home(chores, True)
    await passes(chores, 60)
    assert await chore_said(chores) == [] and await chores.phone.current() is None


async def test_home_in_quiet_hours(chores):
    """"Still on it?" only shows then, and the reminder waits for the morning, both as always."""
    await put(chores, "quiet_hours", {"start": "18:00", "end": "20:00"})
    await machine_runs(chores)
    await start(chores)
    await is_home(chores, False)
    await passes(chores, 200)   # 20 past 6
    await is_home(chores, True)
    await passes(chores, 90)
    assert await chore_said(chores) == [("Still on Litter?", "silent")]
    await passes(chores, 20)
    assert set(await chore_said(chores)) == {DISHES, ("Still on Litter?", "silent")}


async def test_when_the_phone_goes_quiet_it_comes_anyway(chores):
    await put(chores, "quiet_hours", {"start": "05:00", "end": "05:10"})
    await machine_runs(chores)
    await start(chores)
    await is_home(chores, False)
    await passes(chores, 700)
    assert await chore_said(chores) == []
    await passes(chores, 30)
    assert set(await chore_said(chores)) == {DISHES, STILL}


async def test_with_the_assistant_off_meanwhile(chores):
    """It would have run out long ago. It comes with the first look after you're home."""
    await start(chores)
    await is_home(chores, False)
    chores.clock.advance(minutes=300)
    await chores.restart()
    await chores.tick(minutes=1)
    assert await chore_said(chores) == []
    await is_home(chores, True)
    await chores.tick(seconds=30)
    assert await chore_said(chores) == [STILL]


async def test_a_chore_that_waits_does_not_hold_back_the_rest(chores):
    """You forgot to say it's done. Being out for days isn't being busy with it for days."""
    await start(chores)
    await is_home(chores, False)
    await passes(chores, 60)
    async with chores.pool.connection() as c:
        assert await settings.waits_until(c, chores.clock.now) is None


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
