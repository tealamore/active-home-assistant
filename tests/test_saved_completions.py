"""Completions from the app and the plugin: saved first, undoable for 30 seconds, then sent to Asana."""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row

from assistant import completion, crossed, scheduler, settings
from assistant.asana import parse
from assistant.asana.client import AsanaClient, AsanaError
from assistant.asana.sync import sync
from assistant.completion import ALREADY, NotCompleted
from tests.fakes import FakeNotifier
from tests.stubs import StubAsana

CHI = ZoneInfo("America/Chicago")
NOW = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)
UNDO = timedelta(seconds=30)
NOTES = "Category: research\nSubtasks:\n- [ ] study (30x2)\n- [ ] read (30)\n\nKeep  this\tas is.  \r\nAnd this"


# ---------- rewriting a description ----------

@pytest.mark.parametrize("notes,text,expected", [
    ("Subtasks:\n- [ ] switch (5)", "switch (5)", "Subtasks:\n- [x] switch (5)"),
    ("Subtasks:\n- [ ] study (30x3)", "study (30x3)", "Subtasks:\n- [ ] study (30x2)"),
    ("Subtasks:\n- [ ] study (30x2)", "study (30x2)", "Subtasks:\n- [ ] study (30)"),
    ("Subtasks:\n- [ ] dry (20) (blocked)", "dry (20)", "Subtasks:\n- [x] dry (20) (blocked)"),
    ("Subtasks:\n* [ ] a (5)  \r\n- [ ] b (5)\r\n", "b (5)", "Subtasks:\n* [ ] a (5)  \r\n- [x] b (5)\r\n"),
    ("Subtasks:\n- [x] a (5)\n- [ ] a (5)", "a (5)", "Subtasks:\n- [x] a (5)\n- [x] a (5)"),
    (NOTES, "study (30x2)", NOTES.replace("(30x2)", "(30)")),
    ("Subtasks:\n- [ ] study (30x5000)", "study (30x5000)", "Subtasks:\n- [ ] study (30x4999)"),
    # Nothing to do:
    ("Subtasks:\n- [ ] a (5)\n\n- [ ] b (5)", "b (5)", None),         # the plugin's list ends at a blank line
    ("Subtasks:\n- [x] switch (5)", "switch (5)", None),
    ("Subtasks:\n- [ ] study (30)", "study (30x2)", None),
    ("- [ ] switch (5)", "switch (5)", None),                          # a checklist that isn't the subtasks
    ("Subtasks:\n- [ ] a (5)\nNotes:\n- [ ] b (5)", "b (5)", None),
    ("Subtasks: none\n- [ ] a (5)", "a (5)", None),
    ("", "a (5)", None), (None, "a (5)", None),
])
def test_tick_subtask(notes, text, expected):
    assert parse.tick_subtask(notes, text) == expected


def test_ticking_finds_exactly_what_the_parser_reads():
    for s in parse.parse_description(NOTES).subtasks:
        after = parse.parse_description(parse.tick_subtask(NOTES, s.text)).subtasks
        assert [c["name"] for c in crossed.subtask_changes(
            [x.as_dict() for x in parse.parse_description(NOTES).subtasks], [x.as_dict() for x in after])[0]] == [s.text]


# ---------- saving, undoing, sending ----------

class Setup:
    """A synced database, a fake Asana, and a scheduler that sends."""

    def __init__(self, conn):
        self.conn, self.asana, self.notifier = conn, StubAsana(), FakeNotifier()
        self.client = AsanaClient("tok", workspace_gid="1", transport=self.asana.transport())

    async def sync(self, now=NOW):
        await sync(self.conn, self.client, now)

    async def tick(self, now):
        handlers = {completion.SEND: completion.send_handler(self.client),
                    completion.MESSAGE: completion.message_handler(self.notifier)}
        await scheduler.tick(self.conn, handlers, now, CHI, completion.failed_hook(self.notifier))

    async def save(self, gid="1", id=None, now=NOW, at=None, **kw):
        return await completion.save(self.conn, id=id or uuid4(), via="app", gid=gid, completed_at=at or now,
                                     now=now, **kw)

    async def task(self, gid="1"):
        cur = await self.conn.execute("SELECT * FROM task_list WHERE external_id = %s", (gid,))
        return await cur.fetchone()

    async def open_subtasks(self):
        return [s["text"] for s in parse.open_subtasks((await self.task())["subtasks"])]

    async def record(self):
        cur = await self.conn.execute("SELECT kind, name, minutes FROM crossed_off ORDER BY id")
        return [tuple(r.values()) for r in await cur.fetchall()]

    async def states(self):
        cur = await self.conn.execute("SELECT state FROM completions ORDER BY received_at, id")
        return [r["state"] for r in await cur.fetchall()]


@pytest.fixture
async def s(conn):
    setup = Setup(conn)
    setup.asana.add("1", "Research (t 120)", NOTES, due_on="2026-12-12")
    setup.asana.add("2", "Dishes (15)", due_on="2026-12-12")
    setup.asana.add("3", "Write (t 70)", due_on="2026-12-12")
    await setup.sync()
    yield setup
    await setup.client.aclose()


async def test_a_task_counts_at_once_and_reaches_asana_after_30_seconds(s):
    saved = await s.save("2", at=NOW - timedelta(hours=2))   # tapped while the phone was offline
    assert saved == completion.Saved("completed", NOW + UNDO)
    assert (await s.task("2"))["completed_at"] == NOW - timedelta(hours=2)
    assert await s.record() == [("task", "Dishes (15)", 15)]
    await s.tick(NOW + timedelta(seconds=29))
    assert s.asana.writes == []
    await s.tick(NOW + UNDO)
    assert s.asana.writes == [("2", {"completed": True})] and s.notifier.sent == []
    # Asana's time is when it heard; ours stays when you tapped.
    s.asana.tasks["2"]["completed_at"] = (NOW + UNDO).isoformat()
    await s.sync(NOW + timedelta(hours=1))
    assert (await s.task("2"))["completed_at"] == NOW - timedelta(hours=2)
    assert len(await s.record()) == 1


async def test_pomodoros_come_off_one_at_a_time_and_the_rest_is_kept(s):
    assert (await s.save(subtask="study (30x2)")).status == "completed"
    assert await s.open_subtasks() == ["study (30)", "read (30)"]
    assert await s.save(subtask="study (30x2)") == ALREADY       # a second tap on the old text
    assert (await s.save(subtask="study (30)", now=NOW + timedelta(seconds=1))).status == "completed"
    assert await s.record() == [("pomodoro", "study (30x2)", 30), ("subtask", "study (30)", 30)]
    await s.tick(NOW + timedelta(minutes=1))
    assert s.asana.tasks["1"]["notes"] == NOTES.replace("- [ ] study (30x2)", "- [x] study (30)")
    assert (await s.task())["completed_at"] is None and s.asana.completed == []


async def test_a_block_is_counted_here_and_never_sent(s):
    saved = await s.save("3", block_minutes=30)
    assert saved.undo_until == NOW + UNDO and await s.record() == [("block", "Write (t 70)", 30)]
    assert (await s.save("3", block_minutes=10)).status == "completed"   # the last one is shorter
    await s.tick(NOW + timedelta(minutes=5))
    assert s.asana.writes == [] and await s.states() == ["local", "local"]
    for gid, minutes in (("3", 20), ("3", 0), ("3", 70), ("2", 15), ("1", 30)):   # 1 has open subtasks
        with pytest.raises(NotCompleted) as e:
            await s.save(gid, block_minutes=minutes)
        assert e.value.code == "not_a_block"


async def test_the_same_id_again_gets_the_same_answer(s):
    id = uuid4()
    first = await s.save("2", id=id)
    assert await s.save("2", id=id, now=NOW + timedelta(minutes=10)) == first
    assert await s.save("2") == ALREADY                        # another id, same task
    await s.tick(NOW + timedelta(minutes=10))
    assert await s.save("2", id=id, now=NOW + timedelta(hours=1)) == first
    assert s.asana.writes == [("2", {"completed": True})] and len(await s.record()) == 1


async def test_a_task_that_is_gone_or_a_clock_ahead(s):
    with pytest.raises(NotCompleted) as e:
        await s.save("999")
    assert e.value.code == "unknown"
    await s.save("2", at=NOW + timedelta(days=1))
    assert (await s.task("2"))["completed_at"] == NOW


@pytest.mark.parametrize("what", [{"gid": "2"}, {"subtask": "study (30x2)"}, {"subtask": "read (30)"},
                                  {"gid": "3", "block_minutes": 30}])
async def test_undo_puts_everything_back(s, what):
    before = await s.task(what.get("gid", "1"))
    id = uuid4()
    await s.save(id=id, **what)
    await s.sync(NOW + timedelta(seconds=10))          # a sync in between changes nothing
    await completion.undo(s.conn, id, NOW + UNDO)      # the last moment
    await completion.undo(s.conn, id, NOW + UNDO)      # twice is fine
    assert {**await s.task(what.get("gid", "1")), "synced_at": None} == {**before, "synced_at": None}
    assert await s.record() == []
    await s.tick(NOW + timedelta(hours=1))
    assert s.asana.writes == []
    assert (await s.save(**what)).status == "completed"   # and it can be completed again


async def test_undo_is_refused_once_it_is_too_late(s):
    id = uuid4()
    await s.save("2", id=id)
    with pytest.raises(NotCompleted) as e:
        await completion.undo(s.conn, id, NOW + UNDO + timedelta(microseconds=1))   # not sent yet, but promised
    assert e.value.code == "too_late"
    await s.tick(NOW + UNDO)
    with pytest.raises(NotCompleted, match="Reopen it there"):
        await completion.undo(s.conn, id, NOW + UNDO)
    with pytest.raises(NotCompleted) as e:
        await completion.undo(s.conn, uuid4(), NOW)
    assert e.value.code == "unknown" and s.asana.completed == ["2"]


async def test_undoing_one_of_two_with_the_same_name_leaves_the_other(s):
    s.asana.tasks["1"]["notes"] = "Subtasks:\n- [ ] read (30)\n- [ ] read (30)"
    await s.sync(NOW)
    id = uuid4()
    await s.save(id=id, subtask="read (30)")
    assert await s.open_subtasks() == ["read (30)"]
    await completion.undo(s.conn, id, NOW)
    assert await s.open_subtasks() == ["read (30)", "read (30)"]


async def test_the_undo_time_is_a_setting(s):
    await settings.put(s.conn, "undo_seconds", 5)
    assert (await s.save("2")).undo_until == NOW + timedelta(seconds=5)


# ---------- when Asana, the network or this process fails ----------

async def test_syncs_never_bring_it_back_while_asana_is_down(s):
    await s.save("2")
    await s.save(subtask="study (30x2)")
    s.asana.status = 503
    for minutes in range(1, 40):
        await s.tick(NOW + timedelta(minutes=minutes))
    s.asana.status = 200     # reads work again, but the retry isn't due yet
    await s.sync(NOW + timedelta(minutes=40))
    assert (await s.task("2"))["completed_at"] is not None and await s.open_subtasks() == ["study (30)", "read (30)"]
    assert len(await s.record()) == 2 and s.asana.writes == []
    await s.tick(NOW + timedelta(hours=2))
    assert {gid for gid, _ in s.asana.writes} == {"1", "2"} and await s.states() == ["sent", "sent"]
    await s.sync(NOW + timedelta(hours=2, minutes=1))
    await s.sync(NOW + timedelta(hours=3))
    assert len(await s.record()) == 2 and s.notifier.sent == []


async def test_a_sync_that_read_asana_just_before_we_wrote_does_not_undo_it(s):
    stale = [dict(t) for t in s.asana.tasks.values()]
    await s.save("2")
    await s.save(subtask="read (30)")
    await s.tick(NOW + timedelta(minutes=1))

    class Stale:
        async def fetch_tasks(self, now):
            return stale
    await sync(s.conn, Stale(), NOW + timedelta(minutes=1, seconds=5))
    assert (await s.task("2"))["completed_at"] is not None and await s.open_subtasks() == ["study (30x2)"]
    assert len(await s.record()) == 2


async def test_a_long_outage_loses_nothing(s):
    """No internet for days: neither Asana nor Telegram. It stays done here, reaches Asana in the
    end, and you hear about it once you can."""
    await s.save("2")
    s.asana.status, s.notifier.down = 503, True
    now = NOW + UNDO
    while now < NOW + timedelta(days=4):
        await s.tick(now)
        now += timedelta(minutes=10)
    assert (await s.task("2"))["completed_at"] is not None and await s.states() == ["waiting"]
    assert s.notifier.sent == []
    s.notifier.down = False
    for _ in range(7):   # within the hour
        now += timedelta(minutes=10)
        await s.tick(now)
    ((text, _),) = s.notifier.sent
    assert text == ("I haven't been able to complete \"Dishes (15)\" in Asana for about a day. "
                    "It's saved here, and I'll keep trying.")
    s.asana.status = 200
    for _ in range(7):
        now += timedelta(minutes=10)
        await s.tick(now)
    assert s.asana.writes == [("2", {"completed": True})] and await s.states() == ["sent"]
    assert len(s.notifier.sent) == 1 and await scheduler.pending(s.conn) == []


@pytest.mark.parametrize("answer", ["<html>Log in to the hotel's Wi-Fi</html>", "[]", "{}", '{"data": null}', ""])
@pytest.mark.parametrize("subtask", [None, "read (30)"])
async def test_an_answer_that_is_not_asanas_is_tried_again(s, answer, subtask):
    await s.save("1", subtask=subtask)
    ours, s.client._http = s.client._http, httpx.AsyncClient(
        base_url="https://asana.example", transport=httpx.MockTransport(lambda r: httpx.Response(200, text=answer)))
    await s.tick(NOW + UNDO)
    assert await s.states() == ["waiting"]
    s.client._http = ours
    await s.tick(NOW + UNDO + timedelta(minutes=1))
    assert await s.states() == ["sent"] and len(s.asana.writes) == 1 and s.notifier.sent == []


async def test_a_mistake_of_ours_does_not_lose_it(s, monkeypatch):
    await s.save("2")
    complete = s.client.complete_task

    async def broken(gid):
        raise KeyError("a bug")
    monkeypatch.setattr(s.client, "complete_task", broken)
    await s.tick(NOW + UNDO)
    monkeypatch.setattr(s.client, "complete_task", complete)
    await s.tick(NOW + UNDO + timedelta(hours=1))
    assert await s.states() == ["sent"]


async def test_a_refusal_is_final(s):
    await s.save("2")
    s.asana.status, s.notifier.down = 403, True
    await s.tick(NOW + UNDO)
    assert await s.states() == ["failed"]   # that stands, even if you can't be told yet
    s.asana.status, s.notifier.down = 200, False
    for minutes in (0, 1):
        await s.tick(NOW + UNDO + timedelta(minutes=minutes, seconds=1))
    assert "refused to complete \"Dishes (15)\" (Asana returned 403)" in s.notifier.sent[0][0]
    await s.sync(NOW + timedelta(minutes=10))
    assert (await s.task("2"))["completed_at"] is None and await s.record() == []   # back on your list
    assert await scheduler.pending(s.conn) == []


async def test_asana_turned_off_after_saving(s):
    await s.save("2")
    handlers = {completion.SEND: completion.send_handler(None), completion.MESSAGE: completion.message_handler(s.notifier)}
    for _ in range(2):
        await scheduler.tick(s.conn, handlers, NOW + UNDO, CHI)
    assert "Asana is turned off" in s.notifier.sent[0][0] and await s.states() == ["failed"]


TWINS = "Subtasks:\n- [ ] set (10)\n- [ ] set (10)\n- [ ] set (10x2)"


@pytest.mark.parametrize("left,after", [
    (0, TWINS.replace("[ ] set (10)\n", "[x] set (10)\n", 1)),
    (1, TWINS.replace("[ ] set (10)\n", "[x] set (10)\n", 1)),
    (2, None), (9, None),
])
def test_ticking_one_of_two_that_read_the_same(left, after):
    assert parse.tick_subtask(TWINS, "set (10)", left) == after


@pytest.mark.parametrize("lose", [0, 1, 2])
async def test_two_subtasks_that_read_the_same(s, lose):
    """Asana ticks one, but its answer gets lost. The next try must not tick the other."""
    s.asana.tasks["1"]["notes"] = TWINS
    s.asana.lost_answers = {lose}
    await s.sync()
    for i, text in enumerate(["set (10x2)", "set (10)", "set (10)"]):
        await s.save(subtask=text, now=NOW + timedelta(seconds=i))
    now = NOW + UNDO + timedelta(seconds=2)
    while "waiting" in await s.states():
        await s.tick(now)
        now += timedelta(minutes=1)
        await s.sync(now)
        # The copy just read from Asana agrees with ours, however recent the tick.
        assert await s.open_subtasks() == ["set (10)"]
    assert await s.states() == ["sent"] * 3 and len(s.asana.writes) == 3
    await s.sync(now + timedelta(hours=1))
    assert await s.open_subtasks() == ["set (10)"]


async def test_undoing_pomodoros_goes_backwards(s):
    """Undoing the first of two would leave no telling what the second one was."""
    first, second = uuid4(), uuid4()
    await s.save(id=first, subtask="study (30x2)")
    await s.save(id=second, subtask="study (30)")
    await s.save(subtask="read (30)")   # nothing to do with it
    with pytest.raises(completion.NotCompleted) as e:
        await completion.undo(s.conn, first, NOW)
    assert e.value.code == "too_late"
    for id in (second, first):
        await completion.undo(s.conn, id, NOW)
    assert await s.open_subtasks() == ["study (30x2)"] and await s.record() == [("subtask", "read (30)", 30)]


async def test_undo_and_the_send_at_the_same_moment(s, other):
    """They used to wait for each other until the database stopped one."""
    for i in range(15):
        id, now = uuid4(), NOW + timedelta(minutes=i)
        await s.save("2", id=id, now=now)
        await s.conn.commit()
        async def undo():
            try:
                await completion.undo(other, id, now + UNDO)
                return "undone"
            except completion.NotCompleted:
                return "sent"
        outcome, _ = await asyncio.gather(undo(), s.tick(now + UNDO))
        await other.commit()
        assert (await s.states())[-1] == outcome
        await s.conn.execute("UPDATE tasks SET completed_at = NULL")
        await s.conn.commit()
    assert "failed" not in {e["status"] for e in await (await s.conn.execute("SELECT status FROM scheduled_events")).fetchall()}


async def test_a_crash_after_asana_answered_changes_nothing_twice(s):
    """Asana took the write, and the process died before saving that: the next start sends it again."""
    await s.save(subtask="study (30x2)")
    await s.save("2")
    await s.conn.commit()
    try:
        async with s.conn.transaction():
            await s.tick(NOW + UNDO)
            assert len(s.asana.writes) == 2
            raise RuntimeError("power cut")
    except RuntimeError:
        pass
    assert await s.states() == ["waiting", "waiting"]
    await s.tick(NOW + timedelta(minutes=5))
    assert s.asana.tasks["1"]["notes"] == NOTES.replace("(30x2)", "(30)")    # one repeat, not two
    assert s.asana.tasks["2"]["completed"] and await s.states() == ["sent", "sent"]


async def test_pomodoros_reach_asana_in_order_after_a_timeout(s):
    """The first one fails. The second must wait for it, or Asana would only hear of one."""
    await s.save(subtask="study (30x2)")
    await s.save(subtask="study (30)")   # even in the same instant
    s.asana.status = 503
    real = s.client.get_notes

    async def once(gid):
        s.asana.status, s.client.get_notes = 200, real
        raise AsanaError("network error: ReadTimeout", transient=True)
    s.client.get_notes = once
    await s.tick(NOW + timedelta(seconds=31))
    assert await s.states() == ["waiting", "waiting"]
    await s.sync(NOW + timedelta(minutes=1))
    assert len(await s.record()) == 2   # and a sync in between takes nothing back
    for minutes in (2, 3, 5):
        await s.tick(NOW + timedelta(minutes=minutes))
    assert await s.states() == ["sent", "sent"] and "- [x] study (30)" in s.asana.tasks["1"]["notes"]


async def test_edits_made_in_asana_meanwhile_survive(s):
    await s.save(subtask="read (30)")
    s.asana.tasks["1"]["notes"] = NOTES + "\nadded in Asana"
    await s.tick(NOW + UNDO)
    assert s.asana.tasks["1"]["notes"] == NOTES.replace("[ ] read", "[x] read") + "\nadded in Asana"


async def test_a_subtask_removed_in_asana_meanwhile_is_left_alone(s):
    await s.save(subtask="read (30)")
    s.asana.tasks["1"]["notes"] = "Subtasks:\n- [ ] study (30x2)"
    await s.tick(NOW + UNDO)
    assert s.asana.writes == [] and await s.states() == ["sent"]


# ---------- at the same time ----------

@pytest.fixture
async def other(s):
    """A second connection, as a second request would have."""
    await s.conn.commit()
    c = await psycopg.AsyncConnection.connect(os.environ["TEST_DATABASE_URL"], row_factory=dict_row, autocommit=True)
    yield c
    await c.close()


@pytest.mark.parametrize("same_id", [True, False])
async def test_two_requests_at_once_complete_it_once(s, other, same_id):
    ids = [uuid4()] * 2 if same_id else [uuid4(), uuid4()]
    async with s.conn.transaction():
        first = await s.save("2", id=ids[0])
        second = asyncio.create_task(completion.save(other, id=ids[1], via="plugin", gid="2", completed_at=NOW, now=NOW))
        await asyncio.sleep(0.1)
        assert not second.done()
    assert await second == (first if same_id else ALREADY)
    assert len(await s.record()) == 1 and len(await scheduler.pending(s.conn)) == 1


async def test_undo_while_it_is_being_sent_is_too_late(s, other):
    id = uuid4()
    await s.save("2", id=id)
    await s.conn.commit()
    async with s.conn.transaction():
        await s.tick(NOW + UNDO)      # sent, not committed yet
        with pytest.raises(NotCompleted) as e:
            await asyncio.wait_for(completion.undo(other, id, NOW + UNDO), 2)
        assert e.value.code == "too_late"
    assert await s.states() == ["sent"]


async def test_a_sync_and_a_completion_at_once(s, other):
    """The completion arrives after the sync read Asana, while it's writing."""
    async with s.conn.transaction():
        await crossed.last_copy(s.conn)
        saving = asyncio.create_task(completion.save(other, id=uuid4(), via="app", gid="2", completed_at=NOW, now=NOW))
        await asyncio.sleep(0.1)
        assert not saving.done()
    assert (await saving).status == "completed"
    await s.sync(NOW + timedelta(seconds=5))
    assert (await s.task("2"))["completed_at"] == NOW and len(await s.record()) == 1


# ---------- alongside /today ----------

async def test_completed_in_the_app_while_todays_retry_is_waiting(s):
    s.asana.status = 503
    await completion.complete(s.conn, s.client, await s.task("2"), NOW)
    await s.save("2", now=NOW + timedelta(seconds=10))
    s.asana.status = 200
    handlers = {completion.KIND: completion.handler(s.client, s.notifier),
                completion.SEND: completion.send_handler(s.client)}
    await scheduler.tick(s.conn, handlers, NOW + timedelta(minutes=2), CHI)
    assert (await s.task("2"))["completed_at"] == NOW + timedelta(seconds=10) and len(await s.record()) == 1


async def test_a_completion_from_today_is_not_undone_by_a_stale_sync(s):
    stale = [dict(t) for t in s.asana.tasks.values()]
    await completion.complete(s.conn, s.client, await s.task("2"), NOW)

    class Stale:
        async def fetch_tasks(self, now):
            return stale
    await sync(s.conn, Stale(), NOW + timedelta(seconds=1))
    assert (await s.task("2"))["completed_at"] == NOW and len(await s.record()) == 1
