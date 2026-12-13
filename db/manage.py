"""Database helper: create/reset a database and apply migrations + seed.

Uses psycopg only, so it works without psql on the PATH.

    python db/manage.py reset              # rebuild the main database (WILDFIRE_DB)
    python db/manage.py reset --test       # rebuild the test database (WILDFIRE_TEST_DB)
    python db/manage.py reset --no-seed    # schema and reference data only
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS = ROOT / "db" / "migrations"
SEED = ROOT / "db" / "seed"


def load_env() -> None:
    """Load .env if python-dotenv is installed; real env vars win."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(ROOT / ".env", override=False)


def conninfo(dbname: str) -> str:
    """Build a libpq conninfo from the standard PG* variables plus a db name."""
    return psycopg.conninfo.make_conninfo(
        host=os.getenv("PGHOST", "localhost"),
        port=os.getenv("PGPORT", "5432"),
        user=os.getenv("PGUSER", "postgres"),
        password=os.getenv("PGPASSWORD") or None,
        dbname=dbname,
    )


def main_db_name() -> str:
    return os.getenv("WILDFIRE_DB", "wildfire")


def test_db_name() -> str:
    return os.getenv("WILDFIRE_TEST_DB", "wildfire_test")


def sql_files(include_seed: bool) -> list[Path]:
    files = sorted(MIGRATIONS.glob("*.sql"))
    if include_seed:
        files += sorted(SEED.glob("*.sql"))
    return files


def recreate_database(dbname: str) -> None:
    """Drop (forcing out other sessions) and create an empty database."""
    with psycopg.connect(conninfo(os.getenv("PGADMIN_DB", "postgres")), autocommit=True) as admin:
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(dbname)))
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))


def apply_files(dbname: str, include_seed: bool = True, verbose: bool = True) -> None:
    """Run every migration (and seed) file in one transaction: all or nothing."""
    with psycopg.connect(conninfo(dbname)) as conn:
        for path in sql_files(include_seed):
            if verbose:
                print(f"  applying {path.relative_to(ROOT).as_posix()}")
            # No parameters -> simple query protocol, so multi-statement files and $$ bodies work.
            conn.execute(path.read_text(encoding="utf-8"))


def reset(dbname: str, include_seed: bool = True, verbose: bool = True) -> None:
    recreate_database(dbname)
    apply_files(dbname, include_seed, verbose)


def main(argv: list[str] | None = None) -> int:
    load_env()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p_reset = sub.add_parser("reset", help="drop, recreate, migrate and seed a database")
    p_reset.add_argument("--test", action="store_true", help="target WILDFIRE_TEST_DB instead of WILDFIRE_DB")
    p_reset.add_argument("--no-seed", action="store_true", help="skip db/seed/*.sql")
    args = parser.parse_args(argv)

    dbname = test_db_name() if args.test else main_db_name()
    print(f"Resetting database '{dbname}'")
    try:
        reset(dbname, include_seed=not args.no_seed)
    except psycopg.OperationalError as exc:
        print(f"Could not connect to PostgreSQL: {exc}", file=sys.stderr)
        return 1
    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
