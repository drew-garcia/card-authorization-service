"""The velocity Lua scripts against a real Redis (the test database, flushed per test).

The limits are the production defaults unless a test says otherwise:
5 per 10 minutes, $500 per 24 hours (DEFAULT_LIMITS in tests/conftest.py).
"""

import time
from collections.abc import Callable
from uuid import UUID, uuid4

import pytest
import redis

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
