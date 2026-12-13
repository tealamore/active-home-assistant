"""Live mode (nudge_engine = 'bandit'): the choice model picks, the timing model
decides once per slot, and the hard limits still hold however the models
explore. Also /nudges, the /status line, knobs, and the evaluation report."""
import random
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from assistant import rules, settings
from assistant.bandit import shadow
from assistant.bandit.model import LinearTS
from assistant.bandit.shadow import Bandit, knobs
from assistant.commands import nudges, rest, status
from tests.fakes import FakeNotifier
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


async def sent(conn):
    cur = await conn.execute("SELECT rule, sent_at, subject_key FROM suggestions ORDER BY id")
    return await cur.fetchall()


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

async def test_live_r4_is_logged_as_live_with_model_scores(conn, live):
    bandit, reporter, _ = live
    chosen = await rules.run_once(conn, FakeNotifier(), at(15), CHI, bandit=bandit)
    assert chosen.family == "r4"
    choice, timing = await decisions(conn)
    assert (choice["model"], choice["mode"], timing["model"], timing["mode"]) == ("choice", "live", "timing", "live")
    assert 0 < choice["propensity"] <= 1 and choice["sampled_score"] is not None
    assert timing["action"] == "send" and 0 < timing["propensity"] <= 1 and timing["sampled_score"] is not None
    assert reporter.reports == []


async def test_the_choice_model_picks_not_the_weights(conn, live):
    bandit, _, ids = live
    # The weighted pick favors the 10-minute Sweep 2 to 1; this model is certain longer is better.
    await force(bandit, conn, "choice", {"log_minutes": 1.0})
    for i in range(10):
        assert await rules.free(conn, FakeNotifier(), at(15, i), CHI, bandit=bandit) is None
        assert (await sent(conn))[-1]["subject_key"].endswith(":2026-12-14")
        cur = await conn.execute("SELECT task_id FROM suggestions ORDER BY id DESC LIMIT 1")
        assert (await cur.fetchone())["task_id"] == ids["outside"]


async def test_the_model_only_chooses_from_the_rules_pool(conn, live):
    bandit, _, ids = live
    await conn.execute("INSERT INTO suggestions (rule, subject_key, sent_at, response, responded_at)"
                       " SELECT 'r4', 'asana:' || external_id || ':' || due_on, %s, 'dismissed', %s"
                       " FROM tasks WHERE id = %s", (at(9), at(9), ids["outside"]))
    await force(bandit, conn, "choice", {"cat_other": 5.0, "bias": 0.0})
    for i in range(5):
        await rules.free(conn, FakeNotifier(), at(15, i), CHI, bandit=bandit)
        cur = await conn.execute("SELECT task_id FROM suggestions ORDER BY id DESC LIMIT 1")
        assert (await cur.fetchone())["task_id"] == ids["home"]   # the dismissed task never comes back


async def test_free_in_live_mode_logs_a_live_choice_only(conn, live):
    bandit, _, _ = live
    await rules.free(conn, FakeNotifier(), at(9), CHI, bandit=bandit)
    assert [(d["model"], d["mode"]) for d in await decisions(conn)] == [("choice", "live")]


async def test_a_choice_failure_falls_back_to_the_rules_pick(conn, live, monkeypatch):
    bandit, reporter, _ = live

    def broken(conn_, now, kind):
        async def choose(units, ahead):
            raise RuntimeError("bug")
        return choose
    monkeypatch.setattr(bandit, "chooser", broken)
    assert await rules.free(conn, FakeNotifier(), at(15), CHI, bandit=bandit) is None
    assert reporter.reports == ["the learned nudges (choosing a task)"]
    assert [(d["model"], d["mode"]) for d in await decisions(conn)] == [("choice", "shadow")]


# ---------- timing ----------

async def test_timing_waits_outside_the_learned_window_once_per_slot(conn, live):
    bandit, _, _ = live
    notifier = FakeNotifier()
    # 11:30: after the morning brief's hours, before the prior's 12:00-22:00 window.
    assert await rules.run_once(conn, notifier, at(11, 30), CHI, bandit=bandit) is None
    assert [(d["model"], d["action"], d["slot_start"]) for d in await decisions(conn)] == \
        [("timing", "wait", at(11, 30))]
    # The rest of the slot, and a restart in it, don't decide again.
    restarted = Bandit(CHI, None, seed=1)
    for minute in (35, 40, 55):
        await rules.run_once(conn, notifier, at(11, minute), CHI, bandit=restarted)
    assert len(await decisions(conn)) == 1 and notifier.sent == []
    await rules.run_once(conn, notifier, at(12), CHI, bandit=bandit)
    assert [d["slot_start"] for d in await decisions(conn) if d["model"] == "timing"] == [at(11, 30), at(12)]


async def test_interruption_cost_makes_it_pickier(conn, live):
    bandit, _, _ = live
    await settings.put(conn, "interruption_cost", 1.0)   # above the prior's +0.6 in the window
    assert await rules.run_once(conn, FakeNotifier(), at(15), CHI, bandit=bandit) is None
    assert [d["action"] for d in await decisions(conn)] == ["wait"]


async def test_a_timing_failure_sends_nothing_this_run(conn, live, monkeypatch):
    bandit, reporter, _ = live

    async def boom(*a, **k):
        raise RuntimeError("bug")
    monkeypatch.setattr(bandit, "timing_gate", boom)
    notifier = FakeNotifier()
    assert await rules.run_once(conn, notifier, at(15), CHI, bandit=bandit) is None
    assert notifier.sent == [] and reporter.reports == ["the learned nudges (deciding the timing)"]


async def test_deadlines_outrank_suggestions_and_skip_timing(conn, live):
    bandit, _, _ = live
    await add_task(conn, "Essay (60)", due_at=at(16))
    chosen = await rules.run_once(conn, FakeNotifier(), at(15), CHI, bandit=bandit)
    assert chosen.family == "r1" and await decisions(conn) == []


# ---------- hard limits hold whatever the models want ----------

async def test_an_eager_model_still_obeys_quiet_hours_rest_cap_and_spacing(conn, live):
    """A timing model certain that every moment is perfect, run every 5 minutes for two days."""
    bandit, _, _ = live
    await force(bandit, conn, "timing", {"bias": 2.0})
    for i in range(5):
        await add_task(conn, f"Task {i} (5)", due="2026-12-14", category="home")
    notifier = FakeNotifier()
    now = at(0)
    while now < at(0, day=14):
        await rules.run_once(conn, notifier, now, CHI, bandit=bandit)
        now += timedelta(minutes=5)
    times = [s["sent_at"] for s in await sent(conn) if s["rule"] == "r4"]   # the brief is exempt from spacing
    assert times, "the eager model should have sent something"
    for t in times:
        local = t.astimezone(CHI).time()
        assert datetime(2026, 1, 1, 7).time() <= local < datetime(2026, 1, 1, 22, 30).time()   # quiet hours
    for a, b in zip(times, times[1:]):
        assert b - a >= rules.SPACING                                                            # spacing
    per_day = {}
    for t in times:
        per_day[t.astimezone(CHI).date()] = per_day.get(t.astimezone(CHI).date(), 0) + 1
    assert max(per_day.values()) <= 6                                                            # the cap


async def test_rest_mode_blocks_live_suggestions(conn, live):
    bandit, _, _ = live
    await force(bandit, conn, "timing", {"bias": 2.0})
    await rest.set_rest(conn, "2h", at(14), CHI)
    assert await rules.run_once(conn, FakeNotifier(), at(15), CHI, bandit=bandit) is None
    assert await decisions(conn) == []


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


# ---------- /nudges and /status ----------

async def test_nudges_command(conn):
    assert (await nudges.nudges(conn, None)).startswith("Suggestions: shadow.")
    assert (await nudges.nudges(conn, " LEARNED ")).startswith("The learned models pick")
    assert await shadow.engine(conn) == "bandit"
    assert (await nudges.nudges(conn, None)).startswith("Suggestions: learned.")
    assert (await nudges.nudges(conn, "rules")).startswith("Suggestions follow the fixed rules, and nothing")
    assert await shadow.engine(conn) == "rules"
    for junk in ("bandit", "on", "x" * 5000, "learned; DROP TABLE settings"):
        assert await nudges.nudges(conn, junk) == nudges.USAGE
    assert await shadow.engine(conn) == "rules"


async def test_status_shows_the_engine(conn):
    async def last_line():
        return (await status.status(conn, at(12), CHI, None, 0, [])).splitlines()[-1]
    assert await last_line() == "Nudge engine: rules, learning in the background, 0 outcomes learned"
    await settings.put(conn, "nudge_engine", "bandit")
    assert await last_line() == "Nudge engine: learned (live), 0 outcomes learned"
    await settings.put(conn, "nudge_engine", "rules")
    assert await last_line() == "Nudge engine: rules"


# ---------- the evaluation report ----------

async def test_the_report_runs_on_a_real_history(conn, live):
    bandit, _, _ = live
    notifier = FakeNotifier()
    await rules.run_once(conn, notifier, at(15), CHI, bandit=bandit)
    await rules.run_once(conn, notifier, at(9, day=13), CHI, bandit=bandit)
    cur = await conn.execute("SELECT id FROM suggestions LIMIT 1")
    await rules.respond(conn, (await cur.fetchone())["id"], "done", at(15, 5), CHI, bandit)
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


async def test_nudges_command_handler(conn):
    from tests.fakes import FakePool, make_context, make_update
    u = make_update("/nudges learned")
    await nudges.cmd_nudges(u, make_context({"pool": FakePool(conn), "tz": CHI}, args=["learned"]))
    assert u.effective_message.replies[0][0].startswith("The learned models pick")
    u = make_update("/nudges")
    await nudges.cmd_nudges(u, make_context({"pool": FakePool(conn), "tz": CHI}))
    assert u.effective_message.replies[0][0].startswith("Suggestions: learned.")


async def test_an_unreadable_engine_setting_means_rules(conn, live, monkeypatch):
    bandit, reporter, _ = live

    async def boom(conn_):
        raise RuntimeError("bug")
    monkeypatch.setattr(shadow, "engine", boom)
    assert await bandit.live(conn) is False
    assert reporter.reports == ["the learned nudges (reading the engine setting)"]


async def test_a_live_r4_choice_failure_falls_back_to_rule_r4(conn, live, monkeypatch):
    bandit, reporter, _ = live

    def broken(conn_, now, kind):
        async def choose(units, ahead):
            raise RuntimeError("bug")
        return choose
    monkeypatch.setattr(bandit, "chooser", broken)
    chosen = await rules.run_once(conn, FakeNotifier(), at(15), CHI, rng=random.Random(1), bandit=bandit)
    assert chosen.family == "r4" and chosen.extra["live"] is None   # the rules picked, inside R4's window
    assert reporter.reports == ["the learned nudges (choosing a task)"]
    assert {d["mode"] for d in await decisions(conn)} == {"shadow"}
