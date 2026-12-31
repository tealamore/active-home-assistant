import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from assistant import main, scheduler
from assistant.asana.client import AsanaClient
from assistant.errors import ErrorReporter
from assistant.questions import Asker
from assistant.workflows import Engine
from tests.fakes import FakeMessenger, FakePool, asked, make_service

CHI = ZoneInfo("America/Chicago")
NOW = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)


def asana(status=200, tasks=()):
    def handler(request):
        if status != 200:
            return httpx.Response(status)
        return httpx.Response(200, json={"data": list(tasks), "next_page": None})
    return AsanaClient("tok", workspace_gid="1", transport=httpx.MockTransport(handler))


def asana_copy(conn, client, messenger=None):
    messenger = messenger or FakeMessenger()
    return main.AsanaCopy(FakePool(conn), client, messenger, ErrorReporter(messenger))


async def test_sync_once_success_and_failure_warning(conn):
    m = FakeMessenger()
    ok = asana_copy(conn, asana(tasks=[{"gid": "1", "name": "a (5)", "completed": False}]), m)
    assert await ok.sync_once(NOW) == "Synced 1 tasks from Asana."

    bad = asana_copy(conn, asana(status=503), m)
    for _ in range(3):
        assert (await bad.sync_once(NOW)).startswith("Asana sync failed: Asana returned 503")
    assert len(m.sent) == 1 and "3 times" in m.sent[0]
    bad.asana = asana()
    await bad.sync_once(NOW)
    assert m.sent[-1] == "Asana sync recovered."


async def test_sync_failure_hides_unexpected_error_details(conn):
    class Broken:
        async def fetch_tasks(self, now):
            raise RuntimeError("postgres://user:secret@host")

    s = asana_copy(conn, Broken())
    assert await s.sync_once(NOW) == "Asana sync failed: RuntimeError"


async def test_scheduler_once_runs_handlers(conn):
    fired = []

    async def h(c, ev, late, now):
        fired.append(ev["payload"])

    s = make_service(conn, handlers={"timer": h})
    await scheduler.schedule(conn, "timer", NOW, {"label": "x"})
    assert await s.scheduler_once(NOW + timedelta(seconds=1)) == 1
    assert fired == [{"label": "x"}]


async def test_every_survives_errors():
    calls = []

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        if len(calls) >= 3:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await main.every(0, flaky, "test")
    assert len(calls) == 3


async def test_the_reminder_about_an_old_load(conn):
    asker = Asker(None)
    s = make_service(conn, questions=asker, workflows=Engine(asker, CHI, {"wash_minutes": 5}))
    await s.workflows.begin(conn, "laundry", NOW)
    await s.rules_once(NOW + timedelta(hours=23))
    assert await asked(conn) == []
    await s.rules_once(NOW + timedelta(hours=25))
    assert await asked(conn) == ["Your laundry has been open for over a day. Still going?"]


async def test_every_reports_each_crash_immediately():
    m = FakeMessenger()
    calls = []

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("secret detail")
        if len(calls) == 2:
            raise KeyError("x")
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await main.every(0, flaky, "scheduler", ErrorReporter(m))
    assert m.sent == [
        "Unexpected error in the scheduler loop: RuntimeError. Details are in docker compose logs.",
        "Unexpected error in the scheduler loop: KeyError. Details are in docker compose logs.",
    ]
    assert "secret" not in str(m.sent)


async def test_unexpected_sync_errors_are_reported_but_outages_wait(conn):
    class Broken:
        async def fetch_tasks(self, now):
            raise RuntimeError("bug")

    m = FakeMessenger()
    s = asana_copy(conn, Broken(), m)
    await s.sync_once(NOW)
    assert m.sent[0].startswith("Unexpected error in the Asana sync: RuntimeError")
    m.sent.clear()
    s.asana = asana(status=503)
    await s.sync_once(NOW)
    assert m.sent == []  # an Asana outage only warns after 3 in a row


async def test_asana_off_means_no_sync(conn):
    s = asana_copy(conn, None)
    assert await s.sync_once(NOW) == main.ASANA_OFF
    assert await s.refresh(NOW) is False


async def test_refresh_reports_success_and_failure(conn):
    m = FakeMessenger()
    s = asana_copy(conn, asana(tasks=[{"gid": "1", "name": "a (5)", "completed": False}]), m)
    assert await s.refresh(NOW) is True
    s.asana = asana(status=503)
    assert await s.refresh(NOW) is False


async def test_syncs_do_not_overlap(conn):
    running, overlaps = [], []

    class Slow:
        async def fetch_tasks(self, now):
            overlaps.append(len(running))
            running.append(1)
            await asyncio.sleep(0.01)
            running.pop()
            return []

    s = asana_copy(conn, Slow())
    await asyncio.gather(s.sync_once(NOW), s.refresh(NOW))
    assert overlaps == [0, 0]


async def test_feature_flag_controls_client_and_sync_loop(conn):
    from assistant.config import Config
    env = {"ASANA_PAT": "p", "DATABASE_URL": "x"}
    on = main.make_asana(Config.from_env(env))
    assert isinstance(on, AsanaClient)
    await on.aclose()
    assert main.make_asana(Config.from_env({**env, "ASANA_ENABLED": "false"})) is None

    for client, expected in ((None, 2), (object(), 3)):
        loops = main.background_loops(make_service(conn, copy=asana_copy(conn, client)), None)
        assert len(loops) == expected
        for coro in loops:
            coro.close()  # built, never started
