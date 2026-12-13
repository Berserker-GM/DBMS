"""Shared pytest fixtures.

Tests run against a real PostgreSQL database (WILDFIRE_TEST_DB, default
'wildfire_test'). It is rebuilt from db/migrations + db/seed once per test
session. Each test then gets its own connection inside a transaction that
is rolled back afterwards, so tests never see each other's rows.
"""

from __future__ import annotations

import sys
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "db"))

import manage  # noqa: E402  (db/manage.py)

manage.load_env()


@pytest.fixture(scope="session")
def test_db() -> str:
    """Rebuild the test database once per session and return its name."""
    dbname = manage.test_db_name()
    if dbname == manage.main_db_name():
        pytest.exit("WILDFIRE_TEST_DB must differ from WILDFIRE_DB; refusing to wipe the main database.")
    try:
        manage.reset(dbname, include_seed=True, verbose=False)
    except psycopg.OperationalError as exc:
        pytest.exit(f"Cannot reach PostgreSQL for the test database: {exc}")
    return dbname


@pytest.fixture
def conn(test_db: str):
    """A connection with an open transaction that is always rolled back."""
    with psycopg.connect(manage.conninfo(test_db)) as connection:
        # Start the outer transaction now, so `with conn.transaction()` inside
        # a test creates a SAVEPOINT rather than committing.
        connection.execute("SELECT 1")
        try:
            yield connection
        finally:
            connection.rollback()


@pytest.fixture
def ids(conn) -> dict[str, int]:
    """Map seed names/codes to their generated ids, e.g. ids['N-01'], ids['Pine Ridge']."""
    found: dict[str, int] = {}
    for table, key in (("forest_zone", "name"), ("weather_station", "name"), ("sensor_node", "code")):
        for name, row_id in conn.execute(f"SELECT {key}, id FROM {table}"):
            found[name] = row_id
    return found
