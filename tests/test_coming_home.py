"""Coming home after a good while: one short at-home task, once you've settled in."""
from __future__ import annotations

from datetime import timedelta

import pytest

from assistant import possible
from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_app_calls import complete
from tests.test_home import is_home
from tests.test_new_day import put
from tests.test_questions import DAY, Phone, labels, nudge, rows
from tests.test_reminders import connect
from tests.test_sessions import KINDS, Computer, asked, passes

WELCOME = "Welcome home. Litter for 5 minutes?"


@pytest.fixture(scope="module")
def google():
    return StubFirebase()


@pytest.fixture
async def world(conn, google):
    """3 PM on a Saturday. The gym was just crossed off, so no other nudge is near."""
    google.pushes.clear()
    google.status, google.good = 200, ""

    def tasks(asana):
        asana.add("1", "Litter (5)", "Category: home", due_on=DAY)
        asana.add("2", "Vacuum (15)", "Category: home", due_on=DAY)
        asana.add("3", "Text Sam (2)", due_on=DAY)       # can be done anywhere
        asana.add("4", "Gym (60)", due_on=DAY)
        asana.add("5", "Water the plants (1)", "Category: home", due_on="2026-12-13")
    async with live_world(conn, tasks, firebase=google) as w:
        w.phone, w.pushes = Phone(w), google.pushes
        await connect(w, KINDS)
        await put(w, "explore_percent", 0)
        await put(w, "next_within_minutes", 0)   # finishing something brings nothing here (see test_whats_next.py)
        await complete(w, task_gid="4")
        w.pc = Computer(w, w.http["watcher"])
        yield w


async def goes_out_and_back(world, minutes=70) -> None:
    await is_home(world, False)
    world.clock.advance(minutes=minutes)
    await complete(world, task_gid="3")   # so that it isn't the 90 minutes that bring a nudge
    await is_home(world, True)


async def came(world, minutes: int) -> list[tuple[int, str]]:
    """Each new nudge, and how many minutes from now it came, without the times it asks again."""
    seen, found = {id for id, in await rows(world, "SELECT id FROM questions")}, []
    for minute in range(1, minutes + 1):
        await world.tick(minutes=1)
        for id, text in await rows(world, "SELECT id, text FROM questions WHERE kind = 'nudge' AND asked_again = 0 ORDER BY created_at"):
            if id not in seen:
                seen.add(id)
                found.append((minute, text))
    return found


async def test_welcome_home(world):
    await goes_out_and_back(world)
    assert await came(world, 20) == [(10, WELCOME)]
    asked = await rows(world, "SELECT text FROM question_reasons ORDER BY position")
    assert asked == [("You came home a little while ago",), ("It only takes 5 minutes",)]
    assert await rows(world, "SELECT came_home_at FROM whereabouts") == [(None,)]
    assert len(world.pushes) == 1 and set(world.pushes[0]["data"]) == {"type", "id"}


async def test_it_is_a_nudge_like_any_other(world):
    await goes_out_and_back(world)
    await came(world, 10)
    assert (await world.phone.http.get("/v1/status")).json()["nudges_today"] == 1
    q = await world.phone.current()
    doing = await world.phone.answer(q, "doing")
    await world.phone.answer(doing, "completed")
    await world.tick(seconds=31)
    assert "1" in world.asana.completed
    assert await came(world, 88) == []   # the next one is 90 minutes after that


@pytest.mark.parametrize("minutes, offered", [(59, []), (60, [(10, WELCOME)]), (60 * 24 * 2, [])])
async def test_only_after_a_good_while(world, minutes, offered):
    """Two days later nothing on the list is due that day, so there's nothing to offer either."""
    await goes_out_and_back(world, minutes)
    assert await came(world, 30) == offered


async def test_once_each_time(world):
    await goes_out_and_back(world)
    assert len(await came(world, 20)) == 1
    await is_home(world, False)
    world.clock.advance(minutes=5)
    await is_home(world, True)   # the mailbox
    assert await came(world, 30) == []


async def test_out_again_before_the_10_minutes(world):
    await goes_out_and_back(world)
    assert await came(world, 5) == []
    await is_home(world, False)
    assert await came(world, 10) == []
    await is_home(world, True)
    assert await came(world, 30) == [(10, WELCOME)]   # from when you were really back


@pytest.mark.parametrize("between", [False, None])
async def test_not_offered_hours_later(world, between):
    """Nothing could be offered when you came home. A walk to the mailbox, or a phone that lost track, doesn't bring it back."""
    assert (await world.phone.http.put("/v1/rest", json={"minutes": 120})).status_code == 200
    await goes_out_and_back(world, 60)
    assert await came(world, 55) == []
    await complete(world, task_gid="2")   # so that no other nudge is near either
    assert await came(world, 7) == []     # the rest is over, and so is the hour in which it's offered
    await is_home(world, between)
    assert await came(world, 5) == []
    await is_home(world, True)
    assert await came(world, 30) == []


async def test_the_phone_says_it_late(world):
    """It had no signal. It says when you came home, so it's offered right away, or not at all any more."""
    left = world.clock.now
    await is_home(world, False)
    world.clock.advance(minutes=100)
    await complete(world, task_gid="3")
    await is_home(world, True, since=left + timedelta(minutes=70))
    assert await came(world, 3) == [(1, WELCOME)]


async def test_much_too_late(world):
    left = world.clock.now
    await is_home(world, False)
    world.clock.advance(minutes=140)
    await complete(world, task_gid="3")
    await is_home(world, True, since=left + timedelta(minutes=70))
    assert await came(world, 30) == []


async def test_saying_it_again_is_not_coming_home(world):
    await is_home(world, True)
    for _ in range(3):
        world.clock.advance(hours=1)
        await complete(world, task_gid="3")
        await is_home(world, True)
        assert await rows(world, "SELECT came_home_at FROM whereabouts") == [(None,)]
    await is_home(world, None)
    world.clock.advance(hours=2)
    await is_home(world, True)   # it couldn't tell, so nobody knows whether you were out
    assert await rows(world, "SELECT came_home_at FROM whereabouts") == [(None,)]


async def test_nothing_short_to_do(world):
    world.asana.tasks["1"]["name"] = "Litter (16)"
    world.asana.tasks["2"]["name"] = "Vacuum"
    await world.sync()
    await goes_out_and_back(world)
    assert await came(world, 60) == []


async def test_nothing_due_today(world):
    """The plants are due tomorrow. This is for today's list, not for getting ahead."""
    for gid in ("1", "2"):
        world.asana.tasks[gid]["due_on"] = "2026-12-13"
    await world.sync()
    await goes_out_and_back(world)
    assert await came(world, 30) == []


async def test_done_in_asana_on_the_way(world):
    await goes_out_and_back(world)
    await came(world, 9)
    world.asana.tasks["1"].update(completed=True, completed_at=world.clock.now.isoformat())
    assert await came(world, 5) == [(1, "Welcome home. Vacuum for 15 minutes?")]


# ---------- what holds it back ----------

@pytest.mark.parametrize("path, body", [("/v1/rest", {"minutes": 300}), ("/v1/settings", {"quiet_hours": {"start": "15:00", "end": "23:00"}})])
async def test_a_rest_and_quiet_hours(world, path, body):
    assert (await world.phone.http.put(path, json=body)).status_code == 200
    await goes_out_and_back(world)
    assert await came(world, 60) == []


async def test_nudges_turned_off(world):
    await put(world, "nudges", 0)
    await goes_out_and_back(world)
    assert await came(world, 60) == []


async def test_right_after_another_nudge(world):
    """It takes the place of one you didn't answer, when that would be asked again."""
    await is_home(world, False)
    assert await came(world, 90) == [(90, "Nothing crossed off since 3:00. Text Sam for 2 minutes?")]   # on the bus
    await is_home(world, True)
    assert await came(world, 50) == [(15, WELCOME)]
    assert len([q for q in (await world.phone.http.get("/v1/questions?status=open")).json()["questions"]]) == 1


@pytest.mark.parametrize("option", ["shower", "hungry", "tired", "out", "not_today"])
async def test_what_is_blocking_you(world, option):
    """You said so as you came in. After half an hour to eat, the chore you put off for that comes back instead."""
    await put(world, "nudge_gap_minutes", 0)
    await goes_out_and_back(world)
    q = await world.phone.answer(await nudge(world, "Vacuum"), "not_this")
    await world.phone.answer(q, option)
    assert [text for _, text in await came(world, 59) if text.startswith("Welcome")] == []


async def test_a_game(world):
    await goes_out_and_back(world)
    await asked(world)
    await passes(world, 40)
    assert await rows(world, "SELECT id FROM questions WHERE text LIKE 'Welcome%%'") == []


async def test_while_you_do_something_already(world):
    await goes_out_and_back(world)
    r = await world.phone.http.post("/v1/starts", json={"id": "3f0c9a2e-0000-4000-8000-000000000001", "task_gid": "2",
                                                       "started_at": world.clock.now.isoformat()})
    await came(world, 20)
    assert await rows(world, "SELECT id FROM questions WHERE text LIKE 'Welcome%%'") == []
    await world.phone.answer(r.json()["question"], "completed")
    assert await came(world, 5) == [(1, WELCOME)]


async def test_a_phone_that_cannot_show_it(world):
    await connect(world, ["timer"])
    await goes_out_and_back(world)
    assert await came(world, 60) == []
    async with world.pool.connection() as c:
        assert await possible.came_home(c, world.clock.now) is None   # too late by now
