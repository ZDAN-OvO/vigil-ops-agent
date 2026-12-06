import os

import pytest
from psycopg.conninfo import conninfo_to_dict

from vigil_kb.db import Database


@pytest.fixture
async def db():
    dsn = os.environ.get("KB_TEST_DATABASE_URL")
    if not dsn or conninfo_to_dict(dsn).get("dbname") != "vigil_kb_integration":
        pytest.fail("集成测试需要单独的 vigil_kb_integration 临时库及 KB_TEST_DATABASE_URL")
    db = Database(dsn)
    async with db.connect(autocommit=True) as fixture_connection:
        await fixture_connection.execute("SELECT pg_advisory_lock(831750215)")
        await fixture_connection.execute("DROP SCHEMA IF EXISTS kb CASCADE")
        assert await db.migrate() == ["0001_kb_init.sql"]
        try:
            yield db
        finally:
            await fixture_connection.execute("DROP SCHEMA IF EXISTS kb CASCADE")
