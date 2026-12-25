"""The shared decide step, and the log of every decision."""
import random
from collections import Counter
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from assistant import crossed, decide, pick, settings
from assistant.bandit.shadow import Bandit
from assistant.questions import Questions
from tests.fakes import asked
from tests.helpers import add_task

CHI = ZoneInfo("America/Chicago")
NOW = datetime(2026, 12, 12, 20, 0, tzinfo=timezone.utc)


@pytest.fixture
async def units(conn):
    await add_task(conn, "Laundry (60)", gid="1")
    await add_task(conn, "Gym (60)", gid="2", category="health")
    await add_task(conn, "Call mom (30)", gid="3")
    found, _ = await pick.candidates(conn, NOW, CHI)
    return found


def test_the_rules_do_something_else_as_often_as_they_say():
    """The logged chances must be the real ones, or comparing decisions later would be wrong."""
    laundry, gym, call = (pick.Unit({}, name, w, self_running=name == "laundry")
                          for name, w in (("laundry", 1), ("gym", 1), ("call", 2)))
    rng, n = random.Random(7), 40_000
    seen, said = Counter(), {}
    for _ in range(n):
        nudge, chance, unit, options = decide.by_rules([laundry, gym, call], True, 0.05, rng)
        seen[nudge] += 1
        seen[unit.label] += 1
        said[nudge] = chance
        said |= {u.label: c for u, c in options}
    assert said == {True: 0.95, False: 0.05, "laundry": 0.95, "gym": pytest.approx(0.05 / 3), "call": pytest.approx(0.1 / 3)}
    for what, chance in said.items():
        assert seen[what] / n == pytest.approx(chance, abs=0.004), what


async def test_no_exploring_when_it_is_turned_off(conn, units):
    await settings.put(conn, "explore_percent", 0)
    for wanted in (True, False):
        for seed in range(50):
            d = await decide.decide(conn, NOW, units, False, wanted, rng=random.Random(seed))
            assert (d.nudge, d.chance, d.unit.name, d.unit_chance) == (wanted, 1.0, "Laundry", 1.0)


@pytest.mark.parametrize("value,used", [("lots", 10), (-1, 10), (True, 10), (None, 10), (25, 25), (3.7, 3)])
async def test_a_nonsense_setting_counts_as_not_set(conn, value, used):
    await settings.put(conn, "explore_percent", value)
    assert await settings.number(conn, "explore_percent") == used


async def log(conn):
    cur = await conn.execute("SELECT model, mode, action, propensity, id FROM bandit_decisions ORDER BY id")
    return await cur.fetchall()


async def test_a_wait_is_logged_with_everything_it_could_have_picked(conn, units):
    await crossed.record_step(conn, 1, "laundry: started", NOW - timedelta(minutes=50))
    bandit = Bandit(CHI, seed=1)
    d = decide.Decision(False, 0.95, units[0], pick.chances(units, 0.05), extra={"minutes_quiet": 45})
    await bandit.log_nudge(conn, d, NOW, None)
    (row,) = await log(conn)
    assert (row["model"], row["mode"], row["action"]) == ("timing", "shadow", "wait")
    assert row["propensity"] == pytest.approx(0.95)
    cur = await conn.execute("SELECT name, value_num FROM bandit_context WHERE decision_id = %s", (row["id"],))
    knew = {r["name"]: r["value_num"] for r in await cur.fetchall()}
    assert knew["minutes_since_crossed_off"] == 50 and knew["minutes_quiet"] == 45 and knew["local_hour"] == 14
    cur = await conn.execute("SELECT chance, minutes, category, self_running FROM bandit_options ORDER BY position")
    options = await cur.fetchall()
    assert len(options) == 3 and sum(o["chance"] for o in options) == pytest.approx(1)
    assert {(o["minutes"], o["category"], o["self_running"]) for o in options} == {
        (60, None, True), (60, "health", False), (30, None, False)}
    # A wait has no outcome to learn from yet, so it never reaches the models.
    cur = await conn.execute("SELECT count(*) AS n FROM scheduled_events")
    assert (await cur.fetchone())["n"] == 0
    assert "Laundry" not in str(knew) + str(options)   # ids and numbers, no names


async def test_the_log_says_what_got_done_afterwards(conn, units):
    bandit = Bandit(CHI, seed=1)
    wait = decide.Decision(False, 0.95, units[0], pick.chances(units))
    await bandit.log_nudge(conn, wait, NOW, None)
    await bandit.log_nudge(conn, wait, NOW + timedelta(hours=1), None)
    for minutes in (0, 1, 45, 46):    # at the decision itself, inside, the last minute, too late
        await crossed.record_step(conn, minutes, "step", NOW + timedelta(minutes=minutes))
    cur = await conn.execute("SELECT action, crossed_off_after FROM nudge_log ORDER BY made_at")
    assert [tuple(r.values()) for r in await cur.fetchall()] == [("wait", 2), ("wait", 0)]
    await settings.put(conn, "outcome_minutes", 10)
    cur = await conn.execute("SELECT crossed_off_after FROM nudge_log ORDER BY made_at LIMIT 1")
    assert (await cur.fetchone())["crossed_off_after"] == 1


async def test_free_logs_its_options_too(conn, units):
    questions = Questions(CHI, None, None, Bandit(CHI, seed=1), None)
    await questions.free(conn, NOW)
    assert await asked(conn) == ["Start laundry?"]
    cur = await conn.execute("SELECT chance FROM bandit_options ORDER BY chance")
    assert [r["chance"] for r in await cur.fetchall()] == [0, 0, 1]


async def test_the_learned_models_answer_the_same_question(conn, units):
    await settings.put(conn, "nudge_engine", "bandit")
    bandit = Bandit(CHI, seed=1)
    d = await decide.decide(conn, NOW, units, False, False, bandit=bandit)
    assert d.live is not None and d.unit.name == "Laundry"     # your order still holds until they learn it
    assert 0 <= d.chance <= 1 and len(d.options) == 3
    await bandit.log_nudge(conn, d, NOW, None)
    assert {(r["mode"], r["action"]) for r in await log(conn)} >= {("live", "send" if d.nudge else "wait")}


async def test_a_broken_model_falls_back_to_the_rules(conn, units, monkeypatch):
    await settings.put(conn, "nudge_engine", "bandit")
    bandit = Bandit(CHI, seed=1)

    async def broken(*a, **k):
        raise RuntimeError("bug")
    monkeypatch.setattr(bandit, "ensure_loaded", broken)
    d = await decide.decide(conn, NOW, units, False, True, bandit=bandit, rng=random.Random(3))
    assert d.live is None and d.nudge
    await bandit.log_nudge(conn, d, NOW, None)   # logging fails too, and is only reported
    assert await log(conn) == []


async def test_rules_only_mode_logs_nothing(conn, units):
    await settings.put(conn, "nudge_engine", "rules")
    d = await decide.decide(conn, NOW, units, False, True, bandit=Bandit(CHI, seed=1), rng=random.Random(3))
    await Bandit(CHI, seed=1).log_nudge(conn, d, NOW, None)
    assert await log(conn) == []
