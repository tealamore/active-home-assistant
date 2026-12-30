from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from assistant import scheduler, settings

UTC = timezone.utc
CHI = ZoneInfo("America/Chicago")
NOON = datetime(2026, 12, 12, 18, 0, tzinfo=UTC)  # 12:00 in Chicago


class Recorder:
    def __init__(self, fail_times=0, exc=scheduler.Retry("NetworkError")):
        self.calls = []
        self.fail_times = fail_times
        self.exc = exc

    async def __call__(self, conn, ev, late, now):
        if self.fail_times:
            self.fail_times -= 1
            raise self.exc
        self.calls.append((ev["payload"], late))


async def status(conn, eid):
    cur = await conn.execute("SELECT status, attempts, due_at FROM scheduled_events WHERE id = %s", (eid,))
    return await cur.fetchone()


async def test_due_event_fires_once(conn):
    rec = Recorder()
    eid = await scheduler.schedule(conn, "timer", NOON, {"label": "x"})
    await scheduler.schedule(conn, "timer", NOON + timedelta(minutes=5), {"label": "later"})
    assert await scheduler.tick(conn, {"timer": rec}, NOON, CHI) == 1
    assert await scheduler.tick(conn, {"timer": rec}, NOON, CHI) == 0
    assert rec.calls == [({"label": "x"}, False)]
    assert (await status(conn, eid))["status"] == "done"


async def test_overdue_after_downtime_is_marked_late(conn):
    rec = Recorder()
    await scheduler.schedule(conn, "timer", NOON - timedelta(minutes=5), {"label": "old"})
    await scheduler.schedule(conn, "timer", NOON - timedelta(minutes=4, seconds=59), {"label": "recent"})
    await scheduler.tick(conn, {"timer": rec}, NOON, CHI)
    # Exactly 5 minutes late is late; a second less is a normal slow tick.
    assert rec.calls == [({"label": "old"}, True), ({"label": "recent"}, False)]


async def test_send_failure_backs_off_then_fails(conn):
    rec = Recorder(fail_times=99)
    failed = []

    async def on_failed(c, ev):
        failed.append(ev["id"])

    eid = await scheduler.schedule(conn, "timer", NOON)
    now = NOON
    for expected_wait in [1, 2, 5, 10]:
        await scheduler.tick(conn, {"timer": rec}, now, CHI, on_failed)
        row = await status(conn, eid)
        assert row["status"] == "pending"
        assert row["due_at"] == now + timedelta(minutes=expected_wait)
        now = row["due_at"]
    await scheduler.tick(conn, {"timer": rec}, now, CHI, on_failed)
    row = await status(conn, eid)
    assert (row["status"], row["attempts"]) == ("failed", 5)
    assert failed == [eid]


async def broken(conn, ev):
    raise RuntimeError("bug")


@pytest.mark.parametrize("on_failed", [None, broken])
async def test_giving_up_does_not_need_anyone_to_hear_of_it(conn, on_failed):
    """One that never works doesn't hold up the next, even if the message about it fails too."""
    eid, rec, now = await scheduler.schedule(conn, "timer", NOON), Recorder(), NOON
    for _ in range(5):
        await scheduler.tick(conn, {"timer": Recorder(fail_times=1)}, now, CHI, on_failed)
        now = (await status(conn, eid))["due_at"]
    assert (await status(conn, eid))["status"] == "failed"
    await scheduler.schedule(conn, "timer", now, {"label": "next"})
    assert await scheduler.tick(conn, {"timer": rec}, now, CHI, on_failed) == 1
    assert rec.calls == [({"label": "next"}, False)]


async def test_asana_writes_use_longer_backoff(conn):
    rec = Recorder(fail_times=1, exc=scheduler.Retry("Asana returned 503"))
    eid = await scheduler.schedule(conn, "completion", NOON)
    await scheduler.tick(conn, {"completion": rec}, NOON, CHI)
    assert (await status(conn, eid))["due_at"] == NOON + timedelta(minutes=1)
    assert sum(scheduler.BACKOFF["completion"]) >= 24 * 60  # keeps trying for about a day
    await scheduler.tick(conn, {"completion": rec}, NOON + timedelta(minutes=1), CHI)
    assert (await status(conn, eid))["status"] == "done"


async def test_crashing_handler_does_not_block_others(conn):
    async def boom(c, ev, late, now):
        await c.execute("SELECT 1/0")

    ok = Recorder()
    bad = await scheduler.schedule(conn, "boom", NOON - timedelta(minutes=1))
    good = await scheduler.schedule(conn, "timer", NOON)
    await scheduler.tick(conn, {"boom": boom, "timer": ok}, NOON, CHI)
    assert (await status(conn, bad))["status"] == "failed"
    assert (await status(conn, good))["status"] == "done"


async def test_unknown_kind_fails(conn):
    eid = await scheduler.schedule(conn, "mystery", NOON)
    await scheduler.tick(conn, {}, NOON, CHI)
    assert (await status(conn, eid))["status"] == "failed"


async def test_follow_ups_wait_for_quiet_hours_but_timers_fire(conn):
    await settings.put(conn, "quiet_hours", {"start": "11:00", "end": "13:00"})
    rec = Recorder()
    follow = await scheduler.schedule(conn, "nudge", NOON, {"follow_up": True})
    timer = await scheduler.schedule(conn, "timer", NOON)
    await scheduler.tick(conn, {"nudge": rec, "timer": rec}, NOON, CHI)
    assert (await status(conn, timer))["status"] == "done"
    row = await status(conn, follow)
    assert row["status"] == "pending" and row["due_at"] == NOON + timedelta(hours=1)


async def test_cancel_only_pending_and_matching_kind(conn):
    eid = await scheduler.schedule(conn, "timer", NOON)
    assert not await scheduler.cancel(conn, eid, kind="laundry")
    assert await scheduler.cancel(conn, eid, kind="timer")
    assert not await scheduler.cancel(conn, eid)
    assert await scheduler.pending(conn) == []


async def test_skip_locked_lets_two_workers_split_work(conn):
    import psycopg
    from psycopg.rows import dict_row
    from tests.conftest import TEST_DB

    await scheduler.schedule(conn, "timer", NOON)
    await conn.commit()
    other = await psycopg.AsyncConnection.connect(TEST_DB, row_factory=dict_row)
    try:
        async with other.transaction():
            await other.execute("SELECT id FROM scheduled_events FOR UPDATE")
            rec = Recorder()
            assert await scheduler.tick(conn, {"timer": rec}, NOON, CHI) == 0  # row is locked elsewhere
    finally:
        await other.close()
