"""What can't be done right now: a chore at home while you're out, and one outside in the dark or in bad weather.

This only keeps it from being suggested: in nudges, "I'm free", a game's chores and what's left in the
evening. It stays on your list, you can start it yourself, and set times are still reminded of.

Your phone works out whether you're home and says only that. Without word from it, without a location in .env,
or with an old forecast, it counts as possible.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from . import scheduler, settings, weather
from .bandit.sun import Daylight, daylight

if TYPE_CHECKING:   # pick needs this
    from .pick import Unit

QUIET_PHONE = timedelta(hours=12)   # it says so every few hours, so after this long it's off or can't tell
HOUSEHOLD = ("home", "outside")     # what's in these categories is done at home, or in its yard
OUTSIDE = "outside"                 # this one also needs daylight and dry weather
SOME_TIME = 30                      # minutes, for a chore without an estimate
OUT = "you're out"
DARK, DARK_SOON = "it's dark", "it'll be dark soon"
BAD = {weather.RAIN: "it's raining, or about to", weather.SNOW: "it's snowing, or about to",
       weather.STORM: "there's a storm, or one is close"}


async def told(conn, at_home: bool | None, since: datetime, now: datetime) -> None:
    """Your phone says that you're home, or out, or that it can't tell."""
    a_while = timedelta(minutes=await settings.number(conn, "out_minutes_that_count"))
    await conn.execute(
        "INSERT INTO whereabouts AS w (at_home, since, heard_at) VALUES (%s, %s, %s)"
        " ON CONFLICT (only_one) DO UPDATE SET at_home = EXCLUDED.at_home, since = EXCLUDED.since, heard_at = EXCLUDED.heard_at,"
        "   came_home_at = CASE WHEN EXCLUDED.at_home AND NOT w.at_home AND EXCLUDED.since - w.since >= %s"
        "                       THEN EXCLUDED.since ELSE w.came_home_at END",
        (at_home, min(since, now), now, a_while))
    if at_home is False:
        await scheduler.left_home(conn, min(since, now))


async def came_home(conn, now: datetime) -> datetime | None:
    """When you came home, if that's just long enough ago to offer something to do.

    Only out again for a moment, you settle in anew, but it's still that same time you came home."""
    cur = await conn.execute("SELECT came_home_at AS at, GREATEST(came_home_at, since) AS settled FROM whereabouts"
                             " WHERE at_home AND came_home_at IS NOT NULL AND heard_at > %s", (now - QUIET_PHONE,))
    row = await cur.fetchone()
    first, last = [timedelta(minutes=await settings.number(conn, key)) for key in ("settle_in_minutes", "home_offer_minutes")]
    return row["at"] if row and now - row["settled"] >= first and now - row["at"] < last else None


async def welcomed(conn) -> None:
    """Once for each time you come home."""
    await conn.execute("UPDATE whereabouts SET came_home_at = NULL")


async def is_home(conn, now: datetime) -> bool | None:
    """Whether you're home, or None when nobody knows."""
    cur = await conn.execute("SELECT at_home FROM whereabouts WHERE heard_at > %s", (now - QUIET_PHONE,))
    row = await cur.fetchone()
    return row and row["at_home"]


def at_home(unit: Unit) -> bool:
    """Whether this is done at home. "At home:" in the description says so. Without that it's what you filed
    under home or outside, now or the last time it had this name, and what runs by itself, like laundry."""
    if unit.task["at_home"] is not None:
        return unit.task["at_home"]
    return unit.by_machine or _category(unit) in HOUSEHOLD


def _category(unit: Unit) -> str | None:
    return unit.task["category"] or unit.task["guessed_category"]


@dataclass(frozen=True)
class Possible:
    out: bool
    at: datetime                             # when it would be done
    light: Daylight | None                   # None: it doesn't know where home is
    weather: list[tuple[datetime, str]]      # the hours with rain, snow or a storm

    @classmethod
    async def load(cls, conn, now: datetime, location: tuple[float, float] | None = None, at: datetime | None = None) -> Possible:
        """For now, or for a game's break at `at`. `location` is the one in .env, for the sun."""
        at = max(at or now, now)
        return cls(await is_home(conn, now) is False, at, daylight(at, *location) if location else None,
                   await weather.coming(conn, now, at))

    def why_not(self, unit: Unit) -> str | None:
        """Why this can't be done now, or None if it can."""
        if self.out and at_home(unit):
            return OUT
        return self._why_not_outside(unit.minutes or SOME_TIME) if _category(unit) == OUTSIDE else None

    def _why_not_outside(self, minutes: int) -> str | None:
        """It has to be light and dry until it's done."""
        if self.light is not None and self.light.dark:
            return DARK
        if self.light is not None and self.light.minutes_to_sunset is not None and self.light.minutes_to_sunset < minutes:
            return DARK_SOON
        ends = self.at + timedelta(minutes=min(minutes, 24 * 60))
        return next((BAD[what] for begins, what in self.weather if begins < ends), None)
