"""Empty the stack's database and velocity windows between load test steps.

    docker compose exec -T api python -m authz.loadtest.reset

Run inside the api container, it uses the stack's own DATABASE_URL and
REDIS_URL (authz_stack and Redis database 0), so nothing on the host needs
to know them. Each step starts from empty tables: otherwise every step adds
rows, the indexes grow, and later (higher-rate) steps run against a bigger
database than earlier ones, which skews the comparison.

It refuses any database whose name doesn't end in _stack, _test or _sim, so
a mistyped URL can't empty the dev database (authz).
scripts/simulate_and_check.sh --reset goes through the same guard, first
with --check (before it migrates anything), then for the reset itself: with
the stack's database on RDS (design-notes/aws-deploy.md), a wrong
DATABASE_URL is one typo away from a database that matters.
"""

import argparse
import sys

import redis
from sqlalchemy import Engine, make_url, text
from sqlmodel import SQLModel

import authz.models  # noqa: F401  # registers the tables on SQLModel.metadata

# _sim: README's native simulate-and-check uses authz_sim.
THROWAWAY_SUFFIXES = ("_stack", "_test", "_sim")


def is_throwaway_database(url: str) -> bool:
    """True if the URL names a database that is meant to be emptied."""
    name = make_url(url).database or ""
    return name.endswith(THROWAWAY_SUFFIXES)


def empty_tables(engine: Engine) -> int:
    """TRUNCATE every table the app defines. Returns how many were emptied.

    One TRUNCATE for all of them, CASCADE for the foreign keys between them;
    alembic_version isn't an app table, so the schema stays migrated.
    """
    tables = [t.name for t in SQLModel.metadata.sorted_tables]
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE"))
    return len(tables)


def empty_velocity_windows(url: str) -> bool:
    """FLUSHDB on REDIS_URL's own database. False if Redis is unreachable."""
    try:
        redis.Redis.from_url(url, socket_connect_timeout=2).flushdb()
    except (redis.ConnectionError, redis.TimeoutError):
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m authz.loadtest.reset",
        description="Empty every app table and the velocity windows.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="empty the database even if its name doesn't end in _stack, _test or _sim",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="only check the database name (exit 0 or 2); connect to nothing",
    )
    args = parser.parse_args(argv)

    # Imported here so --help works without DATABASE_URL set.
    from authz.db import get_engine
    from authz.settings import get_settings

    settings = get_settings()
    if not args.force and not is_throwaway_database(settings.database_url):
        name = make_url(settings.database_url).database
        print(f"refusing to empty database {name!r}: not *_stack, *_test or *_sim")
        return 2
    if args.check:
        return 0
    count = empty_tables(get_engine())
    flushed = empty_velocity_windows(settings.redis_url)
    print(
        f"emptied {count} tables"
        + ("" if flushed else "; Redis unreachable, velocity windows kept")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
