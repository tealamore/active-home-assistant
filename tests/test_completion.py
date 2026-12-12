from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from assistant import completion, scheduler
from assistant.asana.client import AsanaClient, AsanaError
from tests.fakes import FakeNotifier
from tests.helpers import add_task

CHI = ZoneInfo("America/Chicago")
NOW = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)


def client(*statuses):
    """Returns each status in turn (last one repeats); records requests."""
    seen = []

    def handler(request):
        seen.append(request)
        code = statuses[min(len(seen), len(statuses)) - 1]
        if code == "net":
            raise httpx.ConnectError("down")
        return httpx.Response(code, json={"data": {}})

    c = AsanaClient("tok", workspace_gid="1", transport=httpx.MockTransport(handler))
    c.seen = seen
    return c


async def task_row(conn, tid):
    cur = await conn.execute("SELECT * FROM tasks WHERE id = %s", (tid,))
    return await cur.fetchone()


@pytest.mark.parametrize("status,transient", [(500, True), (503, True), (429, True), (401, False),
                                              (403, False), (404, False)])
async def test_transient_classification(status, transient):
    with pytest.raises(AsanaError) as e:
        await client(status).complete_task("1")
    assert e.value.transient is transient


async def test_complete_now(conn):
    tid = await add_task(conn, "Mow (20)", gid="555")
    c = client(200)
    assert await completion.complete(conn, c, await task_row(conn, tid), NOW) == "Completed in Asana: Mow (20)"
    assert c.seen[0].url.path == "/api/1.0/tasks/555"
    assert (await task_row(conn, tid))["completed_at"] == NOW
    assert await completion.complete(conn, c, await task_row(conn, tid), NOW) == "That task is already done."


async def test_asana_down_queues_retries_then_succeeds(conn):
    tid = await add_task(conn, "Mow (20)", gid="555")
    c = client(503, "net", 200)
    n = FakeNotifier()
    msg = await completion.complete(conn, c, await task_row(conn, tid), NOW)
    assert "keep retrying" in msg
    assert "Already on it" in await completion.complete(conn, c, await task_row(conn, tid), NOW)

    handlers = {completion.KIND: completion.handler(c, n)}
    hook = completion.failed_hook(n)
    await scheduler.tick(conn, handlers, NOW + timedelta(minutes=1), CHI, hook)  # network error -> retry
    assert n.sent == [] and (await task_row(conn, tid))["completed_at"] is None
    (ev,) = await scheduler.pending(conn)
    await scheduler.tick(conn, handlers, ev["due_at"], CHI, hook)
    assert n.sent[-1][0] == "Asana is back. Completed: Mow (20)"
    assert (await task_row(conn, tid))["completed_at"] is not None


async def test_permanent_refusal_is_not_retried(conn):
    tid = await add_task(conn, "Mow (20)", gid="555")
    msg = await completion.complete(conn, client(403), await task_row(conn, tid), NOW)
    assert msg.startswith("Asana refused that (Asana returned 403)")
    assert await scheduler.pending(conn) == []


async def test_queued_write_refused_later_tells_you(conn):
    n = FakeNotifier()
    await scheduler.schedule(conn, completion.KIND, NOW, {"task_id": 1, "gid": "9", "name": "Mow"})
    await scheduler.tick(conn, {completion.KIND: completion.handler(client(404), n)}, NOW, CHI)
    assert "refused" in n.sent[0][0] and await scheduler.pending(conn) == []


async def test_gives_up_after_about_a_day_and_says_so(conn):
    n = FakeNotifier()
    c = client(503)
    await scheduler.schedule(conn, completion.KIND, NOW, {"task_id": 1, "gid": "9", "name": "Mow"})
    handlers, hook = {completion.KIND: completion.handler(c, n)}, completion.failed_hook(n)
    now = NOW
    while await scheduler.pending(conn):
        await scheduler.tick(conn, handlers, now, CHI, hook)
        now += timedelta(hours=13)
    assert len(c.seen) == len(scheduler.BACKOFF[completion.KIND]) + 1
    assert len(n.sent) == 1 and "after retrying for about a day" in n.sent[0][0]


async def test_failed_hook_ignores_other_kinds():
    n = FakeNotifier()
    await completion.failed_hook(n)(None, {"kind": "timer", "payload": {}})
    assert n.sent == []


async def test_local_tasks_are_never_sent_to_asana(conn):
    tid = await add_task(conn, "Mine (5)", source="local")
    c = client(200)
    assert await completion.complete(conn, c, await task_row(conn, tid), NOW) == "That task isn't from Asana."
    assert c.seen == []


async def test_asana_off_never_completes(conn):
    tid = await add_task(conn, "Mow (20)", gid="555")
    assert "turned off" in await completion.complete(conn, None, await task_row(conn, tid), NOW)
    assert (await task_row(conn, tid))["completed_at"] is None

    n = FakeNotifier()
    ev = {"payload": {"task_id": tid, "gid": "555", "name": "Mow (20)"}}
    await completion.handler(None, n)(conn, ev, False, NOW)
    assert "turned off" in n.sent[0][0] and (await task_row(conn, tid))["completed_at"] is None
