"""Database engine and per-request sessions."""

import threading
from collections.abc import Iterator
from typing import Any

from sqlalchemy import Engine
from sqlmodel import Session, create_engine

from authz.settings import Settings, get_settings
from authz.tracing import instrument_engine

_engine: Engine | None = None
_metrics_engine: Engine | None = None
_engine_lock = threading.Lock()

# The scrape pool (get_metrics_engine): one connection, one spare, and a
# 1 s wait for either, well inside Prometheus's 4 s scrape_timeout.
METRICS_POOL_SIZE = 1
METRICS_MAX_OVERFLOW = 1
METRICS_POOL_TIMEOUT_SECONDS = 1.0


def connect_args(settings: Settings) -> dict[str, Any]:
    """What psycopg is told when it opens each connection (the timeouts).

    connect_timeout bounds the TCP connect and Postgres's startup
    handshake. The server-side limits go in `options`, the libpq parameter
    that runs `SET name = value` for the session as it starts, so every
    pooled connection has them without an extra round trip per request.
    Values are milliseconds (Postgres reads a bare number as ms).
    """
    args: dict[str, Any] = {"connect_timeout": settings.db_connect_timeout_seconds}
    session_settings = {
        "statement_timeout": settings.db_statement_timeout_ms,
        "lock_timeout": settings.db_lock_timeout_ms,
        "idle_in_transaction_session_timeout": settings.db_idle_in_transaction_timeout_ms,
    }
    options = " ".join(
        f"-c {name}={value}"
        for name, value in session_settings.items()
        if value is not None
    )
    if options:
        args["options"] = options
    return args


def get_engine() -> Engine:
    """One engine (and connection pool) per process, built on first use.

    Built lazily rather than at import time, so importing the app doesn't need
    DATABASE_URL to be set (tests swap in their own engine).

    Sync routes run in a threadpool, so a worker's first burst of requests
    calls this from many threads at once. functools.lru_cache, used here
    before, doesn't lock while it builds the value: every thread that found
    the cache empty built its own engine, each with its own pool, and one
    worker could open 40+ connections. The lock makes exactly one thread
    build the engine while the others wait for it. The check before the lock
    keeps the common case (engine already built) lock-free; the check inside
    it stops a thread that waited from building a second one.
    """
    global _engine  # assigning a module-level name inside a function needs this
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                settings = get_settings()
                # pool_size and max_overflow: see the comment on them in
                # settings.py. A request waiting for a connection holds no row
                # locks yet, so waiting can't deadlock; it gives up after
                # pool_timeout (settings.db_pool_timeout_seconds).
                _engine = create_engine(
                    settings.database_url,
                    # SQL errors must not include bound webhook signing keys.
                    hide_parameters=True,
                    pool_pre_ping=settings.db_pool_pre_ping,
                    pool_size=settings.db_pool_size,
                    max_overflow=settings.db_max_overflow,
                    pool_timeout=settings.db_pool_timeout_seconds,
                    connect_args=connect_args(settings),
                )
                # A span per SQL statement. Listeners on this engine only;
                # they cost nothing while tracing is off (no provider).
                instrument_engine(_engine)
    return _engine


def get_metrics_engine() -> Engine:
    """A second, tiny engine per process, used only by GET /metrics.

    The scrape reads the webhook backlog from the database. Through the
    request pool, that read queued behind swipes whenever the pool was
    exhausted, which is exactly an overload. Past Prometheus's 4 s scrape
    timeout the whole scrape failed, and the decision SLO, the stall alert
    and the dead count went blind while they mattered most
    (design-notes/slos.md, "API scrape during pool exhaustion"). With its own
    pool the scrape never waits for a swipe's connection, and if its own
    connection is somehow stuck, pool_timeout gives up after 1 s; the read
    then fails, and the backlog series are left out of that one scrape while
    the rest of /metrics is still served.

    It costs up to 2 more connections per API worker (8 for 4 workers;
    Compose's Postgres allows 200). Same lazy, locked build as get_engine().
    """
    global _metrics_engine
    if _metrics_engine is None:
        with _engine_lock:
            if _metrics_engine is None:
                settings = get_settings()
                _metrics_engine = create_engine(
                    settings.database_url,
                    pool_pre_ping=True,
                    pool_size=METRICS_POOL_SIZE,
                    max_overflow=METRICS_MAX_OVERFLOW,
                    pool_timeout=METRICS_POOL_TIMEOUT_SECONDS,
                    connect_args=connect_args(settings),
                )
                instrument_engine(_metrics_engine)
    return _metrics_engine


def dispose_engine() -> None:
    """Close both engines' connections and forget them; the next call builds new ones."""
    global _engine, _metrics_engine
    with _engine_lock:
        for built in (_engine, _metrics_engine):
            if built is not None:
                built.dispose()
        _engine = None
        _metrics_engine = None


def get_session() -> Iterator[Session]:
    """FastAPI dependency: one session per request, closed when it ends.

    A generator dependency: FastAPI runs the code before `yield`, hands the
    session to the route, then runs the rest (closing it) after the response.
    """
    with Session(get_engine()) as session:
        yield session


def get_metrics_session() -> Iterator[Session]:
    """FastAPI dependency for GET /metrics: a session on the scrape pool.

    A dependency rather than a direct get_metrics_engine() call, so tests can
    swap in their own engine through app.dependency_overrides, as they do for
    get_session. A Session only takes a connection at its first query, so
    nothing waits here.
    """
    with Session(get_metrics_engine()) as session:
        yield session
