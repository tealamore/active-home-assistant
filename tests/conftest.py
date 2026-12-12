import os

import psycopg
import pytest
from psycopg.rows import dict_row

from assistant import db

TEST_DB = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture
async def conn():
    """A connection to a freshly migrated, empty test database."""
    if not TEST_DB:
        pytest.skip("TEST_DATABASE_URL not set")
    c = await psycopg.AsyncConnection.connect(TEST_DB, row_factory=dict_row)
    await c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    await c.commit()
    await db.migrate(c)
    yield c
    await c.close()
