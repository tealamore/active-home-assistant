import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from assistant import main, scheduler
from assistant.asana.client import AsanaClient
from tests.fakes import FakeNotifier, FakePool

CHI = ZoneInfo("America/Chicago")
NOW = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)


def asana(status=200, tasks=()):
    def handler(request):
        if status != 200:
            return httpx.Response(status)
        return httpx.Response(200, json={"data": list(tasks), "next_page": None})
    return AsanaClient("tok", workspace_gid="1", transport=httpx.MockTransport(handler))


async def test_sync_once_success_and_failure_warning(conn):
    n = FakeNotifier()
    ok = main.Service(FakePool(conn), asana(tasks=[{"gid": "1", "name": "a (5)", "completed": False}]), n, CHI)
    assert await ok.sync_once(NOW) == "Synced 1 tasks from Asana."

    bad = main.Service(FakePool(conn), asana(status=503), n, CHI)
    for _ in range(3):
        assert (await bad.sync_once(NOW)).startswith("Asana sync failed: Asana returned 503")
    assert len(n.sent) == 1 and "3 times" in n.sent[0][0]
    bad.asana = asana()
    await bad.sync_once(NOW)
    assert n.sent[-1][0] == "Asana sync recovered."


async def test_sync_failure_hides_unexpected_error_details(conn):
    class Broken:
        async def fetch_tasks(self, now):
            raise RuntimeError("postgres://user:secret@host")

    s = main.Service(FakePool(conn), Broken(), FakeNotifier(), CHI)
    assert await s.sync_once(NOW) == "Asana sync failed: RuntimeError"


async def test_scheduler_once_runs_handlers(conn):
    fired = []

    async def h(c, ev, late, now):
        fired.append(ev["payload"])

    s = main.Service(FakePool(conn), None, FakeNotifier(), CHI, {"timer": h})
    await scheduler.schedule(conn, "timer", NOW, {"label": "x"})
    assert await s.scheduler_once(NOW + timedelta(seconds=1)) == 1
    assert fired == [{"label": "x"}]


async def test_every_survives_errors(monkeypatch):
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


async def test_try_send_swallows_send_errors():
    from assistant.notify import SendError

    class Down:
        async def send(self, text, buttons=None):
            raise SendError("NetworkError")

    await main._try_send(Down(), "hi")  # no exception


async def test_rules_once_sends_brief_with_workflows(conn):
    from assistant.workflows import Engine

    n = FakeNotifier()
    s = main.Service(FakePool(conn), None, n, CHI)
    s.workflows = Engine(n, CHI, {"wash_minutes": 5})
    await s.workflows.start(conn, "laundry", NOW)
    morning = datetime(2026, 12, 13, 8, 30, tzinfo=CHI)
    c = await s.rules_once(morning)
    assert c.rule == "r3" and "Laundry: Washing" in n.sent[-1][0]



async def test_every_reports_each_crash_immediately():
    from assistant.errors import ErrorReporter

    n = FakeNotifier()
    calls = []

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("secret detail")
        if len(calls) == 2:
            raise KeyError("x")
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await main.every(0, flaky, "scheduler", ErrorReporter(n))
    assert [t for t, _ in n.sent] == [
        "Unexpected error in the scheduler loop: RuntimeError. Details are in docker compose logs.",
        "Unexpected error in the scheduler loop: KeyError. Details are in docker compose logs.",
    ]
    assert "secret" not in str(n.sent)


async def test_unexpected_sync_errors_are_reported_but_outages_wait(conn):
    from assistant.errors import ErrorReporter

    class Broken:
        async def fetch_tasks(self, now):
            raise RuntimeError("bug")

    n = FakeNotifier()
    s = main.Service(FakePool(conn), Broken(), n, CHI, reporter=ErrorReporter(n))
    await s.sync_once(NOW)
    assert n.sent[0][0].startswith("Unexpected error in the Asana sync: RuntimeError")
    n.sent.clear()
    s.asana = asana(status=503)
    await s.sync_once(NOW)
    assert n.sent == []  # an Asana outage only warns after 3 in a row


async def test_asana_off_means_no_sync(conn):
    s = main.Service(FakePool(conn), None, FakeNotifier(), CHI)
    assert await s.sync_once(NOW) == main.ASANA_OFF
    assert await s.refresh(NOW) is False


async def test_refresh_reports_success_and_failure(conn):
    n = FakeNotifier()
    s = main.Service(FakePool(conn), asana(tasks=[{"gid": "1", "name": "a (5)", "completed": False}]), n, CHI)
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

    s = main.Service(FakePool(conn), Slow(), FakeNotifier(), CHI)
    await asyncio.gather(s.sync_once(NOW), s.refresh(NOW))
    assert overlaps == [0, 0]


async def test_feature_flag_controls_client_and_sync_loop(conn):
    from assistant.config import Config
    env = {"TELEGRAM_TOKEN": "t", "TELEGRAM_CHAT_ID": "1", "ASANA_PAT": "p", "DATABASE_URL": "x"}
    on = main.make_asana(Config.from_env(env))
    assert isinstance(on, AsanaClient)
    await on.aclose()
    assert main.make_asana(Config.from_env({**env, "ASANA_ENABLED": "false"})) is None

    for client, expected in ((None, 2), (object(), 3)):
        loops = main.background_loops(main.Service(FakePool(conn), client, FakeNotifier(), CHI), None)
        assert len(loops) == expected
        for coro in loops:
            coro.close()  # built, never started
