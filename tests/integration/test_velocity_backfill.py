"""Approvals made while Redis was down go back into the windows (bug 14).

Real Postgres and Redis. Flagged approvals are made the way production makes
them: swipes through the API with a limiter whose Redis is unreachable.
"""

import threading
from collections.abc import Callable
from datetime import timedelta
from typing import Any, cast

import pytest
import redis
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from authz.main import app
from authz.services.velocity import VelocityLimiter, get_velocity_limiter
from authz.services.velocity_backfill import (
    OVERLAP,
    backfill_unchecked,
    make_backfill_client,
)
from authz.settings import Settings
from authz.workers.hold_expiry import run_velocity_backfill

MakeCard = Callable[[int], str]
MakeLimiter = Callable[..., VelocityLimiter]
JsonLogs = Callable[[], list[dict[str, Any]]]

DOWN = "redis://127.0.0.1:1/0"


@pytest.fixture
def client_limiter(make_limiter: MakeLimiter) -> VelocityLimiter:
    """The production limits: 5 per 10 minutes, $500 a day."""
    return make_limiter()


@pytest.fixture
def backfill_client(test_redis_url: str) -> redis.Redis:
    return make_backfill_client(test_redis_url)


def swipe(client: TestClient, card_id: str, request_id: str, cents: int = 1000) -> str:
    response = client.post(
        "/authorizations",
        json={
            "network_request_id": request_id,
            "card_id": card_id,
            "amount_cents": cents,
            "currency": "USD",
            "merchant_name": "Corner Coffee",
            "merchant_category_code": "5814",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    return body["decline_reason"] or body["decision"]


def swipe_with_redis_down(
    client: TestClient, make_limiter: MakeLimiter, card_id: str, request_id: str
) -> str:
    original = app.dependency_overrides[get_velocity_limiter]
    app.dependency_overrides[get_velocity_limiter] = lambda: make_limiter(url=DOWN)
    try:
        return swipe(client, card_id, request_id)
    finally:
        app.dependency_overrides[get_velocity_limiter] = original


def slots(redis_client: redis.Redis, card_id: str) -> set[str]:
    # cast: redis-py types replies loosely (sync or async, bytes or str).
    members = cast(
        list[bytes], redis_client.zrange(f"velocity:{{{card_id}}}:times", 0, -1)
    )
    return {m.decode() for m in members}


def test_flagged_approvals_count_against_the_limit_once_backfilled(
    client: TestClient,
    make_card: MakeCard,
    make_limiter: MakeLimiter,
    client_limiter: VelocityLimiter,
    backfill_client: redis.Redis,
    redis_client: redis.Redis,
    engine: Engine,
) -> None:
    card = make_card(1_000_000)
    for i in range(4):
        assert swipe_with_redis_down(client, make_limiter, card, f"down-{i}") == (
            "approved"
        )
    # Redis is back, but it never saw those four.
    assert slots(redis_client, card) == set()

    with Session(engine) as s:
        result = backfill_unchecked(
            s, backfill_client, client_limiter.limits, after=None
        )
    assert result.added == 4
    assert slots(redis_client, card) == {f"down-{i}" for i in range(4)}
    amounts = cast(
        dict[bytes, bytes], redis_client.hgetall(f"velocity:{{{card}}}:amounts")
    )
    assert {v.decode() for v in amounts.values()} == {"1000"}
    # Both keys expire, like the ones reserve() writes.
    assert 0 < redis_client.pttl(f"velocity:{{{card}}}:times") <= 86_400_000

    # Four of five used: one more approval, then the limit.
    assert swipe(client, card, "up-0") == "approved"
    assert swipe(client, card, "up-1") == "velocity_exceeded"


def test_cold_window_counts_outage_approvals_before_the_worker_runs(
    client: TestClient, make_card: MakeCard, make_limiter: MakeLimiter
) -> None:
    """The first swipe rebuilds the missing window including all four approvals."""
    card = make_card(1_000_000)
    for i in range(4):
        swipe_with_redis_down(client, make_limiter, card, f"down-{i}")
    assert [swipe(client, card, f"up-{i}") for i in range(6)] == ["approved"] + [
        "velocity_exceeded"
    ] * 5


def test_backfill_is_idempotent_and_leaves_existing_slots_alone(
    client: TestClient,
    make_card: MakeCard,
    make_limiter: MakeLimiter,
    client_limiter: VelocityLimiter,
    backfill_client: redis.Redis,
    redis_client: redis.Redis,
    engine: Engine,
) -> None:
    card = make_card(1_000_000)
    swipe(client, card, "healthy")  # a real slot, at its real time
    swipe_with_redis_down(client, make_limiter, card, "down")
    before = redis_client.zscore(f"velocity:{{{card}}}:times", "healthy")

    with Session(engine) as s:
        first = backfill_unchecked(
            s, backfill_client, client_limiter.limits, after=None
        )
        again = backfill_unchecked(
            s, backfill_client, client_limiter.limits, after=None
        )
    assert (first.added, again.added) == (1, 0)
    assert redis_client.zscore(f"velocity:{{{card}}}:times", "healthy") == before
    assert slots(redis_client, card) == {"healthy", "down"}


def test_only_flagged_approvals_within_the_day_are_backfilled(
    client: TestClient,
    make_card: MakeCard,
    make_limiter: MakeLimiter,
    client_limiter: VelocityLimiter,
    backfill_client: redis.Redis,
    redis_client: redis.Redis,
    engine: Engine,
) -> None:
    card, poor = make_card(1_000_000), make_card(10)
    swipe(client, card, "unflagged")
    redis_client.flushdb()  # so only what the backfill adds is there
    swipe_with_redis_down(client, make_limiter, card, "old")
    swipe_with_redis_down(client, make_limiter, card, "recent")
    assert swipe_with_redis_down(client, make_limiter, poor, "declined") == (
        "insufficient_funds"
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE authorizations SET created_at = now() - interval '25 hours' "
                "WHERE network_request_id = 'old'"
            )
        )
    with Session(engine) as s:
        result = backfill_unchecked(
            s, backfill_client, client_limiter.limits, after=None
        )
    assert result.added == 1
    assert slots(redis_client, card) == {"recent"}
    assert slots(redis_client, poor) == set()


def test_the_watermark_rereads_only_the_overlap(
    client: TestClient,
    make_card: MakeCard,
    make_limiter: MakeLimiter,
    client_limiter: VelocityLimiter,
    backfill_client: redis.Redis,
    redis_client: redis.Redis,
    engine: Engine,
) -> None:
    """A pass starts OVERLAP before the newest swipe the last one saw: a swipe
    that started earlier but committed later is still picked up."""
    card = make_card(1_000_000)
    swipe_with_redis_down(client, make_limiter, card, "seen")
    with Session(engine) as s:
        first = backfill_unchecked(
            s, backfill_client, client_limiter.limits, after=None
        )
    assert first.watermark is not None
    redis_client.flushdb()

    swipe_with_redis_down(client, make_limiter, card, "late")
    swipe_with_redis_down(client, make_limiter, card, "too-late")
    # "late" started inside the overlap; "too-late" before it.
    with engine.begin() as conn:
        for rid, offset in [("late", OVERLAP / 2), ("too-late", OVERLAP * 2)]:
            conn.execute(
                text(
                    "UPDATE authorizations SET created_at = :at "
                    "WHERE network_request_id = :rid"
                ),
                {"at": first.watermark - offset, "rid": rid},
            )
    with Session(engine) as s:
        second = backfill_unchecked(
            s, backfill_client, client_limiter.limits, after=first.watermark
        )
    # "seen" is reread (it's at the watermark) and re-added after the flush.
    assert slots(redis_client, card) == {"seen", "late"}
    assert second.added == 2
    assert second.watermark == first.watermark


def test_pages_through_more_than_one_batch(
    client: TestClient,
    make_card: MakeCard,
    make_limiter: MakeLimiter,
    client_limiter: VelocityLimiter,
    backfill_client: redis.Redis,
    redis_client: redis.Redis,
    engine: Engine,
) -> None:
    card = make_card(1_000_000)
    for i in range(7):
        swipe_with_redis_down(client, make_limiter, card, f"down-{i}")
    with Session(engine) as s:
        result = backfill_unchecked(
            s, backfill_client, client_limiter.limits, after=None, batch_size=3
        )
    assert result.added == 7
    assert len(slots(redis_client, card)) == 7


def test_redis_still_down_raises_so_the_watermark_doesnt_move(
    client: TestClient,
    make_card: MakeCard,
    make_limiter: MakeLimiter,
    client_limiter: VelocityLimiter,
    engine: Engine,
) -> None:
    card = make_card(1_000_000)
    swipe_with_redis_down(client, make_limiter, card, "down")
    with Session(engine) as s, pytest.raises(redis.ConnectionError):
        backfill_unchecked(
            s, make_backfill_client(DOWN), client_limiter.limits, after=None
        )


def _settings(test_redis_url: str, test_database_url: str) -> Settings:
    return Settings(
        database_url=test_database_url,
        redis_url=test_redis_url,
        velocity_backfill_interval_seconds=0.05,
    )


def test_the_worker_loop_survives_redis_being_down_then_backfills(
    client: TestClient,
    make_card: MakeCard,
    make_limiter: MakeLimiter,
    engine: Engine,
    redis_client: redis.Redis,
    test_redis_url: str,
    test_database_url: str,
    json_logs: JsonLogs,
) -> None:
    card = make_card(1_000_000)
    swipe_with_redis_down(client, make_limiter, card, "down")
    settings = _settings(test_redis_url, test_database_url)

    # Redis unreachable: the loop logs and keeps going.
    stop = threading.Event()
    down = threading.Thread(
        target=run_velocity_backfill,
        args=(engine, make_backfill_client(DOWN), settings, stop),
    )
    down.start()
    stop.wait(0.3)
    assert down.is_alive()
    stop.set()
    down.join(timeout=10)
    assert not down.is_alive()
    skipped = [
        line
        for line in json_logs()
        if line["msg"] == "velocity backfill skipped: redis unavailable"
    ]
    assert skipped and all(line["level"] == "WARNING" for line in skipped)

    # Redis back: the next pass adds the swipe.
    stop = threading.Event()
    up = threading.Thread(
        target=run_velocity_backfill,
        args=(engine, make_backfill_client(test_redis_url), settings, stop),
    )
    up.start()
    for _ in range(100):
        if slots(redis_client, card):
            break
        stop.wait(0.05)
    stop.set()
    up.join(timeout=10)
    assert slots(redis_client, card) == {"down"}
    assert any(
        line["msg"] == "velocity backfill: 1 flagged approvals added to the windows"
        for line in json_logs()
    )


def test_overlap_is_longer_than_the_pool_timeout() -> None:
    """A transaction can start, wait up to the pool timeout, then commit."""
    assert timedelta(seconds=30) < OVERLAP


def test_worker_cannot_mark_a_partially_rebuilt_window_ready(
    client: TestClient,
    make_card: MakeCard,
    make_limiter: MakeLimiter,
    client_limiter: VelocityLimiter,
    backfill_client: redis.Redis,
    redis_client: redis.Redis,
    engine: Engine,
) -> None:
    card = make_card(100_000)
    assert swipe(client, card, "checked", 49_000) == "approved"
    assert swipe_with_redis_down(client, make_limiter, card, "unchecked") == "approved"
    redis_client.flushdb()
    with Session(engine) as session:
        result = backfill_unchecked(
            session, backfill_client, client_limiter.limits, after=None
        )
    assert result.added == 1
    assert slots(redis_client, card) == {"unchecked"}
    assert swipe(client, card, "over", 1) == "velocity_exceeded"
    assert slots(redis_client, card) == {"checked", "unchecked"}
