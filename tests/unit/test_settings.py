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
