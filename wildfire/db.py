"""Connection settings shared by db/manage.py, the simulator, the API and the tests."""

from __future__ import annotations

import os
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parent.parent


def load_env() -> None:
    """Load .env if python-dotenv is installed; real environment variables win."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(ROOT / ".env", override=False)


def conninfo(dbname: str | None = None, app: str = "wildfire") -> str:
    """libpq conninfo from the standard PG* variables; defaults to the main database.

    `app` becomes the session's application_name, which change_log records as
    "changed_by" (psql sessions show up as "psql").
    """
    return psycopg.conninfo.make_conninfo(
        application_name=app,
        host=os.getenv("PGHOST", "localhost"),
        port=os.getenv("PGPORT", "5432"),
        user=os.getenv("PGUSER", "postgres"),
        password=os.getenv("PGPASSWORD") or None,
        dbname=dbname or main_db_name(),
    )


def main_db_name() -> str:
    return os.getenv("WILDFIRE_DB", "wildfire")


def test_db_name() -> str:
    return os.getenv("WILDFIRE_TEST_DB", "wildfire_test")


def connect(dbname: str | None = None, app: str = "wildfire", **kwargs) -> psycopg.Connection:
    return psycopg.connect(conninfo(dbname, app), **kwargs)
