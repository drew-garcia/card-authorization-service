"""Velocity limits through POST /authorizations, with real Postgres and Redis.

The `client` fixture normally uses limits no test reaches; this module
overrides client_limiter with the production defaults (5 approvals per 10
minutes, $500 per 24 hours) unless a test builds its own.
"""

import time
from collections.abc import Callable
from typing import Any
from uuid import uuid4

import pytest
import redis
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from authz.main import app
from authz.services import outbox
from authz.services.velocity import VelocityLimiter, get_velocity_limiter

MakeCard = Callable[[int], str]
MakeLimiter = Callable[..., VelocityLimiter]
OutboxCounts = Callable[[], dict[str, tuple[int, int]]]
JsonLogs = Callable[[], list[dict[str, Any]]]


@pytest.fixture
def client_limiter(make_limiter: MakeLimiter) -> VelocityLimiter:
    """Overrides the integration conftest's: the real default limits."""
    return make_limiter()


def body(card_id: str, request_id: str, amount_cents: int = 1000) -> dict[str, Any]:
    return {
        "network_request_id": request_id,
        "card_id": card_id,
        "amount_cents": amount_cents,
        "currency": "USD",
        "merchant_name": "Corner Coffee",
        "merchant_category_code": "5814",
    }


def swipe(
    client: TestClient, card_id: str, request_id: str, amount_cents: int = 1000
) -> dict[str, Any]:
    response = client.post(
        "/authorizations", json=body(card_id, request_id, amount_cents)
    )
    assert response.status_code == 200, response.text
    return response.json()


def balance(client: TestClient, card_id: str) -> int:
    return client.get(f"/cards/{card_id}").json()["available_cents"]


def slots(redis_client: redis.Redis, card_id: str) -> int:
    return redis_client.zcard(f"velocity:{{{card_id}}}:times")


def test_the_sixth_swipe_in_ten_minutes_is_declined_and_recorded(
    client: TestClient,
    make_card: MakeCard,
    engine: Engine,
    outbox_counts: OutboxCounts,
) -> None:
    card_id = make_card(1_000_000)
    for i in range(5):
        assert swipe(client, card_id, f"r{i}")["decision"] == "approved"

    sixth = swipe(client, card_id, "r5")
    assert sixth["decision"] == "declined"
    assert sixth["decline_reason"] == "velocity_exceeded"
    # No money moved and no hold was placed for it.
    assert balance(client, card_id) == 1_000_000 - 5 * 1000
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT a.decline_reason, COUNT(h.id) FROM authorizations a "
                "LEFT JOIN holds h ON h.authorization_id = a.id "
                "WHERE a.network_request_id = 'r5' GROUP BY a.decline_reason"
            )
        ).one()
    assert tuple(row) == ("velocity_exceeded", 0)
    # Consumers hear about it: one authorization.declined event, like any decline.
    counts = outbox_counts()
    assert counts["authorization.declined"] == (1, 1)
    assert counts["authorization.approved"] == (5, 5)


def test_the_daily_amount_is_enforced(client: TestClient, make_card: MakeCard) -> None:
    card_id = make_card(1_000_000)
    assert swipe(client, card_id, "r0", 400_00)["decision"] == "approved"
    over = swipe(client, card_id, "r1", 100_01)
    assert over["decline_reason"] == "velocity_exceeded"
    assert swipe(client, card_id, "r2", 100_00)["decision"] == "approved"
    assert balance(client, card_id) == 1_000_000 - 500_00


def test_a_repeat_of_a_velocity_decline_gets_the_same_answer_after_the_window(
    client: TestClient, make_card: MakeCard, make_limiter: MakeLimiter
) -> None:
    """Idempotency beats a freed-up window: the recorded decline is the answer."""
    app.dependency_overrides[get_velocity_limiter] = lambda: make_limiter(
        max_authorizations=1, window_ms=300
    )
    card_id = make_card(1_000_000)
    assert swipe(client, card_id, "r0")["decision"] == "approved"
    first = swipe(client, card_id, "r1")
    assert first["decline_reason"] == "velocity_exceeded"
    time.sleep(0.4)
    assert swipe(client, card_id, "r1") == first
    # A new swipe does fit now.
    assert swipe(client, card_id, "r2")["decision"] == "approved"


def test_insufficient_funds_declines_take_no_slot(
    client: TestClient, make_card: MakeCard, redis_client: redis.Redis
) -> None:
    """Only approvals count (design-notes/velocity-limits.md)."""
    card_id = make_card(5000)
    for i in range(6):
        declined = swipe(client, card_id, f"big{i}", 6000)
        assert declined["decline_reason"] == "insufficient_funds"
    assert slots(redis_client, card_id) == 0
    for i in range(5):
        assert swipe(client, card_id, f"r{i}")["decision"] == "approved"


def test_unknown_card_declines_take_no_slot(
    client: TestClient, redis_client: redis.Redis
) -> None:
    card_id = str(uuid4())
    reasons = {swipe(client, card_id, f"r{i}")["decline_reason"] for i in range(7)}
    assert reasons == {"card_not_found"}
    assert slots(redis_client, card_id) == 0


def test_a_postgres_failure_after_the_reservation_gives_the_slot_back(
    client: TestClient,
    make_card: MakeCard,
    redis_client: redis.Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redis counted the swipe, then the transaction failed before commit.

    The outbox write stands in for any failure inside the transaction (a
    dropped connection, a constraint, a crash in our code). The transaction
    rolls back, so the card isn't debited, and the slot must not stay taken.
    """
    card_id = make_card(1_000_000)

    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("database went away")

    monkeypatch.setattr(outbox, "append_event", broken)
    with pytest.raises(RuntimeError):
        client.post("/authorizations", json=body(card_id, "r0"))
    assert slots(redis_client, card_id) == 0
    assert balance(client, card_id) == 1_000_000

    # The network retries the same id once we're healthy: approved, counted once.
    monkeypatch.undo()
    assert swipe(client, card_id, "r0")["decision"] == "approved"
    for i in range(1, 5):
        assert swipe(client, card_id, f"r{i}")["decision"] == "approved"
    assert swipe(client, card_id, "r5")["decline_reason"] == "velocity_exceeded"


def test_redis_down_fails_open_and_logs_it(
    client: TestClient,
    make_card: MakeCard,
    make_limiter: MakeLimiter,
    json_logs: JsonLogs,
) -> None:
    """No Redis: decided on the balance alone, never over the balance."""
    app.dependency_overrides[get_velocity_limiter] = lambda: make_limiter(
        url="redis://127.0.0.1:1/0"
    )
    card_id = make_card(7000)
    decisions = [swipe(client, card_id, f"r{i}")["decision"] for i in range(8)]
    # Past the 5-per-window limit (fail open), but the balance still holds.
    assert decisions == ["approved"] * 7 + ["declined"]
    assert balance(client, card_id) == 0

    warnings = [
        line
        for line in json_logs()
        if line["msg"] == "velocity check skipped: redis unavailable"
    ]
    assert len(warnings) == 8
    assert all(w["level"] == "WARNING" and w["request_id"] for w in warnings)
    assert {w["network_request_id"] for w in warnings} == {f"r{i}" for i in range(8)}


def test_velocity_disabled_skips_redis(client: TestClient, make_card: MakeCard) -> None:
    """VELOCITY_ENABLED=false makes the dependency return None: no limits."""
    app.dependency_overrides[get_velocity_limiter] = lambda: None
    card_id = make_card(1_000_000)
    decisions = {swipe(client, card_id, f"r{i}")["decision"] for i in range(7)}
    assert decisions == {"approved"}
