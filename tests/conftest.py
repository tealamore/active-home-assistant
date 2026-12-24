import asyncio
import functools
import os

import httpx
import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from assistant import db

TEST_DB = os.environ.get("TEST_DATABASE_URL")

# Every HTTP client reads all the root certificates again, and a test makes about ten. None calls a real service.
httpx._transports.default.create_ssl_context = functools.cache(httpx._transports.default.create_ssl_context)


@pytest.fixture(scope="session")
def fresh_database():
    """Empties the test database. Copying a migrated one takes a fraction of running every migration again."""
    if not TEST_DB:
        pytest.skip("TEST_DATABASE_URL not set")
    name = conninfo_to_dict(TEST_DB)["dbname"]
    template = f"{name}_migrated"

    async def migrate():
        async with await psycopg.AsyncConnection.connect(make_conninfo(TEST_DB, dbname=template), row_factory=dict_row) as c:
            await db.migrate(c)

    with psycopg.connect(make_conninfo(TEST_DB, dbname="postgres"), autocommit=True) as admin:
        def make(new, like):
            admin.execute(f'DROP DATABASE IF EXISTS "{new}" WITH (FORCE)')
            admin.execute(f'CREATE DATABASE "{new}" TEMPLATE "{like}" STRATEGY FILE_COPY')
        make(template, "template0")
        asyncio.run(migrate())
        yield lambda: make(name, template)
        admin.execute(f'DROP DATABASE "{template}"')


@pytest.fixture
async def conn(fresh_database):
    """A connection to a freshly migrated, empty test database."""
    fresh_database()
    async with await psycopg.AsyncConnection.connect(TEST_DB, row_factory=dict_row) as c:
        yield c
