"""The reminder about an old load of laundry, and the one suggestion when you're free."""
import random
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from assistant import rules, settings
from assistant.bandit.shadow import Bandit
from assistant.questions import Asker
from assistant.workflows import Engine
from tests.fakes import asked
from tests.helpers import add_task

CHI = ZoneInfo("America/Chicago")
ASKER = Asker(None)
STILL_GOING = "Your laundry has been open for over a day. Still going?"


def at(h, m=0, day=12):
    return datetime(2026, 12, day, h, m, tzinfo=CHI).astimezone(timezone.utc)


@pytest.fixture
async def load(conn) -> dict:
    """In the washer since 9 AM the day before."""
    engine = Engine(ASKER, CHI)
    await engine.begin(conn, "laundry", at(9, day=11))
    return await engine.open_one(conn, "laundry")


async def remind(conn, now) -> list[str]:
    """What it asks at this moment."""
    before = await asked(conn)
    found = await rules.remind(conn, ASKER, now, CHI)
    new = (await asked(conn))[len(before):]
    assert (found is None) == (new == [])
    return new


async def test_a_load_thats_been_open_for_over_a_day(conn, load):
    assert await remind(conn, at(8, 59)) == [] and await remind(conn, at(9, 1)) == [STILL_GOING]
    for hours in (1, 24, 48):   # once for each load
        assert await remind(conn, at(9, 1) + timedelta(hours=hours)) == []
    cur = await conn.execute("SELECT kind, workflow_id, workflow_state FROM questions")
    assert await cur.fetchall() == [{"kind": "workflow", "workflow_id": load["id"], "workflow_state": "stale"}]


@pytest.mark.parametrize("why", ["quiet", "rest", "tired", "doing"])
async def test_it_waits(conn, load, why):
    until = at(15)
    if why == "quiet":
        await settings.put(conn, "quiet_hours", {"start": "13:00", "end": "15:00"})
    elif why == "rest":
        await settings.put(conn, "rest_until", until.isoformat())
    elif why == "tired":
        await settings.hold(conn, until, "tired")
    else:
        await ASKER.ask(conn, "in_progress", None, "Shower first.", at(13), lasts=until - at(13))
    assert await remind(conn, at(14)) == [] and await remind(conn, at(15, 1)) == [STILL_GOING]


async def test_one_that_was_put_away_is_over(conn, load):
    await conn.execute("UPDATE workflows SET closed_at = %s", (at(8),))
    assert await remind(conn, at(10)) == []


async def test_no_reminder_of_a_task(conn):
    """However late it is, and whatever time it's set for."""
    await add_task(conn, "Essay (60)", due_at=at(15))
    await add_task(conn, "Late (5)", due="2026-12-11")
    for minutes in range(0, 24 * 60, 30):
        assert await remind(conn, at(0) + timedelta(minutes=minutes)) == []


# ----- I'm free -----

async def test_a_suggestion_ignores_the_limits(conn):
    tid = await add_task(conn, "Vacuum (20)", due="2026-12-17")
    bandit = Bandit(CHI, seed=1)
    c = await rules.suggestion(conn, at(23), CHI, bandit, rng=random.Random(0))
    assert (c.extra["unit"].name, c.extra["unit"].task["id"], c.extra["getting_ahead"]) == ("Vacuum", tid, True)
    await conn.execute("DELETE FROM tasks")
    assert await rules.suggestion(conn, at(23) + timedelta(minutes=1), CHI, bandit) is None
