"""Metrics recorded by the circuit breaker and the webhook sender, and the helpers.

No database or network: the breaker runs on a fake clock and the sender on
httpx.MockTransport. Values are read from prometheus_client's default
registry, which holds this process's metrics (the tests don't set
PROMETHEUS_MULTIPROC_DIR). Counters only ever go up and other tests touch
them too, so each test compares before and after, or uses its own circuit
name.
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from prometheus_client import REGISTRY

from authz import metrics
from authz.services.circuit_breaker import CircuitBreaker
from authz.services.delivery import DeliveryError, Endpoint, OutboxMessage
from authz.services.signing import generate_secret
from authz.workers.delivery import event_lag_seconds, make_sender


def sample(name: str, labels: dict[str, str] | None = None) -> float:
    """A sample's current value; 0 if it doesn't exist yet."""
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0


# --- helpers ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (200, "2xx"),
        (204, "2xx"),
        (301, "3xx"),
        (404, "4xx"),
        (503, "5xx"),
        (None, "error"),
        (99, "error"),
        (600, "error"),
    ],
)
def test_status_class(status: int | None, expected: str) -> None:
    assert metrics.status_class(status) == expected


def test_registry_is_the_default_one_outside_multiprocess_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(metrics.MULTIPROC_DIR_ENV, raising=False)
    assert metrics.registry() is REGISTRY


def test_registry_reads_the_multiprocess_directory_when_it_is_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(metrics.MULTIPROC_DIR_ENV, str(tmp_path))
    fresh = metrics.registry()
    # A new registry per scrape, never the default one: the default holds
    # only this process's values, the multiprocess collector everyone's.
    assert fresh is not REGISTRY
    assert fresh is not metrics.registry()
    # An empty directory (no worker has written yet) is not an error.
    assert list(fresh.collect()) == []


def test_mark_process_dead_is_a_no_op_outside_multiprocess_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(metrics.MULTIPROC_DIR_ENV, raising=False)
    metrics.mark_process_dead(12345)  # must not raise or touch anything


# --- circuit breaker ----------------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _state(name: str) -> float | None:
    return REGISTRY.get_sample_value("authz_circuit_breaker_state", {"circuit": name})


def _transitions(name: str, state: str) -> float:
    return sample(
        "authz_circuit_breaker_transitions_total", {"circuit": name, "state": state}
    )


def test_a_new_breaker_reports_closed() -> None:
    name = f"redis-{uuid4()}"
    CircuitBreaker(name)
    # The series exists from the start, so "closed" can be told apart from
    # "not reporting".
    assert _state(name) == 0


def test_every_transition_updates_the_gauge_and_the_counter() -> None:
    name = f"redis-{uuid4()}"
    clock = FakeClock()
    breaker = CircuitBreaker(
        name, failure_threshold=2, window_seconds=10, reset_seconds=5, clock=clock
    )

    for _ in range(2):
        assert breaker.allow()
        breaker.record_failure()
    assert _state(name) == 2
    assert _transitions(name, "open") == 1

    clock.now += 5
    assert breaker.allow()  # the probe: open -> half-open happens here
    assert _state(name) == 1
    assert _transitions(name, "half_open") == 1

    breaker.record_failure()  # the probe failed: open again
    assert _state(name) == 2
    assert _transitions(name, "open") == 2

    clock.now += 5
    assert breaker.allow()
    breaker.record_success()  # the probe worked: closed
    assert _state(name) == 0
    assert _transitions(name, "closed") == 1


def test_open_turns_half_open_on_the_next_call_not_on_a_timer() -> None:
    """The documented lag: with no callers, the gauge keeps showing open."""
    name = f"redis-{uuid4()}"
    clock = FakeClock()
    breaker = CircuitBreaker(
        name, failure_threshold=1, window_seconds=10, reset_seconds=5, clock=clock
    )
    assert breaker.allow()
    breaker.record_failure()
    clock.now += 60
    assert breaker.state == "half_open"  # what a caller would see
    assert _state(name) == 2  # the gauge waits for an actual call
    assert breaker.allow()
    assert _state(name) == 1


def test_failures_that_dont_open_it_change_nothing() -> None:
    name = f"redis-{uuid4()}"
    breaker = CircuitBreaker(name, failure_threshold=5, clock=FakeClock())
    for _ in range(4):
        assert breaker.allow()
        breaker.record_failure()
    breaker.record_success()
    assert _state(name) == 0
    assert _transitions(name, "open") == 0
    assert _transitions(name, "closed") == 0  # still closed, not a transition


# --- webhook sender -----------------------------------------------------------


def _endpoint() -> Endpoint:
    return Endpoint(
        id=uuid4(), url="http://customer.test/events", secret=generate_secret()
    )


def _message(created_at: datetime | None = None) -> OutboxMessage:
    return OutboxMessage(
        id=uuid4(),
        aggregate_type="authorization",
        aggregate_id=uuid4(),
        event_type="authorization.approved",
        payload={"amount_cents": 100},
        created_at=created_at or datetime.now(UTC) - timedelta(seconds=3),
        attempts=0,
    )


def _attempts(outcome: str, status_class: str) -> float:
    return sample(
        "authz_webhook_attempts_total",
        {"outcome": outcome, "status_class": status_class},
    )


def _lag_count() -> float:
    return sample("authz_webhook_event_lag_seconds_count")


def _lag_sum() -> float:
    return sample("authz_webhook_event_lag_seconds_sum")


def _send_with(handler: httpx.MockTransport) -> int:
    with httpx.Client(transport=handler) as client:
        return make_sender(client, "w1")(_endpoint(), _message())


def test_a_delivered_webhook_counts_an_attempt_and_observes_its_lag() -> None:
    before = (_attempts("delivered", "2xx"), _lag_count(), _lag_sum())

    assert _send_with(httpx.MockTransport(lambda _r: httpx.Response(204))) == 204

    assert _attempts("delivered", "2xx") == before[0] + 1
    assert _lag_count() == before[1] + 1
    # The message was written about 3 s ago.
    assert 2.5 < _lag_sum() - before[2] < 60


def test_a_non_2xx_counts_a_failed_attempt_by_status_class_and_no_lag() -> None:
    before = (_attempts("failed", "5xx"), _attempts("failed", "4xx"), _lag_count())

    with pytest.raises(DeliveryError):
        _send_with(httpx.MockTransport(lambda _r: httpx.Response(503)))
    with pytest.raises(DeliveryError):
        _send_with(httpx.MockTransport(lambda _r: httpx.Response(401)))

    assert _attempts("failed", "5xx") == before[0] + 1
    assert _attempts("failed", "4xx") == before[1] + 1
    assert _lag_count() == before[2]  # lag is only for deliveries


def test_a_redirect_is_a_failed_3xx() -> None:
    before = _attempts("failed", "3xx")
    with pytest.raises(DeliveryError):
        _send_with(
            httpx.MockTransport(
                lambda _r: httpx.Response(302, headers={"location": "http://x"})
            )
        )
    assert _attempts("failed", "3xx") == before + 1


def test_no_response_counts_a_failed_attempt_with_status_class_error() -> None:
    before = _attempts("failed", "error")

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(DeliveryError):
        _send_with(httpx.MockTransport(refuse))
    assert _attempts("failed", "error") == before + 1


def test_event_lag_is_never_negative() -> None:
    """An event that reads as written in the future (a skewed worker clock)."""
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    future = _message(created_at=now + timedelta(seconds=2))
    past = _message(created_at=now - timedelta(seconds=90))
    assert event_lag_seconds(future, now) == 0.0
    assert event_lag_seconds(past, now) == 90.0


@pytest.mark.parametrize("decision", ["approved", "declined"])
def test_decision_latency_series_exist_before_the_first_swipe(decision: str) -> None:
    """Both series start at 0 when the process starts. One that appears on its
    first swipe, already counting, has no earlier sample for rate() to compare
    against, so those swipes would be missing from the latency SLO."""
    bucket = {"decision": decision, "le": "0.1"}
    assert (
        REGISTRY.get_sample_value("authz_decision_duration_seconds_bucket", bucket)
        is not None
    )


def test_decisions_shed_exists_at_zero_without_labels() -> None:
    """The decision SLO adds it to every ratio; no labels means no `or vector(0)`."""
    assert REGISTRY.get_sample_value("authz_decisions_shed_total") is not None
