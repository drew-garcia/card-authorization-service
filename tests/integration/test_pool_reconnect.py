"""What a pooled connection that Postgres has dropped costs, with and without pre-ping.

DB_POOL_PRE_PING trades a round trip per checkout (SELECT 1) against
failing a request when a pooled connection is dead, after a Postgres
restart, a failover or an idle-connection timeout. These tests pin the
two sides of that trade on real Postgres: pg_terminate_backend kills the
pool's connections the way a restart would, as seen from the client.
design-notes/optimization-pass.md.
"""

from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from authz.db import dispose_engine, get_engine
from authz.settings import get_settings


@pytest.fixture
def app_engine(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    test_database_url: str,
    engine: Engine,  # authz_test, migrated; also used to kill connections
) -> Iterator[Engine]:
    """The app's own engine (db.get_engine), with pre-ping set by the test's param."""
    monkeypatch.setenv("DATABASE_URL", test_database_url)
    monkeypatch.setenv("DB_POOL_PRE_PING", request.param)
    get_settings.cache_clear()
    dispose_engine()
    yield get_engine()
    dispose_engine()
    get_settings.cache_clear()


def _open_pooled_connections(app_engine: Engine, n: int) -> list[int]:
    """Check n connections out at once, so the pool holds n; return their pids."""
    held = [app_engine.connect() for _ in range(n)]
    pids = [c.execute(text("SELECT pg_backend_pid()")).scalar_one() for c in held]
    for c in held:
        c.close()  # back to the pool, still open
    return pids


def _kill(engine: Engine, pids: list[int]) -> None:
    with engine.connect() as admin:
        for pid in pids:
            admin.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})


def _query(app_engine: Engine) -> bool:
    """One request's worth of work; True if it succeeded."""
    try:
        with app_engine.connect() as c:
            c.execute(text("SELECT 1")).scalar_one()
        return True
    except DBAPIError as e:
        # Only a dropped connection is the expected failure.
        assert e.connection_invalidated
        return False


@pytest.mark.parametrize("app_engine", ["true"], indirect=True)
def test_with_pre_ping_a_dropped_connection_never_fails_a_request(
    app_engine: Engine, engine: Engine
) -> None:
    _kill(engine, _open_pooled_connections(app_engine, 3))
    assert [_query(app_engine) for _ in range(5)] == [True] * 5


@pytest.mark.parametrize("app_engine", ["false"], indirect=True)
def test_without_pre_ping_dropped_connections_fail_one_request_then_recover(
    app_engine: Engine, engine: Engine
) -> None:
    """The first request on a dead connection fails; the rest are fine.

    SQLAlchemy treats a disconnect error as "the database went away": it
    invalidates that connection and marks every connection the pool opened
    before it as stale, so they are replaced on their next checkout instead
    of each failing one more request. With all 3 pooled connections dead,
    exactly 1 request fails per process, not 3.
    """
    _kill(engine, _open_pooled_connections(app_engine, 3))
    assert [_query(app_engine) for _ in range(5)] == [False] + [True] * 4
