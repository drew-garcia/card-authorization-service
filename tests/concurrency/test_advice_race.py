"""Stand-in advices racing the swipes, captures and repeats they're about.

Through a multi-worker server, so every request has its own process and
database connection. Lock order (services/advices.py) is what keeps these
free of deadlocks: a deadlock shows up here as a 500.
"""

import asyncio
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from simulator.client import api_headers
from sqlalchemy import Engine, func
from sqlmodel import Session, select

from authz.invariants import check_invariants
from authz.models import AdviceRow, AuthorizationRow

MakeCard = Callable[[int], str]
OutboxCounts = Callable[[], dict[str, tuple[int, int]]]

AMOUNT = 1_000
ROUNDS = 30


def _swipe(card_id: str, n: int) -> dict[str, Any]:
    return {
        "network_request_id": f"race-{n}",
        "card_id": card_id,
        "amount_cents": AMOUNT,
        "currency": "USD",
        "merchant_name": "Corner Coffee",
        "merchant_category_code": "5814",
    }


def _advice(card_id: str, n: int, decision: str, advice_id: str = "") -> dict[str, Any]:
    return {
        "advice_id": advice_id or f"adv-{n}",
        "decision": decision,
        "reason": "issuer_timeout",
        "authorization": _swipe(card_id, n),
    }


async def _gather(
    base_url: str, requests: list[tuple[str, dict[str, Any]]]
) -> list[httpx.Response]:
    async with httpx.AsyncClient(
        headers=api_headers(), base_url=base_url, timeout=30
    ) as client:
        return await asyncio.gather(
            *(client.post(path, json=body) for path, body in requests)
        )


def _balance(base_url: str, card_id: str) -> int:
    return httpx.get(f"{base_url}/cards/{card_id}", headers=api_headers()).json()[
        "available_cents"
    ]


def _assert_consistent(engine: Engine, outbox_counts: OutboxCounts) -> None:
    with Session(engine) as s:
        assert check_invariants(s) == []
    for event_type, (events, changes) in outbox_counts().items():
        assert events == changes, event_type


# A card with plenty of money, and one that can only cover a few swipes, so
# both our approvals and our declines get overridden.
@pytest.mark.parametrize("balance", [ROUNDS * AMOUNT * 2, 3 * AMOUNT])
@pytest.mark.parametrize("decision", ["approved", "declined"])
def test_an_advice_racing_its_swipe_ends_with_the_network_decision(
    live_server: str,
    make_card: MakeCard,
    engine: Engine,
    outbox_counts: OutboxCounts,
    balance: int,
    decision: str,
) -> None:
    card_id = make_card(balance)
    requests: list[tuple[str, dict[str, Any]]] = []
    for n in range(ROUNDS):
        # Alternate who is sent first, so each side gets a head start.
        pair = [
            ("/authorizations", _swipe(card_id, n)),
            ("/advices", _advice(card_id, n, decision)),
        ]
        requests.extend(pair if n % 2 else pair[::-1])

    responses = asyncio.run(_gather(live_server, requests))

    assert [r.status_code for r in responses] == [200] * len(requests)
    with Session(engine) as s:
        assert (
            s.exec(select(func.count()).select_from(AuthorizationRow)).one() == ROUNDS
        )
        assert s.exec(select(func.count()).select_from(AdviceRow)).one() == ROUNDS
    # The network has the last word on every swipe, whoever came first.
    spent = ROUNDS * AMOUNT if decision == "approved" else 0
    assert _balance(live_server, card_id) == balance - spent
    _assert_consistent(engine, outbox_counts)


def test_concurrent_identical_advices_record_one(
    live_server: str, make_card: MakeCard, engine: Engine, outbox_counts: OutboxCounts
) -> None:
    card_id = make_card(500)  # overspends
    body = _advice(card_id, 0, "approved")

    responses = asyncio.run(_gather(live_server, [("/advices", body)] * 40))

    assert [r.status_code for r in responses] == [200] * 40
    assert all(r.json() == responses[0].json() for r in responses)
    assert responses[0].json()["overspend_cents"] == AMOUNT - 500
    assert _balance(live_server, card_id) == 500 - AMOUNT
    _assert_consistent(engine, outbox_counts)


def test_competing_advices_for_one_swipe_one_wins(
    live_server: str, make_card: MakeCard, engine: Engine, outbox_counts: OutboxCounts
) -> None:
    card_id = make_card(10 * AMOUNT)
    bodies = [
        _advice(card_id, 0, "approved" if i % 2 else "declined", advice_id=f"adv-{i}")
        for i in range(20)
    ]

    responses = asyncio.run(_gather(live_server, [("/advices", b) for b in bodies]))

    codes = sorted(r.status_code for r in responses)
    assert codes == [200] + [409] * 19
    [winner] = [r.json() for r in responses if r.status_code == 200]
    spent = AMOUNT if winner["decision"] == "approved" else 0
    assert _balance(live_server, card_id) == 10 * AMOUNT - spent
    _assert_consistent(engine, outbox_counts)


@pytest.mark.parametrize("settlement", ["/captures", "/reversals"])
def test_a_declined_advice_racing_a_settlement_never_double_releases(
    live_server: str,
    make_card: MakeCard,
    engine: Engine,
    outbox_counts: OutboxCounts,
    settlement: str,
) -> None:
    balance = ROUNDS * AMOUNT
    card_id = make_card(balance)
    authorization_ids = [
        httpx.post(
            f"{live_server}/authorizations",
            headers=api_headers(),
            json=_swipe(card_id, n),
        ).json()["authorization_id"]
        for n in range(ROUNDS)
    ]
    requests: list[tuple[str, dict[str, Any]]] = []
    for n, authorization_id in enumerate(authorization_ids):
        if settlement == "/captures":
            settle = {
                "network_capture_id": f"cap-{n}",
                "authorization_id": authorization_id,
                "amount_cents": AMOUNT,
            }
        else:
            settle = {
                "network_reversal_id": f"rev-{n}",
                "authorization_id": authorization_id,
            }
        pair = [(settlement, settle), ("/advices", _advice(card_id, n, "declined"))]
        requests.extend(pair if n % 2 else pair[::-1])

    responses = asyncio.run(_gather(live_server, requests))

    settled = 0
    for n in range(ROUNDS):
        first, second = responses[2 * n], responses[2 * n + 1]
        # The order each pair was sent in, as built above.
        settle_response, advice_response = (first, second) if n % 2 else (second, first)
        outcome = advice_response.json()["outcome"]
        assert advice_response.status_code == 200
        if outcome == "released_hold":
            assert settle_response.status_code == 409  # the hold was voided first
        else:
            assert outcome == "unreconciled"
            assert settle_response.status_code == 200
            settled += 1
    # Only captures keep money; a reversal or a void gives it all back.
    kept = settled * AMOUNT if settlement == "/captures" else 0
    assert _balance(live_server, card_id) == balance - kept
    _assert_consistent(engine, outbox_counts)


@pytest.mark.parametrize("decision", ["declined", "approved"])
def test_concurrent_identical_advices_on_our_decline_record_one(
    live_server: str,
    make_card: MakeCard,
    engine: Engine,
    outbox_counts: OutboxCounts,
    decision: str,
) -> None:
    """A decline has no hold, so no row lock serializes these duplicates.

    Regression: one of them saw the other's advice commit between its two
    lookups and was refused with 409 "already has an advice", found by the
    simulator's stand-in run.
    """
    card_id = make_card(500)
    ours = httpx.post(
        f"{live_server}/authorizations", headers=api_headers(), json=_swipe(card_id, 0)
    ).json()
    assert ours["decision"] == "declined"
    body = _advice(card_id, 0, decision)

    # Several waves: the first races to record it, the rest replay it.
    answers: list[dict[str, Any]] = []
    for _ in range(5):
        responses = asyncio.run(_gather(live_server, [("/advices", body)] * 40))
        assert [r.status_code for r in responses] == [200] * 40
        answers.extend(r.json() for r in responses)
    assert all(a == answers[0] for a in answers)
    expected = "matched" if decision == "declined" else "approved_override"
    assert answers[0]["outcome"] == expected
    spent = AMOUNT if decision == "approved" else 0
    assert _balance(live_server, card_id) == 500 - spent
    _assert_consistent(engine, outbox_counts)
