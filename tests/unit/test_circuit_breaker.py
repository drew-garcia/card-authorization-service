"""The circuit breaker's state machine, on a fake clock (no sleeping)."""

import threading

import pytest

from authz.services.circuit_breaker import CircuitBreaker


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def breaker(clock: FakeClock) -> CircuitBreaker:
    return CircuitBreaker(
        "test", failure_threshold=5, window_seconds=10, reset_seconds=5, clock=clock
    )


def fail(breaker: CircuitBreaker, times: int) -> None:
    for _ in range(times):
        assert breaker.allow()
        breaker.record_failure()


def test_four_failures_keep_it_closed(breaker: CircuitBreaker) -> None:
    fail(breaker, 4)
    assert breaker.state == "closed"
    assert breaker.allow()


def test_five_failures_in_ten_seconds_open_it(
    breaker: CircuitBreaker, clock: FakeClock
) -> None:
    for _ in range(5):
        fail(breaker, 1)
        clock.advance(2)  # the 5th lands at +8 s
    assert breaker.state == "open"
    assert not breaker.allow()


def test_failures_spread_over_more_than_ten_seconds_dont_open_it(
    breaker: CircuitBreaker, clock: FakeClock
) -> None:
    for _ in range(10):
        fail(breaker, 1)
        clock.advance(2.5)  # never 5 inside any 10 s
    assert breaker.state == "closed"


def test_a_failure_exactly_ten_seconds_old_has_left_the_window(
    breaker: CircuitBreaker, clock: FakeClock
) -> None:
    fail(breaker, 1)
    clock.advance(10)
    fail(breaker, 4)
    assert breaker.state == "closed"


def test_successes_in_between_dont_reset_the_count(breaker: CircuitBreaker) -> None:
    """A flapping dependency (fails every other call) still opens it."""
    for _ in range(4):
        fail(breaker, 1)
        assert breaker.allow()
        breaker.record_success()
    fail(breaker, 1)
    assert breaker.state == "open"


def test_open_refuses_until_the_reset_time(
    breaker: CircuitBreaker, clock: FakeClock
) -> None:
    fail(breaker, 5)
    clock.advance(4.999)
    assert not breaker.allow()
    clock.advance(0.001)
    assert breaker.state == "half_open"
    assert breaker.allow()


def test_half_open_lets_exactly_one_probe_through(
    breaker: CircuitBreaker, clock: FakeClock
) -> None:
    fail(breaker, 5)
    clock.advance(5)
    assert breaker.allow()
    assert not breaker.allow()
    assert not breaker.allow()


def test_a_successful_probe_closes_it_with_a_clean_slate(
    breaker: CircuitBreaker, clock: FakeClock
) -> None:
    fail(breaker, 5)
    clock.advance(5)
    assert breaker.allow()
    breaker.record_success()
    assert breaker.state == "closed"
    # The failures before opening are forgotten: 4 more don't reopen it.
    fail(breaker, 4)
    assert breaker.state == "closed"


def test_a_failed_probe_reopens_it_for_another_reset_period(
    breaker: CircuitBreaker, clock: FakeClock
) -> None:
    fail(breaker, 5)
    clock.advance(5)
    fail(breaker, 1)
    assert breaker.state == "open"
    clock.advance(4.9)
    assert not breaker.allow()
    clock.advance(0.1)
    assert breaker.allow()


def test_a_probe_that_never_reports_back_doesnt_wedge_it(
    breaker: CircuitBreaker, clock: FakeClock
) -> None:
    fail(breaker, 5)
    clock.advance(5)
    assert breaker.allow()  # the probe's caller vanishes without record_*()
    clock.advance(4.9)
    assert not breaker.allow()
    clock.advance(0.1)
    assert breaker.allow()


def test_a_late_failure_while_open_doesnt_extend_it(
    breaker: CircuitBreaker, clock: FakeClock
) -> None:
    """Calls allowed before it opened may finish (and fail) after."""
    fail(breaker, 5)
    clock.advance(3)
    breaker.record_failure()
    clock.advance(2)
    assert breaker.allow()


def test_opening_and_closing_are_logged_once(
    breaker: CircuitBreaker, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="authz.services.circuit_breaker")
    fail(breaker, 5)
    for _ in range(20):
        breaker.allow()
    clock.advance(5)
    assert breaker.allow()
    breaker.record_success()
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("WARNING", "circuit opened"),
        ("INFO", "circuit closed"),
    ]


def test_concurrent_callers_in_half_open_get_one_probe(
    breaker: CircuitBreaker, clock: FakeClock
) -> None:
    fail(breaker, 5)
    clock.advance(5)
    allowed: list[bool] = []
    lock = threading.Lock()
    start = threading.Barrier(32)

    def call() -> None:
        start.wait()
        result = breaker.allow()
        with lock:
            allowed.append(result)

    threads = [threading.Thread(target=call) for _ in range(32)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert allowed.count(True) == 1
