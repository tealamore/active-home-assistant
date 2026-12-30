"""In a car nothing asks for you. What was due comes once you've stopped, and not as a pile of sounds."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from assistant import messages
from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_app_calls import complete
from tests.test_home import is_home
from tests.test_new_day import put
from tests.test_questions import DAY, UTC, Phone, nudge, rows
from tests.test_reminders import connect, listed
from tests.test_sessions import KINDS, Computer
from tests.test_starting import start
from tests.test_waits_for_you import laundry, timer

ALL = [*KINDS, "workflow", "deadline", "timer", "brief", "notice"]


@pytest.fixture(scope="module")
def google():
    return StubFirebase()


@pytest.fixture
async def world(conn, google):
    """3 PM on a Saturday. The gym was just crossed off, so the 90 minutes start now."""
    google.pushes.clear()
    google.status, google.good = 200, ""

    def tasks(asana):
        asana.add("1", "Litter (5)", "Category: home", due_on=DAY)
        asana.add("2", "Text Sam (2)", due_on=DAY)
        asana.add("3", "Gym (60)", due_on=DAY)
        asana.add("4", "Call the bank (10)", due_on=DAY, due_at="2026-12-12T23:00:00+00:00")   # 5 PM
    async with live_world(conn, tasks, firebase=google) as w:
        w.phone, w.pushes = Phone(w), google.pushes
        w.parts.service.workflows.overrides = {}
        await connect(w, ALL)
        await put(w, "explore_percent", 0)
        await put(w, "wash_minutes", 60)
        await put(w, "next_within_minutes", 0)
        await complete(w, task_gid="3")
        w.pc = Computer(w, w.http["watcher"])
        yield w


async def rides(world, riding=True, since=None, status=204, part="app"):
    r = await world.http[part].put("/v1/ride", json={"riding": riding, "since": (since or world.clock.now).strftime(UTC)})
    assert r.status_code == status, r.text


def start_of_day(world, hours: int):
    """That many hours into the day of these tests, where you live."""
    return datetime(2026, 12, 12, tzinfo=world.parts.service.tz) + timedelta(hours=hours)


async def came(world, minutes: int) -> list[tuple[int, str, str]]:
    """What's new in this many minutes: when, how loud, and its text."""
    seen, found = {id for id, in await rows(world, "SELECT id FROM questions")}, []
    for minute in range(1, minutes + 1):
        await world.tick(minutes=1)
        if minute % 5 == 0:
            await world.rules()
        for id, alert, text in await rows(world, "SELECT id, alert, text FROM questions ORDER BY created_at, text"):
            if id not in seen:
                seen.add(id)
                found.append((minute, alert, text))
    return found


# ---------- while you ride ----------

async def test_nothing_asks_until_you_have_stopped(world):
    """A timer, the laundry, the 90 minutes, a deadline and the evening reminder are all due in these 3.5 hours."""
    await laundry(world)
    await timer(world, 20)
    await rides(world)
    assert await came(world, 210) == [] and world.pushes == []
    await rides(world, False)
    first = await came(world, 1)
    assert sorted(text for _, _, text in first) == ["Timer: Water. It went off at 3:20 PM.", "Washer's done. It finished at 4:00 PM."]
    assert sorted(alert for _, alert, _ in first) == ["normal", "silent"]
    assert len(world.pushes) == 2
    later = await came(world, 20)
    assert [(minute, text.split(". ")[0]) for minute, _, text in later] == [
        (5, "Was due at Sat 17:00: Call the bank"), (10, "Nothing crossed off since 3:00"),
        (15, "3 tasks are left today (17 minutes).")]
    assert len(world.pushes) == 2 + len(later)


async def test_without_a_ride_it_all_comes_as_usual(world):
    """So the test above fails for the right reason."""
    await timer(world, 20)
    found = await came(world, 90)
    assert [(minute, text.split(":")[0]) for minute, _, text in found if minute in (20, 90)] == [
        (20, "Timer"), (90, "Nothing crossed off since 3")]


async def test_what_was_asked_just_before_is_not_pushed(world):
    """It was asked between two passes, and the phone says that you're riding before the push."""
    await nudge(world, "Text Sam")
    await rides(world)
    await came(world, 5)
    assert world.pushes == []


async def test_a_report_from_the_pc_pushes_nothing(world):
    """The watcher's reports push right away, also between the end of the ride and the next pass."""
    await rides(world)
    async with world.pool.connection() as c:
        for text in ("One", "Two"):
            await messages.notice(c, text, world.clock.now)
    await world.pc.report()
    await rides(world, False)
    await world.pc.report()
    assert world.pushes == []
    await world.tick(seconds=30)
    assert sorted(alert for alert, in await rows(world, "SELECT alert FROM questions WHERE kind = 'notice'")) == ["normal", "silent"]
    assert len(world.pushes) == 2


async def test_a_nudge_you_put_off_waits_too(world):
    await world.phone.answer(await nudge(world, "Text Sam"), "snooze")
    await rides(world)
    assert await came(world, 40) == [] and world.pushes == []
    await rides(world, False)
    for _ in range(9):
        await world.tick(minutes=1)
    assert world.pushes == []
    await world.tick(minutes=1)
    await world.tick(minutes=1)
    assert len(world.pushes) == 1
    assert (await world.phone.current())["text"] == "Text Sam?"


async def test_one_without_an_answer_is_not_asked_again(world):
    await nudge(world, "Text Sam", lasts=timedelta(hours=1))
    await rides(world)
    assert await came(world, 20) == []
    await rides(world, False)
    found = await came(world, 12)
    assert [(minute, text.split("?")[0]) for minute, _, text in found if "due" not in text.lower()] == [(10, "How about now")]


async def test_whats_next_waits_as_well(world):
    """You finished something as you left."""
    await put(world, "next_within_minutes", 30)
    await rides(world)
    await complete(world, task_gid="2")
    assert await came(world, 10) == []
    await rides(world, False)
    assert [minute for minute, _, text in await came(world, 12) if "Next: " in text] == [10]


async def test_what_you_finish_right_after_a_ride_brings_the_next_one_at_once(world):
    await put(world, "next_within_minutes", 30)
    await rides(world)
    world.clock.advance(minutes=10)
    await rides(world, False)
    await complete(world, task_gid="2")
    assert (await world.phone.current())["text"].startswith("Next: ")


async def test_still_on_it_waits(world):
    await start(world, "1")
    await rides(world)
    assert await came(world, 20) == []
    await rides(world, False)
    assert [text for _, _, text in await came(world, 1)] == ["Still on Litter?"]


async def test_the_morning_question_waits(world):
    world.asana.add("9", "Thesis (900)", due_on=DAY)
    await world.sync()
    world.clock.advance(hours=-3)
    await rides(world)
    assert await came(world, 10) == []
    await rides(world, False)
    assert "Today adds up to" in (await came(world, 1))[0][2]


async def test_a_game_left_running_neither_asks_nor_rings(world):
    await rides(world)
    await world.pc.open()
    for _ in range(3):
        world.clock.advance(minutes=1)
        await world.pc.report()
    assert await rows(world, "SELECT 1 FROM sessions WHERE asked") == []
    await rides(world, False)
    world.clock.advance(minutes=1)
    await world.pc.report()
    (asked,) = await listed(world)
    assert asked["kind"] == "how_long"


async def test_a_ring_without_an_answer_in_a_car_is_the_last(world):
    await world.pc.open()
    world.clock.advance(minutes=1)
    await world.pc.report()
    r = await world.phone.post((await listed(world))[0], "60")
    assert r.status_code == 200
    await rides(world)
    for _ in range(90):
        world.clock.advance(minutes=1)
        await world.pc.report()
        await world.parts.service.scheduler_once(world.clock.now)
    assert await rows(world, "SELECT count(*) FROM questions WHERE kind = 'time_up' AND status = 'expired'") == [(1,)]
    assert await rows(world, "SELECT muted FROM sessions") == [(True,)]


async def test_im_free_still_works(world):
    """You asked."""
    await rides(world)
    assert (await world.phone.http.post("/v1/free")).json()["question"]["kind"] == "nudge"


async def test_completions_still_reach_asana(world):
    await rides(world)
    await complete(world, task_gid="2")
    await world.tick(minutes=1)
    assert "2" in world.asana.completed
    assert await rows(world, "SELECT 1 FROM questions WHERE kind = 'nudge'") == []


# ---------- once you've stopped ----------

async def test_what_started_at_home_waits_until_you_are_there(world):
    await is_home(world, True)
    await laundry(world)
    await world.tick(minutes=31)
    await is_home(world, False)
    await rides(world)
    assert await came(world, 60) == []
    await rides(world, False)
    assert "Washer" not in str(await came(world, 5))
    await is_home(world, True)
    assert [text for _, _, text in await came(world, 1)] == ["Washer's done. It finished at 4:00 PM."]


async def test_a_deadline_you_had_heard_of_is_not_said_again(world):
    world.clock.advance(minutes=65)
    await world.rules()
    assert await rows(world, "SELECT text FROM questions WHERE kind = 'deadline'") == [("Due at Sat 17:00: Call the bank",)]
    await rides(world)
    await came(world, 90)
    await rides(world, False)
    assert "due at" not in str(await came(world, 20))


async def deadlines(world, minutes: int) -> list[str]:
    return [text for _, _, text in await came(world, minutes) if "ue at" in text]


async def stops_for_a_moment(world):
    """Between two looks of the rules, so none of them sees that you stopped."""
    for _ in range(3):
        await came(world, 21)
        await rides(world, False)
        await world.tick(minutes=3)
        await rides(world)
        await world.tick(minutes=1)
    await rides(world, False)


async def hears_it_late(world):
    began = world.clock.now
    await came(world, 120)
    await rides(world, False, since=began + timedelta(minutes=75))


async def never_hears_it(world):
    await came(world, 239)
    await world.tick(minutes=1)


async def is_off_afterwards(world):
    await came(world, 75)
    await rides(world, False)
    world.clock.advance(minutes=40)
    await world.restart()


@pytest.mark.parametrize("ends", [stops_for_a_moment, hears_it_late, never_hears_it, is_off_afterwards])
async def test_a_deadline_that_passed_is_said_however_the_ride_ends(world, ends):
    """The ride covers the whole hour before 5 PM, so its last reminder waited as well."""
    world.clock.advance(minutes=50)
    await rides(world)
    await ends(world)
    assert world.clock.now > start_of_day(world, 17)
    assert await deadlines(world, 60) == ["Was due at Sat 17:00: Call the bank"]
    assert await rows(world, "SELECT * FROM held_deadlines") == []


async def test_a_deadline_that_is_still_ahead_is_said_as_usual(world):
    world.clock.advance(minutes=50)
    await rides(world)
    await came(world, 30)
    await rides(world, False)
    assert await deadlines(world, 90) == ["Due at Sat 17:00: Call the bank"]


async def test_one_that_quiet_hours_overtake_is_said_in_the_morning(world):
    await put(world, "quiet_hours", {"start": "17:03", "end": "08:30"})
    world.clock.advance(minutes=50)
    await rides(world)
    await came(world, 75)
    await rides(world, False)
    assert await deadlines(world, 60) == []
    world.clock.now = start_of_day(world, 32) + timedelta(minutes=25)
    assert "Was due at Sat 17:00: Call the bank" in await deadlines(world, 15)


async def test_one_in_quiet_hours_is_not_said_as_without_a_ride(world):
    await put(world, "quiet_hours", {"start": "15:30", "end": "20:00"})
    world.clock.advance(minutes=50)
    await rides(world)
    await came(world, 75)
    await rides(world, False)
    assert await deadlines(world, 180) == []


async def test_one_from_before_the_ride_is_not_said(world):
    world.clock.advance(minutes=125)
    await rides(world)
    await came(world, 30)
    await rides(world, False)
    assert await deadlines(world, 30) == []


async def test_one_you_did_or_moved_on_the_way_is_not_said(world):
    world.asana.add("5", "Book a table (5)", due_on=DAY, due_at="2026-12-12T23:00:00+00:00")
    await world.sync()
    world.clock.advance(minutes=50)
    await rides(world)
    await came(world, 60)
    await complete(world, task_gid="4")
    world.asana.tasks["5"]["due_at"] = "2026-12-13T02:00:00+00:00"   # 8 PM
    await world.tick(minutes=1)
    await world.sync()
    await came(world, 15)
    await rides(world, False)
    assert set(await deadlines(world, 200)) == {"Due at Sat 20:00: Book a table"}
    assert await rows(world, "SELECT * FROM held_deadlines") == []


async def test_a_short_stop_brings_no_nudge(world):
    world.clock.advance(minutes=89)
    for _ in range(3):
        await rides(world)
        assert await came(world, 9) == []
        await rides(world, False)
        assert [text for _, _, text in await came(world, 9) if "crossed off" in text] == []


# ---------- when the phone says it late, wrong or not at all ----------

async def test_a_ride_that_never_ends_is_over_after_4_hours(world):
    await timer(world, 20)
    await rides(world)
    assert await came(world, 239) == []
    assert "Timer: Water. It went off at 3:20 PM." in [text for _, _, text in await came(world, 1)]


async def test_saying_it_again_does_not_start_the_4_hours_anew(world):
    began = world.clock.now
    await timer(world, 20)
    await rides(world)
    await came(world, 180)
    await rides(world, since=began)
    assert len(await came(world, 61)) > 0


async def test_word_that_comes_late(world):
    """No signal on the way: it only hears of the ride once that's over."""
    began = world.clock.now
    await rides(world)
    world.clock.advance(minutes=60)
    await rides(world, False, since=began + timedelta(minutes=30))
    await timer(world, 1)
    assert [text for _, _, text in await came(world, 1)] == ["Timer: Water"]
    assert [minute for minute, _, text in await came(world, 60) if "crossed off" in text] == [29]


async def test_a_time_from_the_future_counts_as_now(world):
    await rides(world, since=world.clock.now + timedelta(days=2))
    await timer(world, 20)
    assert "Timer: Water. It went off at 3:20 PM." in [text for _, _, text in await came(world, 241)]


async def test_a_restart_on_the_way(world):
    await timer(world, 20)
    await rides(world)
    await came(world, 30)
    await world.restart()
    assert await came(world, 30) == []
    await rides(world, False)
    assert [text for _, _, text in await came(world, 1)] == ["Timer: Water. It went off at 3:20 PM."]


@pytest.mark.parametrize("body", [
    {}, {"riding": None, "since": "2026-12-12T21:00:00Z"}, {"riding": "yes", "since": "2026-12-12T21:00:00Z"},
    {"riding": 1, "since": "2026-12-12T21:00:00Z"}, {"riding": True}, {"riding": True, "since": "now"}])
async def test_what_it_does_not_take(world, body):
    r = await world.phone.http.put("/v1/ride", json=body)
    assert r.status_code == 400 and await rows(world, "SELECT * FROM ride") == []


@pytest.mark.parametrize("part", ["watcher", "plugin"])
async def test_only_the_app_can_say_so(world, part):
    await rides(world, status=403, part=part)
    assert await rows(world, "SELECT * FROM ride") == []


async def test_it_keeps_no_record_of_your_trips(world):
    for riding in (True, False, True, False):
        await rides(world, riding)
        world.clock.advance(minutes=20)
    assert await rows(world, "SELECT count(*) FROM ride") == [(1,)]


async def test_what_waited_does_not_say_so_afterwards(world):
    await timer(world, 20)
    await rides(world)
    await came(world, 30)
    await rides(world, False)
    await came(world, 1)
    ((payload, status),) = await rows(world, "SELECT payload, status FROM scheduled_events WHERE kind = 'timer'")
    assert status == "done" and set(payload) == {"id", "label", "set_at"}


async def test_a_timer_that_the_server_missed_later_on_still_says_so(world):
    await rides(world)
    await came(world, 5)
    await rides(world, False)
    await came(world, 5)
    await timer(world, 20)
    world.clock.advance(minutes=30)
    assert [text for _, _, text in await came(world, 1)] == ["(late, server was down) Timer: Water"]
