import random
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from assistant import pick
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
    await add_task(conn, "Laundry (60)", subtasks=[sub("switch (5)", 5), sub("fold (10)", 10, blocked=True),
                                                   sub("wash (5)", 5, done=True)])
    await add_task(conn, "Research (t 100)")
    await add_task(conn, "Clean (15)", pick_options=["kitchen"])
    units, ahead = await pick.candidates(conn, NOW, CHI)
    assert not ahead
    assert labels(units) == sorted([
        "Quick (5)", "Long (60)", "Laundry (60) › switch (5)", "Research (t 100): one 30-minute chunk",
        "Clean (15) → kitchen",
    ])
    w = {u.label: u.weight for u in units}
    assert w["Quick (5)"] == 12 and w["Long (60)"] == 1
    assert w["Research (t 100): one 30-minute chunk"] == 12


async def test_open_subtasks_replace_their_task(conn):
    """The plugin's own examples (its tests/pick.test.ts), so both pick from the same list."""
    await add_task(conn, "Laundry (60)", subtasks=[sub("put away (10)", 10), sub("switch (5)", 5), sub("find socks")])
    await add_task(conn, "Garage (60)", subtasks=[sub("find boxes")])              # nothing in it can be picked
    await add_task(conn, "Packed (20)", subtasks=[sub("tape (5)", 5, done=True)])  # all ticked: the task itself
    await add_task(conn, "Research (120)", subtasks=[sub("study (30x2)", 30, repeats=2), sub("read (30)", 30)])
    units, _ = await pick.candidates(conn, NOW, CHI)
    assert {u.label: (u.weight, u.minutes) for u in units} == {
        "Laundry (60) › put away (10)": (6, 10), "Laundry (60) › switch (5)": (12, 5),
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
