from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from assistant import scheduler, settings
from assistant.questions import Asker
from assistant.workflows import Engine
from tests.fakes import asked

CHI = ZoneInfo("America/Chicago")
T0 = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)  # 12:00 Chicago


def minutes(n):
    return T0 + timedelta(minutes=n)


class Load:
    """A load of laundry, started at T0."""

    def __init__(self, conn, **settings):
        self.conn, self.engine = conn, Engine(Asker(None), CHI, settings)

    async def start(self):
        assert await self.engine.begin(self.conn, "laundry", T0)
        return self

    async def due(self, now):
        return await scheduler.tick(self.conn, self.engine.handlers(), now, CHI)

    async def now(self) -> dict | None:
        return await self.engine.open_one(self.conn, "laundry")

    async def press(self, option, at, seq=None) -> bool:
        wf = await self.now()
        return await self.engine.press(self.conn, wf["id"], wf["data"]["seq"] if seq is None else seq, option, at)

    async def at(self) -> tuple[str, str | None]:
        """How far it is, and when the next step is due, if it isn't waiting for you."""
        steps = await scheduler.pending(self.conn, kind="wf_step")
        return (await self.now())["state"], f"{steps[0]['due_at'].astimezone(CHI):%H:%M}" if steps else None


@pytest.fixture
async def load(conn):
    return await Load(conn, wash_minutes=2, dry_minutes=2).start()


async def test_full_laundry_flow(conn, load):
    assert await load.at() == ("washing", "12:02") and await asked(conn) == []
    assert not await load.engine.begin(conn, "laundry", T0)   # one at a time
    assert await load.due(minutes(2)) == 1
    assert await asked(conn) == ["Washer's done."] and await load.at() == ("wash_done", None)
    assert await load.press("dryer", minutes(3))
    assert await load.at() == ("drying", "12:05")
    await load.due(minutes(5))
    assert (await asked(conn))[-1] == "Dryer's done."
    assert await load.press("out", minutes(6))
    assert await load.at() == ("put_away", "14:06")
    await load.due(minutes(126))
    assert (await asked(conn))[-1] == "Time to put the laundry away."
    assert await load.press("put_away", minutes(127))
    assert await load.now() is None
    assert await scheduler.pending(conn) == []  # leftover reminders cancelled


async def test_hanging_to_dry_skips_the_dryer(load):
    await load.due(minutes(2))
    assert await load.press("hang", minutes(2))
    assert (await load.now())["state"] == "put_away"


async def test_default_minutes_come_from_settings(conn):
    assert await (await Load(conn).start()).at() == ("washing", "12:45")  # 45 minute default wash


async def test_an_answer_to_an_earlier_step_does_nothing(conn, load):
    await load.due(minutes(2))
    wf = await load.now()
    id, seq = wf["id"], wf["data"]["seq"]
    assert await load.press("dryer", T0)
    assert not await load.press("dryer", T0, seq)   # the same tap again must not advance anything
    assert not await load.press("dryer", T0)        # nor one while it waits for a timer
    assert not await load.engine.press(conn, 999999, 1, "dryer", T0)
    assert (await load.now())["state"] == "drying" and (await load.now())["id"] == id


async def test_reminds_three_times_and_then_stops(conn, load):
    for i in range(6):
        await load.due(minutes(2 + 30 * i))
    cur = await conn.execute("SELECT text FROM questions ORDER BY created_at")
    assert [q["text"] for q in await cur.fetchall()] == ["Washer's done."] + ["Reminder: Washer's done."] * 3


async def test_snooze_and_not_today(conn, load):
    await load.due(minutes(2))
    assert await load.press("snooze", minutes(2))
    cur = await conn.execute("SELECT due_at FROM scheduled_events WHERE kind = 'wf_prompt'")
    assert (await cur.fetchone())["due_at"] == minutes(17)
    # The reminder scheduled before the snooze is now stale; only the snoozed prompt fires.
    await load.due(minutes(17))
    cur = await conn.execute("SELECT text FROM questions")
    assert [q["text"] for q in await cur.fetchall()] == ["Washer's done.", "Washer's done."]
    await load.press("hang", minutes(17))
    await load.due(minutes(137))
    assert await load.press("not_today", minutes(137))
    cur = await conn.execute("SELECT due_at FROM scheduled_events WHERE kind = 'wf_prompt' AND status = 'pending'")
    assert (await cur.fetchone())["due_at"].astimezone(CHI) == datetime(2026, 12, 13, 10, tzinfo=CHI)


async def test_put_away_reminder_waits_for_quiet_hours(conn, load):
    await settings.put(conn, "quiet_hours", {"start": "13:00", "end": "15:00"})
    await load.due(minutes(2))
    await load.press("hang", minutes(2))
    await load.due(minutes(122))  # 14:02, quiet
    assert "Time to put the laundry away." not in await asked(conn)
    await load.due(minutes(180))  # 15:00
    assert (await asked(conn))[-1] == "Time to put the laundry away."


async def test_washer_timer_after_downtime_is_marked_late(conn, load):
    await load.due(minutes(30))
    assert await asked(conn) == ["(late, server was down) Washer's done."]
