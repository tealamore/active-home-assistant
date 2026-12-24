"""Keys for the programs that call the web server: the app, the watcher, the Obsidian plugin and
the updater.

    docker compose exec assistant python -m assistant.keys new watcher laptop
    docker compose exec assistant python -m assistant.keys revoke watcher laptop
    docker compose exec assistant python -m assistant.keys list

Each program can have a key on every device it runs on. The device is any short name you like, and
"main" if you leave it out. `new` prints the key once. If that device already had one for the same
program, the old one stops working at once. The other devices' keys aren't touched.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import re
import secrets
import sys

import psycopg
from psycopg.rows import dict_row

PARTS = ("app", "watcher", "plugin", "updater")
_DEVICE = re.compile(r"[a-z0-9][a-z0-9-]{0,29}\Z")   # like "laptop" or "pc-2"
USAGE = __doc__.strip() + "\n\nPrograms: app, watcher, plugin, updater. A device's name has a to z, 0 to 9 and hyphens, at most 30, and starts\nwith a letter or number."


def _hash(key: str) -> bytes:
    """A plain SHA-256 is enough here: the keys are 256 random bits, so there's nothing to guess."""
    return hashlib.sha256(key.encode()).digest()


async def new(conn, part: str, device: str = "main") -> str:
    if part not in PARTS or not _DEVICE.match(device):
        raise ValueError(part, device)
    key = secrets.token_urlsafe(32)
    await conn.execute(
        "INSERT INTO api_keys (part, device, key_hash) VALUES (%s, %s, %s)"
        " ON CONFLICT (part, device) DO UPDATE SET key_hash = EXCLUDED.key_hash, created_at = now()",
        (part, device, _hash(key)))
    return key


async def revoke(conn, part: str, device: str = "main") -> bool:
    cur = await conn.execute("DELETE FROM api_keys WHERE part = %s AND device = %s RETURNING part", (part, device))
    return await cur.fetchone() is not None


async def owner(conn, key: str) -> tuple[str, str] | None:
    """The program and device this key belongs to, or None if it isn't a valid key."""
    given = _hash(key)
    cur = await conn.execute("SELECT part, device, key_hash FROM api_keys")
    # compare_digest takes the same time however much of the hash matches.
    matches = [(r["part"], r["device"]) for r in await cur.fetchall()
               if hmac.compare_digest(bytes(r["key_hash"]), given)]
    return matches[0] if matches else None


async def run(conn, args: list[str]) -> str:
    match args:
        case ["list"]:
            cur = await conn.execute("SELECT part, device, created_at FROM api_keys ORDER BY part, device")
            rows = await cur.fetchall()
            return "\n".join(f"{r['part']} on {r['device']}: made {r['created_at']:%Y-%m-%d}" for r in rows) or "No keys."
        case ["new" | "revoke" as command, part, *rest] if len(rest) < 2:
            device = rest[0].lower() if rest else "main"
            if part not in PARTS or (command == "new" and not _DEVICE.match(device)):
                return USAGE
            if command == "new":
                old = " The old one just stopped working." if await revoke(conn, part, device) else ""
                return f"Key for the {part} on {device}, shown only this once.{old}\n{await new(conn, part, device)}"
            if await revoke(conn, part, device):
                return f"The key for the {part} on {device} is cancelled."
            return f"There's no key for the {part} on {device}. `list` shows the ones there are."
    return USAGE


async def main(args: list[str]) -> None:
    conn = await psycopg.AsyncConnection.connect(os.environ["DATABASE_URL"], row_factory=dict_row)
    async with conn:
        print(await run(conn, args))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
