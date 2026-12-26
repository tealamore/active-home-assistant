"""What can't be done right now: a chore at home while you're out.

This only keeps it from being suggested: in nudges, "I'm free", a game's chores and what's left in the
evening. It stays on your list, you can start it yourself, and set times are still reminded of.

Your phone works out whether you're home and says only that. Without word from it, everything can be done.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:   # pick needs this
    from .pick import Unit

QUIET_PHONE = timedelta(hours=12)   # it says so every few hours, so after this long it's off or can't tell
HOUSEHOLD = ("home", "outside")     # what's in these categories is done at home, or in its yard
OUT = "you're out"


async def told(conn, at_home: bool | None, since: datetime, now: datetime) -> None:
    """Your phone says that you're home, or out, or that it can't tell."""
    await conn.execute(
        "INSERT INTO whereabouts (at_home, since, heard_at) VALUES (%s, %s, %s)"
        " ON CONFLICT (only_one) DO UPDATE SET at_home = EXCLUDED.at_home, since = EXCLUDED.since, heard_at = EXCLUDED.heard_at",
        (at_home, min(since, now), now))


async def is_home(conn, now: datetime) -> bool | None:
    """Whether you're home, or None when nobody knows."""
    cur = await conn.execute("SELECT at_home FROM whereabouts WHERE heard_at > %s", (now - QUIET_PHONE,))
    row = await cur.fetchone()
    return row and row["at_home"]


def at_home(unit: Unit) -> bool:
    """Whether this is done at home. "At home:" in the description says so. Without that it's what you filed
    under home or outside, now or the last time it had this name, and what runs by itself, like laundry."""
    task = unit.task
    if task["at_home"] is not None:
        return task["at_home"]
    return unit.by_machine or (task["category"] or task["guessed_category"]) in HOUSEHOLD


@dataclass(frozen=True)
class Possible:
    out: bool

    @classmethod
    async def load(cls, conn, now: datetime) -> Possible:
        return cls(await is_home(conn, now) is False)

    def why_not(self, unit: Unit) -> str | None:
        """Why this can't be done now, or None if it can."""
        return OUT if self.out and at_home(unit) else None
