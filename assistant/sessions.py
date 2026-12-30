"""Games and videos: one notification, 30 minutes in, with a chore to pause for.

A session is one time you sat down to play or watch. It counts the time that the game or video was in front of you.
Once that's 30 minutes (`play_minutes`) you're told once, with a chore. Nothing is asked before that, and nothing comes
after it, whatever you do with it. A break of up to 10 minutes is still the same session, so the next one can only come
once you've been away for longer.

In quiet hours, a rest, or while you're doing a chore, hungry, tired or out, it's skipped, and not kept for later.

`check` compares the watchers' last reports with the session. It runs when a report arrives and with the 30-second
loop, always holding the questions' lock, so everything here survives a restart.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from uuid import uuid4

from psycopg import sql

from . import messages, pick, settings, views, watcher
from .chore import BY_ITSELF
from .timeutil import is_quiet, last_quiet_end

NOTHING_TODAY = "There's nothing to do from today's list right now, so take a break whenever you like."


class Sessions:
    def __init__(self, questions, tz):
        self.questions, self.tz = questions, tz

    async def _minutes(self, conn, key: str) -> timedelta:
        return timedelta(minutes=await settings.number(conn, key))

    async def _set(self, conn, s: dict, **columns) -> None:
        """Change the session, here and in the database."""
        s.update(columns)
        await conn.execute(sql.SQL("UPDATE sessions SET ({}) = ROW({}) WHERE id = {}").format(
            sql.SQL(", ").join(map(sql.Identifier, columns)), sql.SQL(", ").join(map(sql.Placeholder, columns)),
            sql.Placeholder("id")), {**columns, "id": s["id"]})

    async def _open(self, conn) -> dict | None:
        cur = await conn.execute("SELECT * FROM sessions WHERE ended_at IS NULL")
        return await cur.fetchone()

    async def current(self, conn, now: datetime) -> dict | None:
        """What you're playing or watching right now, for the app: its own timer then leaves it to us."""
        s = await self._open(conn)
        if s is None or s["away_since"] is not None or now - s["seen_at"] >= watcher.FRESH:
            return None
        return {"id": str(s["id"]), "kind": s["kind"], "started_at": views.utc(s["started_at"]), "state": "playing"}

    async def check(self, conn, now: datetime) -> None:
        seen, s = await watcher.look(conn, now), await self._open(conn)
        if s is not None and now - s["seen_at"] > await self._minutes(conn, "session_gap_minutes"):
            s = await self._end(conn, s, now)
        if await self._left_on(conn, seen, now):
            if s is not None and s["kind"] == "video":
                await self._end(conn, s, now)
            return
        if s is not None and (s["kind"], seen.kind) == ("video", "game"):
            if now - seen.since < timedelta(seconds=await settings.number(conn, "game_seconds")):
                return   # you only clicked on it
            s = await self._end(conn, s, now)
        if s is None:
            s = await self._begin(conn, seen, now)
        if s is None:
            return
        if seen.kind == s["kind"]:
            await self._playing(conn, s, seen, now)
        elif seen.heard and s["away_since"] is None:
            await self._set(conn, s, away_since=now)

    async def _begin(self, conn, seen: watcher.Seen, now: datetime) -> dict | None:
        cur = await conn.execute(
            "SELECT max(ended_at) FILTER (WHERE kind = %s) AS ended, max(seen_at) FILTER (WHERE kind = 'game') AS game"
            " FROM sessions", (seen.kind,))
        last = await cur.fetchone()
        # A report from before the last one ended doesn't start another.
        if seen.kind is None or (last["ended"] is not None and last["ended"] >= seen.at):
            return None
        # It counts from the end of the one before: with the PC asleep, say, the game may never have closed. A video
        # also counts from when you left your last game.
        since = max(t for t in (seen.since, last["ended"], last["game"] if seen.kind == "video" else None) if t is not None)
        cur = await conn.execute(
            "INSERT INTO sessions (id, kind, name, started_at, seen_at, checked_at) VALUES (%s, %s, %s, %s, %s, %s) RETURNING *",
            (uuid4(), seen.kind, seen.name, since, since, now))
        return await cur.fetchone()

    async def _end(self, conn, s: dict, now: datetime) -> None:
        await self._set(conn, s, ended_at=now)

    async def _left_on(self, conn, seen: watcher.Seen, now: datetime) -> bool:
        """A video that you fell asleep with: nothing's been typed or clicked since quiet hours ended."""
        if seen.kind != "video":
            return False
        start, end = await settings.quiet_hours(conn)
        return not is_quiet(now, start, end, self.tz) and seen.used_at < last_quiet_end(now, end, self.tz)

    async def _playing(self, conn, s: dict, seen: watcher.Seen, now: datetime) -> None:
        # If you went away in between, only what came after that counts.
        all_along = s["away_since"] is None and seen.at - s["seen_at"] < watcher.FRESH
        since = s["seen_at"] if all_along else max(s["seen_at"], seen.since)
        await self._set(conn, s, seen_at=max(seen.at, s["seen_at"]), away_since=None,
                        watched=s["watched"] + max(seen.at - since, timedelta()))
        if not s["asked"] and s["watched"] >= await self._minutes(conn, "play_minutes"):
            await self._set(conn, s, asked=True)
            await self._tell(conn, s, now)

    async def _tell(self, conn, s: dict, now: datetime) -> None:
        start, end = await settings.quiet_hours(conn)
        if (is_quiet(now, start, end, self.tz) or await settings.resting(conn, now)
                or await settings.waits_until(conn, now) is not None or not await self.questions.phone.shows(conn, "nudge")):
            return
        so_far = f"You've been {'watching' if s['kind'] == 'video' else 'playing'} for {int(s['watched'].total_seconds() // 60)} minutes."
        why = f"a {s['kind']} has been on for a while"
        units, ahead = await pick.candidates(conn, now, self.tz, self.questions.bandit.location)
        if units and not ahead:   # what's for another day is no reason to stop playing
            await self.questions.suggest(conn, now, "break", rule=BY_ITSELF, lead=f"{so_far} ", session_id=s["id"],
                                         snoozes_left=0, why=why)
        else:
            await messages.notice(conn, f"{so_far} {NOTHING_TODAY}", now, lasts=await self._minutes(conn, "nudge_lasts_minutes"))
