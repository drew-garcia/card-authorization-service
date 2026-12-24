"""Simultaneous swipes against the velocity limits, through a 4-worker server.

The server runs with the production limits (5 approvals per card per 10
minutes, $500 per card per 24 hours), so four processes race on one card's
Redis window. Each test repeats 20 times (pytest-repeat's marker wins over
CI's --count 10): a race can pass by luck once, not twenty times in a row.
"""

import asyncio
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

import httpx
import pytest
import redis
from simulator.client import api_headers

MakeCard = Callable[[int], str]
StartServer = Callable[..., AbstractContextManager[tuple[str, Path]]]

SWIPES = 20
RUNS = 20
HIGH_BALANCE_CENTS = 10_000_000  # $100,000: the balance never decides


@pytest.fixture(scope="module")
def velocity_server(
    start_server: StartServer, server_env_default_limits: dict[str, str]
) -> Iterator[str]:
    """A server of this module's own, with the real velocity limits."""
    with start_server(workers=4, env=server_env_default_limits) as (base_url, _log):
        yield base_url


def _body(card_id: str, request_id: str, amount_cents: int) -> dict[str, Any]:
    return {
        "network_request_id": request_id,
        "card_id": card_id,
        "amount_cents": amount_cents,
        "currency": "USD",
        "merchant_name": "Corner Coffee",
        "merchant_category_code": "5814",
    }


async def _post_all(
    base_url: str, bodies: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Send every body at once (asyncio.gather starts them all before awaiting)."""
    async with httpx.AsyncClient(
        headers=api_headers(), base_url=base_url, timeout=30
    ) as client:
        responses = await asyncio.gather(
            *(client.post("/authorizations", json=body) for body in bodies)
        )
    assert [r.status_code for r in responses] == [200] * len(bodies)
    return [r.json() for r in responses]


def _outcomes(answers: list[dict[str, Any]]) -> Counter[str]:
    return Counter(a["decline_reason"] or a["decision"] for a in answers)


def _balance(base_url: str, card_id: str) -> int:
    return httpx.get(f"{base_url}/cards/{card_id}", headers=api_headers()).json()[
        "available_cents"
    ]


def _slots(redis_client: redis.Redis, card_id: str) -> int:
    return redis_client.zcard(f"velocity:{{{card_id}}}:times")


@pytest.mark.repeat(RUNS)
def test_twenty_simultaneous_swipes_give_exactly_five_approvals(
    velocity_server: str, make_card: MakeCard, redis_client: redis.Redis
) -> None:
    card_id = make_card(HIGH_BALANCE_CENTS)
    bodies = [_body(card_id, f"race-{i}", 1000) for i in range(SWIPES)]
    answers = asyncio.run(_post_all(velocity_server, bodies))
    assert _outcomes(answers) == {"approved": 5, "velocity_exceeded": 15}
    # The money and the window agree with the answers.
    assert _balance(velocity_server, card_id) == HIGH_BALANCE_CENTS - 5 * 1000
    assert _slots(redis_client, card_id) == 5


@pytest.mark.repeat(RUNS)
def test_twenty_simultaneous_swipes_stop_at_the_daily_amount(
    velocity_server: str, make_card: MakeCard
) -> None:
    """$150 each: three fit in $500 (and in the count of 5), a fourth doesn't."""
    card_id = make_card(HIGH_BALANCE_CENTS)
    bodies = [_body(card_id, f"race-{i}", 150_00) for i in range(SWIPES)]
    answers = asyncio.run(_post_all(velocity_server, bodies))
    assert _outcomes(answers) == {"approved": 3, "velocity_exceeded": 17}
    assert _balance(velocity_server, card_id) == HIGH_BALANCE_CENTS - 3 * 150_00


@pytest.mark.repeat(RUNS)
def test_simultaneous_repeats_of_one_swipe_take_one_slot(
    velocity_server: str, make_card: MakeCard, redis_client: redis.Redis
) -> None:
    """The network retrying one swipe 20 times at once is still one swipe."""
    card_id = make_card(HIGH_BALANCE_CENTS)
    answers = asyncio.run(
        _post_all(velocity_server, [_body(card_id, "same", 1000)] * SWIPES)
    )
    assert all(a == answers[0] for a in answers)
    assert answers[0]["decision"] == "approved"
    assert _slots(redis_client, card_id) == 1

    # Four more fit, then the window is full.
    more = [_body(card_id, f"more-{i}", 1000) for i in range(SWIPES)]
    assert _outcomes(asyncio.run(_post_all(velocity_server, more))) == {
        "approved": 4,
        "velocity_exceeded": 16,
    }


@pytest.mark.repeat(RUNS)
def test_balance_declines_give_their_slots_back_under_load(
    velocity_server: str, make_card: MakeCard, redis_client: redis.Redis
) -> None:
    """Room for 3 swipes of balance: 3 approve; the others decline for funds
    or velocity. Whatever the interleaving, only the 3 approvals hold a slot."""
    card_id = make_card(3 * 1000)
    bodies = [_body(card_id, f"race-{i}", 1000) for i in range(SWIPES)]
    outcomes = _outcomes(asyncio.run(_post_all(velocity_server, bodies)))
    assert outcomes["approved"] == 3
    assert (
        outcomes["approved"]
        + outcomes["insufficient_funds"]
        + outcomes["velocity_exceeded"]
        == SWIPES
    )
    assert _balance(velocity_server, card_id) == 0
    assert _slots(redis_client, card_id) == 3


@pytest.mark.repeat(RUNS)
def test_one_id_with_two_bodies_at_once_counts_its_approval_once(
    velocity_server: str, make_card: MakeCard, redis_client: redis.Redis
) -> None:
    """Half the copies reuse the id with another amount: those get 409.

    The slot must contain the winning amount. Counting slots alone
    would miss an approval recorded against the other body's reservation.
    """
    card_id = make_card(HIGH_BALANCE_CENTS)
    bodies = [_body(card_id, "same", 1000 if i % 2 else 2000) for i in range(SWIPES)]

    async def post_raw() -> list[httpx.Response]:
        async with httpx.AsyncClient(
            headers=api_headers(), base_url=velocity_server, timeout=30
        ) as client:
            return await asyncio.gather(
                *(client.post("/authorizations", json=body) for body in bodies)
            )

    responses = asyncio.run(post_raw())
    winners = [r.json() for r in responses if r.status_code == 200]
    assert {r.status_code for r in responses} <= {200, 409}
    assert len(winners) == SWIPES // 2  # every copy of the winning body
    assert all(w == winners[0] for w in winners)
    assert winners[0]["decision"] == "approved"
    assert _slots(redis_client, card_id) == 1
    assert (
        redis_client.hget(f"velocity:{{{card_id}}}:amounts", "same")
        == str(winners[0]["amount_cents"]).encode()
    )


def test_concurrent_first_swipes_after_redis_loss_share_one_allowance(
    velocity_server: str, make_card: MakeCard, redis_client: redis.Redis
) -> None:
    card = make_card(HIGH_BALANCE_CENTS)
    first = [_body(card, f"old-{i}", 1000) for i in range(4)]
    assert _outcomes(asyncio.run(_post_all(velocity_server, first))) == {"approved": 4}
    redis_client.flushdb()
    more = [_body(card, f"new-{i}", 1000) for i in range(SWIPES)]
    assert _outcomes(asyncio.run(_post_all(velocity_server, more))) == {
        "approved": 1,
        "velocity_exceeded": SWIPES - 1,
    }
    assert _slots(redis_client, card) == 5
    assert _balance(velocity_server, card) == HIGH_BALANCE_CENTS - 5000


def test_first_concurrent_swipes_after_stand_in_share_remaining_capacity(
    velocity_server: str, make_card: MakeCard, redis_client: redis.Redis
) -> None:
    card = make_card(HIGH_BALANCE_CENTS)
    original = [_body(card, f"normal-{i}", 100) for i in range(3)]
    assert _outcomes(asyncio.run(_post_all(velocity_server, original))) == {
        "approved": 3
    }
    response = httpx.post(
        f"{velocity_server}/advices",
        headers=api_headers(),
        json={
            "advice_id": "advice",
            "decision": "approved",
            "reason": "issuer_timeout",
            "authorization": _body(card, "network", 100),
        },
    )
    assert response.json()["outcome"] == "created"
    more = [_body(card, f"later-{i}", 100) for i in range(SWIPES)]
    assert _outcomes(asyncio.run(_post_all(velocity_server, more))) == {
        "approved": 1,
        "velocity_exceeded": SWIPES - 1,
    }
    assert _slots(redis_client, card) == 5
    assert _balance(velocity_server, card) == HIGH_BALANCE_CENTS - 500
