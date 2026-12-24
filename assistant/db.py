"""Postgres access: a connection pool and a tiny migration runner.

Migrations are numbered plain SQL files in assistant/migrations, applied in
order at startup. Each file runs in its own transaction, and an advisory lock
stops two processes from migrating at once.
"""
from __future__ import annotations

import logging
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_LOCK_ID = 774_211  # arbitrary, unique to this app


async def open_pool(url: str) -> AsyncConnectionPool:
    pool = AsyncConnectionPool(url, min_size=1, max_size=5, open=False, kwargs={"row_factory": dict_row})
    await pool.open(wait=True)
    return pool


def migration_files() -> list[Path]:
    files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    names = [f.name.split("_", 1)[0] for f in files]
    if len(set(names)) != len(names):
        raise RuntimeError("two migrations share a number")
    return files


async def is_new(conn: psycopg.AsyncConnection) -> bool:
    """Whether the assistant has never used this database."""
    cur = await conn.execute("SELECT to_regclass('schema_migrations') IS NULL AS new")
    row = await cur.fetchone()
    await conn.commit()
    return row["new"]


async def migrate(conn: psycopg.AsyncConnection) -> list[str]:
    """Apply pending migrations. Returns the names applied."""
    applied: list[str] = []
    await conn.execute("SELECT pg_advisory_lock(%s)", (_LOCK_ID,))
    try:
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        await conn.commit()
        cur = await conn.execute("SELECT name FROM schema_migrations")
        done = {row["name"] if isinstance(row, dict) else row[0] for row in await cur.fetchall()}
        for path in migration_files():
            if path.name in done:
                continue
            async with conn.transaction():
                await conn.execute(path.read_text())
                await conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,))
            log.info("applied migration %s", path.name)
            applied.append(path.name)
    finally:
        await conn.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_ID,))
        await conn.commit()
    return applied
