import random
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from assistant import pick, settings
from tests.helpers import add_task, sub

CHI = ZoneInfo("America/Chicago")
NOW = datetime(2026, 12, 12, 20, 0, tzinfo=timezone.utc)  # Sat 14:00 Chicago
DAY = date(2026, 12, 12)


def labels(units):
    return sorted(u.label for u in units)


async def test_pickable_rules_match_plugin(conn):
    await add_task(conn, "Quick (5)")
    await add_task(conn, "Long (60)")
    await add_task(conn, "Meds", projects=["Static Day"])
    await add_task(conn, "Pinned (5)", projects=["static day"])
    await add_task(conn, "No estimate")
    await add_task(conn, "Blocked (5)", blocked=True)
    await add_task(conn, "Tidying (60)", subtasks=[sub("switch (5)", 5), sub("fold (10)", 10, blocked=True),
                                                   sub("wash (5)", 5, done=True)])
    await add_task(conn, "Research (t 100)")
    await add_task(conn, "Clean (15)", pick_options=["kitchen"])
    units, ahead = await pick.candidates(conn, NOW, CHI)
    assert not ahead
    assert labels(units) == sorted([
        "Quick (5)", "Long (60)", "Tidying (60) › switch (5)", "Research (t 100): one 30-minute chunk",
        "Clean (15) → kitchen",
    ])
    w = {u.label: u.weight for u in units}
    assert w["Quick (5)"] == 12 and w["Long (60)"] == 1
    assert w["Research (t 100): one 30-minute chunk"] == 12


async def test_open_subtasks_replace_their_task(conn):
    """The plugin's own examples (its tests/pick.test.ts), so both pick from the same list."""
    await add_task(conn, "Tidying (60)", subtasks=[sub("put away (10)", 10), sub("switch (5)", 5), sub("find socks")])
    await add_task(conn, "Garage (60)", subtasks=[sub("find boxes")])              # nothing in it can be picked
    await add_task(conn, "Packed (20)", subtasks=[sub("tape (5)", 5, done=True)])  # all ticked: the task itself
    await add_task(conn, "Research (120)", subtasks=[sub("study (30x2)", 30, repeats=2), sub("read (30)", 30)])
    units, _ = await pick.candidates(conn, NOW, CHI)
    assert {u.label: (u.weight, u.minutes) for u in units} == {
        "Tidying (60) › put away (10)": (6, 10), "Tidying (60) › switch (5)": (12, 5),
        "Packed (20)": (3, 20),
        "Research (120) › study (30x2)": (4, 30),   # twice the chance of read (30), as it's there twice
        "Research (120) › read (30)": (2, 30),
    }


async def test_weighting_favours_short_tasks(conn):
    await add_task(conn, "Five (5)")
    await add_task(conn, "Sixty (60)")
    units, _ = await pick.candidates(conn, NOW, CHI)
    rng = random.Random(1)
    counts = Counter(pick.choose(units, rng).label for _ in range(13000))
    assert 10 < counts["Five (5)"] / counts["Sixty (60)"] < 14  # expected 12:1
    assert pick.choose([], rng) is None


async def test_responses_exclude_tasks(conn):
    tid = await add_task(conn, "A (5)", gid="1")
    await add_task(conn, "B (5)", gid="2")
    await add_task(conn, "C (5)", gid="3")
    await add_task(conn, "D (5)", gid="4")
    q = ("INSERT INTO suggestions (rule, subject_key, response, responded_at, snooze_until)"
         " VALUES ('r4', %s, %s, %s, %s)")
    await conn.execute(q, ("asana:1:2026-12-12", "done", NOW, None))
    await conn.execute(q, ("asana:2:2026-12-12", "snoozed", NOW, NOW + timedelta(hours=1)))
    await conn.execute(q, ("asana:3:2026-12-12", "rerolled", NOW, None))
    units, _ = await pick.candidates(conn, NOW, CHI)
    assert labels(units) == ["D (5)"]
    # snooze over -> back
    units, _ = await pick.candidates(conn, NOW + timedelta(hours=2), CHI)
    assert labels(units) == ["B (5)", "D (5)"]


async def test_getting_ahead_respects_early_and_gap(conn):
    await add_task(conn, "Today blocked (5)", blocked=True)
    await add_task(conn, "Vacuum (20)", due="2026-12-15")
    await add_task(conn, "Trash (5)", due="2026-12-14", early_ok=False)
    await add_task(conn, "Mow (30)", due="2026-12-16", gap_days=3)
    await add_task(conn, "Mow (30)", due="2026-12-10", gid="old", completed_at=NOW - timedelta(days=1))
    await add_task(conn, "Far off (5)", due="2026-12-25")
    units, ahead = await pick.candidates(conn, NOW, CHI)
    assert ahead and labels(units) == ["Vacuum (20)"]
    # Once the gap has passed, Mow is allowed.
    await conn.execute("UPDATE tasks SET completed_at = %s WHERE external_id = 'old'", (NOW - timedelta(days=4),))
    units, _ = await pick.candidates(conn, NOW, CHI)
    assert labels(units) == ["Mow (30)", "Vacuum (20)"]


async def test_nothing_at_all(conn):
    assert await pick.candidates(conn, NOW, CHI) == ([], False)


# ---------- chores that run by themselves ----------

def odds(units, explore=0.0):
    return {u.label: round(c, 4) for u, c in pick.chances(units, explore)}


async def test_self_running_chores_come_before_the_gym(conn):
    await add_task(conn, "Gym (5)")          # very likely by its weight alone
    await add_task(conn, "Laundry (60)")
    await add_task(conn, "Do the DISHES (30)")
    units, _ = await pick.candidates(conn, NOW, CHI)
    assert odds(units) == {"Gym (5)": 0, "Laundry (60)": 0.3333, "Do the DISHES (30)": 0.6667}
    rng = random.Random(1)
    assert "Gym (5)" not in {pick.choose(units, rng).label for _ in range(500)}
    # Trying something else on purpose gives the rest a share, by weight among themselves.
    assert odds(units, 0.1) == {"Gym (5)": 0.1, "Laundry (60)": 0.3, "Do the DISHES (30)": 0.6}


@pytest.mark.parametrize("name", ["Wash (30)", "Wash the bed sheets (10)", "wash CLOTHES (10)", "Do laundry (5)", "Do the wash (10)",
                                  "Wash whites (10)"])
async def test_what_counts_as_laundry(conn, name):
    await add_task(conn, name)
    units, _ = await pick.candidates(conn, NOW, CHI)
    assert units[0].self_running
    await conn.execute("INSERT INTO workflows (kind, state) VALUES ('laundry', 'washing')")
    assert (await pick.candidates(conn, NOW, CHI))[0] == []


async def test_only_whole_words_count(conn):
    for name in ("Dishwashers research (5)", "Washington trip (5)", "Relaundrying (5)", "Wash car (30)",
                 "Do the car wash (30)", "Donate clothes (15)"):
        await add_task(conn, name)
    units, _ = await pick.candidates(conn, NOW, CHI)
    assert len(units) == 6 and not any(u.self_running for u in units)


async def test_a_running_chore_makes_way_for_something_that_needs_you(conn):
    await add_task(conn, "Laundry (60)")
    await add_task(conn, "Dishwasher (5)")
    await add_task(conn, "Gym (60)")
    await conn.execute("INSERT INTO workflows (kind, state) VALUES ('laundry', 'washing')")
    await conn.execute("INSERT INTO running_machines VALUES ('dishwasher', %s, %s)", (NOW, NOW + timedelta(hours=1)))
    units, _ = await pick.candidates(conn, NOW, CHI)
    assert labels(units) == ["Gym (60)"]
    await conn.execute("UPDATE workflows SET closed_at = now()")
    units, _ = await pick.candidates(conn, NOW + timedelta(hours=1), CHI)
    assert labels(units) == ["Dishwasher (5)", "Gym (60)", "Laundry (60)"]


STEPS = ["Laundry (60)", "Switch laundry (5)", "Hang the laundry (10)", "Fold laundry (20)", "Put away laundry (10)"]


@pytest.mark.parametrize("state,offered", [
    (None, {"Laundry (60)"}),   # no load started: nothing to switch or fold
    ("washing", set()), ("drying", set()),
    ("wash_done", {"Switch laundry (5)", "Hang the laundry (10)"}),
    ("dry_done", {"Fold laundry (20)", "Put away laundry (10)"}),
    ("put_away_due", {"Fold laundry (20)", "Put away laundry (10)"}),
])
async def test_a_laundry_step_waits_for_its_load(conn, state, offered):
    for name in STEPS:
        await add_task(conn, name)
    await add_task(conn, "Gym (60)")
    await add_task(conn, "Clothes (40)", subtasks=[sub("laundry: switch (5)", 5), sub("laundry: fold (15)", 15)])
    if state:
        await conn.execute("INSERT INTO workflows (kind, state) VALUES ('laundry', %s)", (state,))
    units, _ = await pick.candidates(conn, NOW, CHI)
    clothes = {"wash_done": {"Clothes (40) › laundry: switch (5)"}, "dry_done": {"Clothes (40) › laundry: fold (15)"},
               "put_away_due": {"Clothes (40) › laundry: fold (15)"}}.get(state, set())
    assert set(labels(units)) == offered | clothes | {"Gym (60)"}
    # Starting a machine comes first. Folding is a chore like any other.
    first = {u.label for u in pick.first_choice(units) if u.self_running}
    assert first == ({"Laundry (60)"} if state is None else
                     {"Switch laundry (5)", "Clothes (40) › laundry: switch (5)"} if state == "wash_done" else set())


async def test_subtasks_of_one_laundry_task(conn):
    await add_task(conn, "Laundry (35)", subtasks=[sub("wash (10)", 10), sub("switch (5)", 5), sub("fold (20)", 20)])
    async def offered():
        return [u.name for u in (await pick.candidates(conn, NOW, CHI))[0]]
    assert await offered() == ["wash"]
    await conn.execute("INSERT INTO workflows (kind, state) VALUES ('laundry', 'wash_done')")
    assert await offered() == ["switch"]
    await conn.execute("UPDATE workflows SET state = 'dry_done'")
    assert await offered() == ["fold"]


async def test_the_dishwasher(conn):
    for name in ("Wash dishes (15)", "Load the dishwasher (5)", "Unload dishwasher (5)", "Gym (60)"):
        await add_task(conn, name)
    units, _ = await pick.candidates(conn, NOW, CHI)
    assert {u.label for u in units if u.self_running} == {"Wash dishes (15)", "Load the dishwasher (5)"} and len(units) == 4
    # A load of laundry has nothing to do with the dishes.
    await conn.execute("INSERT INTO workflows (kind, state) VALUES ('laundry', 'washing')")
    assert len((await pick.candidates(conn, NOW, CHI))[0]) == 4
    await conn.execute("INSERT INTO running_machines VALUES ('dishwasher', %s, %s)", (NOW, NOW + timedelta(hours=2)))
    assert labels((await pick.candidates(conn, NOW, CHI))[0]) == ["Gym (60)"]


async def test_a_chore_you_marked_counts_by_its_exact_name(conn):
    await conn.execute("INSERT INTO self_running VALUES ('charge the vacuum', true, 'vacuum')")
    await add_task(conn, "Charge the  Vacuum (5)")
    await add_task(conn, "Charge the vacuum bag supplier (5)")
    await add_task(conn, "House (60)", subtasks=[sub("charge the vacuum (10)", 10), sub("mop (10)", 10)])
    units, _ = await pick.candidates(conn, NOW, CHI)
    assert {u.label for u in units if u.self_running} == {"Charge the  Vacuum (5)", "House (60) › charge the vacuum (10)"}


async def test_nothing_that_runs_by_itself_means_every_task_by_weight(conn):
    await add_task(conn, "Five (5)")
    await add_task(conn, "Sixty (60)")
    units, _ = await pick.candidates(conn, NOW, CHI)
    assert odds(units, 0.5) == {"Five (5)": 0.9231, "Sixty (60)": 0.0769}   # nothing else to explore


async def test_units_say_exactly_what_to_complete(conn):
    await add_task(conn, "Research (120)", subtasks=[sub("Study (30x2)", 30, repeats=2)])
    await add_task(conn, "Write (t 70)")
    await add_task(conn, "Mow back (20)")
    units, _ = await pick.candidates(conn, NOW, CHI)
    assert {(u.name, u.minutes, u.subtask, u.block_minutes) for u in units} == {
        ("Study", 30, "Study (30x2)", None), ("Write", 30, None, 30), ("Mow back", 20, None, None)}


async def test_a_task_with_others_filed_under_it_is_not_picked(conn):
    """The plugin's example: paper and email are under research, so Research itself isn't something to do."""
    await add_task(conn, "Research (t 100)")
    await add_task(conn, "paper (60)", category="research", subtasks=[sub("outline (10)", 10)])
    await add_task(conn, "email prof (15)", category="research")
    units, _ = await pick.candidates(conn, NOW, CHI)
    assert labels(units) == ["email prof (15)", "paper (60) › outline (10)"]


async def test_filed_tasks_that_cannot_be_done_do_not_hide_their_parent(conn):
    await add_task(conn, "Research (60)")
    await add_task(conn, "someday", category="research")                     # no estimate
    await add_task(conn, "waiting (5)", category="research", blocked=True)
    await add_task(conn, "next week (5)", category="research", due="2026-12-20")
    units, _ = await pick.candidates(conn, NOW, CHI)
    assert labels(units) == ["Research (60)"]
    # Its own category doesn't make it its own child, and two Researches are both real tasks.
    await add_task(conn, "research (30)", category="research")
    await add_task(conn, "paper (5)", category="research")
    units, _ = await pick.candidates(conn, NOW, CHI)
    assert labels(units) == ["Research (60)", "paper (5)", "research (30)"]


async def test_late_tasks_count_while_nothing_moves_them(conn):
    await add_task(conn, "Dust (10)", due="2026-12-09")
    await add_task(conn, "Gym (60)")
    assert labels((await pick.candidates(conn, NOW, CHI))[0]) == ["Dust (10)", "Gym (60)"]
    await settings.put(conn, "new_day", 1)
    assert labels((await pick.candidates(conn, NOW, CHI))[0]) == ["Gym (60)"]


async def test_not_today_for_a_late_task_lasts_a_day(conn):
    task = await add_task(conn, "Dust (10)", due="2026-12-09", gid="9")
    (unit,), _ = await pick.candidates(conn, NOW, CHI)
    await conn.execute("INSERT INTO suggestions (rule, subject_key, sent_at, text, task_id, response, responded_at)"
                       " VALUES ('nudge', %s, %s, '', %s, 'dismissed', %s)", (unit.subject_key, NOW, task, NOW))
    assert await pick.candidates(conn, NOW, CHI) == ([], False)
    assert labels((await pick.candidates(conn, NOW + timedelta(days=1), CHI))[0]) == ["Dust (10)"]
