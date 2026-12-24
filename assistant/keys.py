"""Keys for the programs that call the web server: the app, the watcher and the Obsidian plugin.

    docker compose exec assistant python -m assistant.keys new app
    docker compose exec assistant python -m assistant.keys revoke app
    docker compose exec assistant python -m assistant.keys list

`new` prints the key once and replaces the old one, which stops working at once.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import secrets
import sys

import psycopg
from psycopg.rows import dict_row

PARTS = ("app", "watcher", "plugin")


def _hash(key: str) -> bytes:
    """A plain SHA-256 is enough here: the keys are 256 random bits, so there's nothing to guess."""
    return hashlib.sha256(key.encode()).digest()


async def new(conn, part: str) -> str:
    if part not in PARTS:
        raise ValueError(part)
    key = secrets.token_urlsafe(32)
    await conn.execute(
        "INSERT INTO api_keys (part, key_hash) VALUES (%s, %s)"
        " ON CONFLICT (part) DO UPDATE SET key_hash = EXCLUDED.key_hash, created_at = now()", (part, _hash(key)))
    return key


async def revoke(conn, part: str) -> bool:
    cur = await conn.execute("DELETE FROM api_keys WHERE part = %s RETURNING part", (part,))
    return await cur.fetchone() is not None


async def owner(conn, key: str) -> str | None:
    """Which program this key belongs to, or None if it isn't a valid key."""
    given = _hash(key)
    cur = await conn.execute("SELECT part, key_hash FROM api_keys")
    # compare_digest takes the same time however much of the hash matches.
    matches = [r["part"] for r in await cur.fetchall() if hmac.compare_digest(bytes(r["key_hash"]), given)]
    return matches[0] if matches else None


async def run(conn, args: list[str]) -> str:
    match args:
        case ["new", part] if part in PARTS:
            return f"Key for the {part}, shown only this once:\n{await new(conn, part)}"
        case ["revoke", part] if part in PARTS:
            return f"The {part}'s key is cancelled." if await revoke(conn, part) else f"The {part} has no key."
        case ["list"]:
            cur = await conn.execute("SELECT part, created_at FROM api_keys ORDER BY part")
            return "\n".join(f"{r['part']}: made {r['created_at']:%Y-%m-%d}" for r in await cur.fetchall()) or "No keys."
    return __doc__.strip()


async def main(args: list[str]) -> None:
    conn = await psycopg.AsyncConnection.connect(os.environ["DATABASE_URL"], row_factory=dict_row)
    async with conn:
        print(await run(conn, args))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
