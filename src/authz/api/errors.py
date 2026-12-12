"""Answering a request when the database is unreachable, or too slow.

Without this, a dropped or refused Postgres connection escapes the route:
RequestIdMiddleware sends a bare 500 and re-raises, uvicorn logs the
traceback again and, because the response had started, closes the client's
keep-alive connection. During a Postgres restart that turned every failed
request into a second, transport-level failure for whichever request the
client sent next on that connection (a ReadError: design-notes/bugs.md,
"Failure test 2"). Handled here, the error becomes an ordinary response:
the connection stays open, the client gets Retry-After, and the log gets
one WARNING line instead of two tracebacks.

The status stays 500, not 503. In this service a 503 means "shed: nothing
was done, sending it again is always safe" (api/load_shedding.py), and the
simulator resends a 503'd POST /cards, which has no idempotency key. A
connection lost at COMMIT leaves the outcome unknown, which is what a 500
already tells the network: retry with the same network ID, and the
idempotency key sorts it out.

A database timeout is different, and gets a 503 (design-notes/bugs.md,
"Failure test 4"). When the API runs with lock_timeout or statement_timeout
(settings.py, set for the API in docker-compose.yml), Postgres cancels the
statement and the whole transaction rolls back on a healthy connection:
nothing was written, and the outcome is known. That is the shed contract
exactly, so a timeout keeps the same promise and the same Retry-After, and
the network can retry or stand in at once.
"""

import logging

import psycopg
from fastapi import Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.exc import OperationalError

logger = logging.getLogger(__name__)

DATABASE_UNAVAILABLE_DETAIL = "database unavailable, retry later"
DATABASE_TIMEOUT_DETAIL = "database timed out, nothing was done; retry later"
# Postgres's own "go away" codes: admin_shutdown (a fast shutdown ended the
# session), crash_shutdown, cannot_connect_now (starting up or shutting down).
_SHUTDOWN_SQLSTATES = frozenset({"57P01", "57P02", "57P03"})
# query_canceled (statement_timeout, or pg_cancel_backend) and
# lock_not_available (lock_timeout, or NOWAIT, which this code never uses).
_TIMEOUT_SQLSTATES = frozenset({"57014", "55P03"})


def is_database_unavailable(exc: OperationalError) -> bool:
    """True if the database, not the request, is the problem.

    - connection_invalidated: SQLAlchemy saw the connection die mid-use;
    - no SQLSTATE: psycopg failed on the client side, before or without a
      server answer (connection refused, name not resolved, connection
      closed unexpectedly);
    - class 08 (connection exception) or a shutdown code.

    Other OperationalErrors come from a request that reached a healthy
    database. A lock or statement timeout is answered by
    is_database_timeout(); anything else (a deadlock) stays a 500 with a
    traceback, as before, because it may be a bug.
    """
    if exc.connection_invalidated:
        return True
    orig = exc.orig
    if not isinstance(orig, psycopg.Error):
        return False
    sqlstate = orig.sqlstate
    return (
        sqlstate is None or sqlstate.startswith("08") or sqlstate in _SHUTDOWN_SQLSTATES
    )


def is_database_timeout(exc: OperationalError) -> bool:
    """True if Postgres cancelled a statement on a connection that is still fine.

    A dead connection wins: if SQLAlchemy saw it die, the outcome of the
    transaction is unknown, and is_database_unavailable() answers instead.
    """
    if exc.connection_invalidated:
        return False
    orig = exc.orig
    return isinstance(orig, psycopg.Error) and orig.sqlstate in _TIMEOUT_SQLSTATES


async def database_unavailable_handler(request: Request, exc: Exception) -> Response:
    """FastAPI exception handler for sqlalchemy's OperationalError.

    A timeout is a 503, an unreachable database a 500 (the module docstring).

    Registered for OperationalError only; anything it doesn't recognise is
    raised again, and RequestIdMiddleware answers it as before.
    """
    if not isinstance(exc, OperationalError):
        raise exc
    orig = exc.orig
    if is_database_timeout(exc):
        logger.warning(
            "database timeout",
            extra={
                "error": type(orig).__name__,
                "sqlstate": getattr(orig, "sqlstate", None),
                "detail": str(orig).splitlines()[0] if str(orig) else "",
            },
        )
        return JSONResponse(
            status_code=503,
            content={"detail": DATABASE_TIMEOUT_DETAIL},
            headers={"Retry-After": "1"},
        )
    if not is_database_unavailable(exc):
        raise exc
    logger.warning(
        "database unavailable",
        extra={
            "error": type(orig).__name__,
            "sqlstate": getattr(orig, "sqlstate", None),
            # The first line only: psycopg appends hints and the
            # connection's details on the next ones.
            "detail": str(orig).splitlines()[0] if str(orig) else "",
        },
    )
    return JSONResponse(
        status_code=500,
        content={"detail": DATABASE_UNAVAILABLE_DETAIL},
        headers={"Retry-After": "1"},
    )
