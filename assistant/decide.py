"""The one question behind every nudge: given these tasks and this moment, nudge or wait,
which task, and how likely was that choice?

`decide` answers it by the rules, or by the learned models when they're live. Its caller
doesn't need to know which. The rules do something else on purpose about 1 time in 10
(`explore_percent`): otherwise the log only shows how the rules do, and there's nothing to
compare them with. Quiet hours, rest and the other hard limits are checked before this, so
trying things can never get past them.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import datetime

from . import pick, settings
from .pick import Unit


@dataclass(frozen=True)
class Decision:
    nudge: bool
    chance: float                        # how likely this answer (nudge, or wait) was
    unit: Unit                           # what it suggests, or would have
    options: list[tuple[Unit, float]]    # everything it could have picked, and how likely each was
    ahead: bool = False                  # nothing's due today, so these are from the next days
    live: dict | None = None             # what the learned models saw and scored, if they decided
    extra: dict = field(default_factory=dict)   # more of what was known, for the log

    @property
    def unit_chance(self) -> float:
        return next(chance for unit, chance in self.options if unit is self.unit)


def by_rules(units: list[Unit], wanted: bool, explore: float, rng: random.Random) -> tuple[bool, float, Unit, list]:
    """`wanted` is what the timing rule says. `explore` is the chance of doing the opposite, and,
    separately, of suggesting another kind of task than the one that comes first."""
    options = pick.chances(units, explore)
    unit = rng.choices([u for u, _ in options], weights=[chance for _, chance in options], k=1)[0]
    against = rng.random() < explore
    return wanted != against, explore if against else 1 - explore, unit, options


async def decide(conn, now: datetime, units: list[Unit], ahead: bool, wanted: bool, *, bandit=None,
                 extra: dict | None = None, rng: random.Random | None = None) -> Decision:
    """`units` must not be empty."""
    if bandit is not None and await bandit.live(conn):
        decision = await bandit.guarded(conn, "deciding on a nudge", bandit.decide(conn, now, units, ahead, extra or {}))
        if decision is not None:
            return decision
    # Half for each of the two choices, so that one or the other is about `explore_percent`.
    explore = min(await settings.number(conn, "explore_percent"), 100) / 200
    nudge, chance, unit, options = by_rules(units, wanted, explore, rng or random.Random())
    return Decision(nudge, chance, unit, options, ahead, extra=extra or {})
