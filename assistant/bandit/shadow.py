"""The learned suggestions, in two modes (the `nudge_engine` setting):

- 'shadow' (the default): the rules pick every task and the model watches.
- 'bandit': the choice model picks the task, for I'm free, Something else and
  the one notification in a game or video (sessions.py).
- 'rules': nothing is logged or learned.

There was a second model, for when to nudge. Nothing nudges by itself any more, so
nothing asks it, and what it still had to learn from stays as it is in the log.

Each suggestion is logged as a decision with its raw context, and its outcome
becomes a reward:

- an answer in the app resolves it at once;
- otherwise a `bandit_reward` event at the end of the window checks whether
  the task was completed in time ('completed'), went away ('void'), or not
  ('ignored').

Every entry point runs in a savepoint, and an error is reported and
swallowed: logging can't lose a nudge, and a failure while live falls back to
the rules.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

import numpy as np

from .. import scheduler, settings, tasks
from . import priors
from .context import base_context, unit_context
from .features import Encoder, build_vocabulary
from .store import Learner, log_decision, log_options

log = logging.getLogger(__name__)

ENGINES = ("rules", "shadow", "bandit")
DEFAULT_ENGINE = "shadow"
REWARD_WINDOW = timedelta(hours=3)
SYNC_GRACE = timedelta(minutes=15)   # a completion inside the window may reach us on a later sync
EVENT = "bandit_reward"


async def engine(conn) -> str:
    value = await settings.get(conn, "nudge_engine", DEFAULT_ENGINE)
    if value not in ENGINES:
        log.warning("unknown nudge_engine setting; using rules only")
        return "rules"
    return value


async def vocabulary(conn) -> tuple[str, ...]:
    """Categories from tasks (so 'outside' is known on day one) and from logged decisions."""
    cur = await conn.execute(
        "SELECT category, count(*) AS n FROM ("
        "  SELECT COALESCE(category, guessed_category) AS category FROM tasks"
        "  UNION ALL SELECT value_text FROM bandit_context WHERE name = 'category'"
        ") c WHERE category IS NOT NULL GROUP BY category")
    return build_vocabulary({r["category"]: r["n"] for r in await cur.fetchall()})


async def exploration_scale(conn) -> float:
    """How much it tries things, from settings, clamped to a sane range."""
    value = await settings.get(conn, "exploration_scale", 1.0)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return 1.0
    return min(3.0, max(0.1, float(value)))


class Bandit:
    def __init__(self, tz, location: tuple[float, float] | None = None, reporter=None, seed=None):
        self.tz, self.location, self.reporter = tz, location, reporter
        self.learners: dict[str, Learner] | None = None
        self.rng = np.random.default_rng(seed)

    # ---------- live mode ----------

    async def live(self, conn) -> bool:
        try:
            return await engine(conn) == "bandit"
        except Exception as e:
            await self._report("reading the engine setting", e)
            return False

    async def guarded(self, conn, what: str, coro):
        """Run a live step in a savepoint. On any error: report, roll back, return None."""
        try:
            async with conn.transaction():
                return await coro
        except Exception as e:
            await self._report(what, e)
            return None

    def chooser(self, conn, now: datetime, kind: str):
        """Thompson-sample the choice model over the rules' pool."""
        async def choose(units, ahead):
            learners = await self.ensure_loaded(conn, now)
            scale = await exploration_scale(conn)
            base = await base_context(conn, now, self.tz, self.location)
            day = now.astimezone(self.tz).date()
            raws = [{**base, **unit_context(u, day, ahead, rerolled=kind == "another")} for u in units]
            model, encoder = learners["choice"].model, learners["choice"].encoder
            rows = [encoder.encode(raw) for raw in raws]
            i, sampled, mean = model.choose(rows, self.rng, scale)
            propensity = model.choice_propensity(rows, i, self.rng, scale)
            return units[i], {"raw": raws[i], "propensity": propensity, "sampled": float(sampled[i]),
                              "mean": float(mean[i])}
        return choose

    # ---------- logging and learning ----------

    async def _report(self, what: str, exc: Exception) -> None:
        log.warning("learned nudges: %s failed: %s", what, type(exc).__name__)
        if self.reporter is not None:
            await self.reporter.report(f"the learned nudges ({what})", exc)

    async def ensure_loaded(self, conn, now: datetime) -> dict[str, Learner]:
        if self.learners is None:
            encoder = Encoder(await vocabulary(conn))
            learner = Learner("choice", encoder, priors.choice)
            await learner.load(conn, now)
            self.learners = {"choice": learner}
        return self.learners

    async def log_choice(self, conn, candidate, suggestion_id: int, now: datetime, kind: str) -> None:
        """Log what was suggested. Never fails."""
        try:
            async with conn.transaction():
                await self._record(conn, candidate, suggestion_id, now, kind)
        except Exception as e:
            await self._report("logging a nudge", e)

    async def _record(self, conn, candidate, suggestion_id: int, now: datetime, kind: str) -> None:
        if await engine(conn) == "rules":
            return
        unit, live = candidate.extra["unit"], candidate.extra["live"]
        learners = await self.ensure_loaded(conn, now)
        if live is not None:  # the model chose: log exactly what it saw
            raw, mode, sampled = live["raw"], "live", live["sampled"]
        else:
            day = now.astimezone(self.tz).date()
            raw = await base_context(conn, now, self.tz, self.location, exclude_suggestion=suggestion_id)
            raw.update(unit_context(unit, day, candidate.extra["getting_ahead"],
                                    rerolled=kind == "another"))
            mode, sampled = "shadow", None
        x = learners["choice"].encoder.encode(raw)
        common = dict(made_at=now, mode=mode, raw=raw, task_id=unit.task.get("id"), suggestion_id=suggestion_id)
        choice = await log_decision(conn, model="choice", action=candidate.subject_key,
                                    propensity=candidate.extra["propensity"], sampled_score=sampled,
                                    mean_score=float(learners["choice"].model.mean() @ x), **common)
        await log_options(conn, choice, candidate.extra["options"])
        await scheduler.schedule(conn, EVENT, now + REWARD_WINDOW + SYNC_GRACE, {"suggestion_id": suggestion_id})

    async def resolve_suggestion(self, conn, suggestion_id: int, outcome: str, now: datetime) -> int:
        """Resolve every open decision for this suggestion. Returns how many were resolved."""
        try:
            async with conn.transaction():
                return await self._resolve(conn, suggestion_id, outcome, now)
        except Exception as e:
            await self._report("learning from a response", e)
            return 0

    async def _resolve(self, conn, suggestion_id: int, outcome: str, now: datetime) -> int:
        cur = await conn.execute(
            "SELECT id FROM bandit_decisions WHERE suggestion_id = %s AND model = 'choice' AND resolved_at IS NULL ORDER BY id",
            (suggestion_id,))
        open_decisions = await cur.fetchall()
        if not open_decisions:
            return 0
        learners = await self.ensure_loaded(conn, now)
        resolved = 0
        for d in open_decisions:
            resolved += await learners["choice"].resolve(conn, d["id"], outcome, now)
        return resolved

    def reward_handler(self):
        """The end of the reward window: completed in time, gone, or ignored."""
        async def handle(conn, ev, late, now):
            sid = ev["payload"].get("suggestion_id")
            if not isinstance(sid, int) or isinstance(sid, bool):
                return
            cur = await conn.execute(
                # A pomodoro or a subtask counts, not only the whole task.
                "SELECT s.sent_at, s.task_id, EXISTS (SELECT 1 FROM crossed_off c JOIN tasks t"
                "   ON t.source = c.source AND t.external_id = c.external_id WHERE t.id = s.task_id"
                "   AND c.crossed_at BETWEEN s.sent_at AND s.sent_at + %s) AS worked_on"
                " FROM suggestions s WHERE s.id = %s", (REWARD_WINDOW, sid))
            s = await cur.fetchone()
            if s is None:
                return
            task = await tasks.get(conn, s["task_id"]) if s["task_id"] else None
            if task is None:
                outcome = "void"
            elif s["worked_on"] or (task["completed_at"] is not None
                                    and s["sent_at"] <= task["completed_at"] <= s["sent_at"] + REWARD_WINDOW):
                outcome = "completed"
            else:
                outcome = "ignored"
            await self.resolve_suggestion(conn, sid, outcome, now)
        return handle
