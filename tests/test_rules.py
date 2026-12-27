import random
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from assistant import rules, scheduler, settings
from assistant.bandit.shadow import Bandit
from assistant.questions import Asker
from tests.fakes import asked
from tests.helpers import add_task, sub

CHI = ZoneInfo("America/Chicago")
ASKER = Asker(None)


def at(h, m=0, day=12):
    return datetime(2026, 12, day, h, m, tzinfo=CHI).astimezone(timezone.utc)


async def run(conn, now):
    """What the rules sent, if anything."""
    chosen = await rules.run_once(conn, ASKER, now, CHI)
    return chosen and chosen.rule


async def respond(conn, response, until=None):
    """As an answer in the app does (questions._respond)."""
    await conn.execute("UPDATE suggestions SET response = %s, snooze_until = %s", (response, until))


@pytest.fixture(autouse=True)
async def early_mornings(conn):
    """Quiet hours end at 05:00, so the morning brief (05:00-09:00) stays out of the way."""
    await settings.put(conn, "quiet_hours", {"start": "22:30", "end": "05:00"})


# ----- rules -----

async def test_r1_timed_windows(conn):
    due = at(15)
    await add_task(conn, "Essay (60)", due="2026-12-12", due_at=due)
    for now, window, critical in [(at(15, day=11), "r1:24h", False), (at(12, 30), "r1:3h", True),
                                  (at(14, 30), "r1:1h", True)]:
        (c,) = await rules.r1_deadlines(conn, now, CHI)
        assert (c.rule, c.critical) == (window, critical)
        assert c.text == "Due at Sat 15:00: Essay (60)"
    assert await rules.r1_deadlines(conn, at(15, 1), CHI) == []
    assert await rules.r1_deadlines(conn, at(10, day=11), CHI) == []


async def test_the_evening_is_one_reminder_for_everything_left(conn):
    """None for each task, whatever the time."""
    await add_task(conn, "Gym (60)")
    await add_task(conn, "Litter (5)")
    await add_task(conn, "Research (120)", subtasks=[sub("read", 30)])
    await add_task(conn, "Tomorrow (5)", due="2026-12-13")
    await add_task(conn, "Yesterday (5)", due="2026-12-11")
    sent = []
    for minutes in range(0, 17 * 60, 5):
        await run(conn, at(9) + timedelta(minutes=minutes))
    cur = await conn.execute("SELECT kind, text, created_at, expires_at FROM questions")
    sent = [tuple(r.values()) for r in await cur.fetchall()]
    assert sent == [("brief", "3 tasks are left today (185 minutes).", at(18), at(0, day=13))]
    cur = await conn.execute("SELECT count(*) AS n FROM question_tasks")
    assert (await cur.fetchone())["n"] == 3


@pytest.mark.parametrize("task, text", [
    ([("Gym (60)", {})], "1 task is left today (60 minutes)."),
    ([("Call mom", {})], "1 task is left today. 1 has no estimate."),
    ([("Gym (60)", {}), ("Call mom", {}), ("Bills", {})], "3 tasks are left today (60 minutes). 2 have no estimate."),
    ([("Take meds", {"projects": ["Static Day"]}), ("Stretch (10)", {"projects": ["Static Day"]})],
     "2 tasks are left today (10 minutes)."),   # those need no estimate
    ([("Garage", {"subtasks": [sub("sweep", 10), sub("sort", 20, repeats=2)]})], "1 task is left today (50 minutes)."),
    ([("Gym (60)", {}), ("Taxes (30)", {"blocked": True})], "1 task is left today (60 minutes)."),
    ([("Taxes (30)", {"blocked": True})], None),
    ([("Gym (60)", {"completed_at": at(12)})], None),
    ([], None),
])
async def test_what_the_evening_says(conn, task, text):
    for name, more in task:
        await add_task(conn, name, **more)
    assert await rules.r2_evening(conn, at(17, 59), CHI) == []
    assert [c.text for c in await rules.r2_evening(conn, at(18), CHI)] == ([text] if text else [])


async def test_the_evening_waits_for_rest_but_not_for_the_45_minutes(conn):
    await conn.execute("INSERT INTO suggestions (rule, subject_key, sent_at) VALUES ('r1:24h', 'a', %s)", (at(19, 50),))
    await settings.put(conn, "rest_until", at(20).isoformat())
    await add_task(conn, "Gym (60)")
    assert await run(conn, at(18)) is None and await run(conn, at(20)) == "r2" and await run(conn, at(21)) is None


async def test_no_evening_reminder_at_night(conn):
    """The PC was off until then."""
    await add_task(conn, "Gym (60)")
    assert await run(conn, at(22, 30)) is None and await run(conn, at(6, day=13)) == "r3"


async def test_r3_brief_only_after_quiet_hours(conn):
    await settings.put(conn, "quiet_hours", {"start": "22:30", "end": "08:30"})
    await add_task(conn, "Meds")
    assert await rules.r3_brief(conn, at(8), CHI, []) == []
    (c,) = await rules.r3_brief(conn, at(8, 30), CHI, ["Laundry: Drying."])
    assert c.text == "Good morning. 1 task today. Laundry: Drying."
    assert await rules.r3_brief(conn, at(13), CHI, []) == []


async def test_r5_stale_workflow(conn):
    await conn.execute("INSERT INTO workflows (kind, state, started_at) VALUES ('laundry', 'drying', %s)",
                       (at(9, day=11),))
    assert await rules.r5_stale(conn, at(8, day=12), CHI) == []
    (c,) = await rules.r5_stale(conn, at(10, day=12), CHI)
    assert "over a day" in c.text


# ----- guardrails and run_once -----

async def test_quiet_hours_block_everything(conn):
    await settings.put(conn, "quiet_hours", {"start": "13:00", "end": "15:00"})
    await add_task(conn, "Essay (60)", due_at=at(15))
    assert await run(conn, at(14, 30)) is None and await asked(conn) == []


async def test_rest_mode_lets_only_critical_through(conn):
    await add_task(conn, "Five (5)")
    await add_task(conn, "Essay (60)", due_at=at(16))
    await settings.put(conn, "rest_until", at(15).isoformat())
    assert await run(conn, at(13, 1)) == "r1:3h"   # essay is 3h away: critical
    assert await run(conn, at(14)) is None         # Five isn't
    assert await asked(conn) == ["Due at Sat 16:00: Essay"]


async def test_45_minutes_between_reminders_and_no_daily_limit(conn):
    for i in range(8):
        await add_task(conn, f"Tomorrow {i} (5)", due="2026-12-13", due_at=at(9, day=13))
    assert await run(conn, at(10)) == "r1:24h"
    assert await run(conn, at(10, 30)) is None  # spacing: 45 min
    assert [await run(conn, at(hour)) for hour in range(11, 18)] == ["r1:24h"] * 7
    assert len(await asked(conn)) == 8


async def test_one_per_run_and_critical_first(conn):
    await add_task(conn, "Essay (60)", due_at=at(14))
    await add_task(conn, "Today (5)")
    assert await run(conn, at(13, 10)) == "r1:1h" and len(await asked(conn)) == 1


async def test_dedup_and_dismiss(conn):
    await add_task(conn, "Essay (60)", due_at=at(17))
    await run(conn, at(9))
    assert await run(conn, at(10)) is None  # the same reminder isn't repeated
    await respond(conn, "dismissed")
    # The critical ones for the same task are also suppressed after Dismiss.
    assert await rules.r1_deadlines(conn, at(16, 30), CHI)
    assert await run(conn, at(16, 30)) is None


async def test_the_brief_is_exempt_from_the_45_minutes(conn):
    await conn.execute("INSERT INTO suggestions (rule, subject_key, sent_at) VALUES ('r1:24h', 'a', %s)", (at(5),))
    await add_task(conn, "Essay (60)", due_at=at(17))
    assert await run(conn, at(5, 5)) == "r3"
    assert await run(conn, at(5, 40)) is None   # the one a day before isn't
    assert await run(conn, at(5, 45)) == "r1:24h"


async def test_a_snoozed_subject_is_held_back(conn):
    await add_task(conn, "Essay (60)", due_at=at(17))
    await run(conn, at(9))
    await respond(conn, "snoozed", at(10, 1))
    # A different rule for the same task during the snooze is held back too.
    (c,) = await rules.r1_deadlines(conn, at(9, 50), CHI)
    c.rule = "r1:other"
    assert await rules.filter_candidates(conn, [c], at(9, 50), CHI) == []
    assert await rules.filter_candidates(conn, [c], at(10, 2), CHI) == [c]


# ----- a snoozed one comes back -----

async def again(conn, now):
    cur = await conn.execute("SELECT max(id) AS id FROM suggestions")
    await scheduler.schedule(conn, "nudge_again", now, {"suggestion_id": (await cur.fetchone())["id"]})
    await scheduler.tick(conn, {"nudge_again": rules.again_handler(ASKER)}, now, CHI)
    cur = await conn.execute("SELECT count(*) AS n FROM questions")
    return (await cur.fetchone())["n"]


async def test_a_snoozed_one_comes_back(conn):
    await add_task(conn, "Essay (60)", due_at=at(17))
    await run(conn, at(9))
    assert await again(conn, at(9, 30)) == 1   # answered otherwise since
    await respond(conn, "snoozed", at(10))
    assert await again(conn, at(10)) == 2 and await asked(conn) == ["Due at Sat 17:00: Essay"]


@pytest.mark.parametrize("gone", ["UPDATE tasks SET completed_at = now()", "DELETE FROM tasks"])
async def test_a_snoozed_one_whose_task_is_gone_stays_away(conn, gone):
    await add_task(conn, "Essay (60)", due_at=at(17))
    await run(conn, at(9))
    await respond(conn, "snoozed", at(10))
    await conn.execute(gone)
    assert await again(conn, at(10)) == 1


async def test_a_suggestion_from_before_the_app_does_not_come_back(conn):
    """Snoozed in Telegram, and due after the update."""
    tid = await add_task(conn, "Today (5)")
    await conn.execute("INSERT INTO suggestions (rule, subject_key, text, response, task_id)"
                       " VALUES ('r4', 'x', 'Got a few minutes? Today (5)', 'snoozed', %s)", (tid,))
    assert await again(conn, at(10)) == 0


# ----- I'm free -----

async def test_a_suggestion_ignores_the_limits(conn):
    tid = await add_task(conn, "Vacuum (20)", due="2026-12-17")
    bandit = Bandit(CHI, seed=1)
    c = await rules.suggestion(conn, at(23), CHI, bandit, rng=random.Random(0))
    assert (c.rule, c.text, c.task["id"], c.extra["getting_ahead"]) == ("free", "Vacuum (20)", tid, True)
    await conn.execute("DELETE FROM tasks")
    assert await rules.suggestion(conn, at(23) + timedelta(minutes=1), CHI, bandit) is None
