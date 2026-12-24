"""The start of each day, at 12:01 AM: finish what was mostly done, and move the rest to today.

This writes to Asana by itself, so it's off until you turn it on:

    docker compose exec assistant python -m assistant.new_day          what it would do now
    docker compose exec assistant python -m assistant.new_day on       (or off)

1. Copy Asana.
2. Finish each task from an earlier day that got two thirds of its own estimate or more.
3. Copy Asana again, because a repeating task's next copy has just appeared.
4. Move every other open task from an earlier day to today, unless that's more than 10.

Both are silent. Each change is saved before Asana hears of it, and each part of a day is done
once. So a restart, a crash or Asana being down halfway only means it carries on later.
"""
from __future__ import annotations

import asyncio
import logging
import sys
from datetime import date, datetime, time, timedelta, timezone
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row

from . import crossed, settings
from .asana.client import AsanaError

log = logging.getLogger(__name__)
STARTS = time(0, 1)
RETRY = timedelta(minutes=10)


async def mostly_done(conn, day: date, tz) -> list[dict]:
    """Open tasks from before `day` that got enough of their own estimate, with `worked` minutes. Not one
    that you reopened after this finished it before."""
    cur = await conn.execute(
        "SELECT * FROM tasks t WHERE source = 'asana' AND completed_at IS NULL AND due_on < %s AND minutes > 0"
        " AND NOT EXISTS (SELECT 1 FROM day_changes c WHERE c.task_gid = t.external_id AND c.kind = 'finished'"
        "                 AND c.state = 'undone') ORDER BY due_on, id", (day,))
    tasks = await cur.fetchall()
    share = await settings.number(conn, "done_share_percent")
    worked = await crossed.minutes_worked(conn, tasks, tz) if tasks else {}
    return [{**t, "worked": worked[t["external_id"]]} for t in tasks
            if worked[t["external_id"]] * 100 >= t["minutes"] * share]


async def left_over(conn, day: date) -> list[dict]:
    """The other open tasks from before `day`. Not ones marked `Bump: no`, or that you put back on that date."""
    cur = await conn.execute(
        "SELECT * FROM tasks t WHERE source = 'asana' AND completed_at IS NULL AND due_on < %s AND bump_ok"
        " AND NOT EXISTS (SELECT 1 FROM day_changes c WHERE c.task_gid = t.external_id AND c.kind = 'bumped'"
        "                 AND c.state = 'undone' AND c.from_on = t.due_on) ORDER BY due_on, id", (day,))
    return await cur.fetchall()


class NewDay:
    """`copy_asana` brings our copy up to date and says whether that worked. `lock` keeps a copy from
    being taken while something is being changed."""

    def __init__(self, pool, asana, tz, copy_asana, lock: asyncio.Lock):
        self.pool, self.asana, self.tz, self.copy_asana, self.lock = pool, asana, tz, copy_asana, lock
        self._one_at_a_time = asyncio.Lock()
        self._try_again: datetime | None = None

    async def run(self, now: datetime) -> None:
        """Do what's left of today's, if it's on. Cheap when there's nothing left."""
        local = now.astimezone(self.tz)
        if self.asana is None or local.time() < STARTS:
            return
        async with self._one_at_a_time:
            if self._try_again is not None and now < self._try_again:
                return
            async with self.pool.connection() as conn:
                if not await settings.number(conn, "new_day"):
                    return
                await conn.execute("INSERT INTO new_days (day) VALUES (%s) ON CONFLICT DO NOTHING", (local.date(),))
                cur = await conn.execute("SELECT * FROM new_days WHERE day = %s", (local.date(),))
                today = await cur.fetchone()
            if today["bumped_at"] is not None:
                return
            try:
                if not await self.copy_asana(now):
                    raise AsanaError("couldn't copy Asana", transient=True)
                if today["finished_at"] is None:
                    await self._finish(local.date(), now)
                    if not await self.copy_asana(now):
                        raise AsanaError("couldn't copy Asana", transient=True)
                await self._bump(local.date(), now)
                self._try_again = None
            except AsanaError as e:   # changes that were refused are skipped, so this is an outage
                log.warning("start of the day: %s. Carrying on in 10 minutes.", e)
                self._try_again = now + RETRY

    async def _finish(self, day: date, now: datetime) -> None:
        mine = await self._mine()
        async with self.pool.connection() as conn:
            for t in await mostly_done(conn, day, self.tz):
                if mine is not None and t["external_id"] not in mine:
                    continue
                log.info("start of the day: finishing task %s, %s of %s minutes", t["external_id"], t["worked"], t["minutes"])
                await self._plan(conn, day, "finished", t, None)
        await self._carry_out(day, "finished", now)
        async with self.pool.connection() as conn:
            await conn.execute("UPDATE new_days SET finished_at = %s WHERE day = %s", (now, day))

    async def _mine(self) -> set[str] | None:
        """Copying whole projects also copies other people's tasks, which stay as they are."""
        return await self.asana.my_open_gids() if self.asana.project_gids else None

    async def _bump(self, day: date, now: datetime) -> None:
        mine = await self._mine()
        async with self.pool.connection() as conn:
            tasks = [t for t in await left_over(conn, day) if mine is None or t["external_id"] in mine]
            cur = await conn.execute("SELECT allowed OR EXISTS (SELECT 1 FROM day_changes c WHERE c.day = d.day"
                                     " AND c.kind = 'bumped') AS allowed FROM new_days d WHERE day = %s", (day,))
            if not (await cur.fetchone())["allowed"] and len(tasks) > await settings.number(conn, "bump_without_asking"):
                log.info("start of the day: %s tasks would move, so it asks first", len(tasks))
                await conn.execute("UPDATE new_days SET too_many = true, bumped_at = %s WHERE day = %s", (now, day))
                return
            for t in tasks:
                log.info("start of the day: moving task %s from %s", t["external_id"], t["due_on"])
                await self._plan(conn, day, "bumped", t, day)
        await self._carry_out(day, "bumped", now)
        async with self.pool.connection() as conn:
            await conn.execute("UPDATE new_days SET bumped_at = %s WHERE day = %s", (now, day))

    async def _plan(self, conn, day: date, kind: str, task: dict, to_on: date | None) -> None:
        await conn.execute(
            "INSERT INTO day_changes (id, day, kind, task_gid, name, from_on, from_at, to_on)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (day, task_gid, kind) DO NOTHING",
            (uuid4(), day, kind, task["external_id"], task["name"], task["due_on"], task["due_at"], to_on))

    async def _carry_out(self, day: date, kind: str, now: datetime) -> None:
        """Tell Asana about each planned change. Raises if Asana is down, with the rest still planned."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM day_changes WHERE day = %s AND kind = %s AND state = 'planned' ORDER BY from_on, task_gid",
                (day, kind))
            planned = await cur.fetchall()
        for change in planned:
            async with self.lock, self.pool.connection() as conn:
                cur = await conn.execute("SELECT completed_at, due_on FROM tasks WHERE source = 'asana'"
                                         " AND external_id = %s FOR UPDATE", (change["task_gid"],))
                task, state = await cur.fetchone(), "skipped"
                if task is not None and (task["completed_at"] is not None if kind == "finished"
                                         else task["due_on"] == change["to_on"]):
                    state = "done"   # Asana heard of it right before we crashed
                elif task is not None and task["completed_at"] is None and task["due_on"] == change["from_on"]:
                    # Otherwise you got to it first.
                    try:
                        await self._tell_asana(change)
                        await self._change_copy(conn, change, now)
                        state = "done"
                    except AsanaError as e:
                        if e.transient:
                            raise
                        log.warning("start of the day: Asana refused task %s: %s", change["task_gid"], e)
                await conn.execute("UPDATE day_changes SET state = %s WHERE id = %s", (state, change["id"]))

    async def _tell_asana(self, change: dict) -> None:
        gid = change["task_gid"]
        if change["kind"] == "finished":
            await self.asana.complete_task(gid)
        elif change["from_at"] is None:
            await self.asana.set_due_on(gid, change["to_on"].isoformat())
        else:   # the same time of day. Giving Asana only a date would drop it.
            await self.asana.set_due_at(gid, self._same_time(change).isoformat())

    def _same_time(self, change: dict) -> datetime:
        clock = change["from_at"].astimezone(self.tz).time()
        return datetime.combine(change["to_on"], clock, tzinfo=self.tz).astimezone(timezone.utc)

    async def _change_copy(self, conn, change: dict, now: datetime) -> None:
        """Ours too, so that the next copy shows nothing new: this isn't you crossing something off."""
        where = " WHERE source = 'asana' AND external_id = %s"
        if change["kind"] == "finished":
            await conn.execute("UPDATE tasks SET completed_at = %s" + where, (now, change["task_gid"]))
        else:
            await conn.execute(
                "UPDATE tasks SET first_due_on = COALESCE(first_due_on, due_on), due_on = %s, due_at = %s" + where,
                (change["to_on"], change["from_at"] and self._same_time(change), change["task_gid"]))

    # ---------- answers to the morning question ----------

    async def bump_anyway(self, now: datetime) -> None:
        """You said yes to moving more than `bump_without_asking`. If Asana is down, `run` carries on."""
        day = now.astimezone(self.tz).date()
        async with self.pool.connection() as conn:
            cur = await conn.execute("UPDATE new_days SET too_many = false, bumped_at = NULL, allowed = true"
                                     " WHERE day = %s AND too_many RETURNING 1", (day,))
            if await cur.fetchone() is None:
                return   # yesterday's question, or you've answered it already
        self._try_again = None
        await self.run(now)

    async def undo(self, id: UUID, now: datetime) -> str | None:
        """Take one change back in Asana. Returns something to tell you, if there is anything."""
        async with self.lock, self.pool.connection() as conn:
            cur = await conn.execute("SELECT * FROM day_changes WHERE id = %s FOR UPDATE", (id,))
            change = await cur.fetchone()
            if change is None or change["state"] != "done":
                return None
            gid, where = change["task_gid"], " WHERE source = 'asana' AND external_id = %s"
            told = None
            if change["kind"] == "finished":
                await self.asana.reopen_task(gid)
                await conn.execute("UPDATE tasks SET completed_at = NULL" + where, (gid,))
                cur = await conn.execute("SELECT 1 FROM tasks WHERE source = 'asana' AND name = %s AND external_id <> %s"
                                         " AND completed_at IS NULL LIMIT 1", (change["name"], gid))
                if await cur.fetchone() is not None:
                    told = f"Asana has already made the next {change['name']}. That copy is yours to delete."
            else:
                if change["from_at"] is None:
                    await self.asana.set_due_on(gid, change["from_on"].isoformat())
                else:
                    await self.asana.set_due_at(gid, change["from_at"].astimezone(timezone.utc).isoformat())
                await conn.execute("UPDATE tasks SET due_on = %s, due_at = %s, first_due_on = NULLIF(first_due_on, %s)"
                                   + where, (change["from_on"], change["from_at"], change["from_on"], gid))
            await conn.execute("UPDATE day_changes SET state = 'undone' WHERE id = %s", (id,))
            return told


async def command(conn, args: list[str], now: datetime, tz) -> str:
    if args in (["on"], ["off"]):
        await settings.put(conn, "new_day", int(args == ["on"]))
        await conn.commit()
        if args == ["off"]:
            return "Off. Nothing is finished or moved by itself any more."
        return "On. It finishes and moves tasks at 12:01 AM, and today's within a minute from now."
    if args:
        return __doc__.split("\n\n")[2]
    day = now.astimezone(tz).date()
    done = await mostly_done(conn, day, tz)
    gids = {t["external_id"] for t in done}
    left = [t for t in await left_over(conn, day) if t["external_id"] not in gids]
    lines = ["It's on." if await settings.number(conn, "new_day") else "It's off. If it were on, today it would:"]
    lines += [f"  finish {t['name']}: {t['worked']} of {t['minutes']} minutes done" for t in done]
    lines += [f"  move {t['name']} from {t['due_on']} to {day}" for t in left]
    if len(left) > await settings.number(conn, "bump_without_asking"):
        lines.append("  (that's many, so it would ask before moving any)")
    return "\n".join(lines) if done or left else lines[0] + "\n  change nothing: no open task is from an earlier day."


async def main(args: list[str]) -> None:
    from .config import Config
    config = Config.from_env()
    async with await psycopg.AsyncConnection.connect(config.database_url, row_factory=dict_row) as conn:
        print(await command(conn, args, datetime.now(timezone.utc), config.tz))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
