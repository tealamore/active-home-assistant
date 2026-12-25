"""Adding a task in the app, over real HTTP: it gets to Asana whatever fails on the way, and only once."""
import asyncio
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest

from assistant import adding, settings
from assistant.asana.client import AsanaClient, AsanaError
from tests.live import live_world
from tests.test_integration import ENV
from tests.test_questions import DAY, add_tasks, labels, rows


@pytest.fixture
async def world(conn):
    async with live_world(conn, add_tasks) as w:
        yield w


async def add(world, name="Vacuum", minutes=15, id=None, **more):
    return await world.http["app"].post("/v1/tasks", json={"id": id or str(uuid4()), "name": name, "minutes": minutes, **more})


async def listing(world) -> dict:
    r = await world.http["app"].get("/v1/tasks")
    assert r.status_code == 200, r.text
    return r.json()


def named(world, name) -> list[dict]:
    return [t for t in world.asana.tasks.values() if t["name"] == name]


async def test_it_goes_to_asana_and_onto_todays_list_at_once(world):
    r = await add(world)
    assert (r.status_code, r.json()) == (200, {"status": "added"})
    (gid, asked), = world.asana.writes
    assert asked == {"name": "Vacuum (15)", "due_on": DAY, "assignee": "me", "workspace": "1"}
    listed = await listing(world)
    (task,) = [t for t in listed["tasks"] if t["gid"] == gid]
    assert (task["name"], task["minutes"], task["due_on"], task["pick"]["minutes"]) == ("Vacuum", 15, DAY, 15)
    assert task["url"] == f"https://app.asana.com/0/0/{gid}" and listed["adding"] == []
    await world.sync()
    assert await listing(world) == listed


async def test_obsidian_shows_it_and_the_app_can_complete_it(world):
    await add(world)
    (task,) = named(world, "Vacuum (15)")
    page = (await world.http["plugin"].get("/asana/tasks?assignee=me&workspace=1&completed_since=now"
                                           "&opt_fields=name,due_on,completed,projects.name,notes")).json()
    assert {"gid": task["gid"], "name": "Vacuum (15)", "due_on": DAY, "completed": False, "notes": "", "projects": []} in page["data"]
    r = await world.http["app"].post("/v1/completions", json={
        "id": str(uuid4()), "task_gid": task["gid"], "completed_at": world.clock.now.strftime("%Y-%m-%dT%H:%M:%SZ")})
    assert r.json()["status"] == "completed"
    await world.tick(minutes=1)
    assert task["completed"]


async def test_without_minutes_its_on_the_list_but_never_suggested(world):
    await add(world, "Call mom", None)
    listed = await listing(world)
    assert "Call mom" not in labels(listed) and "Call mom" in [t["name"] for t in listed["others"]]


@pytest.mark.parametrize("name, minutes, there", [
    ("Dishes", 15, "Dishes (15)"), ("Dishes", None, "Dishes"), ("Dishes (20)", 15, "Dishes (20)"),
    ("Read (t 90)", 30, "Read (t 90)"), ("  Fix \n the   sink ", 5, "Fix the sink (5)"), ("Call (mom)", 5, "Call (mom) (5)"),
    ("Dishes (0)", 15, "Dishes (15)"), ("(t 0) Read", 15, "Read (15)"), ("(0)", 15, "(0) (15)"),
])
async def test_how_the_estimate_is_written(world, name, minutes, there):
    assert (await add(world, name, minutes)).status_code == 200
    assert world.asana.writes[-1][1]["name"] == there


async def test_the_same_one_again_adds_nothing(world):
    id = str(uuid4())
    replies = await asyncio.gather(*(add(world, id=id) for _ in range(8)))
    assert {r.status_code for r in replies} == {200} and {r.json()["status"] for r in replies} <= {"added", "saved"}
    assert (await add(world, id=id)).json() == {"status": "added"}
    assert (await add(world, "Another name", id=id)).json() == {"status": "added"}
    assert len(world.asana.writes) == 1


async def test_two_with_the_same_name_are_two_tasks(world):
    await add(world)
    await add(world)
    assert len(named(world, "Vacuum (15)")) == 2


# ---------- Asana is down, or its answer gets lost ----------

async def test_with_asana_down_it_waits_and_goes_later(world):
    world.asana.status = 503
    assert (await add(world)).json() == {"status": "saved"}
    world.clock.advance(seconds=1)
    await add(world, "Call mom", None)
    waiting = (await listing(world))["adding"]
    assert [(w["name"], w["minutes"]) for w in waiting] == [("Vacuum", 15), ("Call mom", None)] and set(waiting[0]) == {"id", "name", "minutes"}
    await world.tick(minutes=1)
    world.asana.status = 200
    await world.tick(minutes=10)
    assert [w[1]["name"] for w in world.asana.writes] == ["Vacuum (15)", "Call mom"]
    listed = await listing(world)
    assert listed["adding"] == [] and "Vacuum" in labels(listed)


async def test_it_never_gives_up_and_asks_less_and_less_often(world):
    world.asana.status = 503
    await add(world)
    before = len(world.asana.requests)
    for _ in range(3 * 24 * 4):
        await world.parts.service.adder.run(world.clock.advance(minutes=15))
    assert 60 <= len(world.asana.requests) - before <= 80
    world.asana.status = 200
    await world.parts.service.adder.run(world.clock.advance(minutes=60))
    assert len(named(world, "Vacuum (15)")) == 1


async def test_a_few_at_a_time_so_the_timers_arent_held_up(world):
    world.asana.status = 503
    for n in range(8):
        await add(world, f"Chore {n}")
    world.asana.status = 200
    await world.tick(minutes=1)
    assert len(world.asana.writes) == 3
    for _ in range(2):
        await world.tick(seconds=30)
    assert len(world.asana.writes) == 8 and (await listing(world))["adding"] == []


async def test_its_due_on_the_day_it_gets_there(world):
    """Obsidian shows only what's due today, so one that waited overnight would otherwise be hidden there."""
    world.asana.status = 503
    await add(world)
    await world.tick(hours=10)   # past midnight in Chicago
    world.asana.status = 200
    await world.tick(hours=1)
    assert named(world, "Vacuum (15)")[0]["due_on"] == "2026-12-13"


async def test_made_but_the_answer_got_lost(world):
    world.asana.lost_answers = {0}
    id = str(uuid4())
    assert (await add(world, id=id)).json() == {"status": "saved"}
    assert (await add(world, id=id)).json() == {"status": "saved"}   # it isn't asked again right away
    await world.tick(minutes=1)
    assert len(named(world, "Vacuum (15)")) == 1
    listed = await listing(world)
    assert listed["adding"] == [] and labels(listed).count("Vacuum") == 1
    assert (await add(world, id=id)).json() == {"status": "added"}


async def test_made_and_completed_in_asana_before_the_next_try(world):
    world.asana.lost_answers = {0}
    await add(world)
    (task,) = named(world, "Vacuum (15)")
    task.update(completed=True, completed_at=world.clock.now.isoformat())
    await world.tick(minutes=1)
    assert len(named(world, "Vacuum (15)")) == 1 and (await listing(world))["adding"] == []
    assert "Vacuum" not in labels(await listing(world))


async def test_two_with_the_same_name_and_both_answers_lost(world):
    world.asana.lost_answers = {0, 1}
    await add(world)
    await add(world)
    await world.tick(minutes=1)
    assert len(named(world, "Vacuum (15)")) == 2
    assert len({gid for gid, in await rows(world, "SELECT task_gid FROM added_tasks WHERE state = 'sent'")}) == 2


async def test_two_with_the_same_name_hours_apart_and_both_answers_lost(world):
    world.asana.lost_answers = {0}
    await add(world)
    world.asana.status = 503
    await world.tick(hours=2)
    world.asana.status = 200
    world.asana.lost_answers.add(len(world.asana.writes))
    await add(world)
    await world.tick(hours=1)
    assert len(named(world, "Vacuum (15)")) == 2 and (await listing(world))["adding"] == []


@pytest.mark.parametrize("asana_down", [True, False])
async def test_the_start_of_the_day_moves_one_whose_answer_got_lost(world, asana_down):
    """Late in the evening the answer gets lost, and nothing is tried until the next morning."""
    async with world.pool.connection() as c:
        await settings.put(c, "new_day", 1)
    await world.tick()
    world.asana.lost_answers = {len(world.asana.writes)}
    await add(world)
    if asana_down:
        world.asana.status = 503
        await world.tick(hours=8)
        world.asana.status = 200
    await world.tick(hours=10)
    await world.tick(hours=1)
    assert [t["due_on"] for t in named(world, "Vacuum (15)")] == ["2026-12-13"]
    assert (await listing(world))["adding"] == []


async def test_moved_in_obsidian_before_the_next_try(world):
    world.asana.lost_answers = {0}
    await add(world)
    (task,) = named(world, "Vacuum (15)")
    await world.sync()
    r = await world.http["plugin"].put(f"/asana/tasks/{task['gid']}", json={"data": {"due_on": "2026-12-13"}})
    assert r.status_code == 200
    await world.tick(minutes=1)
    assert [t["due_on"] for t in named(world, "Vacuum (15)")] == ["2026-12-13"] and (await listing(world))["adding"] == []


async def test_the_next_copy_of_a_repeating_task_isnt_taken_for_it(world):
    world.asana.add("50", "Vacuum (15)", due_on=DAY, repeats_daily=True)
    await world.sync()
    world.asana.status = 503
    await add(world)
    world.asana.status = 200
    await world.parts.asana.complete_task("50")
    world.asana.tasks["500"]["created_at"] = world.clock.now.isoformat(timespec="milliseconds")
    await world.sync()
    await world.tick(minutes=1)
    assert sorted(t["due_on"] for t in named(world, "Vacuum (15)") if not t["completed"]) == [DAY, "2026-12-13"]


async def test_an_older_task_with_the_same_name_isnt_taken_for_it(world):
    """Yesterday's Vacuum is still open, and Asana never heard of the new one."""
    old = (world.clock.now - timedelta(hours=20)).isoformat(timespec="milliseconds")
    world.asana.add("50", "Vacuum (15)", due_on=DAY, created_at=old)
    world.asana.add("51", "Vacuum (15)", due_on="2026-12-13", created_at=world.clock.now.isoformat(timespec="milliseconds"))
    world.asana.status = 503
    await add(world)
    world.asana.status = 200
    await world.tick(minutes=1)
    assert len(world.asana.writes) == 1 and len(named(world, "Vacuum (15)")) == 3


async def test_a_crash_right_after_asana_made_it(world, monkeypatch):
    async def crash(*args):
        raise RuntimeError("the power went out")
    monkeypatch.setattr(adding, "store_new", crash)
    id = str(uuid4())
    assert (await add(world, id=id)).status_code == 500
    monkeypatch.undo()
    assert (await add(world, id=id)).json() == {"status": "saved"}
    await world.restart()
    await world.tick(minutes=1)
    assert len(named(world, "Vacuum (15)")) == 1
    assert await rows(world, "SELECT state, tries FROM added_tasks") == [("sent", 2)]


async def test_a_slow_asana_doesnt_hold_up_the_app(world, monkeypatch):
    monkeypatch.setattr(adding, "REPLY_SECONDS", 0.05)
    world.asana.delay = 0.5
    assert (await add(world)).json() == {"status": "saved"}
    world.asana.delay = 0
    await world.tick(minutes=1)
    assert len(named(world, "Vacuum (15)")) == 1 and (await listing(world))["adding"] == []


async def test_the_next_try_comes_while_the_first_is_still_going(world):
    world.asana.delay = 0.3
    adding_it = asyncio.create_task(add(world))
    await asyncio.sleep(0.15)
    await world.parts.service.adder.run(world.clock.now + timedelta(minutes=2))
    assert (await adding_it).json() == {"status": "added"} and len(world.asana.writes) == 1


async def test_a_copy_that_is_being_taken_doesnt_lose_it(world):
    """That copy was read before the task was made, so writing it must not take the task away again."""
    world.asana.delay = 0.2
    await asyncio.gather(world.sync(), add(world))
    assert "Vacuum" in labels(await listing(world))


async def test_a_list_that_doesnt_show_it_yet_doesnt_take_it_away(world):
    await add(world)
    (task,) = named(world, "Vacuum (15)")
    world.asana.not_listed_yet = {task["gid"]}
    world.clock.advance(minutes=1)
    await world.sync()
    assert "Vacuum" in labels(await listing(world))
    world.clock.advance(minutes=10)   # by now it means that you deleted it
    await world.sync()
    assert "Vacuum" not in labels(await listing(world))


# ---------- Asana won't have it ----------

async def test_asana_refuses_it(world):
    world.asana.refuses = {"Vacuum (15)": 403}
    id = str(uuid4())
    for _ in range(2):
        r = await add(world, id=id)
        assert (r.status_code, r.json()["error"]["code"]) == (409, "not_added")
    assert (await listing(world))["adding"] == [] and await world.asked("notice") == []


async def test_asana_refuses_it_later(world):
    world.asana.status = 503
    await add(world)
    await add(world, "Call mom", None)
    world.asana.status, world.asana.refuses = 200, {"Vacuum (15)": 400}
    await world.tick(minutes=1)
    assert await world.asked("notice") == ['Asana refused to add "Vacuum (15)" (Asana returned 400). The app keeps it on your phone.']
    listed = await listing(world)
    assert [(r["name"], r["minutes"]) for r in listed["refused"]] == [("Vacuum", 15)] and listed["adding"] == []
    assert len(named(world, "Call mom")) == 1, "one that's refused doesn't hold up the next"
    await world.tick(hours=2)
    assert len(await world.asked("notice")) == 1
    await world.tick(days=30)
    assert (await listing(world))["refused"] == []


async def test_with_asana_turned_off(conn):
    async with live_world(conn, lambda asana: None, env={**ENV, "ASANA_ENABLED": "false"}) as w:
        r = await add(w)
        assert (r.status_code, r.json()["error"]["code"]) == (409, "not_added")
        assert (await listing(w))["adding"] == []
        await w.tick(minutes=1)


async def test_one_that_waits_while_asana_is_turned_off_is_kept(world):
    world.asana.status = 503
    id = uuid4()
    await add(world, id=str(id))
    adder = world.parts.service.adder
    asana, adder.asana = adder.asana, None
    assert await adder.add(id, "Vacuum", 15, world.clock.now) is False
    await adder.run(world.clock.advance(hours=1))
    adder.asana, world.asana.status = asana, 200
    await adder.run(world.clock.now)
    assert len(named(world, "Vacuum (15)")) == 1


# ---------- what's asked, and by whom ----------

@pytest.mark.parametrize("wrong", [
    {"id": None}, {"id": "1"}, {"name": None}, {"name": "  "}, {"name": 5}, {"name": "x" * 201}, {"name": "a\0b"},
    {"minutes": 0}, {"minutes": -5}, {"minutes": 1.5}, {"minutes": "15"}, {"minutes": True}, {"minutes": 10**9},
])
async def test_what_it_refuses(world, wrong):
    r = await world.http["app"].post("/v1/tasks", json={"id": str(uuid4()), "name": "Vacuum", "minutes": 15, **wrong})
    assert (r.status_code, r.json()["error"]["code"]) == (400, "bad_field")
    assert world.asana.writes == [] and await rows(world, "SELECT 1 FROM added_tasks") == []


async def test_only_the_app_can_add(world):
    for part in ("watcher", "plugin", "updater"):
        assert (await world.http[part].post("/v1/tasks", json={"id": str(uuid4()), "name": "Vacuum"})).status_code == 403
    assert (await world.http["app"].post("/v1/tasks", headers={"Authorization": "Bearer no"}, json={})).status_code == 401
    assert world.asana.writes == []


async def test_more_than_was_asked_for_never_reaches_asana(world):
    assert (await add(world, assignee="someone", projects=["5"], notes="hi", due_on="2020-01-01")).status_code == 200
    assert set(world.asana.writes[0][1]) == {"name", "due_on", "assignee", "workspace"}


async def test_with_only_some_projects_copied_it_goes_into_the_first(conn):
    async with live_world(conn, lambda asana: None, env={**ENV, "ASANA_PROJECT_GIDS": "77,78"}) as w:
        assert (await add(w)).json() == {"status": "added"}
        assert w.asana.writes[0][1] == {"name": "Vacuum (15)", "due_on": DAY, "assignee": "me", "projects": ["77"]}


async def test_with_projects_and_several_workspaces_a_lost_answer_is_still_found(conn):
    env = {**{k: v for k, v in ENV.items() if k != "ASANA_WORKSPACE_GID"}, "ASANA_PROJECT_GIDS": "77,78"}
    async with live_world(conn, lambda asana: None, env=env) as w:
        w.asana.workspaces = [{"gid": "1", "name": "Home"}, {"gid": "2", "name": "Work"}]
        w.asana.lost_answers = {0}
        await add(w)
        await w.tick(minutes=1)
        assert len(named(w, "Vacuum (15)")) == 1 and (await listing(w))["adding"] == []


async def test_a_login_page_isnt_a_new_task():
    client = AsanaClient("tok", "1", transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html>Sign in</html>")))
    with pytest.raises(AsanaError) as e:
        await client.create_task("Vacuum", DAY)
    assert e.value.transient
    await client.aclose()
