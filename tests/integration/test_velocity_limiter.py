"""The velocity Lua scripts against a real Redis (the test database, flushed per test).

The limits are the production defaults unless a test says otherwise:
5 per 10 minutes, $500 per 24 hours (DEFAULT_LIMITS in tests/conftest.py).
"""

import socket
import threading
import time
from collections.abc import Callable, Iterator
from uuid import UUID, uuid4

import pytest
import redis
from prometheus_client import REGISTRY

from authz.services.circuit_breaker import CircuitBreaker
from authz.services.velocity import (
    Admitted,
    Exceeded,
    Unavailable,
    VelocityLimiter,
)

# The make_limiter fixture in tests/conftest.py.
MakeLimiter = Callable[..., VelocityLimiter]


@pytest.fixture
def card() -> UUID:
    return uuid4()


def test_five_fit_in_the_window_and_the_sixth_is_over(
    make_limiter: MakeLimiter, card: UUID
) -> None:
    limiter = make_limiter()
    results = [limiter.reserve(card, f"r{i}", 100) for i in range(6)]
    assert results[:5] == [Admitted(new=True)] * 5
    assert results[5] == Exceeded("count")


def test_cards_have_separate_windows(make_limiter: MakeLimiter) -> None:
    limiter = make_limiter()
    first, second = uuid4(), uuid4()
    for i in range(5):
        assert limiter.reserve(first, f"a{i}", 100) == Admitted(new=True)
    assert limiter.reserve(second, "b0", 100) == Admitted(new=True)


def test_the_count_window_slides(make_limiter: MakeLimiter, card: UUID) -> None:
    """Swipes older than the window stop counting; the daily total keeps them."""
    limiter = make_limiter(max_authorizations=2, window_ms=500)
    assert limiter.reserve(card, "r0", 100) == Admitted(new=True)
    assert limiter.reserve(card, "r1", 100) == Admitted(new=True)
    assert limiter.reserve(card, "r2", 100) == Exceeded("count")
    time.sleep(0.6)
    assert limiter.reserve(card, "r3", 100) == Admitted(new=True)


def test_exactly_the_daily_limit_fits_and_one_cent_more_does_not(
    make_limiter: MakeLimiter, card: UUID
) -> None:
    limiter = make_limiter()
    assert limiter.reserve(card, "r0", 300_00) == Admitted(new=True)
    assert limiter.reserve(card, "r1", 200_01) == Exceeded("amount")
    assert limiter.reserve(card, "r2", 200_00) == Admitted(new=True)
    assert limiter.reserve(card, "r3", 1) == Exceeded("amount")


def test_one_swipe_over_the_daily_limit_is_always_over(
    make_limiter: MakeLimiter, card: UUID
) -> None:
    assert make_limiter().reserve(card, "r0", 500_01) == Exceeded("amount")


def test_the_daily_window_slides_and_forgets_amounts(
    make_limiter: MakeLimiter, card: UUID, redis_client: redis.Redis
) -> None:
    limiter = make_limiter(daily_limit_cents=1000, window_ms=300, daily_window_ms=600)
    assert limiter.reserve(card, "r0", 1000) == Admitted(new=True)
    assert limiter.reserve(card, "r1", 1) == Exceeded("amount")
    time.sleep(0.7)
    assert limiter.reserve(card, "r2", 1000) == Admitted(new=True)
    # The old swipe's amount went with it: only r2 is left in the hash.
    assert redis_client.hkeys(f"velocity:{{{card}}}:amounts") == [b"r2"]


def test_a_declined_check_takes_no_slot(make_limiter: MakeLimiter, card: UUID) -> None:
    limiter = make_limiter()
    assert limiter.reserve(card, "big", 500_01) == Exceeded("amount")
    for i in range(5):
        assert limiter.reserve(card, f"r{i}", 100) == Admitted(new=True)


def test_the_same_request_id_holds_one_slot(
    make_limiter: MakeLimiter, card: UUID
) -> None:
    """A retry is admitted (it's the same swipe) without counting twice."""
    limiter = make_limiter()
    assert limiter.reserve(card, "same", 100) == Admitted(new=True)
    assert limiter.reserve(card, "same", 100) == Admitted(new=False)
    for i in range(4):
        assert limiter.reserve(card, f"r{i}", 100) == Admitted(new=True)
    assert limiter.reserve(card, "r4", 100) == Exceeded("count")
    # Even with the window full, the swipe holding a slot is still admitted.
    assert limiter.reserve(card, "same", 100) == Admitted(new=False)


def test_release_gives_the_slot_and_the_amount_back(
    make_limiter: MakeLimiter, card: UUID
) -> None:
    limiter = make_limiter()
    for i in range(4):
        assert limiter.reserve(card, f"r{i}", 100) == Admitted(new=True)
    assert limiter.reserve(card, "big", 499_00) == Exceeded("amount")
    assert limiter.reserve(card, "r4", 100) == Admitted(new=True)
    limiter.release(card, "r4")
    assert limiter.reserve(card, "big", 496_00) == Admitted(new=True)


def test_release_of_an_unknown_id_is_harmless(
    make_limiter: MakeLimiter, card: UUID
) -> None:
    limiter = make_limiter()
    limiter.release(card, "never-reserved")
    assert limiter.reserve(card, "r0", 100) == Admitted(new=True)


def test_keys_expire_after_the_daily_window(
    make_limiter: MakeLimiter, card: UUID, redis_client: redis.Redis
) -> None:
    """An idle card costs no memory once its longest window has passed."""
    make_limiter().reserve(card, "r0", 100)
    for key in (f"velocity:{{{card}}}:times", f"velocity:{{{card}}}:amounts"):
        ttl_ms = redis_client.pttl(key)
        assert 0 < ttl_ms <= 24 * 60 * 60 * 1000


def test_redis_down_is_unavailable_within_the_timeout(
    make_limiter: MakeLimiter, card: UUID
) -> None:
    """Nothing listens on port 1: the check gives up fast and never raises."""
    limiter = make_limiter(url="redis://127.0.0.1:1/0")
    started = time.monotonic()
    result = limiter.reserve(card, "r0", 100)
    assert isinstance(result, Unavailable)
    # One try, no retries with backoff (make_client sets Retry(NoBackoff(), 0)).
    assert time.monotonic() - started < 1
    limiter.release(card, "r0")  # best effort: doesn't raise either


def test_the_script_is_reloaded_after_redis_forgets_it(
    make_limiter: MakeLimiter, card: UUID, redis_client: redis.Redis
) -> None:
    """A Redis restart empties its script cache; EVALSHA falls back to EVAL."""
    limiter = make_limiter()
    assert limiter.reserve(card, "r0", 100) == Admitted(new=True)
    redis_client.script_flush()
    assert limiter.reserve(card, "r1", 100) == Admitted(new=True)


class HungRedis:
    """A TCP server that accepts connections and never answers.

    What a paused, overloaded or half-partitioned Redis looks like from the
    client: the connection succeeds, the reply never comes. Only the read
    timeout gets us out. Counts connections, to tell whether a call reached it.
    """

    def __init__(self) -> None:
        self._server = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._server.getsockname()[1]
        self.connections = 0
        self._held: list[socket.socket] = []
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"redis://127.0.0.1:{self.port}/0"

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return  # closed
            self.connections += 1
            self._held.append(conn)  # keep it open, never reply

    def close(self) -> None:
        self._server.close()
        for conn in self._held:
            conn.close()


@pytest.fixture
def hung_redis() -> Iterator[HungRedis]:
    server = HungRedis()
    yield server
    server.close()


def timed_reserve(
    limiter: VelocityLimiter, card: UUID, rid: str
) -> tuple[object, float]:
    started = time.monotonic()
    result = limiter.reserve(card, rid, 100)
    return result, time.monotonic() - started


def test_a_hung_redis_times_out_after_about_50_ms(
    make_limiter: MakeLimiter, card: UUID, hung_redis: HungRedis
) -> None:
    limiter = make_limiter(url=hung_redis.url)
    result, elapsed = timed_reserve(limiter, card, "r0")
    assert isinstance(result, Unavailable)
    assert result.reason == "timeout"
    # 50 ms read timeout; the upper bound leaves room for a slow CI box.
    assert 0.04 <= elapsed < 0.25


def test_a_stopped_redis_is_an_error_not_a_timeout(
    make_limiter: MakeLimiter, card: UUID
) -> None:
    """Connection refused comes back at once; no need to wait 50 ms."""
    limiter = make_limiter(url="redis://127.0.0.1:1/0")
    result = limiter.reserve(card, "r0", 100)
    assert isinstance(result, Unavailable)
    assert result.reason == "error"


def test_five_timeouts_open_the_breaker_and_later_calls_skip_redis(
    make_limiter: MakeLimiter, card: UUID, hung_redis: HungRedis
) -> None:
    limiter = make_limiter(url=hung_redis.url)
    for i in range(5):
        result, _ = timed_reserve(limiter, card, f"r{i}")
        assert isinstance(result, Unavailable) and result.reason == "timeout"
    assert limiter.breaker.state == "open"
    connections = hung_redis.connections

    for i in range(5, 50):
        result, elapsed = timed_reserve(limiter, card, f"r{i}")
        assert isinstance(result, Unavailable) and result.reason == "circuit_open"
        assert elapsed < 0.01  # no network at all
    # release() is skipped too, and never raises.
    limiter.release(card, "r0")
    assert hung_redis.connections == connections


def test_the_breaker_lets_a_probe_through_and_closes_when_redis_is_back(
    make_limiter: MakeLimiter, card: UUID, test_redis_url: str
) -> None:
    """Redis comes back: after the reset time one call probes it, and it's used again.

    The same breaker on two limiters stands in for one client whose Redis
    goes away and comes back.
    """
    breaker = CircuitBreaker(
        "redis", failure_threshold=5, window_seconds=10, reset_seconds=0.2
    )
    down = make_limiter(url="redis://127.0.0.1:1/0", breaker=breaker)
    up = make_limiter(url=test_redis_url, breaker=breaker)
    for i in range(5):
        assert isinstance(down.reserve(card, f"d{i}", 100), Unavailable)
    assert breaker.state == "open"
    # Still open: even the healthy Redis isn't asked.
    skipped = up.reserve(card, "r0", 100)
    assert isinstance(skipped, Unavailable) and skipped.reason == "circuit_open"

    time.sleep(0.25)
    assert breaker.state == "half_open"
    assert up.reserve(card, "r0", 100) == Admitted(new=True)
    assert breaker.state == "closed"
    assert up.reserve(card, "r1", 100) == Admitted(new=True)


def test_a_failed_probe_keeps_the_breaker_open(
    make_limiter: MakeLimiter, card: UUID
) -> None:
    breaker = CircuitBreaker(
        "redis", failure_threshold=5, window_seconds=10, reset_seconds=0.2
    )
    down = make_limiter(url="redis://127.0.0.1:1/0", breaker=breaker)
    for i in range(5):
        down.reserve(card, f"d{i}", 100)
    time.sleep(0.25)
    probe = down.reserve(card, "probe", 100)
    assert isinstance(probe, Unavailable) and probe.reason == "error"
    assert breaker.state == "open"


def test_an_over_the_limit_answer_is_a_healthy_redis(
    make_limiter: MakeLimiter, card: UUID
) -> None:
    """Exceeded is Redis doing its job: it never counts against the breaker."""
    limiter = make_limiter(max_authorizations=1)
    limiter.reserve(card, "r0", 100)
    for i in range(1, 20):
        assert limiter.reserve(card, f"r{i}", 100) == Exceeded("count")
    assert limiter.breaker.state == "closed"


def test_a_redis_out_of_memory_error_counts_as_a_failure(
    make_limiter: MakeLimiter, card: UUID, redis_client: redis.Redis
) -> None:
    """maxmemory with noeviction makes writes fail with a ResponseError (OOM).

    The script can't run, so the check fails open and the breaker counts it.
    """
    limiter = make_limiter()
    original = redis_client.config_get("maxmemory")["maxmemory"]
    assert original is not None
    redis_client.config_set("maxmemory", 1)  # 1 byte: every write is OOM
    try:
        result = limiter.reserve(card, "r0", 100)
    finally:
        redis_client.config_set("maxmemory", original)
    assert isinstance(result, Unavailable) and result.reason == "error"
    assert "OutOfMemory" in result.error


def _checks(result: str, reason: str = "") -> float:
    """authz_velocity_checks_total for one label pair, in this process."""
    value = REGISTRY.get_sample_value(
        "authz_velocity_checks_total", {"result": result, "reason": reason}
    )
    return value or 0.0


def test_every_check_is_counted_by_result_and_reason(
    make_limiter: MakeLimiter, card: UUID
) -> None:
    """The VelocityChecksSkipped alert reads the skipped share of these."""
    labels = [
        ("admitted", ""),
        ("exceeded", ""),
        ("skipped", "error"),
        ("skipped", "circuit_open"),
    ]
    before = {label: _checks(*label) for label in labels}

    limiter = make_limiter(max_authorizations=1)
    limiter.reserve(card, "r0", 100)  # admitted
    limiter.reserve(card, "r1", 100)  # exceeded
    down = make_limiter(
        url="redis://127.0.0.1:1/0", breaker=CircuitBreaker("t", failure_threshold=1)
    )
    down.reserve(card, "r2", 100)  # refused: error, and the breaker opens
    down.reserve(card, "r3", 100)  # circuit_open

    after = {label: _checks(*label) for label in labels}
    assert {label: after[label] - before[label] for label in labels} == {
        label: 1.0 for label in labels
    }
