"""What the watchers report, and what they should look for.

A watcher runs on each of your computers. It says what kind of program is in front, and names it
only if it's a game. Only its last report is kept.

    docker compose exec assistant python -m assistant.watcher                                  # show the lists
    docker compose exec assistant python -m assistant.watcher add game_programs emulator.exe
    docker compose exec assistant python -m assistant.watcher remove game_programs emulator.exe

Lists: game_programs, ignored_programs, video_sites, blocked_sites, blocked_programs, blocked_words.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import zlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

from . import settings

LISTS = ("game_programs", "ignored_programs", "video_sites", "blocked_sites", "blocked_programs", "blocked_words")
KINDS = ("game", "browser", "other", "blocked", "none")
FRESH = timedelta(seconds=90)      # three reports missed: it's not there any more
LONGEST = timedelta(hours=24)      # a game can't have been in front longer than this


@dataclass(frozen=True)
class Report:
    run_id: UUID
    seq: int
    sent_at: datetime
    stopping: bool
    kind: str
    game: str | None
    since: datetime


async def save(conn, device: str, r: Report, now: datetime) -> bool:
    """Keep this report, unless a newer one from the same run came first."""
    # How long it's been in front, by that computer's own clock, which may be off.
    playing = min(max(r.sent_at - r.since, timedelta()), LONGEST)
    game = r.kind == "game"
    cur = await conn.execute(
        "INSERT INTO watchers (device, run_id, seq, received_at, stopping, front_kind, game, game_since)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (device) DO UPDATE SET run_id = EXCLUDED.run_id,"
        " seq = EXCLUDED.seq, received_at = EXCLUDED.received_at, stopping = EXCLUDED.stopping,"
        " front_kind = EXCLUDED.front_kind, game = EXCLUDED.game, game_since = EXCLUDED.game_since"
        " WHERE watchers.run_id <> EXCLUDED.run_id OR watchers.seq < EXCLUDED.seq RETURNING 1",
        (device, r.run_id, r.seq, now, r.stopping, r.kind, r.game if game else None, now - playing if game else None))
    return await cur.fetchone() is not None


@dataclass(frozen=True)
class Seen:
    """What all your computers show together."""
    watching: bool                  # at least one watcher is there to say
    game: str | None = None
    since: datetime | None = None   # None if no game is in front
    at: datetime | None = None      # when that was reported


async def look(conn, now: datetime, last_words: str | None = None) -> Seen:
    """`last_words` is a watcher that just said it's stopping: what it saw still counts this once."""
    cur = await conn.execute("SELECT * FROM watchers WHERE received_at > %s AND (NOT stopping OR device = %s)",
                             (now - FRESH, last_words))
    seen = await cur.fetchall()
    games = [w for w in seen if w["front_kind"] == "game"]
    if not games:
        return Seen(bool(seen))
    first = min(games, key=lambda w: w["game_since"])
    return Seen(True, first["game"], first["game_since"], max(w["received_at"] for w in games))


async def lists(conn) -> dict[str, list[str]]:
    cur = await conn.execute("SELECT * FROM watcher_lists ORDER BY list, entry")
    found = {name: [] for name in LISTS}
    for r in await cur.fetchall():
        found[r["list"]].append(r["entry"])
    return found


async def wanted(conn) -> dict:
    """The settings as a watcher gets them. The version is made from the rest, so it changes when they do."""
    rest = {"poll_seconds": await settings.number(conn, "poll_seconds"),
            "report_seconds": await settings.number(conn, "report_seconds"), **await lists(conn)}
    return {"version": zlib.crc32(json.dumps(rest).encode()), **rest}


async def run(conn, args: list[str]) -> str:
    match args:
        case []:
            return "\n".join(f"{name}: {', '.join(entries) or 'none'}" for name, entries in (await lists(conn)).items())
        case ["add" | "remove" as command, name, *words] if name in LISTS and "".join(words).strip():
            entry = " ".join(" ".join(words).split()).lower()
            if len(entry) > 200:
                return "That's too long."
            if command == "add":
                await conn.execute("INSERT INTO watcher_lists VALUES (%s, %s) ON CONFLICT DO NOTHING", (name, entry))
                return f"Added to {name}: {entry}"
            cur = await conn.execute("DELETE FROM watcher_lists WHERE list = %s AND entry = %s RETURNING 1", (name, entry))
            return f"Removed from {name}: {entry}" if await cur.fetchone() else f"{name} doesn't have {entry}."
    return __doc__.strip()


async def main(args: list[str]) -> None:
    conn = await psycopg.AsyncConnection.connect(os.environ["DATABASE_URL"], row_factory=dict_row)
    async with conn:
        print(await run(conn, args))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
