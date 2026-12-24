"""Bursts larger than the threadpool must not wedge a worker (design-notes/bugs.md, bug 1).

A uvicorn worker runs sync routes on 40 threadpool threads but has only
DB_POOL_SIZE pooled connections. Before the fix, a request whose session
still had a transaction open kept its connection until FastAPI had built the
response, and building it needs a threadpool thread. A burst of more than 40
requests filled every thread with requests waiting for a connection, while
the requests holding the connections waited for a thread: the worker stopped
answering, and stayed stuck even after the burst ended.

The server here has one worker and a pool of 2, so a burst of a few hundred
requests is far past both limits, as one hot card's burst plus retries was in
the 10-minute simulator runs.
"""

import asyncio
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from simulator.client import api_headers

# The start_server fixture in tests/concurrency/conftest.py.
StartServer = Callable[..., AbstractContextManager[tuple[str, Path]]]
# The make_card fixture in tests/conftest.py: balance in cents -> new card id.
MakeCard = Callable[[int], str]

POOL_SIZE = 2
# Far more than the 40 threads and the 2 connections.
BURST = 300
# Each request takes milliseconds. A wedged worker never answers, so the
# client timeout is the failure; it is well under the pool's 30 s timeout,
# which is what used to unstick some requests (as 500s).
CLIENT_TIMEOUT_SECONDS = 20


@pytest.fixture(scope="module")
def small_pool_server(start_server: StartServer) -> Iterator[tuple[str, Path]]:
    """One worker with a 2-connection pool."""
    with start_server(
        workers=1, env={"DB_POOL_SIZE": str(POOL_SIZE), "DB_MAX_OVERFLOW": "0"}
    ) as server:
        yield server


async def _send_all(
    base_url: str, requests: list[tuple[str, str, dict[str, Any] | None]]
) -> list[httpx.Response | str]:
    """Send every (method, path, body) at once; a timeout comes back as a string."""
    limits = httpx.Limits(max_connections=len(requests))
    async with httpx.AsyncClient(
        headers=api_headers(),
        base_url=base_url,
        timeout=CLIENT_TIMEOUT_SECONDS,
        limits=limits,
    ) as client:

        async def one(method: str, path: str, body: dict[str, Any] | None) -> Any:
            try:
                return await client.request(method, path, json=body)
            except httpx.TimeoutException:
                return "timeout"

        return await asyncio.gather(*(one(*r) for r in requests))


def _statuses(responses: list[httpx.Response | str]) -> Counter[str]:
    return Counter(r if isinstance(r, str) else str(r.status_code) for r in responses)


def _swipe(card_id: str, network_request_id: str) -> dict[str, Any]:
    return {
        "network_request_id": network_request_id,
        "card_id": card_id,
        "amount_cents": 100,
        "currency": "USD",
        "merchant_name": "Corner Coffee",
        "merchant_category_code": "5814",
    }


def _assert_still_answers(base_url: str) -> None:
    """After the burst, a single request is answered at once."""
    started = time.monotonic()
    assert httpx.get(f"{base_url}/readyz", timeout=5).status_code == 200
    assert time.monotonic() - started < 2


def test_a_burst_of_reads_is_answered(
    small_pool_server: tuple[str, Path], make_card: MakeCard
) -> None:
    """GET /cards/{id} reads in a transaction it never commits."""
    base_url, _ = small_pool_server
    card_id = make_card(10_000)

    responses = asyncio.run(
        _send_all(base_url, [("GET", f"/cards/{card_id}", None)] * BURST)
    )

    assert _statuses(responses) == {"200": BURST}
    _assert_still_answers(base_url)


def test_a_burst_of_repeated_swipes_is_answered(
    small_pool_server: tuple[str, Path], make_card: MakeCard
) -> None:
    """Concurrent repeats of a swipe end on authorize()'s replay path, which reads
    the original in a new transaction after rolling back (bug 1 in the 25/s run)."""
    base_url, _ = small_pool_server
    ids = [f"burst-{uuid4().hex[:12]}" for _ in range(BURST // 3)]
    card_id = make_card(len(ids) * 100)
    requests: list[tuple[str, str, dict[str, Any] | None]] = [
        ("POST", "/authorizations", _swipe(card_id, network_request_id))
        for network_request_id in ids
        for _ in range(3)
    ]

    responses = asyncio.run(_send_all(base_url, requests))

    assert _statuses(responses) == {"200": len(requests)}
    # Every repeat got the original answer: one authorization per network ID.
    bodies: dict[str, set[str]] = {}
    for response in responses:
        assert isinstance(response, httpx.Response)
        body = response.json()
        bodies.setdefault(body["network_request_id"], set()).add(
            body["authorization_id"]
        )
    assert all(len(found) == 1 for found in bodies.values())
    assert len(bodies) == len(ids)
    # The card was debited once per network ID, so it is now exactly empty.
    card = httpx.get(
        f"{base_url}/cards/{card_id}", headers=api_headers(), timeout=5
    ).json()
    assert card["available_cents"] == 0
    _assert_still_answers(base_url)
