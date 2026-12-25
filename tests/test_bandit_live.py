"""Live mode (nudge_engine = 'bandit'): the choice model picks and the timing model
decides. That the hard limits still hold is in test_nudge.py. Also the knobs and
the evaluation report."""
import re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from assistant import decide, pick, settings
from assistant.bandit import shadow
from assistant.bandit.model import LinearTS
from assistant.bandit.shadow import Bandit, knobs
from assistant.questions import Questions
from tests.helpers import add_task

CHI = ZoneInfo("America/Chicago")


def at(h, m=0, day=12):
    return datetime(2026, 12, day, h, m, tzinfo=CHI).astimezone(timezone.utc)


class Reporter:
    def __init__(self):
        self.reports = []

    async def report(self, where, exc):
        self.reports.append(where)


async def decisions(conn):
    cur = await conn.execute("SELECT model, mode, action, outcome, propensity, sampled_score, slot_start,"
                             " suggestion_id FROM bandit_decisions ORDER BY id")
    return await cur.fetchall()


async def free(conn, bandit, now) -> int:
    """I'm free. Returns the task it suggested."""
    await Questions(CHI, None, None, bandit, None).free(conn, now)
    cur = await conn.execute("SELECT task_id FROM suggestions ORDER BY id DESC LIMIT 1")
    return (await cur.fetchone())["task_id"]


async def nudge(conn, bandit, now) -> decide.Decision:
    """Whether to nudge now, and about what."""
    units, ahead = await pick.candidates(conn, now, CHI)
    decision = await decide.decide(conn, now, units, ahead, False, bandit=bandit)
    await bandit.log_nudge(conn, decision, now, None)
    return decision


@pytest.fixture
async def live(conn):
    await settings.put(conn, "quiet_hours", {"start": "22:30", "end": "07:00"})
    await settings.put(conn, "nudge_engine", "bandit")
    outside = await add_task(conn, "Mow back (20)", due="2026-12-14", category="outside")
    home = await add_task(conn, "Sweep (10)", due="2026-12-14", category="home")
    reporter = Reporter()
    return Bandit(CHI, (41.88, -87.63), reporter, seed=7), reporter, {"outside": outside, "home": home}


async def force(bandit, conn, name, prefer: dict[str, float], firm=1e6):
    """Replace a model with one that's certain of these weights (for steering tests)."""
    learners = await bandit.ensure_loaded(conn, at(12))
    names = learners[name].encoder.names()
    mean = np.zeros(len(names))
    for feature, value in prefer.items():
        mean[names.index(feature)] = value
    learners[name].model = LinearTS(mean, np.full(len(names), firm))


# ---------- choice ----------

async def test_the_choice_model_picks_not_the_weights(conn, live):
    bandit, reporter, ids = live
    # The weighted pick favors the 10-minute Sweep 2 to 1; this model is certain longer is better.
    await force(bandit, conn, "choice", {"log_minutes": 1.0})
    for i in range(10):
        assert await free(conn, bandit, at(15, i)) == ids["outside"]
    logged = await decisions(conn)
    assert {(d["model"], d["mode"]) for d in logged} == {("choice", "live")} and len(logged) == 10
    assert all(0 < d["propensity"] <= 1 and d["sampled_score"] is not None for d in logged) and reporter.reports == []


async def test_the_model_only_chooses_from_the_rules_pool(conn, live):
    bandit, _, ids = live
    await conn.execute("INSERT INTO suggestions (rule, subject_key, sent_at, response, responded_at)"
                       " SELECT 'nudge', 'asana:' || external_id || ':' || due_on, %s, 'dismissed', %s"
                       " FROM tasks WHERE id = %s", (at(9), at(9), ids["outside"]))
    await force(bandit, conn, "choice", {"cat_other": 5.0, "bias": 0.0})
    for i in range(5):
        assert await free(conn, bandit, at(15, i)) == ids["home"]   # the dismissed task never comes back


async def test_a_choice_failure_falls_back_to_the_rules_pick(conn, live, monkeypatch):
    bandit, reporter, _ = live

    def broken(conn_, now, kind):
        async def choose(units, ahead):
            raise RuntimeError("bug")
        return choose
    monkeypatch.setattr(bandit, "chooser", broken)
    assert await free(conn, bandit, at(15)) is not None
    assert reporter.reports == ["the learned nudges (choosing a task)"]
    assert [(d["model"], d["mode"]) for d in await decisions(conn)] == [("choice", "shadow")]


# ---------- timing ----------

async def test_the_timing_model_decides(conn, live):
    bandit, _, _ = live
    assert not (await nudge(conn, bandit, at(11, 30))).nudge   # before the prior's 12:00-22:00 window
    assert (await nudge(conn, bandit, at(15))).nudge
    timing = [d for d in await decisions(conn) if d["model"] == "timing"]
    assert [(d["mode"], d["action"], d["slot_start"]) for d in timing] == \
        [("live", "wait", at(11, 30)), ("live", "send", at(15))]
    assert all(0 < d["propensity"] <= 1 and d["sampled_score"] is not None for d in timing)


async def test_interruption_cost_makes_it_pickier(conn, live):
    bandit, _, _ = live
    await settings.put(conn, "interruption_cost", 1.0)   # above the prior's +0.6 in the window
    assert not (await nudge(conn, bandit, at(15))).nudge


# ---------- knobs ----------

@pytest.mark.parametrize("cost,scale,expected", [
    (None, None, (0.0, 1.0)), (0.3, 2.0, (0.3, 2.0)), (5, 99, (1.0, 3.0)), (-5, 0, (-1.0, 0.1)),
    ("1", "2", (0.0, 1.0)), (True, False, (0.0, 1.0)), (float("nan"), float("nan"), (0.0, 1.0)),
])
async def test_knobs_are_validated(conn, cost, scale, expected):
    if cost is not None:
        await settings.put(conn, "interruption_cost", cost if cost == cost else "NaN")
        await settings.put(conn, "exploration_scale", scale if scale == scale else "NaN")
    assert await knobs(conn) == expected


async def test_an_unreadable_engine_setting_means_rules(conn, live, monkeypatch):
    bandit, reporter, _ = live

    async def boom(conn_):
        raise RuntimeError("bug")
    monkeypatch.setattr(shadow, "engine", boom)
    assert await bandit.live(conn) is False
    assert reporter.reports == ["the learned nudges (reading the engine setting)"]


# ---------- the evaluation report ----------

async def test_the_report_runs_on_a_real_history(conn, live):
    bandit, _, _ = live
    await free(conn, bandit, at(15))
    cur = await conn.execute("SELECT id FROM suggestions")
    await bandit.resolve_suggestion(conn, (await cur.fetchone())["id"], "done", at(15, 5))
    await nudge(conn, bandit, at(9, day=13))
    sql = Path("scripts/bandit_report.sql").read_text()
    statements = [s.strip() for s in re.sub(r"^(\\echo|--).*$", "", sql, flags=re.M).split(";") if s.strip()]
    assert len(statements) == 7
    results = []
    for statement in statements:
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE)\b", statement, re.I)  # read-only
        cur = await conn.execute(statement)
        results.append(await cur.fetchall())
    outcomes = results[1]
    assert any(r["mode"] == "live" and r["led_to_completion"] == 1 for r in outcomes)
    assert {r["model"] for r in results[5]} == {"choice", "timing"}
