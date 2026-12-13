"""Shadow mode: the rules still decide every nudge, and the learned models
watch. Each suggestion the rules send (R4, /free, Pick another) is logged as a
decision with its raw context, and its outcome becomes a reward:

- a button (Done, Snooze, Dismiss, Pick another) resolves it at once;
- otherwise a `bandit_reward` event at the end of the window checks whether
  the task was completed in time ('completed'), went away ('void'), or not
  ('ignored').

Nothing here can stop or change a nudge: every entry point runs in a
savepoint, and an error is reported and swallowed.

The `nudge_engine` setting: 'rules' (log nothing), 'shadow' (the default), or
'bandit', which steps 5 and 6 of #31 will give a meaning; until then it acts
like 'shadow'.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from .. import scheduler, settings, tasks
from . import priors
from .context import base_context, unit_context
from .features import Encoder, build_vocabulary
from .store import Learner, log_decision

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


class Bandit:
    def __init__(self, tz, location: tuple[float, float] | None = None, reporter=None):
        self.tz, self.location, self.reporter = tz, location, reporter
        self.learners: dict[str, Learner] | None = None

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
        day = now.astimezone(self.tz).date()
        raw = await base_context(conn, now, self.tz, self.location, exclude_suggestion=suggestion_id)
        raw.update(unit_context(unit, day, candidate.extra.get("getting_ahead", False), rerolled=kind == "another"))
        x = learners["choice"].encoder.encode(raw)
        common = dict(made_at=now, mode="shadow", raw=raw, task_id=unit.task.get("id"), suggestion_id=suggestion_id)
        await log_decision(conn, model="choice", action=candidate.subject_key,
                           propensity=candidate.extra.get("propensity"),
                           mean_score=float(learners["choice"].model.mean() @ x), **common)
        if kind == "r4":  # only the proactive suggestion had a timing decision; /free was asked for
            await log_decision(conn, model="timing", action="send", slot_start=slot_start(now), propensity=1.0,
                               mean_score=float(learners["timing"].model.mean() @ x), **common)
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
            cur = await conn.execute("SELECT sent_at, task_id FROM suggestions WHERE id = %s", (sid,))
            s = await cur.fetchone()
            if s is None:
                return
            task = await tasks.get(conn, s["task_id"]) if s["task_id"] else None
            if task is None:
                outcome = "void"
            elif task["completed_at"] is not None and s["sent_at"] <= task["completed_at"] <= \
                    s["sent_at"] + REWARD_WINDOW:
                outcome = "completed"
            else:
                outcome = "ignored"
            await self.resolve_suggestion(conn, sid, outcome, now)
        return handle
