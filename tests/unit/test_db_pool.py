"""The engine's connection pool is fixed-size and configurable.

Creating an engine doesn't connect to the database, so no Postgres is needed.
"""

import threading
from collections.abc import Iterator

import pytest
from sqlalchemy import Engine
from sqlalchemy.pool import QueuePool

from authz.db import (
    METRICS_POOL_TIMEOUT_SECONDS,
    connect_args,
    dispose_engine,
    get_engine,
    get_metrics_engine,
)
from authz.settings import get_settings

DUMMY_URL = "postgresql+psycopg://user:pass@localhost:1/none"


@pytest.fixture(autouse=True)
def _fresh_engine(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Build the settings and engine from this test's environment.

    Both are built once and cached, so they're cleared before the test (to
    pick up the patched variables) and after it (so later tests don't get
    this dummy engine).
    """
    monkeypatch.setenv("DATABASE_URL", DUMMY_URL)
    get_settings.cache_clear()
    dispose_engine()
    yield
    dispose_engine()
    get_settings.cache_clear()


def _pool_limits() -> tuple[int, int]:
    """(pool size, overflow allowed) of the app's engine."""
    pool = get_engine().pool
    assert isinstance(pool, QueuePool)
    # SQLAlchemy has no public getter for the overflow limit.
    return pool.size(), pool._max_overflow  # pyright: ignore[reportPrivateUsage]


def test_pool_is_fixed_size_by_default() -> None:
    assert _pool_limits() == (10, 0)


def test_pool_limits_come_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DB_POOL_SIZE", "3")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "2")
    assert _pool_limits() == (3, 2)


def test_concurrent_first_calls_share_one_engine() -> None:
    """The first burst of requests in a worker must not each build an engine.

    Every request calls get_engine() from its own threadpool thread. If two
    threads both find no engine yet and both build one, each extra engine
    brings its own pool, and the worker opens far more connections than
    db_pool_size allows. A Barrier releases all the threads at the same
    moment, so they really do race for the first call.
    """
    threads = 50
    barrier = threading.Barrier(threads)
    engines: list[Engine] = []

    def first_call() -> None:
        barrier.wait()
        engines.append(get_engine())  # list.append is thread-safe

    workers = [threading.Thread(target=first_call) for _ in range(threads)]
    for t in workers:
        t.start()
    for t in workers:
        t.join()

    assert len({id(e) for e in engines}) == 1


def test_the_scrape_pool_is_small_separate_and_quick_to_give_up() -> None:
    """GET /metrics reads through its own pool, so a scrape never queues behind
    swipes for a connection, and gives up well inside Prometheus's 4 s timeout."""
    metrics_engine = get_metrics_engine()
    pool = metrics_engine.pool
    assert isinstance(pool, QueuePool)
    assert metrics_engine is not get_engine()
    assert pool.size() == 1
    assert pool._max_overflow == 1  # pyright: ignore[reportPrivateUsage]
    assert pool.timeout() == METRICS_POOL_TIMEOUT_SECONDS < 4
    assert get_metrics_engine() is metrics_engine


def test_dispose_forgets_both_engines() -> None:
    first = (get_engine(), get_metrics_engine())
    dispose_engine()
    assert get_engine() is not first[0]
    assert get_metrics_engine() is not first[1]


def test_pre_ping_is_on_by_default() -> None:
    assert get_engine().pool._pre_ping is True  # pyright: ignore[reportAttributeAccessIssue]


def test_pre_ping_can_be_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_POOL_PRE_PING", "false")
    assert get_engine().pool._pre_ping is False  # pyright: ignore[reportAttributeAccessIssue]


def test_a_request_waits_at_most_the_pool_timeout_for_a_connection() -> None:
    pool = get_engine().pool
    assert isinstance(pool, QueuePool)
    assert pool.timeout() == 5.0


def test_by_default_only_the_connect_timeout_is_sent() -> None:
    assert connect_args(get_settings()) == {"connect_timeout": 3}


def test_server_side_timeouts_go_in_the_session_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DB_CONNECT_TIMEOUT_SECONDS", "4")
    monkeypatch.setenv("DB_STATEMENT_TIMEOUT_MS", "5000")
    monkeypatch.setenv("DB_LOCK_TIMEOUT_MS", "2000")
    monkeypatch.setenv("DB_IDLE_IN_TRANSACTION_TIMEOUT_MS", "10000")
    get_settings.cache_clear()
    assert connect_args(get_settings()) == {
        "connect_timeout": 4,
        "options": "-c statement_timeout=5000 -c lock_timeout=2000"
        " -c idle_in_transaction_session_timeout=10000",
    }
