"""What's next: finish something and you're told what to do next, right away. Don't answer, and it asks again.

Whatever you finish counts, in the app, in Obsidian or in Asana itself, which we notice when it's copied. `offer` runs
with the answer or the completion, so the app has the next one at once, and with the 30-second loop for the rest.
There's never more than one: it takes the place of the last, and asking again does too.

Quiet hours, a rest, a game and what you said is in the way hold it back, as for any nudge (nudge.limits). How long
since the last one doesn't. It isn't a guess about a good moment either, so the models only choose the task. Asking
again isn't a new decision for them: what you answer in the end counts for the first time it asked.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from uuid import UUID

from . import crossed, messages, nudge, settings, views
from .asana.parse import display_name, subtask_display_name
from .chore import Chore
from .pick import Unit

log = logging.getLogger(__name__)

NOTHING_LEFT = "That's everything I can suggest for now."


class WhatsNext:
    """`questions` asks for it. All but `due` and `soon` need its lock."""

    def __init__(self, questions, tz):
        self.questions, self.tz = questions, tz

    async def _minutes(self, conn, key: str) -> timedelta:
        return timedelta(minutes=await settings.number(conn, key))

    # ---------- when ----------

    async def soon(self, conn, at: datetime) -> None:
        """You've stopped or turned everything down, so offer something in a while."""
        await settings.put(conn, "next_at", (at + await self._minutes(conn, "nudge_again_minutes")).isoformat())

    async def _finished(self, conn, now: datetime) -> dict | None:
        """What you've just crossed off, if nothing has been offered since."""
        last = await crossed.last(conn)
        fresh = last is not None and now - last["crossed_at"] < await self._minutes(conn, "next_within_minutes")
        if not fresh or last["id"] <= await settings.get(conn, "next_after", 0):
            return None
        # You come home, and the washer that waited for you goes off. That comes first, and what you say to it is something
        # you finish as well.
        return None if await nudge.just_reminded(conn, now, after=last["crossed_at"]) else last

    async def _time_for_one(self, conn, now: datetime) -> bool:
        """Whether `soon` is now. Not hours later, when quiet hours or a rest end."""
        at = await settings.get(conn, "next_at")
        waited = now - datetime.fromisoformat(at) if at else None
        return waited is not None and timedelta() <= waited < await self._minutes(conn, "next_within_minutes")

    async def showing(self, conn, since: datetime) -> dict | None:
        """The nudge that has waited for an answer since then."""
        cur = await conn.execute("SELECT * FROM questions WHERE status = 'open' AND kind = 'nudge' AND session_id IS NULL"
                                 " AND show_at <= %s ORDER BY show_at DESC LIMIT 1", (since,))
        return await cur.fetchone()

    async def _unanswered(self, conn, now: datetime) -> dict | None:
        q = await self.showing(conn, now - await self._minutes(conn, "nudge_again_minutes"))
        return None if q is None or await nudge.just_reminded(conn, now) else q

    async def _allowed(self, conn, now: datetime) -> bool:
        return await self.questions.phone.shows(conn, "nudge") and await nudge.limits(conn, now, self.tz) is None

    async def due(self, conn, now: datetime) -> bool:
        """Whether there's something for `run` to do, once Asana has been copied."""
        return bool(await self._finished(conn, now) or await self._time_for_one(conn, now)
                    or await self._unanswered(conn, now)) and await self._allowed(conn, now)

    async def run(self, conn, now: datetime) -> bool:
        """With the 30-second loop. True if it asked something."""
        async with self.questions.alone(conn):
            return (await self.offer(conn, now) or await self._ask_again(conn, now)) is not None

    # ---------- what ----------

    async def _part(self, conn, q: dict, now: datetime) -> Unit | None:
        """What a nudge is about. None if you typed that yourself."""
        return await views.part(conn, q["gid"], now, self.tz, q["subtask"], q["block_minutes"]) if q["gid"] else None

    async def _why_not(self, conn, q: dict, now: datetime) -> str | None:
        """Why what this nudge is about can't be done any more, or None if it can."""
        unit = await self._part(conn, q, now)
        if unit is not None and not unit.ready:   # you've started the laundry with its own button, say
            return "its machine is running"
        return await self.questions.why_not(conn, Chore(q["gid"], q["name"], q["subtask"], q["block_minutes"]), now)

    async def offer(self, conn, now: datetime) -> UUID | None:
        """The next task, if you've just finished one. With nothing left it says so."""
        finished = await self._finished(conn, now)
        wanted = finished is not None or (await self._time_for_one(conn, now) and not await nudge.just_reminded(conn, now))
        if not wanted or not await self._allowed(conn, now):
            return None
        if finished is not None:
            await settings.put(conn, "next_after", finished["id"])
        await conn.execute("DELETE FROM settings WHERE key = 'next_at'")
        shown = await self.showing(conn, now)
        if shown is not None and await self._why_not(conn, shown, now) is None:
            return None   # you were asked something already, and crossed off something else
        why = "you finished something" if finished else "you stopped, or turned everything down, a while ago"
        id = await self.questions.suggest(
            conn, now, "next", rule=nudge.RULE, lead="Next: ", reasons=self._why(finished), is_next=True,
            finished_id=finished and finished["id"],
            why=f"{why}, and it's number {await nudge.sent_today(conn, now, self.tz) + 1} today")
        if id is None and finished is not None:
            return await self.nothing_left(conn, now)
        return id

    @staticmethod
    def _why(finished: dict | None) -> tuple[str, ...]:
        if finished is None or finished["kind"] == "step":
            return ()
        named = subtask_display_name if finished["kind"] in ("subtask", "pomodoro") else display_name
        return (f"You just finished {named(finished['name'])}",)

    async def nothing_left(self, conn, now: datetime) -> UUID:
        """You've finished or turned down all there is. What you turned down comes round again in a while."""
        text, again = NOTHING_LEFT, await settings.number(conn, "nudge_again_minutes")
        cur = await conn.execute("SELECT 1 FROM suggestions WHERE response = 'rerolled' AND responded_at > %s LIMIT 1",
                                 (now - timedelta(minutes=again),))
        if await cur.fetchone() is not None and await self._allowed(conn, now):
            await self.soon(conn, now)
            text += f" What you passed over comes round again in {again} minutes."
        return await messages.notice(conn, text, now, alert="silent", lasts=await self._minutes(conn, "nudge_lasts_minutes"))

    async def _ask_again(self, conn, now: datetime) -> UUID | None:
        """The same one, unless it can't be done any more. Then it's something else."""
        q = await self._unanswered(conn, now)
        if q is None or not await self._allowed(conn, now):
            return None
        number = await nudge.sent_today(conn, now, self.tz) + 1
        if why_not := await self._why_not(conn, q, now):
            log.info("the one you didn't answer goes away: %s", why_not)
            await conn.execute("UPDATE questions SET status = 'expired' WHERE id = %s", (q["id"],))
            return await self.questions.suggest(conn, now, "next", rule=nudge.RULE, lead="Next: ", is_next=True,
                                                why=f"in place of the last one, and it's number {number} today")
        unit = await self._part(conn, q, now)
        text = views.phrase(unit) if unit is not None and unit.minutes else f"{q['name']}?"
        if unit is not None and unit.task["due_on"] is not None and unit.task["due_on"] > now.astimezone(self.tz).date():
            text += views.getting_ahead(unit)
        return await self.questions.ask(
            conn, "nudge", Chore(q["gid"], q["name"], q["subtask"], q["block_minutes"]), f"How about now? {text}", now, lasts=await self._minutes(conn, "nudge_lasts_minutes"),
            **{key: q[key] for key in ("snoozes_left", "asked_already", "asked_for", "suggestion_id", "is_next", "finished_id")},
            asked_again=q["asked_again"] + 1, why=f"no answer, and it's number {number} today")
