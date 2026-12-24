"""The learned nudge engine, in two modes (the `nudge_engine` setting):

- 'shadow' (the default): the rules decide every nudge and the models watch.
- 'bandit': the choice model picks the task for R4, /free and Pick another, and
  the timing model replaces R4's 13:00-21:00 window, 2-hour gap and 2 a day,
  deciding once per 30-minute slot. Quiet hours, rest, the daily cap, the
  45-minute spacing and dismiss/snooze history stay hard rules in rules.py.
- 'rules': nothing is logged or learned.

Each suggestion sent (R4, /free, Pick another) is logged as a decision with
its raw context, and its outcome becomes a reward:

- a button (Done, Snooze, Dismiss, Pick another) resolves it at once;
- otherwise a `bandit_reward` event at the end of the window checks whether
  the task was completed in time ('completed'), went away ('void'), or not
  ('ignored').

Every entry point runs in a savepoint, and an error is reported and
swallowed: logging can't lose a nudge, and a failure while live falls back to
the rules' pick (or, for timing, to not sending this slot).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import numpy as np

from .. import pick, scheduler, settings, tasks
from ..decide import Decision
from . import priors
from .context import base_context, unit_context
from .features import Encoder, build_vocabulary
from .store import Learner, log_decision, log_options

log = logging.getLogger(__name__)

ENGINES = ("rules", "shadow", "bandit")
DEFAULT_ENGINE = "shadow"
REWARD_WINDOW = timedelta(hours=3)
SYNC_GRACE = timedelta(minutes=15)   # a completion inside the window may reach us on a later sync
SLOT = timedelta(minutes=30)
EVENT = "bandit_reward"


def slot_start(now: datetime) -> datetime:
    """UTC time floored to the 30-minute slot."""
    utc = now.astimezone(timezone.utc)
    return utc.replace(minute=utc.minute - utc.minute % 30, second=0, microsecond=0)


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


async def knobs(conn) -> tuple[float, float]:
    """(interruption_cost, exploration_scale) from settings, clamped to sane ranges."""
    def number(value, default, low, high):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
            return default
        return min(high, max(low, float(value)))
    cost = number(await settings.get(conn, "interruption_cost", 0.0), 0.0, -1.0, 1.0)
    scale = number(await settings.get(conn, "exploration_scale", 1.0), 1.0, 0.1, 3.0)
    return cost, scale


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

    async def slot_decided(self, conn, now: datetime) -> bool:
        cur = await conn.execute("SELECT 1 FROM bandit_decisions WHERE model = 'timing' AND slot_start = %s",
                                 (slot_start(now),))
        return await cur.fetchone() is not None

    def chooser(self, conn, now: datetime, kind: str):
        """For rules.r4_suggest: Thompson-sample the choice model over the rules' pool."""
        async def choose(units, ahead):
            learners = await self.ensure_loaded(conn, now)
            _, scale = await knobs(conn)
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

    async def timing_gate(self, conn, candidate, now: datetime) -> bool:
        """Send this suggestion now, or wait? Logs 'wait' at once; 'send' is logged with the
        suggestion in on_sent. Either way the slot is decided."""
        learners = await self.ensure_loaded(conn, now)
        cost, scale = await knobs(conn)
        live = candidate.extra["live"]
        model = learners["timing"].model
        x = learners["timing"].encoder.encode(live["raw"])
        send, sampled, mean = model.should_send(x, self.rng, threshold=cost, scale=scale)
        p_send = model.send_propensity(x, self.rng, threshold=cost, scale=scale)
        candidate.extra["timing"] = {"propensity": p_send if send else 1.0 - p_send,
                                     "sampled": sampled, "mean": mean}
        if not send:
            await log_decision(conn, model="timing", made_at=now, mode="live", action="wait",
                               raw=live["raw"], slot_start=slot_start(now), task_id=candidate.task.get("id"),
                               propensity=1.0 - p_send, sampled_score=sampled, mean_score=mean)
        return send

    async def decide(self, conn, now: datetime, units: list, ahead: bool, extra: dict) -> Decision:
        """Both choices by the learned models, for decide.decide."""
        unit, live = await self.chooser(conn, now, "nudge")(pick.first_choice(units), ahead)
        learners = await self.ensure_loaded(conn, now)
        cost, scale = await knobs(conn)
        model = learners["timing"].model
        x = learners["timing"].encoder.encode(live["raw"])
        send, sampled, mean = model.should_send(x, self.rng, threshold=cost, scale=scale)
        p_send = model.send_propensity(x, self.rng, threshold=cost, scale=scale)
        live["timing"] = {"sampled": sampled, "mean": mean}
        # Only the chosen one's chance is known: working out all of them would take a draw for each.
        options = [(u, live["propensity"] if u is unit else 0.0) for u in units]
        return Decision(send, p_send if send else 1.0 - p_send, unit, options, ahead, live, extra)

    # ---------- logging and learning ----------

    async def log_nudge(self, conn, decision: Decision, now: datetime, suggestion_id: int | None) -> None:
        """Log a decision from decide.decide: a nudge with its suggestion, or a wait without one.
        Its own savepoint, and errors are only reported: a nudge never fails because of its log."""
        try:
            async with conn.transaction():
                await self._log_nudge(conn, decision, now, suggestion_id)
        except Exception as e:
            await self._report("logging a decision", e)

    async def _log_nudge(self, conn, decision: Decision, now: datetime, suggestion_id: int | None) -> None:
        if await engine(conn) == "rules":
            return
        learners = await self.ensure_loaded(conn, now)
        live, unit = decision.live, decision.unit
        if live is not None:
            raw = dict(live["raw"])
        else:
            raw = await base_context(conn, now, self.tz, self.location, exclude_suggestion=suggestion_id)
            raw.update(unit_context(unit, now.astimezone(self.tz).date(), decision.ahead))
        raw.update(decision.extra)
        x = learners["timing"].encoder.encode(raw)
        common = dict(made_at=now, mode="shadow" if live is None else "live", raw=raw, task_id=unit.task.get("id"),
                      suggestion_id=suggestion_id)
        timing = await log_decision(
            conn, model="timing", action="send" if decision.nudge else "wait", slot_start=slot_start(now),
            propensity=decision.chance, sampled_score=live["timing"]["sampled"] if live else None,
            mean_score=live["timing"]["mean"] if live else float(learners["timing"].model.mean() @ x), **common)
        if timing is not None:
            await log_options(conn, timing, decision.options)
        if decision.nudge:
            await log_decision(
                conn, model="choice", action=unit.subject_key, propensity=decision.unit_chance,
                sampled_score=live["sampled"] if live else None,
                mean_score=live["mean"] if live else float(learners["choice"].model.mean() @ x), **common)
            await scheduler.schedule(conn, EVENT, now + REWARD_WINDOW + SYNC_GRACE, {"suggestion_id": suggestion_id})

    async def _report(self, what: str, exc: Exception) -> None:
        log.warning("learned nudges: %s failed: %s", what, type(exc).__name__)
        if self.reporter is not None:
            await self.reporter.report(f"the learned nudges ({what})", exc)

    async def ensure_loaded(self, conn, now: datetime) -> dict[str, Learner]:
        if self.learners is None:
            encoder = Encoder(await vocabulary(conn))
            learners = {"timing": Learner("timing", encoder, priors.timing),
                        "choice": Learner("choice", encoder, priors.choice)}
            for learner in learners.values():
                await learner.load(conn, now)
            self.learners = learners
        return self.learners

    def on_sent(self, candidate, now: datetime, kind: str):
        """A callback for rules.send: log the decision(s) for the suggestion that was just sent."""
        async def record(conn, suggestion_id: int) -> None:
            try:
                async with conn.transaction():
                    await self._record(conn, candidate, suggestion_id, now, kind)
            except Exception as e:  # never let logging break a nudge that was already sent
                await self._report("logging a nudge", e)
        return record

    async def _record(self, conn, candidate, suggestion_id: int, now: datetime, kind: str) -> None:
        unit = candidate.extra.get("unit")
        if unit is None or await engine(conn) == "rules":
            return
        learners = await self.ensure_loaded(conn, now)
        live = candidate.extra.get("live")
        if live is not None:  # the model chose: log exactly what it saw
            raw, mode, sampled = live["raw"], "live", live["sampled"]
        else:
            day = now.astimezone(self.tz).date()
            raw = await base_context(conn, now, self.tz, self.location, exclude_suggestion=suggestion_id)
            raw.update(unit_context(unit, day, candidate.extra.get("getting_ahead", False),
                                    rerolled=kind == "another"))
            mode, sampled = "shadow", None
        x = learners["choice"].encoder.encode(raw)
        common = dict(made_at=now, mode=mode, raw=raw, task_id=unit.task.get("id"), suggestion_id=suggestion_id)
        choice = await log_decision(conn, model="choice", action=candidate.subject_key,
                                    propensity=candidate.extra.get("propensity"), sampled_score=sampled,
                                    mean_score=float(learners["choice"].model.mean() @ x), **common)
        await log_options(conn, choice, candidate.extra.get("options") or [])
        if kind == "r4":  # only the proactive suggestion had a timing decision; /free was asked for
            timing = candidate.extra.get("timing") or {"propensity": 1.0, "sampled": None,
                                                       "mean": float(learners["timing"].model.mean() @ x)}
            await log_decision(conn, model="timing", action="send", slot_start=slot_start(now),
                               propensity=timing["propensity"], sampled_score=timing["sampled"],
                               mean_score=timing["mean"], **common)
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
            "SELECT id, model FROM bandit_decisions WHERE suggestion_id = %s AND resolved_at IS NULL ORDER BY id",
            (suggestion_id,))
        open_decisions = await cur.fetchall()
        if not open_decisions:
            return 0
        learners = await self.ensure_loaded(conn, now)
        resolved = 0
        for d in open_decisions:
            resolved += await learners[d["model"]].resolve(conn, d["id"], outcome, now)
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
