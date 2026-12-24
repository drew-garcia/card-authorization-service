"""A request that can't reach the database gets a handled 500, not a dropped connection.

No Postgres needed: the session points at a port nothing listens on, as in
test_health.py. TestClient raises any exception that escapes the app
(raise_server_exceptions defaults to True), so a test that gets a response
at all proves the error was handled rather than re-raised to uvicorn, which
is what closed the client's connection.
"""

import asyncio
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from simulator.client import api_headers
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, create_engine

from authz.api.errors import (
    DATABASE_TIMEOUT_DETAIL,
    DATABASE_UNAVAILABLE_DETAIL,
    database_unavailable_handler,
    is_database_timeout,
    is_database_unavailable,
)
from authz.api.load_shedding import SHED_DETAIL
from authz.db import get_session
from authz.main import app

UNREACHABLE_URL = "postgresql+psycopg://user:pass@127.0.0.1:1/none?connect_timeout=2"
CARD_ID = "00000000-0000-0000-0000-000000000001"


@pytest.fixture
def client_without_database() -> Iterator[TestClient]:
    engine = create_engine(UNREACHABLE_URL)

    def broken_session() -> Iterator[Session]:
        with Session(engine) as s:
            yield s

    app.dependency_overrides[get_session] = broken_session
    yield TestClient(app, headers=api_headers())
    app.dependency_overrides.clear()
    engine.dispose()


def _operational(orig: Exception, *, invalidated: bool = False) -> OperationalError:
    return OperationalError("SELECT 1", {}, orig, connection_invalidated=invalidated)


def test_a_refused_connection_is_a_handled_500_with_retry_after(
    client_without_database: TestClient, json_logs: Any
) -> None:
    response = client_without_database.get(f"/cards/{CARD_ID}")
    assert response.status_code == 500
    assert response.json() == {"detail": DATABASE_UNAVAILABLE_DETAIL}
    assert response.headers["retry-after"] == "1"
    assert response.headers["x-request-id"]
    lines = [line for line in json_logs() if line["msg"] == "database unavailable"]
    assert len(lines) == 1
    assert lines[0]["level"] == "WARNING"
    assert lines[0]["error"] == "OperationalError"
    assert lines[0]["sqlstate"] is None
    # One line, no traceback: the outage logs once per request, not twice.
    assert "exc" not in lines[0]


def test_it_is_not_mistaken_for_load_shedding() -> None:
    """A shed 503 promises nothing was done; this 500 promises nothing."""
    assert DATABASE_UNAVAILABLE_DETAIL != SHED_DETAIL


@pytest.mark.parametrize(
    "orig",
    [
        psycopg.OperationalError("connection failed: Connection refused"),
        psycopg.OperationalError("failed to resolve host 'postgres'"),
        psycopg.OperationalError(
            "consuming input failed: server closed the connection"
        ),
        psycopg.errors.AdminShutdown(
            "terminating connection due to administrator command"
        ),
        psycopg.errors.CrashShutdown("crash"),
        psycopg.errors.CannotConnectNow("the database system is starting up"),
        psycopg.errors.ConnectionFailure("connection failure"),
    ],
    ids=lambda e: type(e).__name__ + ":" + str(e)[:20],
)
def test_what_a_postgres_restart_raises_is_unavailable(orig: Exception) -> None:
    """Every error the API raised in the restart runs, by class and SQLSTATE."""
    assert is_database_unavailable(_operational(orig))


@pytest.mark.parametrize(
    "orig",
    [
        psycopg.errors.DeadlockDetected("deadlock detected"),
        psycopg.errors.LockNotAvailable("could not obtain lock"),
        psycopg.errors.QueryCanceled("canceling statement due to statement timeout"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_errors_from_a_healthy_database_are_not(orig: Exception) -> None:
    """These reached a working database: they may be bugs, so they stay 500s
    with a traceback."""
    assert not is_database_unavailable(_operational(orig))


def test_a_connection_sqlalchemy_saw_die_is_unavailable_whatever_the_cause() -> None:
    orig = psycopg.errors.QueryCanceled("canceled")
    assert is_database_unavailable(_operational(orig, invalidated=True))


def test_the_handler_raises_what_it_does_not_recognise() -> None:
    """RequestIdMiddleware then answers it, as before this handler existed."""
    exc = _operational(psycopg.errors.DeadlockDetected("deadlock detected"))
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
    with pytest.raises(OperationalError):
        asyncio.run(database_unavailable_handler(request, exc))


@pytest.mark.parametrize(
    "orig",
    [
        psycopg.errors.LockNotAvailable("canceling statement due to lock timeout"),
        psycopg.errors.QueryCanceled("canceling statement due to statement timeout"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_lock_and_statement_timeouts_are_timeouts(orig: Exception) -> None:
    assert is_database_timeout(_operational(orig))


@pytest.mark.parametrize(
    "orig",
    [
        psycopg.errors.DeadlockDetected("deadlock detected"),
        psycopg.errors.AdminShutdown("terminating connection"),
        psycopg.OperationalError("connection failed: Connection refused"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_other_errors_are_not_timeouts(orig: Exception) -> None:
    assert not is_database_timeout(_operational(orig))


def test_a_timeout_on_a_connection_that_died_is_unavailable_not_a_timeout() -> None:
    """The transaction's outcome is unknown then: a 500, not a 503's promise."""
    exc = _operational(psycopg.errors.QueryCanceled("canceled"), invalidated=True)
    assert not is_database_timeout(exc)
    assert is_database_unavailable(exc)


def test_a_timeout_is_a_503_with_retry_after(json_logs: Any) -> None:
    exc = _operational(psycopg.errors.LockNotAvailable("lock timeout"))
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
    response = asyncio.run(database_unavailable_handler(request, exc))
    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert DATABASE_TIMEOUT_DETAIL.encode() in bytes(response.body)
    lines = [line for line in json_logs() if line["msg"] == "database timeout"]
    assert len(lines) == 1
    assert lines[0]["level"] == "WARNING"
    assert lines[0]["error"] == "LockNotAvailable"


def test_a_timeout_is_not_mistaken_for_load_shedding_in_the_logs() -> None:
    """Same status and promise as a shed, but a different detail, so a 503
    can be traced to its cause."""
    assert DATABASE_TIMEOUT_DETAIL != SHED_DETAIL
