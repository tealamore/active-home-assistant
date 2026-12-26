"""At-home tasks aren't suggested while you're out. The phone says "home" or "out", never where."""
from __future__ import annotations

from datetime import timedelta

import pytest

from assistant import pick
from assistant.asana.parse import parse_description
from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_app_calls import listing
from tests.test_new_day import put
from tests.test_questions import DAY, UTC, Phone, labels, nudge, rows
from tests.test_reminders import connect
from tests.test_sessions import KINDS, Computer, asked, now, passes, reply

HOME = {"Laundry", "Litter", "Mow back", "Vacuum"}   # done at home, each for another reason
ANYWHERE = {"Call mom", "Order stamps"}


def tasks(asana):
    asana.add("1", "Laundry (20)", due_on=DAY)
    asana.add("2", "Litter (5)", "Category: home", due_on=DAY)
    asana.add("3", "Mow back (25)", "Category: Outside", due_on=DAY)
    asana.add("4", "Vacuum (15)", "At home: yes", due_on=DAY)
    asana.add("5", "Call mom (10)", due_on=DAY)
    asana.add("6", "Order stamps (30)", "Category: home\nAt home: no", due_on=DAY)


@pytest.fixture(scope="module")
def google():
    return StubFirebase()


@pytest.fixture
async def world(conn, google):
    """3 PM on a Saturday."""
    google.pushes.clear()
    google.status, google.good = 200, ""
    async with live_world(conn, tasks, firebase=google) as w:
        w.phone, w.pushes = Phone(w), google.pushes
        await connect(w, KINDS)
        await put(w, "explore_percent", 0)
        w.pc = Computer(w, w.http["watcher"])
        yield w


async def is_home(world, at_home, status=204, since=None, part="app"):
    r = await world.http[part].put("/v1/home", json={
        "at_home": at_home, "since": (since or world.clock.now).strftime(UTC)})
    assert r.status_code == status, r.text


async def suggested(world) -> set[str]:
    async with world.pool.connection() as c:
        units, _ = await pick.candidates(c, world.clock.now, world.parts.service.tz)
    return {u.name for u in units}


async def believed(world) -> bool | None:
    return (await world.phone.http.get("/v1/status")).json()["at_home"]


# ---------- the tag ----------

@pytest.mark.parametrize("notes, at_home", [
    ("At home: yes", True), ("at home: YES", True), ("At-home: yes", True), ("At home:", True), ("At home: true", True),
    ("At home: no", False), ("Category: home\nBlocked: yes\nAt home: no\n\nNotes", False),
    ("", None), ("At home: maybe", None), ("At home", None), ("I'm at home: yes", None), ("- at home: yes", None),
    ("At home: yes\nAt home: no", False), ("At home: yes\nAt home: maybe", True),
    ("Subtasks:\n- [ ] a (5)\nAt home: yes", True)])
def test_the_tag(notes, at_home):
    assert parse_description(notes).at_home is at_home


async def test_a_tag_changed_in_obsidian_counts_at_once(world):
    await is_home(world, False)
    r = await world.http["plugin"].put("/asana/tasks/5", json={"data": {"notes": "At home: yes"}})
    assert r.status_code == 200 and await suggested(world) == ANYWHERE - {"Call mom"}
    await world.sync()
    assert await suggested(world) == ANYWHERE - {"Call mom"}
    world.asana.tasks["5"]["notes"] = ""
    await world.sync()
    assert await suggested(world) == ANYWHERE


async def test_a_new_one_goes_by_the_last_of_its_name(world):
    """You add "Litter" in the app, where you can't give it a category."""
    world.asana.add("9", "litter (10)", due_on=DAY)
    await world.sync()
    assert {t["name"]: t["at_home"] for t in (await listing(world))["tasks"]}["litter"] is True


# ---------- home, out, and nobody knows ----------

async def test_everything_is_suggested_until_the_phone_says_you_are_out(world):
    assert await believed(world) is None and await suggested(world) == HOME | ANYWHERE
    await is_home(world, False)
    assert await believed(world) is False and await suggested(world) == ANYWHERE
    await is_home(world, True)
    assert await believed(world) is True and await suggested(world) == HOME | ANYWHERE
    await is_home(world, False)
    await is_home(world, None)   # you took the permission away, say
    assert await believed(world) is None and await suggested(world) == HOME | ANYWHERE


async def test_a_phone_that_went_quiet_does_not_count(world):
    await is_home(world, False)
    world.clock.advance(hours=11, minutes=59)
    assert await believed(world) is False
    world.clock.advance(minutes=1)
    assert await believed(world) is None


async def test_a_weekend_away_stays_away(world):
    """It says so again every few hours, with the time you left."""
    left = world.clock.now
    for _ in range(20):
        await is_home(world, False, since=left)
        world.clock.advance(hours=3)
        assert await believed(world) is False


async def test_only_the_last_word_is_kept_and_never_a_place(world):
    for at_home in (True, False, True):
        await is_home(world, at_home, since=world.clock.now + timedelta(hours=1))   # its clock is ahead
        world.clock.advance(minutes=1)
    (row,) = await rows(world, "SELECT at_home, since <= heard_at FROM whereabouts")
    assert row == (True, True)
    columns = await rows(world, "SELECT column_name FROM information_schema.columns WHERE table_name = 'whereabouts'")
    assert {name for name, in columns} == {"only_one", "at_home", "since", "heard_at", "came_home_at"}


@pytest.mark.parametrize("body", [{}, {"at_home": True}, {"at_home": "yes", "since": "2026-12-12T21:00:00Z"},
                                  {"at_home": 1, "since": "2026-12-12T21:00:00Z"}, {"at_home": True, "since": "now"}])
async def test_bad_input(world, body):
    r = await world.phone.http.put("/v1/home", json=body)
    assert r.status_code == 400 and await rows(world, "SELECT * FROM whereabouts") == []


async def test_only_the_app_can_say_it(world):
    for part in ("watcher", "plugin", "updater"):
        await is_home(world, False, status=403, part=part)


# ---------- everywhere something is suggested ----------

async def test_nudges(world):
    await is_home(world, False)
    names = set()
    for _ in range(3):   # each time another one: what you turned down is left out
        for _ in range(120):
            await world.tick(minutes=1)
            await world.rules()
            q = await world.phone.current()
            if q and q["kind"] == "nudge":
                break
        else:
            break
        names.add(labels(q)[0])
        await world.phone.answer(await world.phone.answer(q, "not_this"), "not_today")
        world.clock.advance(minutes=90)
        await is_home(world, False)
    assert names == ANYWHERE   # and then nothing


async def test_im_free(world):
    await is_home(world, False)
    names = set()
    for _ in range(2):
        q = (await world.phone.http.post("/v1/free", json={})).json()["question"]
        names.add(labels(q)[0])
        await world.phone.answer(await world.phone.answer(q, "not_this"), "not_today")
    assert names == ANYWHERE
    assert (await world.phone.http.post("/v1/free", json={})).json()["question"] is None


async def test_nothing_at_home_from_the_next_days_either(world):
    for gid in ("5", "6"):
        world.asana.tasks[gid]["due_on"] = "2026-12-14"
    world.asana.add("7", "Dust (10)", "Category: home", due_on="2026-12-14")
    await world.sync()
    await is_home(world, False)
    assert await suggested(world) == ANYWHERE


async def test_a_nudge_says_so_when_it_is_for_another_day(world):
    """Everything left today is done at home, so it moves on, and doesn't pass tomorrow's task off as today's."""
    for gid in ("5", "6"):
        world.asana.tasks[gid]["due_on"] = "2026-12-13"
    await world.sync()
    await is_home(world, False)
    for _ in range(100):
        await world.tick(minutes=1)
    q = await world.phone.current()
    assert q["text"].endswith(" It's due Sunday, so you'd be getting ahead.") and labels(q)[0] in ANYWHERE


async def test_something_tiny(world):
    await is_home(world, False)
    tired = await world.phone.answer(await nudge(world, "Call mom"), "not_this")
    assert await world.phone.answer(tired, "tired") is None   # the litter would have been 5 minutes


async def test_a_game_on_a_laptop_somewhere_else(world):
    await is_home(world, False)
    session, q = await reply(world, await asked(world), "60")
    assert q["kind"] == "pick_chore" and set(labels(q)) == ANYWHERE
    assert session["chore"]["name"] == "Call mom"


async def test_leaving_with_a_game_on_changes_the_next_ring(world):
    """Laundry was first on the list. The phone hears about the new one, because it rings by itself too."""
    session, q = await reply(world, await asked(world), "60")
    assert session["chore"]["name"] == "Laundry"
    await is_home(world, False)
    await world.tick(minutes=1)
    after, _ = await now(world)
    assert after["chore"]["name"] == "Call mom" and after["ring_at"] == session["ring_at"]
    await is_home(world, True)
    await world.tick(minutes=1)
    assert (await now(world))[0]["chore"]["name"] == "Call mom"   # it doesn't go back and forth


async def test_a_nudge_you_snoozed_does_not_follow_you_out(world):
    """And it doesn't hold back the ones that you can do there."""
    await world.phone.answer(await nudge(world, "Litter"), "snooze")
    await is_home(world, False)
    await world.tick(minutes=15)
    assert await rows(world, "SELECT status FROM questions WHERE name = 'Litter' ORDER BY created_at") == [("answered",), ("expired",)]
    assert set(labels(await world.phone.current())) <= ANYWHERE   # nothing's been crossed off since the morning


async def test_a_nudge_you_snoozed_that_can_be_done_anywhere_comes_back(world):
    await world.phone.answer(await nudge(world, "Call mom"), "snooze")
    await is_home(world, False)
    await world.tick(minutes=15)
    assert labels(await world.phone.current()) == ["Call mom"]


async def test_a_game_you_closed_and_left(world):
    """"Done playing? Time for the laundry." makes no sense on the bus."""
    await reply(world, await asked(world), "60")
    await passes(world, 5)
    await world.pc.close()
    await is_home(world, False)
    await passes(world, 11)
    assert (await now(world)) == (None, None)


# ---------- the evening ----------

async def evening(world) -> list[tuple]:
    for _ in range(3):
        await world.tick(minutes=5)
        await world.rules()
    return await rows(world, "SELECT text FROM questions WHERE kind = 'brief'")


async def test_the_evening_is_about_what_you_can_do_there(world):
    await put(world, "nudges_a_day", 0)
    world.clock.advance(hours=3)
    await is_home(world, False)
    assert await evening(world) == [("2 tasks are left today (40 minutes). 4 more are for when you're home.",)]
    await is_home(world, True)
    assert len(await evening(world)) == 1   # once a day


async def test_the_evening_waits_for_you_when_everything_is_at_home(world):
    await put(world, "nudges_a_day", 0)
    for gid in ("3", "4", "5", "6"):
        del world.asana.tasks[gid]
    await world.sync()
    world.clock.advance(hours=3)
    await is_home(world, False)
    assert await evening(world) == []
    await is_home(world, True)
    assert await evening(world) == [("2 tasks are left today (25 minutes).",)]


# ---------- what still works while you're out ----------

async def test_the_list_and_starting_stay_as_they_are(world):
    await is_home(world, False)
    listed = (await listing(world))["tasks"]
    assert {t["name"] for t in listed} == HOME | ANYWHERE
    assert {t["name"] for t in listed if t["at_home"]} == HOME and all(t["can_start"] for t in listed)
    blocked = await world.phone.answer(await nudge(world, "Call mom"), "not_this")
    assert "Litter" in labels(blocked)   # "Other": you say what has to come first


async def test_a_set_time_is_still_reminded_of(world):
    due = world.clock.now + timedelta(minutes=50)
    world.asana.add("8", "Take out the trash", "Category: home", due_on=DAY, due_at=due.isoformat())
    await world.sync()
    await is_home(world, False)
    await world.rules()
    assert await rows(world, "SELECT kind FROM questions") == [("deadline",)]
