"""The decision log, rewards, and the persisted models (docs/bandit.md,
"Persistence and restart safety" and "Rewards").

- `log_decision` writes a decision and its raw context. A timing decision for a
  slot that already has one is refused, so a restart can't decide twice.
- `Learner.resolve` turns an outcome into a reward and updates the model, in one
  transaction that locks the model row, so a decision is learned from once.
- `Learner.load` restores the cached model, or rebuilds it from the log when the
  cache is missing, unusable, or was made by a different encoder.

Forgetting is applied per UTC day, on resolve and on load, and a rebuild
replays it on the same days, so a rebuilt model equals the incremental one.
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
from collections.abc import Callable, Mapping
from datetime import date, datetime, timezone

import numpy as np
from psycopg.types.json import Jsonb

from .features import ENCODER_VERSION, Encoder
from .model import LinearTS, ModelStateError

log = logging.getLogger(__name__)

MODELS = ("timing", "choice")
MODES = ("shadow", "live")
HALF_LIFE_DAYS = 60
MAX_TEXT = 200
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

# (timing reward, choice reward) per outcome. None means "no update" for that model.
REWARDS: dict[str, tuple[float | None, float | None]] = {
    "done": (1.0, 1.0),
    "completed": (1.0, 1.0),       # the task or a subtask was completed within the window
    "rerolled": (0.5, -0.5),       # Pick another: the moment was fine, the task wasn't
    "snoozed": (-0.25, 0.25),      # the task was fine, the moment wasn't
    "dismissed": (-1.0, -1.0),
    "ignored": (-0.25, None),      # maybe not seen: says something about timing, nothing about the task
    "void": (None, None),          # the task went away before the window ended
}

Prior = Callable[[Encoder], tuple[np.ndarray, np.ndarray]]


def reward_for(model: str, outcome: str) -> float | None:
    if model not in MODELS or outcome not in REWARDS:
        raise ValueError("unknown model or outcome")
    return REWARDS[outcome][MODELS.index(model)]


def _utc_day(moment: datetime) -> date:
    return moment.astimezone(timezone.utc).date()


def _context_rows(raw: Mapping) -> list[tuple[str, float | None, str | None]]:
    rows = []
    for name, value in raw.items():
        if not isinstance(name, str) or not _NAME.match(name):
            raise ValueError("context names must be short snake_case")
        if value is None:
            rows.append((name, None, None))
        elif isinstance(value, bool):
            rows.append((name, 1.0 if value else 0.0, None))
        elif isinstance(value, (int, float)):
            number = float(value)
            # Postgres can store NaN and inf, but they'd poison the replay; store them as unknown.
            if math.isfinite(number):
                rows.append((name, number, None))
        elif isinstance(value, str):
            rows.append((name, None, value[:MAX_TEXT]))
        else:
            raise ValueError("context values must be numbers, booleans, text or None")
    return rows


async def log_decision(conn, *, model: str, made_at: datetime, mode: str, action: str, raw: Mapping,
                       slot_start: datetime | None = None, task_id: int | None = None,
                       suggestion_id: int | None = None, propensity: float | None = None,
                       sampled_score: float | None = None, mean_score: float | None = None) -> int | None:
    """Write one decision and its raw context. Returns its id, or None if this timing slot
    was already decided. Runs in the caller's transaction if there is one."""
    if model not in MODELS or mode not in MODES:
        raise ValueError("unknown model or mode")
    if (slot_start is not None) != (model == "timing"):
        raise ValueError("timing decisions need a slot, choices don't have one")
    rows = _context_rows(raw)
    async with conn.transaction():
        cur = await conn.execute(
            "INSERT INTO bandit_decisions (model, slot_start, made_at, encoder_version, mode, action, task_id,"
            " suggestion_id, propensity, sampled_score, mean_score)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (slot_start) WHERE model = 'timing' DO NOTHING RETURNING id",
            (model, slot_start, made_at, ENCODER_VERSION, mode, action[:MAX_TEXT], task_id, suggestion_id,
             propensity, sampled_score, mean_score))
        row = await cur.fetchone()
        if row is None:
            return None
        if rows:
            names, nums, texts = zip(*rows)
            await conn.execute(
                "INSERT INTO bandit_context (decision_id, name, value_num, value_text)"
                " SELECT %s, n, v, t FROM unnest(%s::text[], %s::float8[], %s::text[]) AS u(n, v, t)",
                (row["id"], list(names), list(nums), list(texts)))
    return row["id"]


async def log_options(conn, decision_id: int, options: list) -> None:
    """What a decision could have picked: (pick.Unit, chance) pairs."""
    rows = [{"position": i, "task_id": u.task.get("id"), "chance": min(max(float(chance), 0.0), 1.0),
             "minutes": u.minutes, "category": u.task.get("category") or u.task.get("guessed_category"),
             "self_running": u.self_running, "trackable": bool(u.task.get("trackable")),
             "has_subtasks": bool(u.subtask)} for i, (u, chance) in enumerate(options)]
    await conn.execute(
        "INSERT INTO bandit_options SELECT %s, x.* FROM jsonb_to_recordset(%s) AS x(position int, task_id bigint,"
        " chance real, minutes int, category text, self_running boolean, trackable boolean, has_subtasks boolean)",
        (decision_id, Jsonb(rows)))


async def load_contexts(conn, decision_ids: list[int]) -> dict[int, dict]:
    """The raw contexts back, as the encoder reads them: absent names stay absent."""
    cur = await conn.execute(
        "SELECT decision_id, name, value_num, value_text FROM bandit_context WHERE decision_id = ANY(%s)",
        (list(decision_ids),))
    out: dict[int, dict] = {i: {} for i in decision_ids}
    for r in await cur.fetchall():
        out[r["decision_id"]][r["name"]] = r["value_text"] if r["value_text"] is not None else r["value_num"]
    return out


class Learner:
    """One persisted model ('timing' or 'choice')."""

    def __init__(self, name: str, encoder: Encoder, prior: Prior, half_life_days: float = HALF_LIFE_DAYS):
        if name not in MODELS:
            raise ValueError("unknown model")
        self.name, self.encoder, self.prior, self.half_life_days = name, encoder, prior, half_life_days
        self.model: LinearTS | None = None
        self.forgotten_through: date | None = None

    def _fresh(self) -> LinearTS:
        mean, precision = self.prior(self.encoder)
        return LinearTS(mean, precision)

    def fingerprint(self) -> str:
        """The encoder's fingerprint plus the prior's: a cache made with either one different is rebuilt."""
        mean, precision = self.prior(self.encoder)
        digest = hashlib.sha256(np.asarray(mean, "<f8").tobytes() + np.asarray(precision, "<f8").tobytes())
        return f"{self.encoder.fingerprint()}-{digest.hexdigest()[:16]}"

    def _advance(self, model: LinearTS, through: date, day: date) -> date:
        """Apply forgetting for the days from `through` to `day`. Returns the new 'forgotten through'."""
        if day > through:
            model.forget_days((day - through).days, self.half_life_days)
            return day
        return through

    async def load(self, conn, now: datetime) -> str:
        """Restore the cache, or rebuild. Returns 'loaded' or 'rebuilt'. Raises ModelStateError
        if even a rebuild fails, so the caller can fall back to the rules."""
        today = _utc_day(now)
        cur = await conn.execute("SELECT * FROM bandit_models WHERE model = %s", (self.name,))
        row = await cur.fetchone()
        if row is not None and row["encoder_fingerprint"] == self.fingerprint():
            model = self._fresh()
            try:
                model.load_bytes(bytes(row["precision_matrix"]), bytes(row["b_vector"]), row["n_updates"])
                model.mean()  # proves the factorization works
            except ModelStateError as e:
                log.warning("%s model cache unusable (%s); rebuilding from the log", self.name, e)
            else:
                through = self._advance(model, row["forgotten_through"], today)
                await self._save(conn, model, through, now)
                self.model, self.forgotten_through = model, through
                return "loaded"
        await self.rebuild(conn, now)
        return "rebuilt"

    async def rebuild(self, conn, now: datetime) -> None:
        """Replay every resolved decision in order, with forgetting on the same days."""
        cur = await conn.execute(
            "SELECT id, outcome, resolved_at FROM bandit_decisions"
            " WHERE model = %s AND resolved_at IS NOT NULL ORDER BY resolved_at, id", (self.name,))
        decisions = [d for d in await cur.fetchall() if reward_for(self.name, d["outcome"]) is not None]
        contexts = await load_contexts(conn, [d["id"] for d in decisions])
        model = self._fresh()
        through = _utc_day(decisions[0]["resolved_at"]) if decisions else _utc_day(now)
        for d in decisions:
            through = self._advance(model, through, _utc_day(d["resolved_at"]))
            model.update(self.encoder.encode(contexts[d["id"]]), reward_for(self.name, d["outcome"]))
        through = self._advance(model, through, _utc_day(now))
        model.mean()  # raises ModelStateError if the result is unusable
        await self._save(conn, model, through, now)
        self.model, self.forgotten_through = model, through
        log.info("rebuilt the %s model from %d decisions", self.name, len(decisions))

    async def _save(self, conn, model: LinearTS, through: date, now: datetime) -> None:
        precision, b_vector = model.to_bytes()
        await conn.execute(
            "INSERT INTO bandit_models (model, encoder_fingerprint, dim, precision_matrix, b_vector, n_updates,"
            " forgotten_through, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (model) DO UPDATE SET encoder_fingerprint = EXCLUDED.encoder_fingerprint,"
            " dim = EXCLUDED.dim, precision_matrix = EXCLUDED.precision_matrix, b_vector = EXCLUDED.b_vector,"
            " n_updates = EXCLUDED.n_updates, forgotten_through = EXCLUDED.forgotten_through,"
            " updated_at = EXCLUDED.updated_at",
            (self.name, self.fingerprint(), model.dim, precision, b_vector, model.n_updates, through, now))

    async def resolve(self, conn, decision_id: int, outcome: str, now: datetime) -> bool:
        """Record the outcome and learn from it, once. Returns False if the decision doesn't exist,
        belongs to the other model, or was already resolved."""
        if self.model is None:
            raise RuntimeError("load() the learner first")
        reward = reward_for(self.name, outcome)
        async with conn.transaction():
            # The lock serializes resolves, so state is always read after the previous one committed.
            cur = await conn.execute("SELECT * FROM bandit_models WHERE model = %s FOR UPDATE", (self.name,))
            row = await cur.fetchone()
            cur = await conn.execute(
                "UPDATE bandit_decisions SET outcome = %s, reward = %s, resolved_at = %s"
                " WHERE id = %s AND model = %s AND resolved_at IS NULL RETURNING id",
                (outcome, reward, now, decision_id, self.name))
            if await cur.fetchone() is None:
                return False
            if reward is None:
                return True
            model = self._fresh()
            model.load_bytes(bytes(row["precision_matrix"]), bytes(row["b_vector"]), row["n_updates"])
            through = self._advance(model, row["forgotten_through"], _utc_day(now))
            context = (await load_contexts(conn, [decision_id]))[decision_id]
            model.update(self.encoder.encode(context), reward)
            await self._save(conn, model, through, now)
        self.model, self.forgotten_through = model, through
        return True
