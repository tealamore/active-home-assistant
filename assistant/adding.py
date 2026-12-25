"""Tasks you add in the app. Each is saved here first and tried until Asana has it, so none gets lost.

Asana makes another task each time it's asked, and an answer can get lost on the way. So before it
asks again, this looks whether Asana has the task already.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from uuid import UUID

from .asana.client import AsanaError
from .asana.parse import display_name, parse_estimate
from .asana.sync import store_new
from .messages import notice

log = logging.getLogger(__name__)
REPLY_SECONDS = 6                    # the app gives up on a reply after 10
CLOCKS_APART = timedelta(hours=1)    # how far this PC's clock may be off from Asana's
LONGEST_WAIT = 60                    # minutes between two tries, which start at 1 and double
AT_ONCE = 3                          # in each round, so that a slow Asana doesn't hold up your timers
REFUSED_FOR = timedelta(days=30)     # how long the app is told that Asana refused one


class NotAdded(Exception):
    """Asana won't have it, so it's still yours to keep."""


def asana_name(name: str, minutes: int | None) -> str:
    """`Dishes` and 15 -> `Dishes (15)`. An estimate that's in the name already stays, unless it's `(0)`."""
    if minutes is None or parse_estimate(name).minutes:
        return name
    return f"{display_name(name) or name} ({minutes})"


async def not_there(conn, now: datetime) -> dict[str, list[dict]]:
    """For the app: `adding` is what Asana doesn't have yet, and `refused` what it won't have, so that
    the app can keep it."""
    cur = await conn.execute(
        "SELECT id, name, state FROM added_tasks WHERE state = 'waiting' OR (state = 'failed' AND received_at >= %s)"
        " ORDER BY received_at, id", (now - REFUSED_FOR,))
    lists = {"adding": [], "refused": []}
    for r in await cur.fetchall():
        lists["adding" if r["state"] == "waiting" else "refused"].append(
            {"id": str(r["id"]), "name": display_name(r["name"]), "minutes": parse_estimate(r["name"]).minutes})
    return lists


class Adder:
    """`lock` keeps a copy of Asana from being taken while a task is being added."""

    def __init__(self, pool, asana, tz, lock: asyncio.Lock):
        self.pool, self.asana, self.tz, self.lock = pool, asana, tz, lock

    async def add(self, id: UUID, name: str, minutes: int | None, now: datetime) -> bool:
        """Save it and try Asana once. Returns whether Asana has it. The same id again changes nothing."""
        async with self.pool.connection() as conn:
            if self.asana is None:
                state = await self._state(conn, id)
                if state is None:
                    raise NotAdded("Asana is turned off (ASANA_ENABLED=false).")
                return state == "sent"
            cur = await conn.execute(
                "INSERT INTO added_tasks (id, name, received_at, next_try_at) VALUES (%s, %s, %s, %s)"
                " ON CONFLICT (id) DO NOTHING RETURNING id", (id, asana_name(name, minutes), now, now))
            is_new = await cur.fetchone() is not None
        if is_new:
            try:
                async with asyncio.timeout(REPLY_SECONDS):
                    await self._send(id, now, tell=False)
            except (AsanaError, TimeoutError) as e:
                log.warning("couldn't add a task to Asana yet: %s", str(e) or "it took too long")
        async with self.pool.connection() as conn:
            state = await self._state(conn, id)
        if state == "failed":
            raise NotAdded("Asana didn't accept that task.")
        return state == "sent"

    @staticmethod
    async def _state(conn, id: UUID) -> str | None:
        cur = await conn.execute("SELECT state FROM added_tasks WHERE id = %s", (id,))
        row = await cur.fetchone()
        return row and row["state"]

    async def run(self, now: datetime) -> None:
        """Try again what's due. Asana being down for one means it's down for the rest."""
        if self.asana is None:
            return
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT id FROM added_tasks WHERE state = 'waiting' AND next_try_at <= %s"
                                     " ORDER BY received_at, id LIMIT %s", (now, AT_ONCE))
            due = [r["id"] for r in await cur.fetchall()]
        for id in due:
            try:
                await self._send(id, now, tell=True)
            except AsanaError as e:
                log.warning("couldn't add a task to Asana yet: %s", e)
                return

    async def _send(self, id: UUID, now: datetime, tell: bool) -> None:
        """Get it into Asana and our copy. Raises AsanaError if it has to be tried again. `tell` is for
        when nobody is waiting to hear that Asana refused it."""
        async with self.lock:
            async with self.pool.connection() as conn:
                cur = await conn.execute(
                    "UPDATE added_tasks SET tries = tries + 1,"
                    " next_try_at = %s + interval '1 minute' * least(power(2, least(tries, 10)), %s)"
                    " WHERE id = %s AND state = 'waiting' RETURNING *", (now, LONGEST_WAIT, id))
                row = await cur.fetchone()
            if row is None:
                return
            task = await self._made_before(row) if row["asked_at"] else None
            if task is None:
                # Today is the day it gets there: Obsidian shows only what's due today, not what's late.
                due_on = now.astimezone(self.tz).date()
                async with self.pool.connection() as conn:
                    await conn.execute("UPDATE added_tasks SET asked_at = %s, due_on = %s WHERE id = %s", (now, due_on, id))
                try:
                    task = await self.asana.create_task(row["name"], due_on.isoformat())
                except AsanaError as e:
                    if e.transient:
                        raise
                    log.warning("Asana refused a new task: %s", e)
                    async with self.pool.connection() as conn:
                        await conn.execute("UPDATE added_tasks SET state = 'failed' WHERE id = %s", (id,))
                        if tell:
                            await notice(conn, f"Asana refused to add \"{row['name']}\" ({e}). The app keeps it on your phone.", now)
                    return
            async with self.pool.connection() as conn:
                await store_new(conn, task, now)
                await conn.execute("UPDATE added_tasks SET state = 'sent', sent_at = %s, task_gid = %s WHERE id = %s",
                                   (now, str(task["gid"]), id))

    async def _made_before(self, row: dict) -> dict | None:
        """The task that Asana made the last time it was asked, if the answer to that got lost."""
        since = row["asked_at"] - CLOCKS_APART
        found = await self.asana.tasks_since(since)
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT task_gid FROM added_tasks WHERE task_gid IS NOT NULL")
            others = {r["task_gid"] for r in await cur.fetchall()}
            # Moved since, by the start of the day or in Obsidian. A repeating task's next copy has the
            # same name and another date too, but it was never due on this one.
            cur = await conn.execute("SELECT external_id FROM tasks WHERE source = 'asana' AND first_due_on = %s", (row["due_on"],))
            moved = {r["external_id"] for r in await cur.fetchall()}
        def apart(task):
            return abs(datetime.fromisoformat(task["created_at"]) - row["asked_at"])
        same = [t for t in found if t["name"] == row["name"]
                and (t["due_on"] == row["due_on"].isoformat() or str(t["gid"]) in moved)
                and datetime.fromisoformat(t["created_at"]) >= since and str(t["gid"]) not in others]
        return min(same, key=apart, default=None)
