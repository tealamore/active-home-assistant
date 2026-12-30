"""Games and videos: "How long?", a ring when the time is up, and one chore before you go on.

A session is one time you sat down to play. After 20 seconds the app asks how long. When that time
is up it rings until you answer: do the chore and come back, snooze, or say what's in the way.
Without a plan it checks in after 90 minutes. After the chore it asks how long again. Three rings in
a row without an answer, or one at night, and it stays quiet for the rest of that game.

A video is the same, but it's asked about after 15 minutes of watching. With one in the background while
you do something else, you aren't watching (watcher.py), and "I'm working" keeps videos quiet for an hour.

`check` compares the watchers' last reports with the session. It runs when a report arrives and
with the 30-second loop, always holding the questions' lock, so everything here survives a restart.
The phone has its own alarm for `ring_at`; `version` goes up each time that has to change.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from uuid import UUID, uuid4

from psycopg import sql

from . import pick, ride, settings, views, watcher
from .chore import Chore
from .timeutil import is_quiet, last_quiet_end, quiet_end

OFF = timedelta(minutes=5)            # not looked at for this long: the assistant itself was off
NO_CHORE = Chore(None, "a break")     # nothing on your list


def text_of(chore: Chore) -> str:
    return "Pause and take a break, then come back." if chore == NO_CHORE else f"Pause for {chore.name}, then come back."


class Sessions:
    def __init__(self, questions, tz):
        self.questions, self.tz = questions, tz

    async def _minutes(self, conn, key: str) -> timedelta:
        return timedelta(minutes=await settings.number(conn, key))

    async def _seconds(self, conn, key: str) -> timedelta:
        return timedelta(seconds=await settings.number(conn, key))

    async def _set(self, conn, s: dict, **columns) -> None:
        """Change the session, here and in the database."""
        s.update(columns)
        await conn.execute(sql.SQL("UPDATE sessions SET ({}) = ROW({}) WHERE id = {}").format(
            sql.SQL(", ").join(map(sql.Identifier, columns)), sql.SQL(", ").join(map(sql.Placeholder, columns)),
            sql.Placeholder("id")), {**columns, "id": s["id"]})

    async def _open(self, conn) -> dict | None:
        cur = await conn.execute("SELECT * FROM sessions WHERE ended_at IS NULL")
        return await cur.fetchone()

    async def _drop_ring(self, conn, s: dict) -> None:
        await conn.execute("UPDATE questions SET status = 'replaced' WHERE status = 'open' AND session_id = %s"
                           " AND kind = 'time_up'", (s["id"],))

    @staticmethod
    def _chore(s: dict) -> Chore | None:
        return s["chore"] and Chore(s["gid"], s["chore"], s["subtask"], s["block_minutes"])

    # ---------- what the phone sees ----------

    async def current(self, conn) -> dict | None:
        """The session as the app gets it. The phone needs no push after this."""
        s = await self._open(conn)
        if s is None or not (s["asked"] or s["paused"] or s["muted"]):
            return None
        await self._set(conn, s, told=s["version"])
        chore = self._chore(s)
        return {"id": str(s["id"]), "kind": s["kind"], "started_at": views.utc(s["started_at"]),
                "state": "paused" if s["paused"] else "closed" if s["closed"] else "playing",
                "heads_up_at": views.utc(s["heads_up_at"]), "ring_at": views.utc(s["ring_at"]),
                "ring_question_id": s["ring_question_id"] and str(s["ring_question_id"]),
                "chore": chore and {"gid": chore.gid, "name": chore.name},
                "snoozes_left": await self._snoozes_left(conn, s)}

    async def _snoozes_left(self, conn, s: dict) -> int:
        cur = await conn.execute("SELECT snoozes_left FROM questions WHERE id = %s", (s["ring_question_id"],))
        row = await cur.fetchone()
        return row["snoozes_left"] if row else 0

    async def untold(self, conn) -> dict | None:
        """The session the phone's alarm doesn't match yet."""
        cur = await conn.execute("SELECT * FROM sessions WHERE told < version ORDER BY started_at DESC LIMIT 1")
        return await cur.fetchone()

    async def told(self, conn, s: dict) -> None:
        """The phone knows this version. It may have changed again meanwhile. Older sessions don't matter now."""
        await conn.execute("UPDATE sessions SET told = GREATEST(told, %s) WHERE id = %s", (s["version"], s["id"]))
        await conn.execute("UPDATE sessions SET told = version WHERE told < version AND started_at < %s", (s["started_at"],))

    # ---------- comparing with what the watchers see ----------

    async def check(self, conn, now: datetime, last_words: str | None = None) -> None:
        seen, s = await self._look(conn, now, last_words), await self._open(conn)
        gap = await self._minutes(conn, "session_gap_minutes")
        if await self._left_on(conn, seen, now):
            seen = watcher.Seen(True)
            if s is not None and s["kind"] == "video" and not s["paused"]:
                await self._end(conn, s, now, mention=False)
                s = None
        if s is not None:
            off, was = now - s["checked_at"] > OFF, s["checked_at"]
            await self._set(conn, s, checked_at=max(now, was))
            if (now - s["seen_at"] > gap or await self._in_background(conn, s, seen)) and not s["paused"]:
                # With the assistant off, a mention now would come out of nowhere.
                await self._end(conn, s, now, mention=not off)
                s = None
        if s is not None and (s["kind"], seen.kind) == ("video", "game") and not s["paused"]:
            if now - seen.since < await self._seconds(conn, "game_seconds"):
                return
            await self._end(conn, s, now, mention=False)   # the game asks instead
            s = None
        if s is None:
            cur = await conn.execute(
                "SELECT max(ended_at) FILTER (WHERE kind = %s) AS ended,"
                " max(CASE kind WHEN 'game' THEN seen_at ELSE ended_at END) AS before FROM sessions", (seen.kind,))
            last = await cur.fetchone()
            # A report from before you said you'd stopped doesn't start another.
            if seen.kind is None or (last["ended"] is not None and last["ended"] >= seen.at):
                return
            # A video counts from the end of the one before, and from when you left your last game.
            since = max(seen.since, last["before"]) if last["before"] is not None and seen.kind == "video" else seen.since
            s = {"id": uuid4(), "kind": seen.kind, "name": seen.name, "started_at": since, "seen_at": since, "checked_at": now}
            cur = await conn.execute(
                "INSERT INTO sessions (id, kind, name, started_at, seen_at, checked_at) VALUES (%(id)s, %(kind)s, %(name)s,"
                " %(started_at)s, %(seen_at)s, %(checked_at)s) RETURNING *", s)
            s = await cur.fetchone()
        if seen.kind == s["kind"]:
            await self._playing(conn, s, seen, now)
        elif seen.heard:
            await self._away(conn, s, now, sure=last_words is not None, background=seen.background)

    async def _look(self, conn, now: datetime, last_words: str | None = None) -> watcher.Seen:
        """What the watchers see. For an hour after "I'm working", no video counts."""
        seen = await watcher.look(conn, now, last_words)
        if seen.kind == "video" and await settings.said_working(conn, now, "working_minutes"):
            return watcher.Seen(True)
        return seen

    async def _in_background(self, conn, s: dict, seen: watcher.Seen) -> bool:
        """The video is still on, but you've been using something else for 5 minutes. One click isn't using it."""
        return (s["kind"] == "video" and seen.background
                and seen.used_at - s["seen_at"] >= await self._minutes(conn, "video_away_minutes"))

    async def _left_on(self, conn, seen: watcher.Seen, now: datetime) -> bool:
        """A video that you fell asleep with: nothing's been typed or clicked since quiet hours ended."""
        if seen.kind != "video" or await settings.number(conn, "overnight_videos"):
            return False
        start, end = await settings.quiet_hours(conn)
        return not is_quiet(now, start, end, self.tz) and seen.used_at < last_quiet_end(now, end, self.tz)

    async def _playing(self, conn, s: dict, seen: watcher.Seen, now: datetime) -> None:
        back = s["closed"]
        # If you went away in between, or the PC slept, only what came after that counts as watching.
        all_along = s["away_since"] is None and seen.at - s["seen_at"] < watcher.FRESH
        since = s["seen_at"] if all_along else max(s["seen_at"], seen.since)
        await self._set(conn, s, seen_at=max(seen.at, s["seen_at"]), away_since=None, closed=False,
                        watched=s["watched"] + max(seen.at - since, timedelta()))
        if back:
            await self._come_back(conn, s, now)
        await self._ask_how_long(conn, s, now)

    async def _away(self, conn, s: dict, now: datetime, sure: bool, background: bool) -> None:
        """Something else is in front, or the video stopped. That's only news once it lasts, or at once if the
        PC is going off. A video that's still on in the background changes nothing for the first 5 minutes."""
        if s["away_since"] is None:
            await self._set(conn, s, away_since=now)
        waited = now - s["away_since"] >= await self._seconds(conn, "closed_seconds")
        if s["closed"] or s["paused"] or (background and s["kind"] == "video") or not (waited or sure):
            return
        # A phone that never heard of it needs no push, here or when it ends.
        await self._set(conn, s, closed=True, version=s["version"] + (s["asked"] or s["version"] > 0))
        gone_at = s["seen_at"] + await self._minutes(conn, "session_gap_minutes")
        # A ring still to come waits: it shows only if you're back by then.
        await conn.execute("UPDATE questions SET show_at = %s, expires_at = NULL WHERE status = 'open' AND session_id = %s"
                           " AND kind = 'time_up' AND show_at > %s", (gone_at + timedelta(minutes=1), s["id"], now))
        # Stop what's showing, and leave a silent reminder if it was about the chore.
        cur = await conn.execute(
            "UPDATE questions SET status = 'replaced' WHERE status = 'open' AND session_id = %s AND show_at <= %s"
            " RETURNING kind", (s["id"], now))
        if {r["kind"] for r in await cur.fetchall()} & {"time_up", "blocked_by"}:
            chore = self._chore(s)
            if chore not in (None, NO_CHORE):
                await self.questions.ask(conn, "nudge", chore, f"{chore.name}?", now, alert="silent",
                                         lasts=await self._minutes(conn, "nudge_lasts_minutes"))

    async def _come_back(self, conn, s: dict, now: datetime) -> None:
        """You closed it, and it's open again within 10 minutes: the plan still stands."""
        await conn.execute("UPDATE questions SET status = 'replaced' WHERE status = 'open' AND kind = 'nudge'"
                           " AND alert = 'silent' AND session_id IS NULL")
        cur = await conn.execute("SELECT * FROM questions WHERE id = %s", (s["ring_question_id"],))
        ring = await cur.fetchone()
        if ring is None:   # it never got an answer to "How long?"
            await self._set(conn, s, asked=s["muted"], version=s["version"] + (s["asked"] or s["version"] > 0))
        elif ring["status"] == "open":
            at = max(s["ring_at"], now)
            await conn.execute("UPDATE questions SET show_at = %s, expires_at = %s WHERE id = %s",
                               (at, at + await self._minutes(conn, "ring_minutes"), ring["id"]))
            await self._set(conn, s, ring_at=at, version=s["version"] + 1)
        else:   # it was ringing when you closed the game
            await self.ring(conn, s, now + await self._minutes(conn, "second_snooze_minutes"), self._chore(s), now,
                            snoozes_left=ring["snoozes_left"])

    async def _end(self, conn, s: dict, now: datetime, mention: bool) -> None:
        """You've stopped. If a chore was waiting for the break, mention it once, without ringing."""
        cur = await conn.execute("UPDATE questions SET status = 'replaced' WHERE status = 'open' AND session_id = %s"
                                 " RETURNING kind, asked_already", (s["id"],))
        promised = any(q["kind"] == "time_up" and (s["planned"] or q["asked_already"]) for q in await cur.fetchall())
        await self._set(conn, s, ended_at=now, version=s["version"] + (s["asked"] or s["version"] > 0),
                        ring_at=None, heads_up_at=None)
        chore = self._chore(s)
        if mention and promised and chore != NO_CHORE and not await self.questions.why_not(conn, chore, now):
            wait = await settings.waits_until(conn, now)   # you're hungry, say, or in the shower
            done = "Done watching" if s["kind"] == "video" else "Done playing"
            await self.questions.ask(conn, "nudge", chore, f"{done}? Time for {chore.name}.", now, snoozes_left=2,
                                     show_at=wait or now, lasts=await self._minutes(conn, "nudge_lasts_minutes"))

    # ---------- asking ----------

    async def _ask_how_long(self, conn, s: dict, now: datetime) -> UUID | None:
        """Ask, unless it's too soon or something says to stay quiet. Then it's asked once that ends."""
        video = s["kind"] == "video"
        early = (s["watched"] < await self._minutes(conn, "video_minutes") if video
                 else now - s["started_at"] < await self._seconds(conn, "game_seconds"))
        if (s["asked"] or s["paused"] or s["muted"] or early
                or await self._quiet_until(conn, now) is not None or await ride.riding(conn, now)
                or not await self.questions.phone.shows(conn, "how_long")):
            return None
        hold = await settings.held_until(conn)
        cur = await conn.execute("SELECT 1 FROM questions WHERE status = 'open' AND NOT reminder AND session_id IS NULL"
                                 " AND kind IN ('in_progress', 'blocked_by', 'after_blocker')")
        if (hold is not None and hold > now) or await cur.fetchone() is not None:
            return None   # you're eating, or in the middle of a chore
        await self._set(conn, s, asked=True, planned=False, ring_at=None, heads_up_at=None, ring_question_id=None,
                        gid=None, chore=None, subtask=None, block_minutes=None)
        doing = "Watching" if video else "Playing"
        text = f"{doing} {s['name']}. How long?" if s["name"] else "How long will you play?"
        return await self.questions.ask(conn, "how_long", None, text, now, session_id=s["id"], about_video=video,
                                        lasts=await self._minutes(conn, "how_long_lasts_minutes"))

    async def _quiet_until(self, conn, now: datetime) -> datetime | None:
        start, end = await settings.quiet_hours(conn)
        if is_quiet(now, start, end, self.tz):
            return quiet_end(now, start, end, self.tz)
        return await settings.rest_until(conn) if await settings.resting(conn, now) else None

    async def _top(self, conn, now: datetime, at: datetime) -> Chore:
        """The first chore on the list you'd choose from, without what you put off for today or can't do at `at`."""
        units, _ = await pick.candidates(conn, now, self.tz, self.questions.bandit.location, at)
        fine = {(u.task["external_id"], u.subtask) for u in units}
        for t in await views.choices(conn, now, self.tz):
            if (t["gid"], t["pick"]["subtask"]) in fine:
                return Chore(t["gid"], t["pick"]["label"], t["pick"]["subtask"], t["pick"]["block_minutes"])
        return NO_CHORE

    async def ring(self, conn, s: dict, at: datetime, chore: Chore | None, now: datetime, *, snoozes_left: int = 2,
                   heads_up_at: datetime | None = None, asked_already: bool = False) -> None:
        """Set the next ring, in place of the last one. No chore means the one at the top of the list."""
        await self._drop_ring(conn, s)
        chore = chore or await self._top(conn, now, at)
        id = await self.questions.ask(conn, "time_up", chore, text_of(chore), now, alert="ring", show_at=max(at, now),
                                      lasts=await self._minutes(conn, "ring_minutes"), snoozes_left=snoozes_left,
                                      asked_already=asked_already, session_id=s["id"])
        await self._set(conn, s, ring_at=max(at, now), ring_question_id=id, heads_up_at=heads_up_at, gid=chore.gid,
                        chore=chore.name, subtask=chore.subtask, block_minutes=chore.block_minutes, version=s["version"] + 1)

    async def _check_in(self, conn, s: dict, after: datetime, now: datetime, chore: Chore | None = None) -> None:
        """No plan: look again in 90 minutes, though not in quiet hours."""
        at = after + await self._minutes(conn, "check_in_minutes")
        await self._set(conn, s, planned=False)
        await self.ring(conn, s, await self._quiet_until(conn, at) or at, chore, now)

    # ---------- answers ----------

    async def of(self, conn, q: dict) -> dict | None:
        """The session a question belongs to, if it's still going."""
        s = await self._open(conn) if q["session_id"] is not None else None
        return s if s is not None and s["id"] == q["session_id"] else None

    async def ringing(self, conn) -> dict | None:
        """The session that's on, if it has a ring to come."""
        s = await self._open(conn)
        return s if s is not None and s["ring_question_id"] is not None and not s["closed"] else None

    async def hold_ring(self, conn, until: datetime, now: datetime) -> None:
        """Nothing rings before then, and not in quiet hours if it moves. A later ring stays as you planned it."""
        s = await self.ringing(conn)
        if s is not None and s["ring_at"] < until:
            until = await self._quiet_until(conn, until) or until
            cur = await conn.execute("SELECT * FROM questions WHERE id = %s", (s["ring_question_id"],))
            q = await cur.fetchone()
            await self.ring(conn, s, until, self._chore(s), now, snoozes_left=q["snoozes_left"],
                            asked_already=q["asked_already"])

    async def on_a_break(self, conn) -> dict | None:
        """The session that's paused for a chore."""
        s = await self._open(conn)
        return s if s is not None and s["paused"] else None

    async def unanswered(self, conn, q: dict) -> bool:
        """You did answer this, and it only arrives now. Whether the game is still where you left it."""
        s = await self.of(conn, q)
        if s is None or s["paused"] or s["closed"] or (q["kind"] == "pick_chore" and s["ring_at"] is None):
            return False
        if s["muted"]:   # it went quiet because nobody seemed to be there
            await self._set(conn, s, muted=False)
        return True

    async def how_long(self, conn, s: dict, option: str, at: datetime, now: datetime) -> UUID | None:
        if option == "working":   # the video is only on in the background, whatever it looks like
            await settings.put(conn, "working_since", at.isoformat())
            await self._set(conn, s, background=True)
            await self._end(conn, s, now, mention=False)
            return None
        if option == "no_plan":
            await self._check_in(conn, s, at, now)
            return None
        ends = at + timedelta(minutes=int(option))
        before = await self._minutes(conn, "heads_up_minutes")
        await self._set(conn, s, planned=True)
        await self.ring(conn, s, ends, None, now, heads_up_at=ends - before if timedelta(minutes=int(option)) > before else None)
        return await self.questions.ask(conn, "pick_chore", None, "Which chore when it's time?", now, session_id=s["id"],
                                        lasts=await self._minutes(conn, "pick_chore_lasts_minutes"))

    async def chosen(self, conn, s: dict, chore: Chore, now: datetime) -> None:
        await self.ring(conn, s, s["ring_at"], chore, now, heads_up_at=s["heads_up_at"])

    async def snooze(self, conn, s: dict, q: dict, chore: Chore, at: datetime, now: datetime) -> None:
        """Tapped, or left ringing for 5 minutes. Once they're used up, it rings every 15 minutes."""
        key = {2: "snooze_minutes", 1: "second_snooze_minutes"}.get(q["snoozes_left"], "ring_again_minutes")
        await self.ring(conn, s, at + await self._minutes(conn, key), chore, now, snoozes_left=max(q["snoozes_left"] - 1, 0),
                        asked_already=q["asked_already"])

    async def later(self, conn, s: dict, chore: Chore | None, at: datetime, now: datetime) -> None:
        """This chore comes back at `at`, or at the next break if there's no time."""
        await self.ring(conn, s, at, chore, now, asked_already=True)

    async def next_break(self, conn, s: dict, chore: Chore | None, at: datetime, now: datetime) -> None:
        await self._check_in(conn, s, at, now, chore)

    async def pause(self, conn, s: dict) -> None:
        """You're doing it. No ring until you're back."""
        await self._drop_ring(conn, s)
        await self._set(conn, s, paused=True, ring_at=None, heads_up_at=None, ring_question_id=None, version=s["version"] + 1)

    async def mute(self, conn, s: dict) -> None:
        await self._drop_ring(conn, s)
        await self._set(conn, s, muted=True, ring_at=None, heads_up_at=None, ring_question_id=None, version=s["version"] + 1)

    async def resume(self, conn, s: dict, now: datetime, ask: bool = True) -> UUID | None:
        """The chore is out of the way. If you're still playing, ask how long again. After a late answer,
        a ring or that question may be there already."""
        await conn.execute("UPDATE questions SET status = 'replaced' WHERE status = 'open' AND session_id = %s", (s["id"],))
        await self._set(conn, s, paused=False, asked=not ask, planned=False, ring_at=None, heads_up_at=None,
                        ring_question_id=None, gid=None, chore=None, subtask=None, block_minutes=None,
                        version=s["version"] + 1)
        seen = await self._look(conn, now)
        if seen.kind != s["kind"]:
            return None   # `check` ends it if you don't come back
        await self._set(conn, s, seen_at=seen.at, away_since=None, closed=False)
        return await self._ask_how_long(conn, s, now)

    async def stopped(self, conn, s: dict, now: datetime) -> None:
        """You said so, on a phone that couldn't reach us."""
        chore = self._chore(s)
        await self._end(conn, s, now, mention=False)
        if chore not in (None, NO_CHORE):
            await self.questions.ask(conn, "nudge", chore, f"{chore.name}?", now, alert="silent",
                                     lasts=await self._minutes(conn, "nudge_lasts_minutes"))

    # ---------- when nobody answers ----------

    async def ran_out(self, conn, q: dict, now: datetime) -> None:
        """A question of the session wasn't answered in time."""
        s = await self.of(conn, q)
        if s is None:
            return
        if q["kind"] == "how_long":
            await self._check_in(conn, s, q["show_at"], now)
        elif q["kind"] == "time_up":
            if await self._nobody_there(conn, s, now):
                await self.mute(conn, s)   # asleep with the game open, say
            else:
                await self.snooze(conn, s, q, self._chore(s), q["expires_at"], now)
        elif q["kind"] in ("in_progress", "after_blocker"):
            await self.resume(conn, s, now)

    async def _nobody_there(self, conn, s: dict, now: datetime) -> bool:
        """Several rings in a row without an answer, or one in quiet hours, a rest or a car."""
        if await self._quiet_until(conn, now) is not None or await ride.riding(conn, now):
            return True
        cur = await conn.execute(
            "SELECT count(*) AS n FROM questions WHERE session_id = %(id)s AND kind = 'time_up' AND status = 'expired'"
            " AND created_at >= COALESCE((SELECT max(a.received_at) FROM answers a JOIN questions q ON q.id = a.question_id"
            "                             WHERE q.session_id = %(id)s), '-infinity')", {"id": s["id"]})
        return (await cur.fetchone())["n"] >= await settings.number(conn, "ignored_rings")

    async def keep_going(self, conn, now: datetime) -> None:
        """Keep the next ring true: its chore may be crossed off by now, or you've left home or rain is coming,
        and one without a plan doesn't ring in quiet hours."""
        s = await self._open(conn)
        if s is None or s["ring_question_id"] is None or s["closed"]:
            return
        chore = self._chore(s)
        cur = await conn.execute("SELECT * FROM questions WHERE id = %s AND status = 'open'", (s["ring_question_id"],))
        q = await cur.fetchone()
        if q is None:
            return
        if not await self.questions.still_open(conn, chore):
            if q["show_at"] <= now:   # crossed off while it rang: that was the break
                await self.resume(conn, s, now)
                return
            await self.ring(conn, s, s["ring_at"], None, now, snoozes_left=q["snoozes_left"], heads_up_at=s["heads_up_at"],
                            asked_already=q["asked_already"])
        elif q["show_at"] > now and not q["asked_already"] and await self.questions.why_not(conn, chore, now, s["ring_at"]):
            # Another one, unless you put this one off yourself.
            await self.ring(conn, s, s["ring_at"], None, now, snoozes_left=q["snoozes_left"], heads_up_at=s["heads_up_at"])
        elif not s["planned"] and q["show_at"] <= now and q["told_at"] is None:
            quiet = await self._quiet_until(conn, now)
            if quiet is not None:
                await self.ring(conn, s, quiet, chore, now, snoozes_left=q["snoozes_left"], asked_already=q["asked_already"])
