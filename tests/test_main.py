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


async def test_every_alerts_on_repeated_crashes_and_recovery():
    n = FakeNotifier()
    calls = []

    async def flaky():
        calls.append(1)
        if len(calls) <= 4:
            raise RuntimeError("secret detail")
        if len(calls) == 6:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await main.every(0, flaky, "scheduler", n)
    assert [t for t, _ in n.sent] == [
        "The scheduler loop has failed 3 times in a row: RuntimeError; see docker compose logs",
        "The scheduler loop recovered.",
    ]
