"""Database fixtures shared by every test folder that talks to Postgres.

They use the authz_test database (created by docker/initdb), never the dev
one. Start it first with `docker compose up -d`.

Nothing here is autouse: a fixture in this root conftest only runs when a test
(or another fixture) asks for it, so unit tests don't need a database. The
integration/ and concurrency/ conftests opt in to clean_tables for their tests.
"""

import dataclasses
import io
import json
import logging
import os
import secrets
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import redis
from alembic import command
from alembic.config import Config
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import Engine, insert, make_url, text
from sqlmodel import Session, SQLModel, create_engine

import authz.models  # noqa: F401  # registers the tables on SQLModel.metadata
from authz.logging import configure_logging
from authz.models import OutboxEventRow
from authz.schemas import (
    AuthorizationRequest,
    WebhookEndpointCreate,
    WebhookEndpointCreated,
)
from authz.services.authorizations import authorize
from authz.services.cards import create_card
from authz.services.circuit_breaker import CircuitBreaker
from authz.services.velocity import VelocityLimiter, VelocityLimits, make_client
from authz.services.webhooks import create_endpoint
from authz.settings import get_settings
from authz.tracing import make_sampler

# Creates a card with the given balance in cents and returns its id.
MakeCard = Callable[[int], str]
# Places an approved hold: (card_id, amount_cents, age_seconds) -> authorization id.
MakeHold = Callable[[str, int, int], str]
# event type -> (events of that type, changes that should each have one).
OutboxCounts = Callable[[], dict[str, tuple[int, int]]]
# Writes outbox events: (count, aggregates) -> their ids, oldest first.
SeedEvents = Callable[[int, int], list[UUID]]
# Every JSON log line written so far in the test, parsed.
JsonLogs = Callable[[], list[dict[str, Any]]]
# Registers a webhook endpoint: (url, max_in_flight) -> it, secret included.
MakeEndpoint = Callable[..., WebhookEndpointCreated]


# A Redis database of the tests' own (15), so FLUSHDB before each test never
# touches the dev stack's (0). TEST_REDIS_URL overrides it (CI does).
TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6380/15")
# REDIS_URL is a required setting; a .env written before Redis existed
# doesn't have it, so the tests (and the servers and workers they start,
# which inherit this environment) fall back to the test database. Set before
# anything calls get_settings(). An explicit REDIS_URL still wins.
os.environ.setdefault("REDIS_URL", TEST_REDIS_URL)

# The same ephemeral keys for TestClient, live uvicorn workers and the simulator.
for role in ("ADMIN", "NETWORK", "READER", "WEBHOOK"):
    os.environ[f"API_{role}_KEY"] = secrets.token_urlsafe(32)
os.environ["WEBHOOK_ENCRYPTION_KEY"] = secrets.token_hex(32)
os.environ["API_CLIENTS_FILE"] = ""
os.environ["MAX_REQUEST_BODY_BYTES"] = "65536"
os.environ["API_KEY"] = os.environ["API_ADMIN_KEY"]
os.environ["WEBHOOK_ALLOWED_URLS"] = json.dumps(["https://example.com/hooks"])

# The production defaults (settings.py), written out so a developer's .env
# can't change what the velocity tests check. test_settings.py checks they
# match the settings' defaults.
DEFAULT_LIMITS = VelocityLimits(
    max_authorizations=5,
    window_ms=10 * 60 * 1000,
    daily_limit_cents=500_00,
    daily_window_ms=24 * 60 * 60 * 1000,
)
DEFAULT_LIMITS_ENV = {
    "VELOCITY_ENABLED": "true",
    "VELOCITY_MAX_AUTHORIZATIONS": "5",
    "VELOCITY_WINDOW_SECONDS": "600",
    "VELOCITY_DAILY_LIMIT_CENTS": "50000",
    "VELOCITY_DAILY_WINDOW_SECONDS": "86400",
}

# The production Redis timeout (settings.py's default, 50 ms).
REDIS_TIMEOUT_SECONDS = 0.05

# Velocity limits no test outside the velocity tests can reach, so the
# existing balance races still assert what they always did, while every
# authorization still runs through Redis.
UNREACHABLE_LIMITS = VelocityLimits(
    max_authorizations=1_000_000_000,
    window_ms=600_000,
    daily_limit_cents=2**63 - 1,  # BIGINT_MAX: above any amount_cents
    daily_window_ms=86_400_000,
)
# The same, as environment variables for live servers (settings.py names).
UNREACHABLE_LIMITS_ENV = {
    **DEFAULT_LIMITS_ENV,
    "VELOCITY_MAX_AUTHORIZATIONS": str(UNREACHABLE_LIMITS.max_authorizations),
    "VELOCITY_DAILY_LIMIT_CENTS": str(UNREACHABLE_LIMITS.daily_limit_cents),
}
# Makes a limiter on the test Redis; keyword overrides of VelocityLimits.
MakeLimiter = Callable[..., VelocityLimiter]


@pytest.fixture(scope="session")
def test_redis_url() -> str:
    return TEST_REDIS_URL


@pytest.fixture(scope="session")
def redis_client(test_redis_url: str) -> Iterator[redis.Redis]:
    """A client on the test Redis database. Fails loudly if Redis isn't up.

    Loudly on purpose: the API fails open when Redis is down, so without this
    check a missing Redis would let every velocity test but the race ones
    pass for the wrong reason.
    """
    client = redis.Redis.from_url(test_redis_url)
    try:
        client.ping()
    except redis.ConnectionError as exc:
        pytest.fail(
            f"Redis isn't reachable at {test_redis_url} "
            f"(docker compose up -d redis): {exc}"
        )
    yield client
    client.close()


@pytest.fixture
def flush_redis(redis_client: redis.Redis) -> None:
    """Empty the test Redis database, so no test sees another's windows."""
    redis_client.flushdb()


@pytest.fixture
def make_limiter(test_redis_url: str) -> Iterator[MakeLimiter]:
    """Returns a function building a VelocityLimiter on the test Redis.

    With no arguments: the production defaults (5 per 10 minutes, $500 per
    day), a 50 ms timeout and a default circuit breaker. `breaker` swaps in
    another breaker; other keyword arguments override VelocityLimits fields.
    """
    clients: list[redis.Redis] = []

    def _make(
        url: str = test_redis_url,
        breaker: CircuitBreaker | None = None,
        **overrides: int,
    ) -> VelocityLimiter:
        # The production timeout (settings.py's default), written out like
        # DEFAULT_LIMITS so a developer's .env can't change it.
        client = make_client(url, timeout_seconds=REDIS_TIMEOUT_SECONDS)
        clients.append(client)
        # dataclasses.replace: a copy with some fields changed.
        limits = dataclasses.replace(DEFAULT_LIMITS, **overrides)
        return VelocityLimiter(client, limits, breaker)

    yield _make
    for client in clients:
        client.close()


@pytest.fixture
def unreachable_limiter(make_limiter: MakeLimiter) -> VelocityLimiter:
    """A limiter on the test Redis whose limits no ordinary test reaches."""
    return make_limiter(**dataclasses.asdict(UNREACHABLE_LIMITS))


@pytest.fixture(scope="session")
def server_env_default_limits(test_redis_url: str) -> dict[str, str]:
    """Environment for a live server with the production velocity limits."""
    return {"REDIS_URL": test_redis_url, **DEFAULT_LIMITS_ENV}


@pytest.fixture(scope="session")
def server_env_unreachable_limits(test_redis_url: str) -> dict[str, str]:
    """Environment for a live server whose velocity limits no test reaches."""
    return {"REDIS_URL": test_redis_url, **UNREACHABLE_LIMITS_ENV}


@pytest.fixture(scope="session")
def test_database_url() -> str:
    """The configured DATABASE_URL, pointed at authz_test instead of the dev db."""
    url = make_url(get_settings().database_url).set(database="authz_test")
    return url.render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def alembic_config(test_database_url: str) -> Config:
    """Alembic config aimed at authz_test. env.py keeps a URL that's already set."""
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", test_database_url)
    return config


@pytest.fixture(scope="session")
def engine(test_database_url: str, alembic_config: Config) -> Iterator[Engine]:
    """An engine on a freshly migrated authz_test database, shared by all tests.

    The schema is wiped and rebuilt by running the real Alembic migrations, once
    per test run, so the tests also prove the migrations produce a working schema.
    """
    engine = create_engine(test_database_url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    command.upgrade(alembic_config, "head")
    yield engine
    engine.dispose()


@pytest.fixture
def clean_tables(engine: Engine) -> None:
    """Empty every table, so no test sees another's rows.

    It runs before the test rather than after, so a test that crashed (or an
    aborted earlier run) can't leak rows into the next one. TRUNCATE rather
    than a rolled-back transaction, because the services commit their own
    transactions. The table list comes from the models, so new tables are
    covered automatically; alembic_version isn't a model, so it's kept.
    """
    tables = ", ".join(t.name for t in SQLModel.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    """A session for checking rows directly with SQL."""
    with Session(engine) as session:
        yield session


@pytest.fixture
def make_card(engine: Engine) -> MakeCard:
    """Returns a function that creates a card and gives back its id.

    It calls the card service directly, so tests that only need a card don't
    depend on POST /cards working. Each call uses its own short session, like
    a request would.
    """

    def _make_card(balance_cents: int) -> str:
        with Session(engine) as s:
            return str(create_card(s, balance_cents).id)

    return _make_card


@pytest.fixture
def make_hold(engine: Engine) -> MakeHold:
    """Returns a function that places a pending hold and makes it look old.

    The hold comes from the real authorize() service, so the card is debited
    exactly as a swipe would debit it. Then created_at is moved age_seconds
    into the past, which is how the expiry tests get holds old enough to
    expire without waiting.
    """
    counter = 0

    def _make_hold(card_id: str, amount_cents: int, age_seconds: int) -> str:
        nonlocal counter  # rebinding a variable of the enclosing function
        counter += 1
        request = AuthorizationRequest(
            network_request_id=f"hold-{counter}",
            card_id=UUID(card_id),
            amount_cents=amount_cents,
            currency="USD",
            merchant_name="Corner Coffee",
            merchant_category_code="5814",
        )
        with Session(engine) as s:
            response = authorize(s, request, limiter=None)
        assert response.decision == "approved"
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE holds SET created_at = now() - make_interval(secs => :age)"
                    " WHERE authorization_id = :a"
                ),
                {"age": age_seconds, "a": response.authorization_id},
            )
        return str(response.authorization_id)

    return _make_hold


@pytest.fixture
def outbox_counts(engine: Engine) -> OutboxCounts:
    """Returns a function counting outbox events against the changes they describe.

    For each event type it gives (events, changes). The tests start from
    empty tables, so every change must have exactly one event and the two
    numbers must be equal. check_invariants() can only check "at most one",
    because rows from before the outbox existed have none.
    """

    def _outbox_counts() -> dict[str, tuple[int, int]]:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT t.event_type,
                           (SELECT COUNT(*) FROM outbox_events o
                            WHERE o.event_type = t.event_type),
                           t.changes
                    FROM (VALUES
                      ('authorization.approved',
                       (SELECT COUNT(*) FROM authorizations
                        WHERE decision = 'approved')),
                      ('authorization.declined',
                       (SELECT COUNT(*) FROM authorizations
                        WHERE decision = 'declined')),
                      ('authorization.captured', (SELECT COUNT(*) FROM captures)),
                      ('authorization.reversed', (SELECT COUNT(*) FROM reversals)),
                      ('authorization.expired',
                       (SELECT COUNT(*) FROM holds WHERE status = 'expired')),
                      ('authorization.advised', (SELECT COUNT(*) FROM advices))
                    ) AS t(event_type, changes)
                    """
                )
            ).all()
        return {event_type: (events, changes) for event_type, events, changes in rows}

    return _outbox_counts


@pytest.fixture
def seed_events(engine: Engine) -> SeedEvents:
    """Returns a function that writes `count` unpublished outbox events.

    For the delivery tests, which need many events fast and don't care what
    they describe. Event i belongs to aggregate i % aggregates, and each event
    is 1 ms newer than the one before, so the delivery order is known: the
    first event of each aggregate is `approved`, the later ones `captured`.
    They point at no real authorization, so check_invariants() would flag
    them; tests that seed events don't call it.
    """

    def _seed_events(count: int, aggregates: int) -> list[UUID]:
        aggregate_ids = [uuid4() for _ in range(aggregates)]
        base = datetime.now(UTC) - timedelta(hours=1)
        rows = [
            {
                "id": uuid4(),
                "aggregate_type": "authorization",
                "aggregate_id": aggregate_ids[i % aggregates],
                "event_type": (
                    "authorization.approved"
                    if i < aggregates
                    else "authorization.captured"
                ),
                "payload": {"seq": i},
                "created_at": base + timedelta(milliseconds=i),
            }
            for i in range(count)
        ]
        with engine.begin() as conn:
            # Chunks keep each INSERT's parameter count well under the driver's limit.
            for start in range(0, count, 1_000):
                conn.execute(insert(OutboxEventRow), rows[start : start + 1_000])
        return [r["id"] for r in rows]

    return _seed_events


@pytest.fixture
def make_endpoint(engine: Engine) -> MakeEndpoint:
    """Returns a function that registers a webhook endpoint through the service.

    The URL defaults to one that is never contacted: the delivery tests use
    a fake `send`.
    """

    def _make_endpoint(
        url: str = "http://customer.test/events", max_in_flight: int = 4
    ) -> WebhookEndpointCreated:
        with Session(engine) as s:
            return create_endpoint(
                s,
                WebhookEndpointCreate.model_validate(
                    {"url": url, "max_in_flight": max_in_flight}
                ),
            )

    return _make_endpoint


@pytest.fixture
def json_logs() -> Iterator[JsonLogs]:
    """Route all logging through the real JSON setup, into memory, for one test.

    Calls the same configure_logging() the API and workers use, but with a
    StringIO as the stream, and returns a function that parses what has been
    written so far. Afterwards the root logger's handlers, level and record
    factory are put back, so pytest's own log capture works for later tests.
    """
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    saved_factory = logging.getLogRecordFactory()
    access = logging.getLogger("uvicorn.access")
    saved_access_disabled = access.disabled
    stream = io.StringIO()
    configure_logging("DEBUG", stream=stream)

    def _lines() -> list[dict[str, Any]]:
        return [json.loads(line) for line in stream.getvalue().splitlines()]

    yield _lines
    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)
    logging.setLogRecordFactory(saved_factory)
    access.disabled = saved_access_disabled


# One per test session: OpenTelemetry lets the global TracerProvider be set
# only once per process, so it is installed the first time a test asks for
# `spans` and stays. Until then (and in tests that never ask) there is no
# provider and tracing is the usual no-op.
_span_exporter: InMemorySpanExporter | None = None


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    """Every span finished during the test, in memory, sampled as in production.

    SimpleSpanProcessor exports each span as it ends (no background batch),
    so a test can read them straight away with get_finished_spans().
    """
    global _span_exporter
    if _span_exporter is None:
        _span_exporter = InMemorySpanExporter()
        provider = TracerProvider(sampler=make_sampler(1.0))
        provider.add_span_processor(SimpleSpanProcessor(_span_exporter))
        trace.set_tracer_provider(provider)
    _span_exporter.clear()
    yield _span_exporter
    _span_exporter.clear()
