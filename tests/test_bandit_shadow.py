"""Shadow mode against real Postgres and the real rules: what gets logged for a nudge
and for I'm free, how each response becomes a reward, the end-of-window check, the
nudge_engine switch, and that a bandit failure never costs a nudge.
Also the priors (do they reproduce the rules?) and the raw context."""
import random
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from assistant import decide, pick, rules, scheduler, settings, weather
from assistant.bandit import priors, shadow
from assistant.bandit.context import base_context, unit_context
from assistant.bandit.features import Encoder
from assistant.bandit.model import LinearTS
from assistant.bandit.shadow import Bandit, slot_start
from assistant.pick import Unit
from assistant.questions import Answer, Questions
from tests.helpers import add_task, sub

CHI = ZoneInfo("America/Chicago")
CHICAGO = (41.88, -87.63)


def at(h, m=0, day=12):
    return datetime(2026, 12, day, h, m, tzinfo=CHI).astimezone(timezone.utc)


async def decisions(conn):
    cur = await conn.execute("SELECT * FROM bandit_decisions ORDER BY id")
    return await cur.fetchall()


async def context_of(conn, decision_id):
    cur = await conn.execute("SELECT name, value_num, value_text FROM bandit_context WHERE decision_id = %s",
                             (decision_id,))
    return {r["name"]: r["value_text"] if r["value_text"] is not None else r["value_num"]
            for r in await cur.fetchall()}


class Reporter:
    def __init__(self):
        self.reports = []

    async def report(self, where, exc):
        self.reports.append((where, type(exc).__name__))


@pytest.fixture
async def setup(conn):
    await settings.put(conn, "quiet_hours", {"start": "22:30", "end": "05:00"})
    # Due in two days, so it's "getting ahead".
    tid = await add_task(conn, "Mow back (20)", due="2026-12-14", category="outside")
    reporter = Reporter()
    return tid, Bandit(CHI, CHICAGO, reporter), reporter


async def suggest(conn, bandit, now=None) -> int:
    """Nudge now, as nudge.py does. Returns the suggestion's id."""
    now = now or at(15)
    units, ahead = await pick.candidates(conn, now, CHI)
    decision = await decide.decide(conn, now, units, ahead, True, bandit=bandit, rng=random.Random(1))
    assert decision.nudge
    cur = await conn.execute("INSERT INTO suggestions (rule, subject_key, sent_at, task_id) VALUES ('nudge', %s, %s, %s)"
                             " RETURNING id", (decision.unit.subject_key, now, decision.unit.task["id"]))
    sid = (await cur.fetchone())["id"]
    await bandit.log_nudge(conn, decision, now, sid)
    return sid


def app(bandit) -> Questions:
    return Questions(CHI, None, None, bandit, None)


# ---------- what gets logged ----------

async def test_a_nudge_logs_timing_and_choice_with_context(conn, setup):
    tid, bandit, reporter = setup
    sid = await suggest(conn, bandit)
    rows = await decisions(conn)
    assert [(d["model"], d["mode"], d["suggestion_id"], d["task_id"]) for d in rows] == \
        [("timing", "shadow", sid, tid), ("choice", "shadow", sid, tid)]
    timing, choice = rows
    assert choice["propensity"] == 1.0 and choice["mean_score"] is not None
    assert timing["action"] == "send" and timing["slot_start"] == at(15)
    raw = await context_of(conn, choice["id"])
    assert raw["category"] == "outside" and raw["minutes"] == 20 and raw["local_hour"] == 15.0
    assert raw["daylight_known"] == 1.0 and raw["dark"] == 0.0 and raw["forecast_fresh"] == 0.0
    # The nudge being logged doesn't count as its own fatigue.
    assert "precip_prob_3h" not in raw and "minutes_since_nudge" not in raw and raw["nudges_today"] == 0
    cur = await conn.execute("SELECT due_at, payload FROM scheduled_events WHERE kind = %s", (shadow.EVENT,))
    event = await cur.fetchone()
    assert event["payload"] == {"suggestion_id": sid}
    assert event["due_at"] == at(15) + shadow.REWARD_WINDOW + shadow.SYNC_GRACE
    assert reporter.reports == []


async def test_free_logs_a_choice_but_no_timing(conn, setup):
    _, bandit, _ = setup
    await add_task(conn, "Sweep (10)", due="2026-12-14", category="home")
    assert await app(bandit).free(conn, at(9)) is not None
    rows = await decisions(conn)
    assert [d["model"] for d in rows] == ["choice"]
    assert 0 < rows[0]["propensity"] < 1   # the weighted pick's own probability


async def test_reminders_are_not_logged(conn, setup):
    _, bandit, _ = setup
    await add_task(conn, "Essay (60)", due_at=at(16))
    chosen = await rules.run_once(conn, app(bandit), at(15), CHI)
    assert chosen.family == "r1"
    assert await decisions(conn) == []


async def test_engine_rules_logs_nothing_and_bad_values_fall_back(conn, setup):
    _, bandit, _ = setup
    for value in ("rules", "nonsense", 7):
        await settings.put(conn, "nudge_engine", value)
        await conn.execute("DELETE FROM suggestions")
        await suggest(conn, bandit)
        assert await decisions(conn) == []


async def test_a_bandit_failure_never_costs_the_nudge(conn, setup, monkeypatch):
    _, bandit, reporter = setup

    async def boom(*a, **k):
        raise RuntimeError("bug")
    monkeypatch.setattr(shadow, "base_context", boom)
    assert await app(bandit).free(conn, at(15)) is not None
    assert await decisions(conn) == []
    assert reporter.reports == [("the learned nudges (logging a nudge)", "RuntimeError")]
    # The suggestion row survived (the savepoint rolled back only the bandit's part).
    cur = await conn.execute("SELECT count(*) AS n FROM suggestions")
    assert (await cur.fetchone())["n"] == 1


# ---------- responses ----------

@pytest.mark.parametrize("outcome,timing_reward,choice_reward", [
    ("done", 1.0, 1.0), ("dismissed", -1.0, -1.0), ("snoozed", -0.25, 0.25),
])
async def test_an_answer_resolves_both_decisions(conn, setup, outcome, timing_reward, choice_reward):
    _, bandit, _ = setup
    sid = await suggest(conn, bandit)
    await bandit.resolve_suggestion(conn, sid, outcome, at(15, 5))
    timing, choice = await decisions(conn)
    assert (choice["outcome"], choice["reward"]) == (outcome, choice_reward)
    assert (timing["outcome"], timing["reward"]) == (outcome, timing_reward)
    assert bandit.learners["choice"].model.n_updates == 1 and bandit.learners["timing"].model.n_updates == 1

    # The window event later finds nothing open; a second answer changes nothing.
    await shadow.Bandit(CHI).reward_handler()(conn, {"payload": {"suggestion_id": sid}}, False, at(18, 20))
    await bandit.resolve_suggestion(conn, sid, "done", at(15, 6))
    assert [d["outcome"] for d in await decisions(conn)] == [outcome, outcome]


async def test_something_else_logs_the_new_pick(conn, setup):
    _, bandit, _ = setup
    await add_task(conn, "Sweep (10)", due="2026-12-14", category="home")
    questions = app(bandit)
    id = await questions.free(conn, at(15))
    await questions.answer(conn, id, Answer(uuid4(), "another", at(15, 2)), at(15, 2))
    first, second = await decisions(conn)
    assert (first["model"], first["outcome"], first["reward"]) == ("choice", "rerolled", -0.5)
    assert (second["model"], second["outcome"]) == ("choice", None) and second["task_id"] != first["task_id"]
    assert (await context_of(conn, second["id"]))["rerolled"] == 1.0


# ---------- the end of the window ----------

async def window_end(conn, bandit, sid, now=None):
    await bandit.reward_handler()(conn, {"payload": {"suggestion_id": sid}}, False, now or at(18, 15))
    return {d["model"]: (d["outcome"], d["reward"]) for d in await decisions(conn)}


async def test_completed_within_the_window(conn, setup):
    tid, bandit, _ = setup
    sid = await suggest(conn, bandit)
    await conn.execute("UPDATE tasks SET completed_at = %s WHERE id = %s", (at(17, 30), tid))
    assert await window_end(conn, bandit, sid) == {"choice": ("completed", 1.0), "timing": ("completed", 1.0)}


async def test_completed_after_the_window_counts_as_ignored(conn, setup):
    tid, bandit, _ = setup
    sid = await suggest(conn, bandit)
    await conn.execute("UPDATE tasks SET completed_at = %s WHERE id = %s", (at(18, 5), tid))
    assert await window_end(conn, bandit, sid) == {"choice": ("ignored", None), "timing": ("ignored", -0.25)}
    assert bandit.learners["choice"].model.n_updates == 0   # no choice signal from being ignored


async def test_a_deleted_task_is_void(conn, setup):
    tid, bandit, _ = setup
    sid = await suggest(conn, bandit)
    await conn.execute("DELETE FROM tasks WHERE id = %s", (tid,))
    assert await window_end(conn, bandit, sid) == {"choice": ("void", None), "timing": ("void", None)}


@pytest.mark.parametrize("payload", [{}, {"suggestion_id": "1"}, {"suggestion_id": True}, {"suggestion_id": 999}])
async def test_window_event_with_bad_payload_does_nothing(conn, setup, payload):
    _, bandit, reporter = setup
    await bandit.reward_handler()(conn, {"payload": payload}, False, at(18))
    assert reporter.reports == []


async def test_window_event_runs_through_the_scheduler_after_a_restart(conn, setup):
    _, bandit, _ = setup
    sid = await suggest(conn, bandit)
    restarted = Bandit(CHI, CHICAGO)   # fresh process: models load from the database
    fired = await scheduler.tick(conn, {shadow.EVENT: restarted.reward_handler()}, at(23), CHI)
    assert fired == 1
    assert {d["outcome"] for d in await decisions(conn)} == {"ignored"}
    assert restarted.learners["timing"].model.n_updates == 1
    _ = sid


# ---------- slots ----------

@pytest.mark.parametrize("minute,expected", [(0, 0), (29, 0), (30, 30), (59, 30)])
def test_slot_start(minute, expected):
    assert slot_start(at(15, minute)) == at(15, expected)


# ---------- the raw context ----------

async def test_base_context_fatigue_counts_today_only(conn):
    await conn.execute("INSERT INTO suggestions (rule, subject_key, sent_at) VALUES ('nudge', 'a', %s)",
                       (at(23, day=11),))
    raw = await base_context(conn, at(9), CHI, None)
    assert raw["nudges_today"] == 0 and "minutes_since_nudge" not in raw
    await conn.execute("INSERT INTO suggestions (rule, subject_key, sent_at, response, responded_at)"
                       " VALUES ('nudge', 'b', %s, 'dismissed', %s), ('r1:3h', 'c', %s, 'none', NULL)",
                       (at(8), at(8, 1), at(8, 30)))
    await conn.execute("UPDATE suggestions SET critical = true WHERE rule = 'r1:3h'")
    raw = await base_context(conn, at(9), CHI, None)
    assert raw["nudges_today"] == 1 and raw["minutes_since_nudge"] == 60.0   # critical ones don't count
    assert raw["recent_negative"] == 1
    cur = await conn.execute("SELECT id FROM suggestions WHERE subject_key = 'b'")
    excluded = await base_context(conn, at(9), CHI, None, exclude_suggestion=(await cur.fetchone())["id"])
    assert excluded["nudges_today"] == 0 and "minutes_since_nudge" not in excluded


@pytest.mark.parametrize("rule, counts", [("nudge", True), ("r1:24h", True), ("r5", True), ("r2", False), ("r3", False),
                                          ("free", False), ("app", False)])
async def test_what_counts_as_a_nudge(conn, rule, counts):
    """Not the brief and the evening's, which come every day, nor what you asked for yourself."""
    await conn.execute("INSERT INTO suggestions (rule, subject_key, sent_at) VALUES (%s, 'a', %s)", (rule, at(8)))
    raw = await base_context(conn, at(9), CHI, None)
    assert (raw["nudges_today"], raw.get("minutes_since_nudge")) == ((1, 60.0) if counts else (0, None))


async def test_base_context_weather_and_daylight(conn):
    raw = await base_context(conn, at(12), CHI, None)
    assert raw["forecast_fresh"] is False and "precip_prob_3h" not in raw
    assert "daylight_known" not in raw and "dark" not in raw
    hours = [weather.ForecastHour(at(12) + timedelta(hours=i), 80.0, 1.0) for i in range(-1, 6)]
    await weather.store(conn, hours, at(12))
    raw = await base_context(conn, at(12), CHI, CHICAGO)
    assert raw["forecast_fresh"] is True and raw["precip_prob_3h"] == pytest.approx(0.8)
    assert raw["daylight_known"] is True and raw["dark"] is False and 200 < raw["minutes_to_sunset"] < 300
    night = await base_context(conn, at(20), CHI, CHICAGO)
    assert night["dark"] is True and night["minutes_to_sunset"] is None


def test_unit_context():
    task = {"id": 1, "category": None, "guessed_category": "home", "trackable": False, "due_on":
            datetime(2026, 12, 11).date(), "subtasks": [sub("a", 5, done=True), sub("b", 5)]}
    raw = unit_context(Unit(task, "x", 12.0, 5), datetime(2026, 12, 12).date(), getting_ahead=False)
    assert raw == {"category": "home", "trackable": False, "has_subtasks": True, "getting_ahead": False,
                   "overdue": True, "rerolled": False, "minutes": 5, "self_running": False}
    raw = unit_context(Unit({**task, "subtasks": []}, "x", 1.0), datetime(2026, 12, 11).date(), True, True)
    assert "minutes" not in raw and raw["overdue"] is False and raw["has_subtasks"] is False


# ---------- priors ----------

ENC = Encoder(("outside", "home"))


def ctx(hour, since=None, today=0, **extra):
    raw = {"local_hour": hour, "weekday": 2, "nudges_today": today, "category": "home",
           "minutes": 15, "daylight_known": True, "dark": False, "minutes_to_sunset": 120}
    raw.update(extra)
    if since is not None:
        raw["minutes_since_nudge"] = since
    return ENC.encode(raw)


def send_rate(model, x, draws=2000):
    return model.send_propensity(x, np.random.default_rng(0), draws=draws)


def test_timing_prior_reproduces_the_first_rule():
    model = LinearTS(*priors.timing(ENC))
    for hour in (13, 15, 17, 20.5):
        assert send_rate(model, ctx(hour)) > 0.9, hour               # in the window, nothing sent yet
        assert send_rate(model, ctx(hour, since=125, today=1)) > 0.9, hour   # just past the 2-hour gap
    # At 2-hour bucket resolution the window is 12:00-22:00, an hour wider than R4's each side.
    for hour in (7, 9, 11.5, 22, 23.5):
        assert send_rate(model, ctx(hour)) < 0.1, hour               # outside the window
    assert send_rate(model, ctx(15, since=30, today=1)) < 0.1         # too soon after a nudge
    assert send_rate(model, ctx(15, since=100, today=1)) < 0.1        # inside the 2-hour gap
    for today in (2, 3, 12):
        assert send_rate(model, ctx(15, since=125, today=today)) > 0.9, today   # it starts without a daily limit


def test_choice_prior_favors_short_tasks_and_leans_against_rain_outdoors():
    model = LinearTS(*priors.choice(ENC))
    rng = np.random.default_rng(1)
    short, long_ = ctx(15, minutes=10), ctx(15, minutes=90)
    assert model.choice_propensity([short, long_], 0, rng, draws=4000) > 0.6
    dry = [ctx(15, category="outside", forecast_fresh=True, precip_prob_3h=0.0), ctx(15, category="home")]
    wet = [ctx(15, category="outside", forecast_fresh=True, precip_prob_3h=0.9), ctx(15, category="home")]
    assert model.choice_propensity(wet, 0, rng, draws=4000) < model.choice_propensity(dry, 0, rng, draws=4000) - 0.2


def test_priors_work_without_an_outdoor_category():
    enc = Encoder(("home",))
    for build in (priors.timing, priors.choice):
        mean, precision = build(enc)
        assert len(mean) == len(precision) == enc.dim and np.all(precision > 0)


async def test_vocabulary_comes_from_tasks_and_logged_decisions(conn, setup):
    _, bandit, _ = setup
    for i in range(3):
        await add_task(conn, f"Rake {i} (15)", due="2026-12-20", category="garden")
    assert "garden" in await shadow.vocabulary(conn)
    assert "outside" not in await shadow.vocabulary(conn)   # only one task so far


async def test_a_failure_while_learning_is_only_reported(conn, setup, monkeypatch):
    _, bandit, reporter = setup
    sid = await suggest(conn, bandit)

    async def boom(*a, **k):
        raise RuntimeError("bug")
    monkeypatch.setattr(bandit.learners["choice"], "resolve", boom)
    assert await bandit.resolve_suggestion(conn, sid, "done", at(15, 5)) == 0
    assert reporter.reports == [("the learned nudges (learning from a response)", "RuntimeError")]
    # Rolled back as a unit: the window event can still resolve both later.
    assert all(d["outcome"] is None for d in await decisions(conn))
