import json
from datetime import datetime, timezone

import httpx
import pytest

from assistant.asana.client import AsanaClient, AsanaError, check_gid
from assistant.asana.sync import SyncMonitor, sync

NOW = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)


def task(gid, name, **kw):
    return {"gid": gid, "name": name, "notes": kw.pop("notes", ""), "completed": False,
            "due_on": "2026-12-12", "due_at": None, "permalink_url": f"https://app.asana.com/0/0/{gid}",
            "memberships": [{"project": {"gid": str(abs(hash(p)) % 10**9), "name": p}}
                            for p in kw.pop("projects", [])], **kw}


def fake_asana(pages, seen=None):
    """A transport that serves `pages` (a list of task lists) in order and records requests."""
    seen = seen if seen is not None else []

    def handler(request: httpx.Request):
        seen.append(request)
        if request.url.path.endswith("/users/me"):
            return httpx.Response(200, json={"data": {"workspaces": [{"gid": "99", "name": "Home"}]}})
        offset = int(request.url.params.get("offset", "0"))
        nxt = {"offset": str(offset + 1)} if offset + 1 < len(pages) else None
        return httpx.Response(200, json={"data": pages[offset], "next_page": nxt})

    return httpx.MockTransport(handler)


async def test_fetch_pages_and_auth():
    seen = []
    c = AsanaClient("tok", transport=fake_asana([[task("1", "a")], [task("2", "b")]], seen))
    tasks = await c.fetch_tasks(NOW)
    assert [t["gid"] for t in tasks] == ["1", "2"]
    assert all(r.headers["authorization"] == "Bearer tok" for r in seen)
    assert all(r.url.host == "app.asana.com" for r in seen)
    q = seen[-1].url.params
    assert q["assignee"] == "me" and q["workspace"] == "99"
    assert q["completed_since"].startswith("2026-11-12")
    assert "tok" not in str(seen[-1].url)


async def test_project_mode_dedupes():
    seen = []
    c = AsanaClient("tok", project_gids=("5", "6"), transport=fake_asana([[task("1", "a")]], seen))
    assert len(await c.fetch_tasks(NOW)) == 1
    assert {r.url.path for r in seen} == {"/api/1.0/projects/5/tasks", "/api/1.0/projects/6/tasks"}


async def test_errors_do_not_echo_body_or_token():
    c = AsanaClient("tok", workspace_gid="1",
                    transport=httpx.MockTransport(lambda r: httpx.Response(401, text="secret body")))
    with pytest.raises(AsanaError) as e:
        await c.fetch_tasks(NOW)
    assert "401" in str(e.value) and "secret" not in str(e.value) and "tok" not in str(e.value)


async def test_multiple_workspaces_needs_config():
    t = httpx.MockTransport(lambda r: httpx.Response(200, json={"data": {"workspaces": [
        {"gid": "1", "name": "A"}, {"gid": "2", "name": "B"}]}}))
    with pytest.raises(AsanaError, match="ASANA_WORKSPACE_GID"):
        await AsanaClient("tok", transport=t).fetch_tasks(NOW)


@pytest.mark.parametrize("bad", ["../users", "1/2", "abc", "", "1?x=2"])
def test_gid_validation(bad):
    with pytest.raises(AsanaError):
        check_gid(bad)


async def test_complete_task_sends_put():
    seen = []

    def handler(r):
        seen.append(r)
        return httpx.Response(200, json={"data": {}})

    await AsanaClient("tok", transport=httpx.MockTransport(handler)).complete_task("123")
    assert seen[0].method == "PUT" and seen[0].url.path == "/api/1.0/tasks/123"
    assert json.loads(seen[0].content) == {"data": {"completed": True}}
    with pytest.raises(AsanaError):
        await AsanaClient("tok", transport=httpx.MockTransport(handler)).complete_task("../x")


async def test_sync_upserts_parses_and_removes(conn):
    first = [
        task("1", "Mow back (20)", notes="Category: outside\nGap: 3d", projects=["Chores"]),
        task("2", "Research (t 100)", notes="Early: no"),
        task("5", "Clean (15)", notes="Pick one:\n- kitchen\n- office\nSubtasks:\n- [ ] a (5)\n- [x] b (5)"),
        task("3", "Laundry", notes="Subtasks:\n- [ ] switch (5) (blocked)"),
        task("4", "Old (10)", completed=True, completed_at="2026-12-10T12:00:00Z"),
    ]
    c = AsanaClient("tok", workspace_gid="1", transport=fake_asana([first]))
    assert await sync(conn, c, NOW) == 5
    cur = await conn.execute("SELECT * FROM task_list ORDER BY external_id")
    rows = {r["external_id"]: r for r in await cur.fetchall()}
    assert rows["1"]["minutes"] == 20 and rows["1"]["category"] == "outside"
    assert rows["1"]["gap_days"] == 3 and rows["1"]["projects"] == ["Chores"]
    assert rows["2"]["trackable"] and not rows["2"]["early_ok"]
    assert rows["3"]["blocked"] and rows["3"]["subtasks"][0]["text"] == "switch (5)"
    assert rows["2"]["pick_options"] == []
    assert rows["4"]["completed_at"] is not None
    assert rows["5"]["pick_options"] == ["kitchen", "office"]
    assert [(x["text"], x["done"]) for x in rows["5"]["subtasks"]] == [("a (5)", False), ("b (5)", True)]
    assert rows["1"]["completed_at"] is None

    # Second sync: task 2 renamed, task 3 gone.
    second = [task("1", "Mow back (20)", projects=["Chores", "Static Day"]), task("2", "Research (t 60)"), first[4]]
    c = AsanaClient("tok", workspace_gid="1", transport=fake_asana([second]))
    await sync(conn, c, NOW)
    cur = await conn.execute("SELECT external_id, minutes FROM tasks ORDER BY external_id")
    assert [(r["external_id"], r["minutes"]) for r in await cur.fetchall()] == [("1", 20), ("2", 60), ("4", 10)]
    cur = await conn.execute("SELECT external_id, projects FROM task_list ORDER BY external_id")
    assert [(r["external_id"], r["projects"]) for r in await cur.fetchall()] == [
        ("1", ["Chores", "Static Day"]), ("2", []), ("4", [])]
    cur = await conn.execute("SELECT count(*) AS n FROM projects")
    assert (await cur.fetchone())["n"] == 2  # project rows are shared, not duplicated per task
    for table in ("subtasks", "task_pick_options"):  # task 5 is gone, and so are its children
        cur = await conn.execute(f"SELECT count(*) AS n FROM {table}")
        assert (await cur.fetchone())["n"] == 0


async def test_failed_fetch_leaves_tasks_alone(conn):
    ok = AsanaClient("tok", workspace_gid="1", transport=fake_asana([[task("1", "a (5)")]]))
    await sync(conn, ok, NOW)
    bad = AsanaClient("tok", workspace_gid="1", transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    with pytest.raises(AsanaError):
        await sync(conn, bad, NOW)
    cur = await conn.execute("SELECT count(*) AS n FROM tasks")
    assert (await cur.fetchone())["n"] == 1


async def test_local_tasks_survive_sync(conn):
    await conn.execute("INSERT INTO tasks (source, external_id, name) VALUES ('local', 'x', 'mine')")
    await sync(conn, AsanaClient("tok", workspace_gid="1", transport=fake_asana([[]])), NOW)
    cur = await conn.execute("SELECT source FROM tasks")
    assert [r["source"] for r in await cur.fetchall()] == ["local"]


def test_sync_monitor_warns_once_and_recovers():
    m = SyncMonitor()
    err = AsanaError("Asana returned 500")
    assert m.failure(err) is None and m.failure(err) is None
    assert "3 times" in m.failure(err)
    assert m.failure(err) is None  # no repeat
    assert m.success(NOW) == "Asana sync recovered."
    assert m.success(NOW) is None and m.last_success == NOW


async def test_sync_is_a_fixed_number_of_statements(conn):
    statements = []
    real = conn.execute

    async def counting(query, *a, **k):
        statements.append(query)
        return await real(query, *a, **k)

    conn.execute = counting
    many = [task(str(i), f"t{i} (5)", projects=["P"]) for i in range(1, 251)]
    try:
        assert await sync(conn, AsanaClient("tok", workspace_gid="1", transport=fake_asana([many])), NOW) == 250
    finally:
        conn.execute = real
    assert len(statements) == 13
    cur = await real("SELECT count(*) AS n FROM task_projects")
    assert (await cur.fetchone())["n"] == 250


async def test_sync_logs_categories_by_name_without_estimate(conn):
    first = [task("1", "Water plants (10)", notes="Category: Home"),
             task("2", "Call mom (15)"),
             task("3", "  water   PLANTS ", notes="Category: Outside")]
    await sync(conn, AsanaClient("tok", workspace_gid="1", transport=fake_asana([first])), NOW)
    cur = await conn.execute("SELECT name_key, category FROM category_log ORDER BY name_key")
    # Uncategorized tasks are not logged; same name twice in a batch, the later one wins.
    assert await cur.fetchall() == [{"name_key": "water plants", "category": "outside"}]

    # The log outlives the task: it stays after the task leaves Asana.
    await sync(conn, AsanaClient("tok", workspace_gid="1", transport=fake_asana([[]])), NOW)
    cur = await conn.execute("SELECT count(*) AS n FROM category_log")
    assert (await cur.fetchone())["n"] == 1


def test_category_log_skips_empty_names():
    from assistant.asana.sync import category_log
    assert category_log([{"name_key": "", "category": "home"}]) == []



async def guesses(conn):
    cur = await conn.execute("SELECT external_id, category, guessed_category FROM tasks ORDER BY external_id")
    return [(r["external_id"], r["category"], r["guessed_category"]) for r in await cur.fetchall()]


async def test_uncategorized_task_gets_a_saved_guess_on_first_sync(conn):
    client = lambda *pages: AsanaClient("tok", workspace_gid="1", transport=fake_asana(list(pages)))  # noqa: E731
    # A categorized task and an uncategorized repeat in the same batch: the log is
    # written first, so the repeat already gets the guess.
    await sync(conn, client([task("1", "Water plants (10)", notes="Category: Home"),
                             task("2", "WATER PLANTS (5)"), task("3", "Call mom (15)")]), NOW)
    assert await guesses(conn) == [("1", "home", None), ("2", None, "home"), ("3", None, None)]

    # The guess is kept even if the log changes later...
    await sync(conn, client([task("1", "Water plants (10)", notes="Category: Outside"),
                             task("2", "WATER PLANTS (5)"), task("3", "Call mom (15)")]), NOW)
    assert ("2", None, "home") in await guesses(conn)

    # ...and a real category replaces it.
    await sync(conn, client([task("1", "Water plants (10)", notes="Category: Outside"),
                             task("2", "WATER PLANTS (5)", notes="Category: Garden"),
                             task("3", "Call mom (15)")]), NOW)
    assert ("2", "garden", None) in await guesses(conn)


@pytest.mark.parametrize("lost,page,match,transient", [
    (True, None, "network error: ConnectError", True),
    (False, {"data": [], "next_page": {"offset": "more"}}, "too many pages", False),   # and more, and more
])
async def test_a_list_that_never_comes_or_never_ends(lost, page, match, transient):
    def handler(request):
        if lost:
            raise httpx.ConnectError("secret")
        return httpx.Response(200, json=page)
    with pytest.raises(AsanaError, match=match) as e:
        await AsanaClient("tok", workspace_gid="1", transport=httpx.MockTransport(handler)).fetch_tasks(NOW)
    assert e.value.transient is transient
