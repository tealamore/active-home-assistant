"""The Obsidian plugin's calls, against the real server over HTTP: main.assemble's wiring, a real
Postgres, and a fake Asana that can be slow, down or unwilling.

PluginClient sends exactly what the plugin sends (obsidian-asana, src/asana/api.ts and docs/API.md),
so these tests are the contract: if one fails, the plugin would break."""
from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from urllib.parse import quote

import httpx
import pytest

from assistant import db, keys
from tests.conftest import TEST_DB
from tests.live import live_world
from tests.test_integration import ENV, START, Clock, World

TASK_FIELDS = "name,due_on,completed,projects.name,notes"
NOTES = "Category: research\n\nSubtasks:\n- [ ] study (30x2)\n- [ ] read (30)"


class PluginClient:
    def __init__(self, port: int, key: str):
        self.http = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}/asana", timeout=10,
                                      headers={"Authorization": f"Bearer {key}"})

    async def workspace(self) -> str:
        r = await self.http.get("/users/me?opt_fields=workspaces.name")
        (workspace,) = r.json()["data"]["workspaces"]
        return workspace["gid"]

    async def list(self) -> list[dict]:
        """fetchIncompleteTasksAssignedToMe, pages and all."""
        base = (f"/tasks?assignee=me&workspace={quote(await self.workspace())}"
                f"&completed_since=now&opt_fields={TASK_FIELDS}&limit=100")
        path, tasks = base, []
        while path:
            r = await self.http.get(path)
            assert r.status_code == 200, r.text
            tasks += r.json()["data"]
            after = (r.json().get("next_page") or {}).get("offset")
            path = f"{base}&offset={quote(after)}" if after else None
        return tasks

    async def names(self) -> list[str]:
        return [t["name"] for t in await self.list()]

    async def put(self, gid: str, data: dict) -> httpx.Response:
        return await self.http.put(f"/tasks/{gid}", content=json.dumps({"data": data}),
                                   headers={"Content-Type": "application/json"})


def add_tasks(asana):
    asana.add("1", "Research (120)", NOTES, due_on="2026-12-12", projects=[{"gid": "5", "name": "School"}])
    asana.add("2", "Dishes (15)", due_on="2026-12-12")


@pytest.fixture
async def world(conn):
    async with live_world(conn, add_tasks) as w:
        w.plugin = PluginClient(w.port, w.http["plugin"].headers["Authorization"].removeprefix("Bearer "))
        w.other_key = w.http["app"].headers["Authorization"].removeprefix("Bearer ")
        yield w
        await w.plugin.http.aclose()


async def record(world) -> list[tuple]:
    async with world.pool.connection() as c:
        cur = await c.execute("SELECT kind, name FROM crossed_off ORDER BY id")
        return [tuple(r.values()) for r in await cur.fetchall()]


async def test_the_list_has_exactly_what_the_plugin_reads(world):
    world.asana.workspaces.append({"gid": "2", "name": "Work"})   # only the one we use is shown
    r = await world.plugin.http.get("/users/me?opt_fields=workspaces.name")
    assert r.json() == {"data": {"gid": "7", "workspaces": [{"gid": "1", "name": "Home"}]}}
    first, second = await world.plugin.list()
    assert first == {"gid": "1", "name": "Research (120)", "due_on": "2026-12-12", "completed": False,
                     "projects": [{"gid": "5", "name": "School"}], "notes": NOTES}
    assert second["projects"] == [] and second["notes"] == ""


async def test_many_pages(world):
    for i in range(100, 350):
        world.asana.add(str(i), f"Task {i} (5)")
    names = await world.plugin.names()
    assert len(names) == 252 == len(set(names))


async def test_complete_then_undo_then_complete_for_good(world):
    world.asana.status = 503   # Asana being down doesn't matter for this
    r = await world.plugin.put("2", {"completed": True})
    assert (r.status_code, r.json()) == (200, {"data": {"gid": "2"}})
    world.asana.status = 200
    assert await world.plugin.names() == ["Research (120)"]
    assert (await world.plugin.put("2", {"completed": False})).status_code == 200
    assert await world.plugin.names() == ["Research (120)", "Dishes (15)"] and await record(world) == []

    await world.plugin.put("2", {"completed": True})
    await world.tick(seconds=29)
    assert world.asana.completed == []
    await world.tick(seconds=1)
    assert world.asana.completed == ["2"]
    r = await world.plugin.put("2", {"completed": False})
    assert (r.status_code, r.json()["error"]["code"]) == (409, "too_late")
    await world.tick(minutes=5)
    assert world.asana.completed == ["2"] and await record(world) == [("task", "Dishes (15)")]
    assert (await world.plugin.put("2", {"completed": True})).status_code == 200   # again: it stays done, once
    await world.tick(minutes=5)
    assert await world.plugin.names() == ["Research (120)"] and await record(world) == [("task", "Dishes (15)")]
    assert (await world.plugin.put("1", {"completed": False})).status_code == 200   # was open all along


async def test_a_restart_before_sending_loses_nothing(world):
    await world.plugin.put("2", {"completed": True})
    asana = world.asana
    await world.restart()
    await world.tick(minutes=1)
    assert asana.completed == ["2"]


async def test_a_description_can_be_cleared(world):
    assert (await world.plugin.put("1", {"notes": ""})).status_code == 200
    assert world.asana.tasks["1"]["notes"] == ""


async def test_finishing_a_pomodoro_is_noticed_at_once_and_once(world):
    after = NOTES.replace("(30x2)", "(30)")
    assert (await world.plugin.put("1", {"notes": after})).status_code == 200
    assert world.asana.tasks["1"]["notes"] == after and await record(world) == [("pomodoro", "study (30x2)")]
    await world.sync()
    await world.plugin.put("1", {"notes": after})   # the plugin's own retry
    assert await record(world) == [("pomodoro", "study (30x2)")]
    await world.plugin.put("1", {"notes": after.replace("[ ] study", "[x] study") + "\nBlocked: no"})
    assert await record(world) == [("pomodoro", "study (30x2)"), ("subtask", "study (30)")]


async def test_unticking_what_was_just_ticked_takes_it_back(world):
    done = NOTES.replace("[ ] read", "[x] read")
    await world.plugin.put("1", {"notes": done})
    assert await record(world) == [("subtask", "read (30)")]
    await world.plugin.put("1", {"notes": NOTES})
    assert await record(world) == []


async def test_what_was_completed_in_asana_is_reopened_there(world):
    world.asana.tasks["2"].update(completed=True, completed_at="2026-12-12T17:00:00Z")
    await world.sync()
    r = await world.plugin.put("2", {"completed": False})
    assert (r.status_code, r.json()["error"]["code"]) == (409, "too_late") and world.asana.writes == []


async def test_a_page_that_asana_fails_to_give(world):
    path = f"/tasks?assignee=me&workspace={await world.plugin.workspace()}&completed_since=now&limit=1"
    assert (await world.plugin.http.get(path)).status_code == 200
    world.asana.status = 503
    assert (await world.plugin.http.get(path)).status_code == 502


async def test_a_description_is_passed_on_exactly(world):
    text = "Category: home\r\n  odd \t spacing\n\nünïcode 🧺 \u2028 <b>&amp;</b>\nSubtasks:\n- [ ] a (5)"
    await world.plugin.put("1", {"notes": text})
    assert world.asana.writes == [("1", {"notes": text})]
    async with world.pool.connection() as c:
        cur = await c.execute("SELECT category, subtasks FROM task_list WHERE external_id = '1'")
        row = await cur.fetchone()
        assert row["category"] == "home" and [s["text"] for s in row["subtasks"]] == ["a (5)"]


async def test_bumping_shows_everywhere(world):
    assert (await world.plugin.put("2", {"due_on": "2026-12-13"})).status_code == 200
    assert world.asana.writes == [("2", {"due_on": "2026-12-13"})]
    listed = (await world.http["app"].get("/v1/tasks")).json()["tasks"]
    assert "Research" in str(listed) and "Dishes" not in str(listed)


async def test_an_edit_during_a_sync_is_not_put_back_or_counted_twice(world):
    """The sync has read the old description when the plugin saves the new one."""
    world.asana.delay = 0.15
    syncing = asyncio.create_task(world.sync())
    await asyncio.sleep(0.05)
    editing = asyncio.create_task(world.plugin.put("1", {"notes": NOTES.replace("(30x2)", "(30)")}))
    await asyncio.gather(syncing, editing)
    await world.sync()
    assert await record(world) == [("pomodoro", "study (30x2)")]


@pytest.mark.parametrize("listed", [True, False])
async def test_a_task_newer_than_our_copy(world, listed):
    """The plugin lists it before we've copied it. It still gets its 30 seconds, and counts."""
    world.asana.add("3", "New (5)", due_on="2026-12-12")
    if listed:
        assert "New (5)" in await world.plugin.names()
    assert (await world.plugin.put("3", {"completed": True})).status_code == 200
    await world.tick(seconds=29)
    assert world.asana.completed == []
    await world.tick(minutes=1)
    assert world.asana.completed == ["3"] and await record(world) == [("task", "New (5)")]


async def test_a_pomodoro_in_a_task_newer_than_our_copy_counts(world):
    world.asana.add("3", "Study (60)", "Subtasks:\n- [ ] read (30x2)", due_on="2026-12-12")
    await world.plugin.names()
    await world.plugin.put("3", {"notes": "Subtasks:\n- [ ] read (30)"})
    await world.sync()
    assert await record(world) == [("pomodoro", "read (30x2)")]


@pytest.mark.parametrize("minutes", [1, 7])   # before and after a copy could still be older than what we sent
async def test_reopened_in_asana_and_completed_again(world, minutes):
    """Before our next copy, so we still think it's done. Asana has to hear of it."""
    await world.plugin.put("2", {"completed": True})
    await world.tick(minutes=1)
    world.clock.advance(minutes=minutes)
    world.asana.tasks["2"].update(completed=False, completed_at=None)
    assert (await world.plugin.put("2", {"completed": True})).status_code == 200
    await world.tick(minutes=1)
    assert world.asana.tasks["2"]["completed"] and await record(world) == [("task", "Dishes (15)")]
    await world.sync()
    assert await world.plugin.names() == ["Research (120)"]


async def test_reopened_in_asana_and_asana_is_down(world):
    await world.plugin.put("2", {"completed": True})
    await world.tick(minutes=1)
    world.asana.tasks["2"].update(completed=False, completed_at=None)
    world.asana.status = 503
    r = await world.plugin.put("2", {"completed": True})   # we can't tell, so we don't say it's done
    assert (r.status_code, r.json()["error"]["code"]) == (502, "asana_unavailable")


async def test_when_asana_fails_the_plugin_hears_what_and_nothing_changes(world):
    world.asana.status = 503
    for r in (await world.plugin.put("2", {"due_on": "2026-12-13"}), await world.plugin.put("1", {"notes": "x"}),
              await world.plugin.http.get("/users/me")):
        assert (r.status_code, r.json()["error"]["code"]) == (502, "asana_unavailable")
    world.asana.status = 401   # our token is wrong, not the plugin's key
    assert (await world.plugin.put("2", {"due_on": "2026-12-13"})).status_code == 502
    for status in (400, 402, 429):
        world.asana.status = status
        r = await world.plugin.put("2", {"due_on": "2026-12-13"})
        assert (r.status_code, r.json()) == (status, {"errors": [{"message": "stub outage"}]})
    assert r.headers["retry-after"] == "60"
    assert await record(world) == [] and world.asana.writes == []
    async with world.pool.connection() as c:
        cur = await c.execute("SELECT due_on::text AS d FROM tasks WHERE external_id = '2'")
        assert (await cur.fetchone())["d"] == "2026-12-12"


async def test_a_slow_asana_does_not_hold_up_a_completion(world):
    world.asana.delay = 5
    r = await asyncio.wait_for(world.plugin.put("2", {"completed": True}), 1)
    assert r.status_code == 200


async def test_ten_completions_at_once_are_one(world):
    answers = await asyncio.gather(*[world.plugin.put("2", {"completed": True}) for _ in range(10)])
    assert {r.status_code for r in answers} == {200}
    await world.tick(minutes=1)
    assert world.asana.completed == ["2"] and await record(world) == [("task", "Dishes (15)")]


# ---------- the key opens nothing else in Asana ----------

@pytest.mark.parametrize("method,path,status", [
    ("GET", "/tasks/1", 405), ("DELETE", "/tasks/1", 405), ("POST", "/tasks", 405), ("PATCH", "/tasks/1", 405),
    ("GET", "/users/8", 404), ("GET", "/projects", 404), ("GET", "/workspaces/1/tasks/search", 404),
    ("PUT", "/tasks/1/addProject", 404), ("PUT", "/projects/5", 404), ("PUT", "/tasks/1%2FaddProject", 404),
    ("PUT", "/tasks/..%2Fprojects%2F5", 404), ("PUT", "/tasks/%2e%2e", 404), ("PUT", "/tasks/abc", 404),
    ("PUT", "/tasks/1?opt_fields=name", 200),   # a query is ignored, never forwarded
    ("PUT", "/tasks/" + "9" * 40, 404), ("PUT", "/tasks/%D9%A1", 404),   # an Arabic digit one
    ("PUT", "/tasks/999", 404),   # a real id in Asana perhaps, but not on this list
    ("GET", "/tasks?assignee=someone@example.com&workspace=1&completed_since=now", 400),
    ("GET", "/tasks?assignee=me&workspace=2&completed_since=now", 400),
    ("GET", "/tasks?assignee=me&workspace=1&completed_since=2020-01-01", 400),
    ("GET", "/tasks?assignee=me&workspace=1&completed_since=now&project=5", 400),
    ("GET", "/tasks?assignee=me&assignee=8&workspace=1&completed_since=now", 400),
    ("GET", "/tasks?assignee=me&workspace=1&completed_since=now&opt_fields=name,followers", 400),
    ("GET", "/tasks?assignee=me&workspace=1&completed_since=now&limit=1000", 400),
    ("GET", "/tasks?assignee=me&workspace=1&completed_since=now&offset=a%26project%3D5", 400),
    ("GET", "/users/me?opt_fields=email", 400),
])
async def test_nothing_unlisted_reaches_asana(world, method, path, status):
    before = len(world.asana.requests)
    r = await world.plugin.http.request(method, path, json={"data": {"due_on": "2026-12-13"}})
    assert r.status_code == status, r.text
    for request in world.asana.requests[before:]:
        sent = (request.method, request.url.path.removeprefix("/api/1.0"))
        assert sent in (("GET", "/tasks"), ("PUT", "/tasks/1")) and "project" not in request.url.params
    assert world.asana.writes == ([("1", {"due_on": "2026-12-13"})] if status == 200 else [])


@pytest.mark.parametrize("body", [
    {}, {"data": None}, {"data": []}, {"data": {}}, {"data": {"name": "x"}}, {"data": {"assignee": "8"}},
    {"data": {"completed": True, "name": "x"}}, {"data": {"completed": "true"}}, {"data": {"completed": 1}},
    {"data": {"completed": None}}, {"data": {"completed": True}, "options": {}},
    {"data": {"due_on": None}}, {"data": {"due_on": "tomorrow"}}, {"data": {"due_on": "2026-02-30"}},
    {"data": {"due_on": "20261213"}}, {"data": {"due_on": "2026-12-13T10:00:00Z"}}, {"data": {"due_on": 20261213}},
    {"data": {"notes": None}}, {"data": {"notes": ["x"]}}, {"data": {"notes": "x" * 65_536}},
    {"data": {"notes": "a\0b"}}, {"data": {"notes": "\ud83e"}}, {"data": {"html_notes": "<body/>"}},
])
async def test_only_the_three_fields_with_sound_values(world, body):
    r = await world.plugin.http.put("/tasks/1", content=json.dumps(body))
    assert (r.status_code, r.json()["error"]["code"]) == (400, "bad_field")
    assert world.asana.writes == [] and await record(world) == []


async def test_only_the_plugins_key(world):
    for key, status in ((world.other_key, 403), ("nope", 401), (ENV["ASANA_PAT"], 401)):
        r = await world.plugin.http.put("/tasks/2", json={"data": {"completed": True}},
                                        headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == status
    assert await record(world) == []


async def test_asana_turned_off(conn):
    await conn.commit()
    pool = await db.open_pool(TEST_DB)
    w = await World(pool, Clock(START), {**ENV, "ASANA_ENABLED": "false"}).start()
    try:
        key = await keys.new(conn, "plugin")
        await conn.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(w.parts.api), base_url="http://localhost/asana",
                                     headers={"Authorization": f"Bearer {key}"}) as http:
            for r in (await http.get("/users/me"), await http.get("/tasks"),
                      await http.put("/tasks/1", json={"data": {"completed": True}})):
                assert (r.status_code, r.json()["error"]["code"]) == (503, "asana_off")
    finally:
        await w.stop()
        await pool.close()


async def test_projects_mode_only_reaches_listed_tasks(conn, monkeypatch):
    """With ASANA_PROJECT_GIDS set we copy less than the plugin lists. Those tasks still work."""
    await conn.commit()
    pool = await db.open_pool(TEST_DB)
    w = await World(pool, Clock(START), {**ENV, "ASANA_PROJECT_GIDS": "5"}).start()
    try:
        key = await keys.new(conn, "plugin")
        await conn.commit()
        real = w.asana._page
        monkeypatch.setattr(w.asana, "_page", lambda params: real(params) if "assignee" in params
                            else {"data": [], "next_page": None})
        w.asana.add("4", "Elsewhere (5)", NOTES)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(w.parts.api), base_url="http://localhost/asana",
                                     headers={"Authorization": f"Bearer {key}"}) as http:
            assert (await http.put("/tasks/4", json={"data": {"completed": True}})).status_code == 404
            await http.get("/tasks?assignee=me&workspace=1&completed_since=now")
            assert (await http.put("/tasks/4", json={"data": {"notes": "x"}})).status_code == 200
            assert (await http.put("/tasks/4", json={"data": {"completed": True}})).status_code == 200
            # Asana has it already, and we have nothing to undo.
            assert (await http.put("/tasks/4", json={"data": {"completed": False}})).status_code == 409
        assert w.asana.writes == [("4", {"notes": "x"}), ("4", {"completed": True})]
    finally:
        await w.stop()
        await pool.close()
