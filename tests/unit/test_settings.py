"""Worker settings: sensible defaults, and nonsense is refused at startup."""

import pytest
from pydantic import ValidationError

from authz.settings import Settings

DUMMY_URL = "postgresql+psycopg://user:pass@localhost:1/none"
DUMMY_REDIS_URL = "redis://localhost:1/0"


@pytest.fixture(autouse=True)
def _no_worker_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ignore any HOLD_EXPIRY_* or DELIVERY_* set in the shell, so the defaults are tested."""
    for name in (
        "HOLD_EXPIRY_SECONDS",
        "HOLD_EXPIRY_INTERVAL_SECONDS",
        "HOLD_EXPIRY_BATCH_SIZE",
        "DELIVERY_BATCH_SIZE",
        "DELIVERY_FAN_OUT_BATCH_SIZE",
        "DELIVERY_CONCURRENCY",
        "DELIVERY_POLL_INTERVAL_SECONDS",
        "DELIVERY_TIMEOUT_SECONDS",
        "DELIVERY_MAX_BACKOFF_SECONDS",
        "DELIVERY_MAX_ATTEMPTS",
        "VELOCITY_ENABLED",
        "VELOCITY_MAX_AUTHORIZATIONS",
        "VELOCITY_WINDOW_SECONDS",
        "VELOCITY_DAILY_LIMIT_CENTS",
        "VELOCITY_DAILY_WINDOW_SECONDS",
        "REDIS_TIMEOUT_SECONDS",
        "LOAD_SHEDDING_ENABLED",
        "MAX_REQUEST_BODY_BYTES",
        "MAX_IN_FLIGHT_REQUESTS",
        "LOAD_SHED_RESERVED_SLOTS",
        "DB_CONNECT_TIMEOUT_SECONDS",
        "DB_POOL_TIMEOUT_SECONDS",
        "DB_STATEMENT_TIMEOUT_MS",
        "DB_LOCK_TIMEOUT_MS",
        "DB_IDLE_IN_TRANSACTION_TIMEOUT_MS",
    ):
        monkeypatch.delenv(name, raising=False)


def test_hold_expiry_defaults() -> None:
    # _env_file=None: don't read a developer's .env either.
    s = Settings(database_url=DUMMY_URL, redis_url=DUMMY_REDIS_URL, _env_file=None)  # pyright: ignore[reportCallIssue]
    assert s.hold_expiry_seconds == 7 * 24 * 60 * 60
    assert s.hold_expiry_interval_seconds == 60
    assert s.hold_expiry_batch_size == 100


def test_hold_expiry_window_comes_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOLD_EXPIRY_SECONDS", "86400")
    s = Settings(database_url=DUMMY_URL, redis_url=DUMMY_REDIS_URL, _env_file=None)  # pyright: ignore[reportCallIssue]
    assert s.hold_expiry_seconds == 86_400


@pytest.mark.parametrize(
    "name",
    ["HOLD_EXPIRY_SECONDS", "HOLD_EXPIRY_INTERVAL_SECONDS", "HOLD_EXPIRY_BATCH_SIZE"],
)
@pytest.mark.parametrize("value", ["0", "-1"])
def test_hold_expiry_settings_must_be_positive(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    """A zero window would expire every hold the moment it was placed."""
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings(database_url=DUMMY_URL, redis_url=DUMMY_REDIS_URL, _env_file=None)  # pyright: ignore[reportCallIssue]


def test_delivery_defaults() -> None:
    s = Settings(database_url=DUMMY_URL, redis_url=DUMMY_REDIS_URL, _env_file=None)  # pyright: ignore[reportCallIssue]
    assert s.delivery_batch_size == 50
    assert s.delivery_fan_out_batch_size == 500
    # Fits in the default pool of 10 connections.
    assert s.delivery_concurrency == 8
    assert s.delivery_concurrency <= s.db_pool_size + s.db_max_overflow
    assert s.delivery_poll_interval_seconds == 1
    assert s.delivery_timeout_seconds == 5
    assert s.delivery_max_backoff_seconds == 3_600
    assert s.delivery_max_attempts == 8


@pytest.mark.parametrize(
    "name",
    [
        "DELIVERY_BATCH_SIZE",
        "DELIVERY_FAN_OUT_BATCH_SIZE",
        "DELIVERY_CONCURRENCY",
        "DELIVERY_POLL_INTERVAL_SECONDS",
        "DELIVERY_TIMEOUT_SECONDS",
        "DELIVERY_MAX_BACKOFF_SECONDS",
        "DELIVERY_MAX_ATTEMPTS",
    ],
)
@pytest.mark.parametrize("value", ["0", "-1"])
def test_delivery_settings_must_be_positive(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    """A zero batch would claim nothing forever; a zero timeout fails every send;
    zero max attempts would mark every delivery dead before it was tried."""
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings(database_url=DUMMY_URL, redis_url=DUMMY_REDIS_URL, _env_file=None)  # pyright: ignore[reportCallIssue]


def test_velocity_defaults_are_the_product_rules() -> None:
    """5 approvals per card per 10 minutes, $500 per card per rolling day.

    tests/conftest.py writes the same numbers out as DEFAULT_LIMITS for the
    velocity tests; if these change, change those too.
    """
    s = Settings(database_url=DUMMY_URL, redis_url=DUMMY_REDIS_URL, _env_file=None)  # pyright: ignore[reportCallIssue]
    assert s.velocity_enabled is True
    assert s.velocity_max_authorizations == 5
    assert s.velocity_window_seconds == 600
    assert s.velocity_daily_limit_cents == 500_00
    assert s.velocity_daily_window_seconds == 86_400
    assert s.redis_timeout_seconds == 0.05
    assert s.velocity_breaker_failure_threshold == 5
    assert s.velocity_breaker_window_seconds == 10
    assert s.velocity_breaker_reset_seconds == 5


def test_redis_url_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    """Like database_url: it can carry a password, so no default (rule 7)."""
    monkeypatch.delenv("REDIS_URL", raising=False)
    with pytest.raises(ValidationError):
        Settings(database_url=DUMMY_URL, _env_file=None)  # pyright: ignore[reportCallIssue]


@pytest.mark.parametrize(
    "name",
    [
        "VELOCITY_MAX_AUTHORIZATIONS",
        "VELOCITY_WINDOW_SECONDS",
        "VELOCITY_DAILY_LIMIT_CENTS",
        "VELOCITY_DAILY_WINDOW_SECONDS",
        "REDIS_TIMEOUT_SECONDS",
        "VELOCITY_BREAKER_FAILURE_THRESHOLD",
        "VELOCITY_BREAKER_WINDOW_SECONDS",
        "VELOCITY_BREAKER_RESET_SECONDS",
    ],
)
def test_velocity_settings_must_be_positive(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "0")
    with pytest.raises(ValidationError):
        Settings(database_url=DUMMY_URL, redis_url=DUMMY_REDIS_URL, _env_file=None)  # pyright: ignore[reportCallIssue]


def _settings() -> Settings:
    return Settings(database_url=DUMMY_URL, redis_url=DUMMY_REDIS_URL, _env_file=None)  # pyright: ignore[reportCallIssue]


def test_load_shedding_defaults() -> None:
    s = _settings()
    assert s.load_shedding_enabled is True
    assert s.max_in_flight_requests == 8
    assert s.load_shed_reserved_slots == 2


def test_load_shedding_comes_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAX_IN_FLIGHT_REQUESTS", "8")
    monkeypatch.setenv("LOAD_SHED_RESERVED_SLOTS", "0")
    monkeypatch.setenv("LOAD_SHEDDING_ENABLED", "false")
    s = _settings()
    assert (s.max_in_flight_requests, s.load_shed_reserved_slots) == (8, 0)
    assert s.load_shedding_enabled is False


@pytest.mark.parametrize(
    ("cap", "reserved"), [("0", "0"), ("-1", "0"), ("4", "-1"), ("4", "4"), ("4", "5")]
)
def test_load_shedding_limits_are_refused_when_nonsense(
    monkeypatch: pytest.MonkeyPatch, cap: str, reserved: str
) -> None:
    """A reserve as big as the cap would shed every new swipe."""
    monkeypatch.setenv("MAX_IN_FLIGHT_REQUESTS", cap)
    monkeypatch.setenv("LOAD_SHED_RESERVED_SLOTS", reserved)
    with pytest.raises(ValidationError):
        _settings()


def test_database_timeout_defaults() -> None:
    """Connect and pool waits are bounded everywhere; the server-side limits
    are off unless set (Compose sets them for the API only)."""
    s = _settings()
    assert s.db_connect_timeout_seconds == 3
    assert s.db_pool_timeout_seconds == 5.0
    assert s.db_statement_timeout_ms is None
    assert s.db_lock_timeout_ms is None
    assert s.db_idle_in_transaction_timeout_ms is None


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DB_CONNECT_TIMEOUT_SECONDS", "1"),  # libpq would quietly make it 2
        ("DB_POOL_TIMEOUT_SECONDS", "0"),
        ("DB_STATEMENT_TIMEOUT_MS", "0"),  # 0 means "no limit" to Postgres
        ("DB_LOCK_TIMEOUT_MS", "-5"),
    ],
)
def test_database_timeouts_are_refused_when_nonsense(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        _settings()


@pytest.mark.parametrize("idle_ms", ["1000", "5000"])
def test_an_idle_timeout_a_delivery_could_outlast_is_refused(
    monkeypatch: pytest.MonkeyPatch, idle_ms: str
) -> None:
    """A delivery batch sits idle in its transaction while it sends (up to
    delivery_timeout_seconds, 5 s by default)."""
    monkeypatch.setenv("DB_IDLE_IN_TRANSACTION_TIMEOUT_MS", idle_ms)
    with pytest.raises(ValidationError):
        _settings()


def test_an_idle_timeout_longer_than_a_delivery_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DB_IDLE_IN_TRANSACTION_TIMEOUT_MS", "10000")
    assert _settings().db_idle_in_transaction_timeout_ms == 10_000


def test_webhooks_are_denied_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WEBHOOK_ALLOWED_URLS", raising=False)
    assert not _settings().webhook_allowed_urls


def test_webhook_configuration_uses_canonical_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "WEBHOOK_ALLOWED_URLS",
        '["https://EXAMPLE.com:443/hooks","http://receiver:9000/events"]',
    )
    settings = _settings()
    assert settings.webhook_allowed_urls == {
        "https://example.com/hooks",
        "http://receiver:9000/events",
    }


@pytest.mark.parametrize(
    "value",
    [
        "ftp://example.com/",
        "https://user:pass@example.com/",
        "https://example.com/#part",
    ],
)
def test_invalid_webhook_configuration_stops_startup(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("WEBHOOK_ALLOWED_URLS", f'["{value}"]')
    with pytest.raises(ValidationError):
        _settings()


def test_request_size_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _settings().max_request_body_bytes == 65536
    monkeypatch.setenv("MAX_REQUEST_BODY_BYTES", "8192")
    assert _settings().max_request_body_bytes == 8192
    for invalid in ("0", "-1", "oops"):
        monkeypatch.setenv("MAX_REQUEST_BODY_BYTES", invalid)
        with pytest.raises(ValidationError):
            _settings()
