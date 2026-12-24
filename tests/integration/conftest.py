"""Fixtures for integration tests. The shared database fixtures are in tests/conftest.py."""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from simulator.client import api_headers
from sqlalchemy import Engine
from sqlmodel import Session

from authz.db import get_metrics_session, get_session
from authz.main import app
from authz.services.velocity import VelocityLimiter, get_velocity_limiter


@pytest.fixture(autouse=True)
def _clean_tables_before_each_test(clean_tables: None) -> None:
    """autouse=True applies this to every test in this folder, even ones that
    don't ask for it, so each one starts with empty tables."""


@pytest.fixture(autouse=True)
def _flush_redis_before_each_test(flush_redis: None) -> None:
    """The same for the velocity windows in Redis."""


@pytest.fixture
def client_limiter(unreachable_limiter: VelocityLimiter) -> VelocityLimiter:
    """The limiter `client` uses. Limits no ordinary test reaches, so tests
    about balances and idempotency are unaffected, yet every swipe still goes
    through Redis. Velocity tests override this fixture with real limits."""
    return unreachable_limiter


@pytest.fixture
def client(engine: Engine, client_limiter: VelocityLimiter) -> Iterator[TestClient]:
    """A TestClient whose requests each get their own session on authz_test."""

    def test_session() -> Iterator[Session]:
        with Session(engine) as s:
            yield s

    app.dependency_overrides[get_session] = test_session
    # GET /metrics reads the backlog through its own pool in production; in
    # tests it reads authz_test like everything else.
    app.dependency_overrides[get_metrics_session] = test_session
    app.dependency_overrides[get_velocity_limiter] = lambda: client_limiter
    yield TestClient(app, headers=api_headers())
    app.dependency_overrides.clear()
