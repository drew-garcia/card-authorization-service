"""Database engine and per-request sessions."""

import threading
from collections.abc import Iterator

from sqlalchemy import Engine
from sqlmodel import Session, create_engine

from authz.settings import get_settings
from authz.tracing import instrument_engine

_engine: Engine | None = None
_engine_lock = threading.Lock()
_metrics_engine: Engine | None = None

# The metrics engine's limits. One connection, and a scrape waits at most a
# second for it (and two to connect): /metrics must answer well inside
# Prometheus's 4 s scrape timeout even when the main pool is exhausted.
METRICS_POOL_TIMEOUT_SECONDS = 1
METRICS_CONNECT_TIMEOUT_SECONDS = 2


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
                # pool_timeout (30 s by default).
                _engine = create_engine(
                    settings.database_url,
                    pool_pre_ping=True,
                    pool_size=settings.db_pool_size,
                    max_overflow=settings.db_max_overflow,
                )
                # A span per SQL statement. Listeners on this engine only;
                # they cost nothing while tracing is off (no provider).
                instrument_engine(_engine)
    return _engine


def get_metrics_engine() -> Engine:
    """A one-connection engine of its own, for the backlog read in GET /metrics.

    Why not the main pool: the API is overloaded exactly when its pool is
    exhausted, and a scrape queued behind swipes for a connection (30 s by
    default) would time out. Prometheus would then mark the API down,
    dropping every API metric and firing ApiDown, which is the wrong alert
    at the worst moment (design-notes/slos.md). With its own connection, a
    scrape waits at most METRICS_POOL_TIMEOUT_SECONDS and then leaves the
    backlog series out. One more connection per API worker process.

    Not instrumented for tracing: scrapes aren't traced either.
    """
    global _metrics_engine
    if _metrics_engine is None:
        with _engine_lock:
            if _metrics_engine is None:
                _metrics_engine = create_engine(
                    get_settings().database_url,
                    pool_pre_ping=True,
                    pool_size=1,
                    max_overflow=0,
                    pool_timeout=METRICS_POOL_TIMEOUT_SECONDS,
                    connect_args={"connect_timeout": METRICS_CONNECT_TIMEOUT_SECONDS},
                )
    return _metrics_engine


def dispose_engine() -> None:
    """Close the engines' connections and forget them; the next call builds new ones."""
    global _engine, _metrics_engine
    with _engine_lock:
        for engine in (_engine, _metrics_engine):
            if engine is not None:
                engine.dispose()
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
    """FastAPI dependency for GET /metrics: a session on the metrics engine.

    Its own dependency so tests can point it at their database, as they do
    with get_session.
    """
    with Session(get_metrics_engine()) as session:
        yield session
