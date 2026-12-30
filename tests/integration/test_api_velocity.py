"""Velocity limits through POST /authorizations, with real Postgres and Redis.

The `client` fixture normally uses limits no test reaches; this module
overrides client_limiter with the production defaults (5 approvals per 10
minutes, $500 per 24 hours) unless a test builds its own.
"""

import socket
import threading
import time
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
import redis
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError
from sqlmodel import Session

from authz.main import app
from authz.schemas import AuthorizationRequest
from authz.services import outbox
from authz.services.authorizations import authorize
from authz.services.holds import expire_holds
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


def test_partially_restored_redis_window_cannot_admit_a_sixth_swipe(
    client: TestClient, make_card: MakeCard, redis_client: redis.Redis
) -> None:
    card = make_card(100_000)
    for index in range(5):
        assert swipe(client, card, f"partial-{index}")["decision"] == "approved"
    times = f"velocity:{{{card}}}:times"
    amounts = f"velocity:{{{card}}}:amounts"
    redis_client.zrem(times, "partial-4")
    redis_client.hdel(amounts, "partial-4")
    assert slots(redis_client, card) == 4
    assert swipe(client, card, "partial-sixth")["decline_reason"] == "velocity_exceeded"
    assert slots(redis_client, card) == 5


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


def review_reasons(engine: Engine, card_id: str) -> dict[str, tuple[str, str | None]]:
    """network_request_id -> (decision, review_reason) for one card's authorizations."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT network_request_id, decision, review_reason "
                "FROM authorizations WHERE card_id = :card_id"
            ),
            {"card_id": card_id},
        ).all()
    return {rid: (decision, reason) for rid, decision, reason in rows}


def event_review_reasons(engine: Engine) -> dict[str, str | None]:
    """network_request_id -> review_reason in its decision event's payload."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT payload->>'network_request_id', payload->>'review_reason' "
                "FROM outbox_events WHERE event_type IN "
                "('authorization.approved', 'authorization.declined')"
            )
        ).all()
    return {rid: reason for rid, reason in rows}


def test_redis_down_approvals_are_flagged_for_review_and_declines_are_not(
    client: TestClient,
    make_card: MakeCard,
    make_limiter: MakeLimiter,
    engine: Engine,
) -> None:
    """The policy (design-notes/redis-failure-policy.md): fail open, flag for review.

    Enough swipes to open the circuit breaker (5 failures), so both kinds of
    skipped check are covered: Redis refused, and Redis not even asked.
    """
    limiter = make_limiter(url="redis://127.0.0.1:1/0")
    app.dependency_overrides[get_velocity_limiter] = lambda: limiter
    card_id = make_card(7000)
    decisions = [swipe(client, card_id, f"r{i}")["decision"] for i in range(8)]
    assert decisions == ["approved"] * 7 + ["declined"]
    assert limiter.breaker.state == "open"

    approved = {f"r{i}": ("approved", "velocity_unchecked") for i in range(7)}
    assert review_reasons(engine, card_id) == {**approved, "r7": ("declined", None)}
    # Consumers (fraud review) see it in the event too.
    events = event_review_reasons(engine)
    assert events == {**{f"r{i}": "velocity_unchecked" for i in range(7)}, "r7": None}


def test_a_flagged_swipe_replays_the_same_answer_once_redis_is_back(
    client: TestClient, make_card: MakeCard, make_limiter: MakeLimiter, engine: Engine
) -> None:
    """The repeat is answered from its row: it stays flagged, takes no slot."""
    app.dependency_overrides[get_velocity_limiter] = lambda: make_limiter(
        url="redis://127.0.0.1:1/0"
    )
    card_id = make_card(1_000_000)
    first = swipe(client, card_id, "r0")
    app.dependency_overrides[get_velocity_limiter] = lambda: make_limiter()
    assert swipe(client, card_id, "r0") == first
    assert review_reasons(engine, card_id) == {"r0": ("approved", "velocity_unchecked")}


def test_a_hung_redis_costs_five_timeouts_then_none(
    client: TestClient,
    make_card: MakeCard,
    make_limiter: MakeLimiter,
    engine: Engine,
) -> None:
    """Redis accepts the connection and never replies (paused, overloaded).

    The first swipes wait out the 50 ms timeout, then the breaker opens and
    the rest skip Redis: the server sees exactly 5 connections (redis-py
    drops a connection after a timeout, so each timed-out call opened one).
    """
    server = socket.create_server(("127.0.0.1", 0))
    held: list[socket.socket] = []

    def accept() -> None:
        while True:
            try:
                held.append(server.accept()[0])
            except OSError:
                return

    threading.Thread(target=accept, daemon=True).start()
    port = server.getsockname()[1]
    limiter = make_limiter(url=f"redis://127.0.0.1:{port}/0")
    app.dependency_overrides[get_velocity_limiter] = lambda: limiter
    try:
        card_id = make_card(1_000_000)
        decisions = {swipe(client, card_id, f"r{i}")["decision"] for i in range(20)}
        connections = len(held)
    finally:
        server.close()
        for conn in held:
            conn.close()
    assert decisions == {"approved"}
    assert limiter.breaker.state == "open"
    assert connections == 5
    reasons = {reason for _, reason in review_reasons(engine, card_id).values()}
    assert reasons == {"velocity_unchecked"}


def test_approvals_with_a_healthy_redis_are_not_flagged(
    client: TestClient, make_card: MakeCard, engine: Engine
) -> None:
    card_id = make_card(1_000_000)
    swipe(client, card_id, "r0")
    for i in range(1, 6):
        swipe(client, card_id, f"r{i}")  # r5 is velocity_exceeded
    assert {reason for _, reason in review_reasons(engine, card_id).values()} == {None}


def test_velocity_disabled_skips_redis(client: TestClient, make_card: MakeCard) -> None:
    """VELOCITY_ENABLED=false makes the dependency return None: no limits."""
    app.dependency_overrides[get_velocity_limiter] = lambda: None
    card_id = make_card(1_000_000)
    decisions = {swipe(client, card_id, f"r{i}")["decision"] for i in range(7)}
    assert decisions == {"approved"}


def test_conflicting_reservation_cannot_approve_a_larger_amount(
    client: TestClient,
    make_card: MakeCard,
    client_limiter: VelocityLimiter,
    redis_client: redis.Redis,
) -> None:
    card = make_card(100_000)
    client_limiter.reserve(UUID(card), "shared", 1)
    response = client.post("/authorizations", json=body(card, "shared", 50_001))
    assert response.status_code == 409
    assert balance(client, card) == 100_000
    assert swipe(client, card, "shared", 1)["decision"] == "approved"
    assert redis_client.hget(f"velocity:{{{card}}}:amounts", "shared") == b"1"
    assert (
        swipe(client, card, "another", 50_000)["decline_reason"] == "velocity_exceeded"
    )


def test_lost_commit_reply_keeps_the_approved_slot(
    client: TestClient,
    make_card: MakeCard,
    client_limiter: VelocityLimiter,
    redis_client: redis.Redis,
    engine: Engine,
) -> None:
    class LostReply(Session):
        def commit(self) -> None:
            super().commit()
            raise OperationalError("COMMIT", {}, OSError("lost reply"))

    card = make_card(100_000)
    request = AuthorizationRequest.model_validate(body(card, "lost", 50_000))
    with (
        LostReply(engine) as session,
        pytest.raises(OperationalError, match="lost reply"),
    ):
        authorize(session, request, limiter=client_limiter)
    assert slots(redis_client, card) == 1
    assert swipe(client, card, "lost", 50_000)["decision"] == "approved"
    assert balance(client, card) == 50_000
    assert swipe(client, card, "next", 1)["decline_reason"] == "velocity_exceeded"


def test_flush_between_reservation_and_commit_restores_daily_amount(
    client: TestClient,
    make_card: MakeCard,
    client_limiter: VelocityLimiter,
    redis_client: redis.Redis,
    engine: Engine,
) -> None:
    class FlushBeforeCommit(Session):
        def commit(self) -> None:
            redis_client.flushdb()
            super().commit()

    card = make_card(100_000)
    request = AuthorizationRequest.model_validate(body(card, "before", 49_999))
    with FlushBeforeCommit(engine) as session:
        assert (
            authorize(session, request, limiter=client_limiter).decision == "approved"
        )
    assert slots(redis_client, card) == 0
    assert swipe(client, card, "over", 2)["decline_reason"] == "velocity_exceeded"
    assert redis_client.hget(f"velocity:{{{card}}}:amounts", "before") == b"49999"
    assert swipe(client, card, "fits", 1)["decision"] == "approved"


def test_confirmed_commit_rollback_releases_the_slot(
    client: TestClient,
    make_card: MakeCard,
    client_limiter: VelocityLimiter,
    redis_client: redis.Redis,
    engine: Engine,
) -> None:
    class RefusedCommit(Session):
        def commit(self) -> None:
            self.rollback()
            raise OperationalError("COMMIT", {}, OSError("refused commit"))

    card = make_card(100_000)
    request = AuthorizationRequest.model_validate(body(card, "refused", 50_000))
    with (
        RefusedCommit(engine) as session,
        pytest.raises(OperationalError, match="refused commit"),
    ):
        authorize(session, request, limiter=client_limiter)
    assert slots(redis_client, card) == 0
    assert balance(client, card) == 100_000
    assert swipe(client, card, "next", 50_000)["decision"] == "approved"


def test_rebuild_preserves_admission_time_and_counts_stand_in(
    client: TestClient,
    make_card: MakeCard,
    redis_client: redis.Redis,
) -> None:
    card = make_card(100_000)
    assert swipe(client, card, "normal", 40_000)["decision"] == "approved"
    times = f"velocity:{{{card}}}:times"
    admitted = redis_client.zscore(times, "normal")
    assert admitted is not None
    response = client.post(
        "/advices",
        json={
            "advice_id": "stand-in",
            "decision": "approved",
            "reason": "issuer_timeout",
            "authorization": body(card, "network", 1000),
        },
    )
    assert response.json()["outcome"] == "created"
    redis_client.flushdb()
    assert swipe(client, card, "remaining", 9_000)["decision"] == "approved"
    assert redis_client.zscore(times, "normal") == admitted
    assert redis_client.zscore(times, "network") is not None
    assert swipe(client, card, "over", 1)["decline_reason"] == "velocity_exceeded"


def test_commit_and_reconciliation_both_unavailable_keep_slot(
    make_card: MakeCard,
    client_limiter: VelocityLimiter,
    redis_client: redis.Redis,
    engine: Engine,
) -> None:
    class Disconnected(Session):
        def commit(self) -> None:
            super().commit()
            raise OperationalError("COMMIT", {}, OSError("lost reply"))

        def rollback(self) -> None:
            raise OperationalError("ROLLBACK", {}, OSError("disconnected"))

    card = make_card(100_000)
    request = AuthorizationRequest.model_validate(body(card, "unknown", 50_000))
    with (
        Disconnected(engine) as session,
        pytest.raises(OperationalError, match="lost reply"),
    ):
        authorize(session, request, limiter=client_limiter)
    assert slots(redis_client, card) == 1


def approve_advice(
    client: TestClient, card: str, rid: str, amount: int
) -> dict[str, Any]:
    response = client.post(
        "/advices",
        json={
            "advice_id": f"advice-{rid}",
            "decision": "approved",
            "reason": "issuer_timeout",
            "authorization": body(card, rid, amount),
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_matching_advice_and_retries_use_one_slot_in_a_warm_window(
    client: TestClient,
    make_card: MakeCard,
    redis_client: redis.Redis,
) -> None:
    card = make_card(100_000)
    swipe(client, card, "issuer", 10_000)
    assert approve_advice(client, card, "issuer", 10_000)["outcome"] == "matched"
    advice = approve_advice(client, card, "network", 30_000)
    assert advice["outcome"] == "created"
    assert approve_advice(client, card, "network", 30_000) == advice
    assert (
        swipe(client, card, "network", 30_000)["authorization_id"]
        == advice["authorization_id"]
    )
    assert swipe(client, card, "over", 10_001)["decline_reason"] == "velocity_exceeded"
    assert swipe(client, card, "fits", 10_000)["decision"] == "approved"
    assert slots(redis_client, card) == 3


def test_override_counts_from_advice_time_and_survives_late_release(
    client: TestClient,
    make_card: MakeCard,
    redis_client: redis.Redis,
    client_limiter: VelocityLimiter,
    engine: Engine,
) -> None:
    card = make_card(100_000)
    assert swipe(client, card, "first", 40_000)["decision"] == "approved"
    assert (
        swipe(client, card, "override", 20_000)["decline_reason"] == "velocity_exceeded"
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE authorizations SET created_at = now() - interval '2 days' WHERE network_request_id = 'override'"
            )
        )
    # Model an abandoned reservation that predates the binding advice.
    times = f"velocity:{{{card}}}:times"
    stale = int(time.time() * 1000) - 3_600_000
    redis_client.zadd(times, {"override": stale})
    redis_client.hset(f"velocity:{{{card}}}:amounts", "override", 20_000)
    advice = approve_advice(client, card, "override", 20_000)
    assert advice["outcome"] == "approved_override"
    assert swipe(client, card, "blocked", 1)["decline_reason"] == "velocity_exceeded"
    restored = redis_client.zscore(times, "override")
    assert restored is not None and restored > stale
    client_limiter.release(UUID(card), "override", revision=0)
    assert slots(redis_client, card) == 2
    redis_client.flushdb()
    assert (
        swipe(client, card, "still-blocked", 1)["decline_reason"] == "velocity_exceeded"
    )
    assert balance(client, card) == 40_000


@pytest.mark.parametrize("settlement", ["reversal", "expiry"])
def test_released_money_does_not_restore_velocity_capacity(
    client: TestClient,
    make_card: MakeCard,
    redis_client: redis.Redis,
    engine: Engine,
    settlement: str,
) -> None:
    card = make_card(100_000)
    approval = approve_advice(client, card, "network", 50_000)
    if settlement == "reversal":
        response = client.post(
            "/reversals",
            json={
                "authorization_id": approval["authorization_id"],
                "network_reversal_id": "rev",
            },
        )
        assert response.status_code == 200
    else:
        with Session(engine) as session:
            assert expire_holds(session, older_than_seconds=0) == 1
    assert balance(client, card) == 100_000
    assert swipe(client, card, "after", 1)["decline_reason"] == "velocity_exceeded"
    redis_client.flushdb()
    assert (
        swipe(client, card, "after-flush", 1)["decline_reason"] == "velocity_exceeded"
    )
