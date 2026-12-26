"""12:01 AM: finishing what was mostly done and moving the rest to today, against a fake Asana that
drops times, copies repeating tasks and goes down, as the real one can."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from assistant import new_day, scheduler, settings, tasks
from assistant.asana.client import AsanaError
from tests.conftest import TEST_DB
from tests.live import live_world
from tests.test_app_calls import complete
from tests.test_integration import ENV
from tests.test_questions import Phone, rows

CHI = ZoneInfo("America/Chicago")
EVENING = datetime(2026, 12, 13, 5, 0, tzinfo=timezone.utc)   # Saturday 23:00 in Chicago
SAT, SUN = "2026-12-12", "2026-12-13"
RESEARCH = "Subtasks:\n" + "\n".join(f"- [ ] part {n} (30x2)" for n in "abcd")


def add_tasks(asana):
    asana.add("1", "Research (120)", RESEARCH, due_on=SAT)
    asana.add("2", "Gym (60)", due_on=SAT)
    asana.add("3", "Taxes", due_on=SAT)
    asana.add("4", "Tomorrow (5)", due_on=SUN)
    asana.add("5", "Someday (5)")


@pytest.fixture
async def world(conn):
    async with live_world(conn, add_tasks, start=EVENING) as w:
        w.phone = Phone(w)
        await put(w, "new_day", 1)
        async with w.pool.connection() as c:   # Saturday's was done this morning
            await c.execute("INSERT INTO new_days VALUES (%s, now(), now())", (SAT,))
        yield w


async def put(world, key, value):
    async with world.pool.connection() as c:
        await settings.put(c, key, value)


async def pomodoros(world, *parts):
    for part in parts:
        assert (await complete(world, task_gid="1", subtask=part)).json()["status"] == "completed"
    await world.tick(seconds=31)
    world.asana.writes.clear()


async def midnight(world, after=timedelta(minutes=1)):
    """To this long after midnight, in the time zone you live in."""
    local = world.clock.now.astimezone(CHI)
    world.clock.now = (datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), CHI)
                       + after).astimezone(timezone.utc)
    await world.tick(seconds=0)


async def changes(world):
    return await rows(world, "SELECT kind, name, state FROM day_changes ORDER BY from_on, name")


def due(world) -> dict:
    return {g: t["due_on"] for g, t in world.asana.tasks.items() if not t["completed"]}


# ---------- the two examples in the spec, and the edges ----------

async def test_three_of_four_pomodoros_finish_research(world):
    await pomodoros(world, "part a (30x2)", "part a (30)", "part b (30x2)")   # 90 of 120
    await midnight(world)
    assert world.asana.writes[0] == ("1", {"completed": True})
    assert due(world) == {"2": SUN, "3": SUN, "4": SUN, "5": None}
    assert await changes(world) == [("bumped", "Gym (60)", "done"), ("finished", "Research (120)", "done"),
                                    ("bumped", "Taxes", "done")]
    assert await world.asked() == []   # silent


async def test_two_of_them_move_it_to_today_with_60_left(world):
    await pomodoros(world, "part a (30x2)", "part a (30)")
    await midnight(world)
    assert due(world)["1"] == SUN
    research = [t for t in (await world.phone.http.get("/v1/tasks")).json()["tasks"] if t["gid"] == "1"][0]
    assert (research["minutes_done"], research["due_on"], research["first_due_on"]) == (60, SUN, SAT)


@pytest.mark.parametrize("minutes,finished", [(79, False), (80, True)])
async def test_the_bar_is_80_of_120(world, minutes, finished):
    world.asana.tasks["1"]["notes"] = f"Subtasks:\n- [ ] part ({minutes})\n- [ ] rest (50)"
    await world.sync()
    await pomodoros(world, f"part ({minutes})")
    await midnight(world)
    assert world.asana.tasks["1"]["completed"] is finished


async def test_minutes_add_up_over_days(world):
    await pomodoros(world, "part a (30x2)")
    await midnight(world)
    await pomodoros(world, "part a (30)", "part b (30x2)")   # Sunday: 30 + 60
    await midnight(world)
    assert world.asana.tasks["1"]["completed"] is True


async def test_a_task_filed_under_research_counts(world):
    world.asana.add("6", "Grant (90)", "Category: research", due_on=SAT)
    await world.sync()
    await complete(world, task_gid="6")
    await midnight(world)
    assert world.asana.tasks["1"]["completed"] is True


async def test_it_never_finishes_a_task_without_an_estimate_or_from_ticked_boxes(world):
    world.asana.add("6", "Copied (30)", "Subtasks:\n- [x] old tick (30)", due_on=SAT)
    world.asana.add("7", "No estimate", "Subtasks:\n- [ ] part (30)", due_on=SAT)
    await world.sync()
    await complete(world, task_gid="7", subtask="part (30)")
    await midnight(world)
    assert [k for k, _, _ in await changes(world)] == ["bumped"] * 5


async def test_todays_tasks_are_never_finished(world):
    world.asana.tasks["1"]["due_on"] = SUN
    await world.sync()
    await pomodoros(world, "part a (30x2)", "part a (30)", "part b (30x2)")
    await midnight(world)
    assert world.asana.tasks["1"]["completed"] is False


# ---------- when ----------

async def test_it_is_off_until_you_turn_it_on(world):
    await put(world, "new_day", 0)
    await midnight(world, timedelta(hours=9))
    assert world.asana.writes == [] and await rows(world, "SELECT count(*) FROM new_days WHERE day = %s", SUN) == [(0,)]


async def test_at_one_past_midnight_and_not_before(world):
    await midnight(world, timedelta(seconds=59))
    assert world.asana.writes == []
    await world.tick(seconds=1)
    assert len(world.asana.writes) == 3


async def test_once_a_day(world):
    await midnight(world)
    n = len(world.asana.writes)
    world.asana.tasks["2"]["due_on"] = SAT   # you moved it back on purpose
    for _ in range(5):
        await world.tick(hours=2)
        await world.rules()
    await world.restart()
    await world.tick(hours=2)
    assert len(world.asana.writes) == n


async def test_older_tasks_stay_where_they_are(world):
    """One from April, one from the day before yesterday, and one that's mostly done."""
    world.asana.add("6", "Paint the shed (60)", due_on="2026-04-18")
    world.asana.add("7", "Call mom", due_on="2026-12-11")
    world.asana.add("8", "Read (30)", "Subtasks:\n- [ ] chapter (25)", due_on="2026-12-11")
    await world.sync()
    await complete(world, task_gid="8", subtask="chapter (25)")
    for day in (SUN, "2026-12-14", "2026-12-15"):
        await midnight(world)
        assert due(world) == {"1": day, "2": day, "3": day, "4": SUN if day == SUN else day, "5": None,
                              "6": "2026-04-18", "7": "2026-12-11", "8": "2026-12-11"}


@pytest.mark.parametrize("ran, moved", [("2026-12-11", ["2", "7"]), ("2026-12-10", ["2", "7", "8"]), (None, ["2"])])
async def test_the_days_that_the_pc_was_off_count_too(world, ran, moved):
    """From the last day that it ran, and never what's older. Without one, only yesterday."""
    world.asana.tasks.clear()
    for gid, day in (("2", SAT), ("7", "2026-12-11"), ("8", "2026-12-10"), ("9", "2026-12-09")):
        world.asana.add(gid, f"Task {gid}", due_on=day)
    await world.sync()
    async with world.pool.connection() as c:
        await c.execute("DELETE FROM new_days")
        if ran:
            await c.execute("INSERT INTO new_days VALUES (%s, now(), now())", (ran,))
    await midnight(world)
    assert sorted(gid for gid, day in due(world).items() if day == SUN) == moved


async def test_turning_it_on_again_starts_from_yesterday(world):
    """It was off since Thursday, which isn't the same as the PC being off. Turning it on twice changes nothing."""
    world.asana.add("7", "Call mom", due_on="2026-12-11")
    await world.sync()
    async with world.pool.connection() as c:
        await c.execute("UPDATE new_days SET day = '2026-12-10'")
        await new_day.command(c, ["off"], world.clock.now, CHI)
    await midnight(world)
    assert world.asana.writes == []
    async with world.pool.connection() as c:
        shown = await new_day.command(c, [], world.clock.now, CHI)
        await new_day.command(c, ["on"], world.clock.now, CHI)
        assert await new_day.command(c, [], world.clock.now, CHI) == shown.replace(
            "It's off. If it were on, today it would:", "It's on.")
        await new_day.command(c, ["on"], world.clock.now + timedelta(days=3), CHI)
    await world.tick(seconds=30)
    assert due(world) == {"1": SUN, "2": SUN, "3": SUN, "4": SUN, "5": None, "7": "2026-12-11"}
    assert "Call mom" not in shown and shown.count("move") == 3


async def test_after_three_days_off_everything_goes_straight_to_today(world):
    world.clock.now += timedelta(days=3, hours=11)   # Wednesday morning
    await asyncio.gather(world.tick(seconds=0), world.rules(), world.tick(seconds=30))   # everything starts at once
    assert due(world) == {"1": "2026-12-16", "2": "2026-12-16", "3": "2026-12-16", "4": "2026-12-16", "5": None}
    assert len(world.asana.writes) == 4
    (brief,) = await world.asked("brief")
    assert brief == "Good morning. 4 tasks today."   # none late: they were moved before it was sent


@pytest.mark.parametrize("evening,day", [("2026-03-08T05:00:00+00:00", "2026-03-08"), ("2026-11-01T04:00:00+00:00", "2026-11-01")])
async def test_the_nights_the_clocks_change(world, evening, day):
    world.clock.now = datetime.fromisoformat(evening)
    before = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    world.asana.tasks["2"].update(due_on=before, due_at=f"{before}T15:00:00+00:00")   # 9 AM, or 10 AM in summer time
    hour = datetime.fromisoformat(f"{before}T15:00:00+00:00").astimezone(CHI).hour
    await world.sync()
    await midnight(world)
    assert world.asana.tasks["2"]["due_on"] == day
    assert datetime.fromisoformat(world.asana.tasks["2"]["due_at"]).astimezone(CHI).hour == hour


async def test_crossed_off_at_1159_is_done_not_moved(world):
    world.clock.now = datetime(2026, 12, 13, 5, 59, 45, tzinfo=timezone.utc)
    await complete(world, task_gid="2")
    await midnight(world, timedelta(seconds=5))
    world.asana.status = 503   # and Asana hasn't heard of it
    await world.tick(seconds=60)
    world.asana.status = 200
    await world.tick(minutes=11)
    assert "Gym (60)" not in [name for _, name, _ in await changes(world)]
    assert world.asana.tasks["2"]["completed"] is True and world.asana.tasks["2"]["due_on"] == SAT


async def test_turning_it_on_in_the_afternoon_does_todays_at_once(world):
    async with world.pool.connection() as c:
        await c.execute("DELETE FROM new_days")
    world.asana.tasks["3"]["due_on"] = "2026-12-11"
    await world.tick(seconds=30)
    assert world.asana.writes == [("3", {"due_on": SAT})]


# ---------- what stays where it is ----------

async def test_bump_no(world):
    world.asana.tasks["2"]["notes"] = "Bump: no"
    await world.sync()
    await midnight(world)
    assert due(world)["2"] == SAT and due(world)["3"] == SUN


async def test_a_task_due_at_a_time_keeps_it(world):
    world.asana.tasks["2"].update(due_at="2026-12-12T23:30:00.000Z")   # 5:30 PM
    await world.sync()
    await midnight(world)
    assert ("2", {"due_at": "2026-12-13T23:30:00+00:00"}) in world.asana.writes
    assert await rows(world, "SELECT due_on::text, due_at FROM tasks WHERE external_id = '2'") == [
        (SUN, datetime(2026, 12, 13, 23, 30, tzinfo=timezone.utc))]


async def test_more_than_ten_waits_for_you(world):
    for n in range(10, 19):
        world.asana.add(str(n), f"Chore {n} (5)", due_on=SAT)
    await world.sync()
    await midnight(world)
    assert world.asana.writes == []
    assert await rows(world, "SELECT too_many FROM new_days WHERE day = %s", SUN) == [(True,)]
    await world.tick(minutes=11)
    assert world.asana.writes == []   # and it doesn't try again by itself


@pytest.mark.parametrize("theirs,moved", [("2", ["1", "3"]), ("1", ["2", "3"])])
async def test_other_peoples_tasks_are_left_alone(conn, monkeypatch, theirs, moved):
    """ASANA_PROJECT_GIDS copies whole projects, with everyone's tasks. Research, which was mostly done,
    is theirs in the second."""
    async with live_world(conn, add_tasks, start=EVENING, env={**ENV, "ASANA_PROJECT_GIDS": "5"}) as w:
        await put(w, "new_day", 1)
        w.phone, page = Phone(w), w.asana._page
        monkeypatch.setattr(w.asana, "_page", lambda params: page(params) if "assignee" not in params else {
            "data": [t for t in page(params)["data"] if t["gid"] != theirs], "next_page": None})
        if theirs == "1":
            await pomodoros(w, "part a (30x2)", "part a (30)", "part b (30x2)")
        await midnight(w)
        assert [gid for gid, _ in w.asana.writes] == moved


# ---------- when things go wrong ----------

async def test_asana_down_then_back(world):
    world.asana.status = 503
    await midnight(world)
    for _ in range(4):
        await world.tick(minutes=5)
    before = len(world.asana.requests)
    await world.tick(minutes=1)
    assert len(world.asana.requests) == before   # every 10 minutes, not every 30 seconds
    world.asana.status = 200
    await world.tick(minutes=10)
    assert len(world.asana.writes) == 3


async def test_asana_goes_down_right_after_finishing(world, monkeypatch):
    """Nothing is moved until the next copies of what it finished have been seen."""
    await pomodoros(world, "part a (30x2)", "part a (30)", "part b (30x2)")
    complete_task = world.parts.asana.complete_task

    async def last_words(gid):
        await complete_task(gid)
        world.asana.status = 503
    monkeypatch.setattr(world.parts.asana, "complete_task", last_words)
    await midnight(world)
    assert world.asana.writes == [("1", {"completed": True})]
    world.asana.status = 200
    await world.tick(minutes=10)
    assert sorted(gid for gid, _ in world.asana.writes) == ["1", "2", "3"]


async def test_asana_goes_down_halfway(world, monkeypatch):
    """After the first change. It carries on from there, and nothing is changed twice."""
    client, put_task, calls = world.parts.asana, world.parts.asana._put, []

    async def flaky(gid, data):
        calls.append(gid)
        if len(calls) == 2:
            raise AsanaError("network error: ReadTimeout", transient=True)
        await put_task(gid, data)
    await pomodoros(world, "part a (30x2)", "part a (30)", "part b (30x2)")
    monkeypatch.setattr(client, "_put", flaky)
    await midnight(world)
    assert len(world.asana.writes) == 1
    await world.tick(minutes=10)
    assert sorted(gid for gid, _ in world.asana.writes) == ["1", "2", "3"]


async def test_tasks_that_turn_up_during_an_outage_do_not_move_along(world, monkeypatch):
    """It went down after the first of two. By the time it's back, 30 more late tasks are there."""
    put_task = world.parts.asana._put

    async def goes_down(gid, data):
        await put_task(gid, data)
        world.asana.status = 503
    monkeypatch.setattr(world.parts.asana, "_put", goes_down)
    await midnight(world)
    monkeypatch.setattr(world.parts.asana, "_put", put_task)
    first = len(world.asana.writes)
    for n in range(30):
        world.asana.add(f"9{n}", f"Turned up {n}", due_on=SAT)
    world.asana.status = 200
    await world.tick(minutes=10)
    assert first == 1 and sorted(gid for gid, _ in world.asana.writes) == ["1", "2", "3"]


async def test_what_it_just_finished_is_not_moved_too(world, monkeypatch):
    """Asana's list still shows it as open right after."""
    await pomodoros(world, "part a (30x2)", "part a (30)", "part b (30x2)")
    page = world.asana._page

    def old_page(params):
        found = page({k: v for k, v in params.items() if k != "completed_since"})
        return {**found, "data": [{**t, "completed": False, "completed_at": None} for t in found["data"]]}
    monkeypatch.setattr(world.asana, "_page", old_page)
    await midnight(world)
    assert [w for w in world.asana.writes if w[0] == "1"] == [("1", {"completed": True})]
    assert sorted(gid for gid, _ in world.asana.writes) == ["1", "2", "3"]


async def test_a_crash_between_asanas_answer_and_ours_being_saved(world, monkeypatch):
    real = tasks.moved

    async def crash(*args):
        raise RuntimeError("power cut")
    monkeypatch.setattr(tasks, "moved", crash)
    await midnight(world)
    assert len(world.asana.writes) == 1 and {s for _, _, s in await changes(world)} == {"planned"}
    assert await world.asked("notice") == ["Unexpected error in the start of the day: RuntimeError. Details are in docker compose logs."]
    monkeypatch.setattr(tasks, "moved", real)
    await world.tick(seconds=30)
    assert len(world.asana.writes) == 3 and {s for _, _, s in await changes(world)} == {"done"}


async def test_a_bug_here_does_not_hold_up_your_timers(world, monkeypatch):
    async def broken(now):
        raise RuntimeError("bug")
    monkeypatch.setattr(world.parts.service.new_day, "run", broken)
    async with world.pool.connection() as c:
        await scheduler.schedule(c, "timer", world.clock.now + timedelta(minutes=20), {"label": "water the plants"})
    await world.tick(minutes=20)
    assert await world.asked("timer") == ["Timer: water the plants"]


async def test_asana_refuses_one_and_the_rest_go_on(world, monkeypatch):
    put_task = world.parts.asana._put

    async def refuse(gid, data):
        if gid == "3":
            raise AsanaError("Forbidden", status=403)
        await put_task(gid, data)
    monkeypatch.setattr(world.parts.asana, "_put", refuse)
    await midnight(world)
    assert await changes(world) == [("bumped", "Gym (60)", "done"), ("bumped", "Research (120)", "done"),
                                    ("bumped", "Taxes", "skipped")]


async def test_you_got_to_it_first(world, monkeypatch):
    """Moved by you after the plan was made: yours stays."""
    service = world.parts.service.new_day
    carry_out = service._carry_out

    async def later(day, kind, now):
        if kind == "bumped":
            world.asana.tasks["2"]["due_on"] = "2026-12-20"
            async with world.pool.connection() as c:
                await c.execute("UPDATE tasks SET due_on = '2026-12-20' WHERE external_id = '2'")
        await carry_out(day, kind, now)
    monkeypatch.setattr(service, "_carry_out", later)
    await midnight(world)
    assert due(world)["2"] == "2026-12-20" and ("bumped", "Gym (60)", "skipped") in await changes(world)


async def test_asana_turned_off(conn):
    async with live_world(conn, lambda asana: None, env={**ENV, "ASANA_ENABLED": "false"}) as w:
        await put(w, "new_day", 1)
        await w.tick(hours=24)
        assert w.asana.requests == []


# ---------- repeating tasks ----------

async def test_a_repeating_task_whose_next_copy_still_has_the_old_ticks(world):
    """Finished on Sunday, its Sunday copy counts from nothing, though Asana copied Saturday's ticks along."""
    world.asana.add("8", "Practice (30)", "Subtasks:\n- [ ] scales (20)\n- [ ] piece (10)", due_on=SAT, repeats_daily=True)
    await world.sync()
    await complete(world, task_gid="8", subtask="scales (20)")
    await world.tick(seconds=31)
    await midnight(world)
    assert world.asana.tasks["8"]["completed"] is True
    copy = world.asana.tasks["80"]
    assert (copy["due_on"], copy["completed"], "- [x] scales" in copy["notes"]) == (SUN, False, True)
    await midnight(world)
    assert copy["completed"] is False and copy["due_on"] == "2026-12-14"


async def test_a_next_copy_that_is_late_too_moves_to_today(world):
    """The PC was off since Thursday, so the copy that Asana makes for Friday is late as well."""
    async with world.pool.connection() as c:
        await c.execute("UPDATE new_days SET day = '2026-12-10'")
    world.asana.add("8", "Practice (30)", "Subtasks:\n- [ ] scales (20)", due_on="2026-12-10", repeats_daily=True)
    await world.sync()
    await complete(world, task_gid="8", subtask="scales (20)")
    await world.tick(seconds=31)
    await midnight(world)
    assert due(world)["80"] == SUN


# ---------- undo ----------

async def undo(world, name):
    ((id,),) = await rows(world, "SELECT id FROM day_changes WHERE name = %s ORDER BY day DESC LIMIT 1", name)
    return await world.parts.service.new_day.undo(id, world.clock.now)


async def test_undoing_a_bump(world):
    world.asana.tasks["2"].update(due_at="2026-12-12T23:30:00.000Z")
    await world.sync()
    await midnight(world)
    assert await undo(world, "Gym (60)") is None and await undo(world, "Taxes") is None
    assert world.asana.tasks["2"]["due_at"] == "2026-12-12T23:30:00+00:00" and due(world)["3"] == SAT
    n = len(world.asana.writes)
    await undo(world, "Taxes")   # twice
    assert len(world.asana.writes) == n
    await midnight(world)   # it stays where you put it back
    assert due(world)["3"] == SAT and due(world)["2"] == SAT
    assert await rows(world, "SELECT first_due_on FROM tasks WHERE external_id IN ('2', '3')") == [(None,), (None,)]


async def test_undoing_a_bump_after_you_planned_it_again(world):
    await midnight(world)
    await world.http["plugin"].put("/asana/tasks/3", json={"data": {"due_on": "2026-12-25"}})
    n = len(world.asana.writes)
    assert await undo(world, "Taxes") == "Taxes has another date by now, so it stays there."
    assert due(world)["3"] == "2026-12-25" and len(world.asana.writes) == n
    assert await undo(world, "Taxes") is None


async def test_undoing_a_finish_is_for_good(world):
    await pomodoros(world, "part a (30x2)", "part a (30)", "part b (30x2)")
    await midnight(world)
    assert await undo(world, "Research (120)") is None
    assert world.asana.tasks["1"]["completed"] is False
    await midnight(world)
    assert world.asana.tasks["1"]["completed"] is False and due(world)["1"] == "2026-12-14"


async def test_undoing_a_finished_repeating_task_says_so(world):
    world.asana.add("8", "Practice (30)", "Subtasks:\n- [ ] scales (20)", due_on=SAT, repeats_daily=True)
    await world.sync()
    await complete(world, task_gid="8", subtask="scales (20)")
    await world.tick(seconds=31)
    await midnight(world)
    assert await undo(world, "Practice (30)") == (
        "Asana has already made the next Practice (30). That copy is yours to delete.")
    assert "80" in due(world)   # left to you


# ---------- late since ----------

async def test_moving_it_yourself(world):
    """A task you bump in Obsidian on its day is late from then. One you plan again beforehand isn't."""
    plugin = world.http["plugin"]
    for gid, to in (("2", SUN), ("4", "2026-12-20")):
        assert (await plugin.put(f"/asana/tasks/{gid}", json={"data": {"due_on": to}})).status_code == 200
    first = "SELECT external_id, first_due_on::text FROM tasks WHERE external_id IN ('2', '4') ORDER BY external_id"
    assert await rows(world, first) == [("2", SAT), ("4", None)]
    await world.sync()
    assert await rows(world, first) == [("2", SAT), ("4", None)]
    await plugin.put("/asana/tasks/2", json={"data": {"due_on": SAT}})
    assert await rows(world, first) == [("2", None), ("4", None)]


# ---------- the command ----------

async def test_the_command_shows_what_it_would_do_and_changes_nothing(world):
    await put(world, "new_day", 0)
    await pomodoros(world, "part a (30x2)", "part a (30)", "part b (30x2)")
    now = world.clock.now + timedelta(hours=2)
    async with world.pool.connection() as c:
        assert (await new_day.command(c, [], now, CHI)).splitlines() == [
            "It's off. If it were on, today it would:", "  finish Research (120): 90 of 120 minutes done",
            f"  move Gym (60) from {SAT} to {SUN}", f"  move Taxes from {SAT} to {SUN}"]
        await settings.put(c, "bump_without_asking", 1)
        assert "ask before moving" in await new_day.command(c, [], now, CHI)
        assert "change nothing" in await new_day.command(c, [], now - timedelta(days=9), CHI)
        assert (await new_day.command(c, ["on"], now, CHI)).startswith("On.") and await settings.number(c, "new_day") == 1
        assert (await new_day.command(c, ["off"], now, CHI)).startswith("Off.") and await settings.number(c, "new_day") == 0
        assert "new_day on" in await new_day.command(c, ["maybe"], now, CHI)
    assert world.asana.writes == []


async def test_the_command_runs(conn, monkeypatch, capsys):
    for key, value in {**ENV, "DATABASE_URL": TEST_DB}.items():
        monkeypatch.setenv(key, value)
    await new_day.main([])
    assert "It's off" in capsys.readouterr().out
