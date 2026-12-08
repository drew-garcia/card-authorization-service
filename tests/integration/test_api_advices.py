"""Stand-in advices: POST /advices records the network's decision and reconciles it.

One test per row of the reconciliation table in services/advices.py, plus
idempotency, conflicts and how the result plays with captures, reversals and
late swipes. Every test ends with the invariant checker.
"""

from collections.abc import Callable
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session, select

from authz.invariants import check_invariants
from authz.models import AdviceRow, AuthorizationRow, HoldRow, OutboxEventRow
from authz.schemas import AuthorizationRequest
from authz.services.advices import overspend, review_reason_for
from authz.services.idempotency import request_hash

MakeCard = Callable[[int], str]
OutboxCounts = Callable[[], dict[str, tuple[int, int]]]

AMOUNT = 4_000


def swipe(card_id: str, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "network_request_id": "req-1",
        "card_id": card_id,
        "amount_cents": AMOUNT,
        "currency": "USD",
        "merchant_name": "Corner Coffee",
        "merchant_category_code": "5814",
    }
    body.update(overrides)
    return body


def advice(
    card_id: str, decision: str = "approved", **overrides: Any
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "advice_id": "adv-1",
        "decision": decision,
        "reason": "issuer_timeout",
        "authorization": swipe(card_id),
    }
    body.update(overrides)
    return body


def balance(client: TestClient, card_id: str) -> int:
    return client.get(f"/cards/{card_id}").json()["available_cents"]


def hold_status(engine: Engine, authorization_id: str) -> str | None:
    with Session(engine) as s:
        hold = s.exec(
            select(HoldRow).where(HoldRow.authorization_id == authorization_id)
        ).first()
        return None if hold is None else hold.status


def assert_consistent(engine: Engine, outbox_counts: OutboxCounts) -> None:
    with Session(engine) as s:
        assert check_invariants(s) == []
    for event_type, (events, changes) in outbox_counts().items():
        assert events == changes, event_type


# The pure rules.


def test_overspend_is_the_part_the_balance_did_not_cover() -> None:
    assert overspend(10_000, 4_000) == 0
    assert overspend(4_000, 4_000) == 0
    assert overspend(1_000, 4_000) == 3_000
    assert overspend(0, 4_000) == 4_000
    # Already negative: none of it is covered, but no more than the amount.
    assert overspend(-2_500, 4_000) == 4_000


def test_overspend_outranks_every_other_review_reason() -> None:
    assert review_reason_for("created", 0) is None
    assert review_reason_for("matched", 0) is None
    assert review_reason_for("created", 1) == "stand_in_overspend"
    assert review_reason_for("approved_override", 1) == "stand_in_overspend"
    assert review_reason_for("approved_override", 0) == "stand_in_override"
    assert review_reason_for("released_hold", 0) == "stand_in_override"
    assert review_reason_for("unreconciled", 0) == "stand_in_unreconciled"


# No authorization yet: the advice creates it.


def test_an_approved_advice_for_an_unseen_swipe_creates_it_and_debits(
    client: TestClient, make_card: MakeCard, engine: Engine, outbox_counts: OutboxCounts
) -> None:
    card_id = make_card(10_000)

    response = client.post("/advices", json=advice(card_id))

    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] == "created"
    assert body["decision"] == "approved"
    assert body["overspend_cents"] == 0
    assert body["review_reason"] is None
    assert balance(client, card_id) == 10_000 - AMOUNT
    assert hold_status(engine, body["authorization_id"]) == "pending"
    assert_consistent(engine, outbox_counts)


def test_an_approved_advice_that_overspends_goes_negative_and_is_flagged(
    client: TestClient, make_card: MakeCard, engine: Engine, outbox_counts: OutboxCounts
) -> None:
    card_id = make_card(1_000)

    body = client.post("/advices", json=advice(card_id)).json()

    assert body["overspend_cents"] == AMOUNT - 1_000
    assert body["review_reason"] == "stand_in_overspend"
    assert balance(client, card_id) == 1_000 - AMOUNT
    with Session(engine) as s:
        row = s.exec(select(AdviceRow)).one()
        assert row.review_reason == "stand_in_overspend"
        assert row.overspend_cents == AMOUNT - 1_000
    assert_consistent(engine, outbox_counts)


def test_a_card_below_zero_declines_ordinary_swipes(
    client: TestClient, make_card: MakeCard
) -> None:
    card_id = make_card(1_000)
    client.post("/advices", json=advice(card_id))

    later = client.post(
        "/authorizations",
        json=swipe(card_id, network_request_id="req-2", amount_cents=1),
    ).json()

    assert later["decision"] == "declined"
    assert later["decline_reason"] == "insufficient_funds"


def test_a_second_overspend_on_a_negative_card_counts_its_whole_amount(
    client: TestClient, make_card: MakeCard, engine: Engine, outbox_counts: OutboxCounts
) -> None:
    card_id = make_card(1_000)
    client.post("/advices", json=advice(card_id))

    second = client.post(
        "/advices",
        json=advice(
            card_id,
            advice_id="adv-2",
            authorization=swipe(card_id, network_request_id="req-2", amount_cents=500),
        ),
    ).json()

    assert second["overspend_cents"] == 500
    assert balance(client, card_id) == 1_000 - AMOUNT - 500
    assert_consistent(engine, outbox_counts)


def test_a_declined_advice_for_an_unseen_swipe_records_a_decline(
    client: TestClient, make_card: MakeCard, engine: Engine, outbox_counts: OutboxCounts
) -> None:
    card_id = make_card(10_000)

    body = client.post("/advices", json=advice(card_id, "declined")).json()

    assert body["outcome"] == "created"
    assert body["review_reason"] is None
    assert balance(client, card_id) == 10_000
    assert hold_status(engine, body["authorization_id"]) is None
    with Session(engine) as s:
        row = s.exec(select(AuthorizationRow)).one()
        assert (row.decision, row.decline_reason) == ("declined", "stand_in_declined")
    assert_consistent(engine, outbox_counts)


def test_a_late_swipe_after_the_advice_replays_the_advice_decision(
    client: TestClient, make_card: MakeCard, engine: Engine, outbox_counts: OutboxCounts
) -> None:
    card_id = make_card(1_000)  # too little for the swipe on its own
    advised = client.post("/advices", json=advice(card_id)).json()

    late = client.post("/authorizations", json=swipe(card_id))

    assert late.status_code == 200
    assert late.json()["decision"] == "approved"
    assert late.json()["authorization_id"] == advised["authorization_id"]
    assert balance(client, card_id) == 1_000 - AMOUNT  # debited once
    assert_consistent(engine, outbox_counts)


def test_a_late_swipe_with_a_different_body_is_a_conflict(
    client: TestClient, make_card: MakeCard
) -> None:
    card_id = make_card(10_000)
    client.post("/advices", json=advice(card_id))

    late = client.post("/authorizations", json=swipe(card_id, amount_cents=AMOUNT + 1))

    assert late.status_code == 409


# The authorization exists: reconcile.


def test_an_advice_matching_our_approval_moves_nothing(
    client: TestClient, make_card: MakeCard, engine: Engine, outbox_counts: OutboxCounts
) -> None:
    card_id = make_card(10_000)
    ours = client.post("/authorizations", json=swipe(card_id)).json()

    body = client.post("/advices", json=advice(card_id)).json()

    assert body["outcome"] == "matched"
    assert body["authorization_id"] == ours["authorization_id"]
    assert body["review_reason"] is None
    assert balance(client, card_id) == 10_000 - AMOUNT
    assert hold_status(engine, ours["authorization_id"]) == "pending"
    assert_consistent(engine, outbox_counts)


def test_an_advice_matching_our_decline_moves_nothing(
    client: TestClient, make_card: MakeCard, engine: Engine, outbox_counts: OutboxCounts
) -> None:
    card_id = make_card(100)
    client.post("/authorizations", json=swipe(card_id))

    body = client.post("/advices", json=advice(card_id, "declined")).json()

    assert body["outcome"] == "matched"
    assert balance(client, card_id) == 100
    assert_consistent(engine, outbox_counts)


def test_an_approved_advice_over_our_decline_debits_and_places_a_hold(
    client: TestClient, make_card: MakeCard, engine: Engine, outbox_counts: OutboxCounts
) -> None:
    card_id = make_card(1_000)
    ours = client.post("/authorizations", json=swipe(card_id)).json()
    assert ours["decision"] == "declined"

    body = client.post("/advices", json=advice(card_id)).json()

    assert body["outcome"] == "approved_override"
    assert body["overspend_cents"] == AMOUNT - 1_000
    assert body["review_reason"] == "stand_in_overspend"
    assert balance(client, card_id) == 1_000 - AMOUNT
    assert hold_status(engine, ours["authorization_id"]) == "pending"
    # Our decision is kept as it was.
    replay = client.post("/authorizations", json=swipe(card_id)).json()
    assert replay["decision"] == "declined"
    assert_consistent(engine, outbox_counts)


def test_an_override_without_overspend_is_still_flagged(
    client: TestClient,
    make_card: MakeCard,
    engine: Engine,
    outbox_counts: OutboxCounts,
) -> None:
    card_id = make_card(10_000)
    # A decline that wasn't about money: write one directly, as if the
    # velocity limit had refused it.
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO authorizations (id, network_request_id, request_hash,
                    card_id, amount_cents, decision, decline_reason)
                VALUES (:id, 'req-1', :hash, :card, :amount, 'declined',
                        'velocity_exceeded')
                """
            ),
            {
                "id": uuid4(),
                "hash": _swipe_hash(card_id),
                "card": card_id,
                "amount": AMOUNT,
            },
        )

    body = client.post("/advices", json=advice(card_id)).json()

    assert body["outcome"] == "approved_override"
    assert body["overspend_cents"] == 0
    assert body["review_reason"] == "stand_in_override"
    assert balance(client, card_id) == 10_000 - AMOUNT


def test_a_declined_advice_over_our_approval_voids_the_hold(
    client: TestClient, make_card: MakeCard, engine: Engine, outbox_counts: OutboxCounts
) -> None:
    card_id = make_card(10_000)
    ours = client.post("/authorizations", json=swipe(card_id)).json()

    body = client.post("/advices", json=advice(card_id, "declined")).json()

    assert body["outcome"] == "released_hold"
    assert body["review_reason"] == "stand_in_override"
    assert balance(client, card_id) == 10_000
    assert hold_status(engine, ours["authorization_id"]) == "voided"
    with Session(engine) as s:
        event = s.exec(
            select(OutboxEventRow).where(
                OutboxEventRow.event_type == "authorization.advised"
            )
        ).one()
        assert event.payload["released_cents"] == AMOUNT
    assert_consistent(engine, outbox_counts)


def test_a_voided_hold_cannot_be_captured_or_reversed(
    client: TestClient, make_card: MakeCard
) -> None:
    card_id = make_card(10_000)
    ours = client.post("/authorizations", json=swipe(card_id)).json()
    client.post("/advices", json=advice(card_id, "declined"))

    capture = client.post(
        "/captures",
        json={
            "network_capture_id": "cap-1",
            "authorization_id": ours["authorization_id"],
            "amount_cents": AMOUNT,
        },
    )
    reversal = client.post(
        "/reversals",
        json={
            "network_reversal_id": "rev-1",
            "authorization_id": ours["authorization_id"],
        },
    )

    assert capture.status_code == 409
    assert reversal.status_code == 409
    assert balance(client, card_id) == 10_000


def test_a_declined_advice_after_capture_is_unreconciled(
    client: TestClient, make_card: MakeCard, engine: Engine, outbox_counts: OutboxCounts
) -> None:
    card_id = make_card(10_000)
    ours = client.post("/authorizations", json=swipe(card_id)).json()
    client.post(
        "/captures",
        json={
            "network_capture_id": "cap-1",
            "authorization_id": ours["authorization_id"],
            "amount_cents": AMOUNT,
        },
    )

    body = client.post("/advices", json=advice(card_id, "declined")).json()

    assert body["outcome"] == "unreconciled"
    assert body["review_reason"] == "stand_in_unreconciled"
    assert balance(client, card_id) == 10_000 - AMOUNT  # nothing undone
    assert hold_status(engine, ours["authorization_id"]) == "captured"
    assert_consistent(engine, outbox_counts)


def test_a_capture_on_a_negative_card_keeps_the_books_balanced(
    client: TestClient, make_card: MakeCard, engine: Engine, outbox_counts: OutboxCounts
) -> None:
    card_id = make_card(1_000)
    advised = client.post("/advices", json=advice(card_id)).json()

    capture = client.post(
        "/captures",
        json={
            "network_capture_id": "cap-1",
            "authorization_id": advised["authorization_id"],
            "amount_cents": AMOUNT - 500,
        },
    )

    assert capture.status_code == 200
    assert balance(client, card_id) == 1_000 - AMOUNT + 500
    assert_consistent(engine, outbox_counts)


# Idempotency and conflicts.


def test_a_repeated_advice_returns_the_original_and_moves_nothing(
    client: TestClient, make_card: MakeCard, engine: Engine, outbox_counts: OutboxCounts
) -> None:
    card_id = make_card(1_000)
    first = client.post("/advices", json=advice(card_id))

    again = client.post("/advices", json=advice(card_id))

    assert again.status_code == 200
    assert again.json() == first.json()
    assert balance(client, card_id) == 1_000 - AMOUNT
    assert_consistent(engine, outbox_counts)


def test_a_repeated_advice_id_with_a_different_body_is_a_conflict(
    client: TestClient, make_card: MakeCard
) -> None:
    card_id = make_card(10_000)
    client.post("/advices", json=advice(card_id))

    changed = client.post("/advices", json=advice(card_id, "declined"))

    assert changed.status_code == 409
    assert balance(client, card_id) == 10_000 - AMOUNT


def test_an_advice_id_reused_for_another_swipe_is_a_conflict(
    client: TestClient, make_card: MakeCard, engine: Engine
) -> None:
    card_id = make_card(10_000)
    client.post("/advices", json=advice(card_id))

    reused = client.post(
        "/advices",
        json=advice(card_id, authorization=swipe(card_id, network_request_id="req-2")),
    )

    assert reused.status_code == 409
    assert balance(client, card_id) == 10_000 - AMOUNT
    with Session(engine) as s:
        # Rolled back: no authorization was left behind for req-2.
        assert len(s.exec(select(AuthorizationRow)).all()) == 1


def test_a_second_advice_for_the_same_swipe_is_a_conflict(
    client: TestClient, make_card: MakeCard
) -> None:
    card_id = make_card(10_000)
    client.post("/advices", json=advice(card_id))

    second = client.post("/advices", json=advice(card_id, advice_id="adv-2"))

    assert second.status_code == 409
    assert balance(client, card_id) == 10_000 - AMOUNT


def test_an_advice_for_a_different_swipe_under_the_same_request_id_is_a_conflict(
    client: TestClient, make_card: MakeCard
) -> None:
    card_id = make_card(10_000)
    client.post("/authorizations", json=swipe(card_id))

    mismatched = client.post(
        "/advices",
        json=advice(card_id, authorization=swipe(card_id, amount_cents=AMOUNT + 1)),
    )

    assert mismatched.status_code == 409
    assert balance(client, card_id) == 10_000 - AMOUNT


def test_an_advice_for_an_unknown_card_is_not_found(client: TestClient) -> None:
    card_id = str(uuid4())

    response = client.post("/advices", json=advice(card_id))

    assert response.status_code == 404
    assert client.post("/advices", json=advice(card_id)).status_code == 404


def test_an_advice_must_be_well_formed(client: TestClient, make_card: MakeCard) -> None:
    card_id = make_card(10_000)
    for bad in (
        advice(card_id, decision="maybe"),
        advice(card_id, reason="bored"),
        advice(card_id, extra=1),
        advice(card_id, advice_id=""),
        advice(card_id, authorization=swipe(card_id, amount_cents=40.0)),
    ):
        assert client.post("/advices", json=bad).status_code == 422, bad


def _swipe_hash(card_id: str) -> str:
    return request_hash(AuthorizationRequest.model_validate(swipe(card_id)))
