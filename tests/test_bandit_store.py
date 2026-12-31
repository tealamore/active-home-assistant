"""The decision log and persisted models, against real Postgres: restarts,
duplicate and racing rewards, corrupt caches, encoder changes, and forgetting
across days. The rebuilt model must always equal the incremental one."""
import asyncio
import math
from datetime import datetime, timedelta, timezone

import numpy as np
import psycopg
import pytest
from psycopg.rows import dict_row

from assistant.bandit import store
from assistant.bandit.features import Encoder
from assistant.bandit.store import REWARDS, Learner, load_contexts, log_decision, reward_for
from tests.conftest import TEST_DB

NOW = datetime(2026, 12, 12, 21, 0, tzinfo=timezone.utc)
ENC = Encoder(("outside", "home"))


def prior(encoder):
    return np.zeros(encoder.dim), np.full(encoder.dim, 2.0)


def raw(hour=15.0, category="home", **extra):
    return {"local_hour": hour, "category": category, "minutes": 20, "daylight_known": True,
            "dark": False, "minutes_to_sunset": 90, **extra}


async def decide(conn, model="choice", made_at=NOW, **kw):
    kw.setdefault("raw", raw())
    if model == "timing":
        kw.setdefault("slot_start", made_at)
    return await log_decision(conn, model=model, made_at=made_at, mode="shadow", action=kw.pop("action", "x"), **kw)


async def loaded(conn, name="choice", encoder=ENC, now=NOW):
    learner = Learner(name, encoder, prior)
    await learner.load(conn, now)
    return learner


# ---------- the log ----------

async def test_context_round_trip_keeps_absent_and_none_apart(conn):
    original = {"local_hour": 15.5, "dark": True, "rerolled": False, "category": "x" * 500,
                "minutes_to_sunset": None, "nudges_today": 2, "precip_prob_3h": math.nan}
    i = await decide(conn, raw=original)
    back = (await load_contexts(conn, [i]))[i]
    assert back["local_hour"] == 15.5 and back["dark"] == 1.0 and back["rerolled"] == 0.0
    assert back["category"] == "x" * store.MAX_TEXT
    assert "minutes_to_sunset" in back and back["minutes_to_sunset"] is None
    assert "precip_prob_3h" not in back        # NaN is stored as unknown
    assert "forecast_fresh" not in back
    # The encoder reads the stored context exactly as it read the original (NaN was already "unknown").
    assert ENC.encode(back) == ENC.encode({**original, "category": back["category"]})


@pytest.mark.parametrize("bad", [{"Bad Name": 1}, {"x" * 70: 1}, {"1st": 1}, {"ok": [1, 2]}, {"ok": {"a": 1}},
                                 {"ok": b"bytes"}, {5: 1}, {"drop_table;--": 1}])
async def test_bad_context_is_refused_and_nothing_is_written(conn, bad):
    with pytest.raises(ValueError):
        await decide(conn, raw=bad)
    cur = await conn.execute("SELECT count(*) AS n FROM bandit_decisions")
    assert (await cur.fetchone())["n"] == 0


async def test_one_timing_decision_per_slot(conn):
    first = await decide(conn, "timing", action="send")
    assert first is not None
    assert await decide(conn, "timing", action="wait") is None   # e.g. after a restart mid-slot
    assert await decide(conn, "timing", made_at=NOW + timedelta(minutes=30)) is not None
    # Choices have no slot and are never deduplicated.
    assert await decide(conn) != await decide(conn)


async def test_slot_rules_and_names_are_checked(conn):
    with pytest.raises(ValueError):
        await decide(conn, "choice", slot_start=NOW)
    with pytest.raises(ValueError):
        await log_decision(conn, model="timing", made_at=NOW, mode="shadow", action="send", raw={})
    with pytest.raises(ValueError):
        await log_decision(conn, model="other", made_at=NOW, mode="shadow", action="x", raw={})
    with pytest.raises(ValueError):
        await log_decision(conn, model="choice", made_at=NOW, mode="sometimes", action="x", raw={})


async def test_every_outcome_fits_the_schema(conn):
    for outcome in REWARDS:
        i = await decide(conn)
        await conn.execute("UPDATE bandit_decisions SET outcome = %s, resolved_at = %s WHERE id = %s",
                           (outcome, NOW, i))
    with pytest.raises(psycopg.errors.CheckViolation):
        await conn.execute("UPDATE bandit_decisions SET outcome = 'meh', resolved_at = %s WHERE id = %s", (NOW, i))


def test_reward_table():
    assert reward_for("timing", "rerolled") == 0.5 and reward_for("choice", "rerolled") == -0.5
    assert reward_for("choice", "ignored") is None and reward_for("timing", "void") is None
    for timing, choice in REWARDS.values():
        assert all(r is None or -1 <= r <= 1 for r in (timing, choice))
    with pytest.raises(ValueError):
        reward_for("choice", "meh")
    with pytest.raises(ValueError):
        reward_for("other", "done")


# ---------- resolving ----------

async def test_resolve_learns_once(conn):
    learner = await loaded(conn)
    i = await decide(conn)
    assert await learner.resolve(conn, i, "done", NOW)
    assert learner.model.n_updates == 1
    assert not await learner.resolve(conn, i, "dismissed", NOW)   # duplicate delivery
    assert learner.model.n_updates == 1
    cur = await conn.execute("SELECT outcome, reward FROM bandit_decisions WHERE id = %s", (i,))
    assert await cur.fetchone() == {"outcome": "done", "reward": 1.0}


async def test_resolve_ignores_other_models_and_missing_decisions(conn):
    learner = await loaded(conn, "choice")
    timing = await decide(conn, "timing")
    assert not await learner.resolve(conn, timing, "done", NOW)
    assert not await learner.resolve(conn, 999_999, "done", NOW)
    assert learner.model.n_updates == 0


async def test_no_update_outcomes_resolve_without_learning(conn):
    choice = await loaded(conn, "choice")
    a, b = await decide(conn), await decide(conn)
    assert await choice.resolve(conn, a, "ignored", NOW)   # no choice signal
    assert await choice.resolve(conn, b, "void", NOW)
    assert choice.model.n_updates == 0
    cur = await conn.execute("SELECT count(*) AS n FROM bandit_decisions WHERE resolved_at IS NOT NULL")
    assert (await cur.fetchone())["n"] == 2


async def test_resolve_before_load_is_a_bug(conn):
    with pytest.raises(RuntimeError):
        await Learner("choice", ENC, prior).resolve(conn, 1, "done", NOW)


async def test_the_learning_moves_the_right_way(conn):
    learner = await loaded(conn)
    outside, home = raw(category="outside"), raw(category="home")
    for _ in range(10):
        await learner.resolve(conn, await decide(conn, raw=outside), "dismissed", NOW)
        await learner.resolve(conn, await decide(conn, raw=home), "done", NOW)
    mean = learner.model.mean()
    assert mean @ ENC.encode(home) > 0.5 > -0.5 > mean @ ENC.encode(outside)


async def _second_connection():
    return await psycopg.AsyncConnection.connect(TEST_DB, row_factory=dict_row, autocommit=True)


async def test_racing_resolves_of_one_decision_count_once(conn):
    """A Done tap and the window event at the same moment."""
    learner = await loaded(conn)
    i = await decide(conn)
    await conn.commit()
    a, b = await _second_connection(), await _second_connection()
    try:
        results = await asyncio.gather(learner.resolve(a, i, "done", NOW), learner.resolve(b, i, "dismissed", NOW))
        assert sorted(results) == [False, True]
        await Learner("choice", ENC, prior).load(a, NOW)
        cur = await a.execute("SELECT n_updates FROM bandit_models WHERE model = 'choice'")
        assert (await cur.fetchone())["n_updates"] == 1
    finally:
        await a.close()
        await b.close()


async def test_racing_resolves_of_two_decisions_lose_nothing(conn):
    learner = await loaded(conn)
    ids = [await decide(conn) for _ in range(6)]
    await conn.commit()
    connections = [await _second_connection() for _ in ids]
    try:
        await asyncio.gather(*(learner.resolve(c, i, "done", NOW) for c, i in zip(connections, ids)))
        fresh = await loaded(connections[0])
        assert fresh.model.n_updates == 6
    finally:
        for c in connections:
            await c.close()


# ---------- loading and rebuilding ----------

async def test_first_load_starts_at_the_prior(conn):
    learner = Learner("timing", ENC, prior)
    assert await learner.load(conn, NOW) == "rebuilt"
    assert learner.model.n_updates == 0 and np.allclose(learner.model.mean(), 0)
    cur = await conn.execute("SELECT dim, encoder_fingerprint FROM bandit_models WHERE model = 'timing'")
    assert await cur.fetchone() == {"dim": ENC.dim, "encoder_fingerprint": learner.fingerprint()}
    assert learner.fingerprint().startswith(ENC.fingerprint())


async def test_a_changed_prior_rebuilds(conn):
    learner = await loaded(conn)
    await _history(conn, learner)

    def firmer(encoder):
        return np.zeros(encoder.dim), np.full(encoder.dim, 9.0)
    changed = Learner("choice", ENC, firmer)
    assert changed.fingerprint() != learner.fingerprint()
    assert await changed.load(conn, NOW + timedelta(days=9, hours=2)) == "rebuilt"
    expected = Learner("choice", ENC, firmer)
    await expected.rebuild(conn, NOW + timedelta(days=9, hours=2))
    assert np.allclose(changed.model.A, expected.model.A)


async def _history(conn, learner, days=(0, 0, 2, 9)):
    """Resolve decisions on several days so forgetting is part of the history."""
    outcomes = ["done", "dismissed", "rerolled", "snoozed", "completed", "ignored"]
    for n, day in enumerate(days):
        moment = NOW + timedelta(days=day)
        i = await decide(conn, made_at=moment, raw=raw(hour=9 + n, category=("outside", "home", "garden")[n % 3]))
        await learner.resolve(conn, i, outcomes[n % len(outcomes)], moment + timedelta(hours=1))


async def test_restart_loads_the_same_model(conn):
    learner = await loaded(conn)
    await _history(conn, learner)
    later = NOW + timedelta(days=9, hours=2)
    restarted = Learner("choice", ENC, prior)
    assert await restarted.load(conn, later) == "loaded"
    assert np.allclose(restarted.model.A, learner.model.A) and np.allclose(restarted.model.b, learner.model.b)


async def test_rebuild_equals_incremental_including_forgetting(conn):
    learner = await loaded(conn)
    await _history(conn, learner, days=(0, 1, 1, 4, 30, 31))
    later = NOW + timedelta(days=40)
    restarted = Learner("choice", ENC, prior)
    await restarted.load(conn, later)               # incremental, then 9 more days forgotten
    rebuilt = Learner("choice", ENC, prior)
    await rebuilt.rebuild(conn, later)
    assert np.allclose(rebuilt.model.A, restarted.model.A)
    assert np.allclose(rebuilt.model.b, restarted.model.b)
    assert rebuilt.forgotten_through == restarted.forgotten_through == later.date()


async def test_downtime_forgets_once_not_twice(conn):
    learner = await loaded(conn)
    await _history(conn, learner, days=(0,))
    after = NOW + timedelta(days=60)
    first = Learner("choice", ENC, prior)
    await first.load(conn, after)
    second = Learner("choice", ENC, prior)
    await second.load(conn, after)                  # a second restart the same day
    assert np.allclose(first.model.A, second.model.A)


@pytest.mark.parametrize("corruption", [
    "UPDATE bandit_models SET precision_matrix = '\\x00'",
    "UPDATE bandit_models SET b_vector = decode(repeat('000000000000f87f', dim), 'hex')",
    "UPDATE bandit_models SET precision_matrix = decode(repeat('00', dim * dim * 8), 'hex')",
    "UPDATE bandit_models SET n_updates = -1",
])
async def test_corrupt_cache_is_rebuilt_from_the_log(conn, corruption):
    learner = await loaded(conn)
    await _history(conn, learner)
    expected_A = learner.model.A.copy()
    await conn.execute(corruption)
    restarted = Learner("choice", ENC, prior)
    assert await restarted.load(conn, NOW + timedelta(days=9, hours=2)) == "rebuilt"
    assert np.allclose(restarted.model.A, expected_A)


async def test_new_vocabulary_rebuilds_and_backfills(conn):
    """A category that was 'other' gets its own feature; old decisions light it up on replay."""
    learner = await loaded(conn)
    await _history(conn, learner)   # includes 'garden', which ENC maps to 'other'
    bigger = Encoder(("outside", "home", "garden"))
    grown = Learner("choice", bigger, prior)
    assert await grown.load(conn, NOW + timedelta(days=9, hours=2)) == "rebuilt"
    assert grown.model.dim == bigger.dim and grown.model.n_updates == learner.model.n_updates
    garden = bigger.names().index("cat_garden")
    assert grown.model.A[garden, garden] > 2.0   # learned from the logged garden decisions, not just prior


async def test_each_model_has_its_own_cache(conn):
    choice, timing = await loaded(conn, "choice"), await loaded(conn, "timing")
    i = await decide(conn, "timing")
    await timing.resolve(conn, i, "ignored", NOW)
    assert timing.model.n_updates == 1 and choice.model.n_updates == 0
    assert (await loaded(conn, "choice")).model.n_updates == 0


def test_there_are_only_two_models():
    with pytest.raises(ValueError):
        Learner("mood", ENC, prior)
