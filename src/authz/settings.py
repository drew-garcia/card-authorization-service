"""Configuration, read from environment variables (and a local .env file)."""

import json
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    SecretStr,
    TypeAdapter,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

ApiRole = Literal["admin", "network", "reader", "webhook"]


class WebhookKeySettings(BaseSettings):
    """Only migrations, the API and delivery workers need this key."""

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,
        secrets_dir=os.environ.get("WEBHOOK_KEY_DIR"),
    )
    webhook_encryption_key: SecretStr

    @classmethod
    def from_environment(cls) -> Self:
        return cls()  # pyright: ignore[reportCallIssue]  # filled from env or secret file

    def key_bytes(self) -> bytes:
        value = self.webhook_encryption_key.get_secret_value()
        if not re.fullmatch("[0-9a-fA-F]{64}", value):
            raise ValueError("WEBHOOK_ENCRYPTION_KEY must be 64 hexadecimal characters")
        return bytes.fromhex(value)


class ApiCredential(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,30}$")
    role: ApiRole
    key: SecretStr = Field(repr=False)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    # Never silently accept a second role or key in the same JSON object.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate field")
    return fields


def _read_clients(path: Path) -> list[ApiCredential]:
    try:
        data = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields
        )
        clients = TypeAdapter(list[ApiCredential]).validate_python(data)
    except (OSError, ValueError, RecursionError):
        # Validation errors may contain the complete input, including secrets.
        raise ValueError("Cannot read or validate API_CLIENTS_FILE") from None
    if not clients:
        raise ValueError("API_CLIENTS_FILE must contain at least one client")
    return clients


class AccessSettings(BaseSettings):
    """Only the API process needs these credentials."""

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,
        secrets_dir=os.environ.get("API_KEYS_DIR"),
    )
    api_admin_key: SecretStr | None = None
    api_network_key: SecretStr | None = None
    api_reader_key: SecretStr | None = None
    api_webhook_key: SecretStr | None = None
    api_clients_file: str | None = None

    def credentials(self) -> dict[str, ApiCredential]:
        configured: dict[ApiRole, SecretStr | None] = {
            "admin": self.api_admin_key,
            "network": self.api_network_key,
            "reader": self.api_reader_key,
            "webhook": self.api_webhook_key,
        }
        clients: dict[str, ApiCredential] = {
            role: ApiCredential(id=role, role=role, key=key)
            for role, key in configured.items()
            if key is not None
        }
        if self.api_clients_file:
            for client in _read_clients(Path(self.api_clients_file)):
                if client.id in configured or client.id in clients:
                    raise ValueError(
                        "API client IDs must be unique and cannot be role names"
                    )
                clients[client.id] = client
        if not clients:
            raise ValueError("Configure at least one API bearer key")
        for client in clients.values():
            if not re.fullmatch(
                r"[A-Za-z0-9_-]{32,128}", client.key.get_secret_value()
            ):
                raise ValueError(
                    f"Invalid API key for {client.role} (expected 32-128 URL-safe characters)"
                )
        if len({client.key for client in clients.values()}) != len(clients):
            raise ValueError("API credentials must use distinct keys")
        return clients


@lru_cache
def get_api_credentials() -> dict[str, ApiCredential]:
    return AccessSettings().credentials()


def _destination(value: str) -> str:
    """Match the same canonical HTTP URL that registration persists."""
    url = HttpUrl(value)
    if url.username or url.password or url.fragment is not None:
        raise ValueError("Webhook destinations cannot contain credentials or fragments")
    return str(url)


class Settings(BaseSettings):
    # Values come from the environment first, then from .env. Field names
    # match case-insensitively, so DATABASE_URL fills database_url.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # No default on purpose: a missing URL should fail loudly at startup.
    database_url: str

    # Database connections per process (each uvicorn worker is one). The pool
    # is fixed-size: max_overflow=0 means a burst of requests waits for a free
    # connection instead of opening extra ones. Overflow connections are
    # closed as soon as they're returned and reopened for the next request,
    # and under load that churn pushed past Postgres's max_connections (100 by
    # default), which turned the burst into 500s. Keep
    # workers * db_pool_size comfortably below max_connections.
    db_pool_size: int = 10
    db_max_overflow: int = 0
    # Test each pooled connection with a round trip (SELECT 1) before handing
    # it out, so a connection Postgres dropped (a restart, an idle timeout)
    # is replaced instead of failing the request. A swipe checks a
    # connection out twice (its idempotency read is rolled back before the
    # Redis call), so this is two extra round trips per swipe.
    db_pool_pre_ping: bool = True

    # Timeouts on the Postgres path (design-notes/bugs.md, "Failure test 4").
    # Without them a slow or unreachable database holds a request, its
    # load-shedding slot and its pooled connection for as long as it likes.
    #
    # How long a new connection may take to open (libpq's connect_timeout,
    # whole seconds; libpq treats anything under 2 as 2). Every process.
    db_connect_timeout_seconds: int = Field(default=3, ge=2)
    # How long a request waits for a free pooled connection before it fails.
    # SQLAlchemy's default is 30 s, far past the network's 1 s. Every process.
    db_pool_timeout_seconds: float = Field(default=5.0, gt=0)
    # Server-side limits, sent as session settings when a connection opens.
    # None (the default) leaves Postgres's own default: no limit. Compose
    # sets them for the API only (docker-compose.yml): the workers run long
    # batches on purpose, and the tests keep the old behaviour.
    # - statement_timeout: Postgres cancels one statement running longer.
    # - lock_timeout: it gives up waiting for one row or table lock.
    # - idle_in_transaction_session_timeout: it ends a session that sat in
    #   an open transaction, sending nothing, this long (a client that hung
    #   or died mid-transaction, still holding its row locks).
    # Either of the first two rolls the transaction back, and the API
    # answers 503 with Retry-After (api/errors.py): nothing was done.
    # None of them can bound network latency: they count time inside
    # Postgres, not the time a query or its answer spends on the wire.
    db_statement_timeout_ms: int | None = Field(default=None, gt=0)
    db_lock_timeout_ms: int | None = Field(default=None, gt=0)
    db_idle_in_transaction_timeout_ms: int | None = Field(default=None, gt=0)

    # Hold expiry (see workers/hold_expiry.py). A pending hold older than
    # hold_expiry_seconds is expired and its cents go back to the card. 7 days
    # is a common network default for how long an authorization stays valid.
    # Field(gt=0) makes pydantic reject zero or negative values at startup:
    # a zero window would expire every hold the moment it was placed.
    hold_expiry_seconds: int = Field(default=7 * 24 * 60 * 60, gt=0)
    # How long the worker sleeps between runs.
    hold_expiry_interval_seconds: float = Field(default=60, gt=0)
    # Holds claimed (and locked) per transaction. Small batches keep each
    # transaction, and the card rows it locks, short.
    hold_expiry_batch_size: int = Field(default=100, gt=0)

    # Webhook delivery (see workers/delivery.py). Endpoints and their secrets
    # live in the webhook_endpoints table (POST /webhook-endpoints), not here.
    # Exact destinations, provisioned independently of API keys. Empty denies all.
    webhook_allowed_urls: frozenset[Annotated[str, AfterValidator(_destination)]] = (
        Field(default_factory=frozenset, repr=False)
    )
    # Deliveries claimed (and row-locked) per transaction, for one endpoint.
    delivery_batch_size: int = Field(default=50, gt=0)
    # Outbox events fanned out into deliveries per transaction.
    delivery_fan_out_batch_size: int = Field(default=500, gt=0)
    # Threads per worker process, each running its own batches. Each holds a
    # database connection while it sends, so this must fit in the pool
    # (db_pool_size + db_max_overflow); the worker refuses to start otherwise.
    delivery_concurrency: int = Field(default=8, gt=0)
    # How long a thread sleeps when there was nothing to send.
    delivery_poll_interval_seconds: float = Field(default=1.0, gt=0)
    # Per-request HTTP timeout. A batch holds its row locks, a concurrency
    # slot and a database connection while it sends, and it stops at the
    # first failure, so this also caps how long one slow endpoint can stall
    # a batch.
    delivery_timeout_seconds: float = Field(default=5.0, gt=0)
    # A failed delivery waits 2, 4, 8, ... seconds before its next try, capped here.
    delivery_max_backoff_seconds: int = Field(default=3600, gt=0)
    # After this many failed attempts in a row a delivery is marked dead and
    # only POST /events/{id}/replay sends it again. With the default backoff,
    # 8 attempts span about 4 minutes (2 + 4 + ... + 128 s).
    delivery_max_attempts: int = Field(default=8, gt=0)

    # Workers (delivery, hold expiry) touch this file every half second while
    # all their threads are alive, for a container health check (see
    # workers/heartbeat.py). None, the default: no file is written.
    heartbeat_file: Path | None = None

    # Prometheus metrics for the delivery worker (workers/metrics.py,
    # design-notes/metrics.md): its /metrics on this port, all interfaces.
    # None, the default: no metrics server (tests, or two native workers on
    # one machine, which would fight over the port). The API serves its own
    # metrics at GET /metrics on its normal port instead.
    metrics_port: int | None = Field(default=None, ge=1, le=65535)

    # Velocity limits (services/velocity.py, design-notes/velocity-limits.md).
    # A sliding window per card in Redis: at most velocity_max_authorizations
    # approvals in any velocity_window_seconds, and at most
    # velocity_daily_limit_cents approved in any velocity_daily_window_seconds
    # (a rolling day, not a calendar day). Over either: velocity_exceeded.
    # No default, like database_url: a Redis URL can carry a password, so it
    # must come from the environment (hard rule 7; the invariant checker
    # refuses a default on any *_url setting). Every process reads these
    # settings, so the workers need it set too, though only the API uses it.
    redis_url: str
    velocity_enabled: bool = True
    velocity_max_authorizations: int = Field(default=5, gt=0)
    velocity_window_seconds: int = Field(default=10 * 60, gt=0)
    velocity_daily_limit_cents: int = Field(default=500_00, gt=0)
    velocity_daily_window_seconds: int = Field(default=24 * 60 * 60, gt=0)
    # Connect and read timeout for each Redis call. Past it the check fails
    # open: the swipe is decided on balance alone, flagged for review and a
    # warning is logged (design-notes/redis-failure-policy.md). Short,
    # because it sits on every authorization's critical path: a healthy
    # Redis answers the script in about a millisecond.
    redis_timeout_seconds: float = Field(default=0.05, gt=0)
    # Circuit breaker around Redis (services/circuit_breaker.py): after
    # failure_threshold failures within window_seconds, skip Redis entirely
    # for reset_seconds, then let one call through to test it. Per process.
    velocity_breaker_failure_threshold: int = Field(default=5, gt=0)
    velocity_breaker_window_seconds: float = Field(default=10.0, gt=0)
    velocity_breaker_reset_seconds: float = Field(default=5.0, gt=0)
    # The hold expiry worker puts approvals made while Redis was down (flagged
    # velocity_unchecked) back into the windows this often, so they count
    # against each card's limits once Redis is back
    # (services/velocity_backfill.py). 5 s: about the breaker's reset time,
    # so the windows are whole again within seconds of the limits returning.
    velocity_backfill_interval_seconds: float = Field(default=5.0, gt=0)

    # Maximum bytes buffered for one API request before parsing JSON.
    max_request_body_bytes: int = Field(default=64 * 1024, gt=0)

    # Load shedding (api/load_shedding.py, design-notes/load-shedding.md).
    # At most max_in_flight_requests requests run at once in each API
    # process; past that a request gets a 503 at once instead of queueing
    # past the network's 1 s timeout. Little's law: the time a request
    # spends in the server is about (requests in flight) x (time each one
    # needs). On the 4-vCPU box the simulator runs on, each in-flight slot
    # cost 35-40 ms under load, so 8 keeps an accepted swipe's p99 around
    # 0.8 s in a 50/s flood. 24 let it reach 1.5 s, and 12 about 1 s; a
    # smaller cap sheds more swipes at loads the box could have served.
    # The table is in the design note. Retune it for other hardware.
    # New swipes and other ordinary requests get all but
    # load_shed_reserved_slots; advices, captures and reversals can use those
    # too, because they settle money the network has already moved.
    load_shedding_enabled: bool = True
    max_in_flight_requests: int = Field(default=8, gt=0)
    load_shed_reserved_slots: int = Field(default=2, ge=0)

    # Tracing (authz/tracing.py, design-notes/tracing.md). The OTLP/HTTP
    # collector's base URL, e.g. http://localhost:4318 (Jaeger); spans go to
    # its /v1/traces. The standard OpenTelemetry variable name, with the
    # standard meaning. None, the default: tracing is off and nothing is
    # exported. It names a collector and holds no credential.
    otel_exporter_otlp_endpoint: str | None = None
    # service.name on every span. None: each process names itself
    # (authz-api, authz-delivery, authz-hold-expiry, fake-customer).
    otel_service_name: str | None = None
    # Share of new traces kept, 0 to 1. Only roots are sampled: a webhook
    # delivery follows its authorization's decision, so a trace is never
    # half there. Lower it if span export costs too much under load.
    tracing_sample_ratio: float = Field(default=1.0, ge=0.0, le=1.0)

    # Freeze the API's startup objects out of the garbage collector, so a
    # full collection no longer pauses a worker for ~100 ms (main.py,
    # freeze_startup_objects). Off only to measure the difference.
    gc_freeze_at_startup: bool = True

    # Log level for the API and the workers (see authz/logging.py). A
    # Literal, so a typo like LOG_LEVEL=INFOO fails at startup instead of
    # silently logging at the wrong level. Upper case, as logging expects.
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    # A model_validator runs after the fields are parsed, so it can compare
    # two of them; mode="after" hands it the built Settings.
    @model_validator(mode="after")
    def _reserve_leaves_room(self) -> Self:
        if self.load_shed_reserved_slots >= self.max_in_flight_requests:
            raise ValueError(
                "load_shed_reserved_slots must be less than max_in_flight_requests, "
                "or every new swipe would be shed"
            )
        return self

    @model_validator(mode="after")
    def _idle_timeout_outlasts_a_delivery(self) -> Self:
        # A delivery batch keeps its transaction open, sending no SQL, while
        # it POSTs to the customer (up to delivery_timeout_seconds per
        # request). An idle-in-transaction limit shorter than that would end
        # the session under a healthy worker that is just waiting on HTTP.
        idle = self.db_idle_in_transaction_timeout_ms
        if idle is not None and idle <= self.delivery_timeout_seconds * 1000:
            raise ValueError(
                "db_idle_in_transaction_timeout_ms must be longer than "
                "delivery_timeout_seconds, or a delivery batch waiting on a "
                "slow endpoint would lose its session"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    """Build the settings once and reuse them (lru_cache memoises the call)."""
    return Settings()  # pyright: ignore[reportCallIssue]  # filled from env
