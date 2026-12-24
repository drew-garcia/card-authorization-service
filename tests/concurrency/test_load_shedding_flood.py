"""Under a flood, accepted swipes stay fast and the rest get quick 503s.

One uvicorn worker with a cap of 4 requests in flight (1 reserved for
advices, captures and reversals) and a pool of 2 connections gets far more
concurrent swipes than it may run at once. Without shedding, every one of
them would queue for a thread and a connection; with it, the ones past the
cap are answered 503 before anything is read or written.

Also checks that a shed swipe really had no effect: every shed network ID is
sent again afterwards and approves exactly once, and the card ends exactly
one debit per network ID down.
"""

import asyncio
import json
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

StartServer = Callable[..., AbstractContextManager[tuple[str, Path]]]
MakeCard = Callable[[int], str]

MAX_IN_FLIGHT = 4
RESERVED = 1
FLOOD = 300
# One client connection per request, opened before the flood, so a request
# never waits in the client's own pool and the latency measured is the
# server's.
CLIENT_CONNECTIONS = FLOOD
SHARDS = 10
CLIENT_TIMEOUT_SECONDS = 20
AMOUNT_CENTS = 100


@pytest.fixture(scope="module")
def shedding_server(start_server: StartServer) -> Iterator[tuple[str, Path]]:
    with start_server(
        workers=1,
        env={
            "LOAD_SHEDDING_ENABLED": "true",
            "MAX_IN_FLIGHT_REQUESTS": str(MAX_IN_FLIGHT),
            "LOAD_SHED_RESERVED_SLOTS": str(RESERVED),
            "DB_POOL_SIZE": "2",
            "DB_MAX_OVERFLOW": "0",
        },
    ) as server:
        yield server


def _swipe(card_id: str, network_request_id: str) -> dict[str, Any]:
    return {
        "network_request_id": network_request_id,
        "card_id": card_id,
        "amount_cents": AMOUNT_CENTS,
        "currency": "USD",
        "merchant_name": "Corner Coffee",
        "merchant_category_code": "5814",
    }


async def _flood(
    base_url: str, bodies: list[dict[str, Any]]
) -> list[tuple[int | str, float, dict[str, Any] | None]]:
    """POST every body at once; (status or error, seconds, JSON body) for each.

    The requests are spread over SHARDS clients, as the simulator's
    ShardedClient does: one httpx client with hundreds of connections spends
    seconds scanning its own pool (design-notes/bugs.md, bug 6), and that
    time would be measured as server latency.
    """
    per_shard = CLIENT_CONNECTIONS // SHARDS
    limits = httpx.Limits(max_connections=per_shard)
    clients = [
        httpx.AsyncClient(
            headers=api_headers(),
            base_url=base_url,
            timeout=CLIENT_TIMEOUT_SECONDS,
            limits=limits,
        )
        for _ in range(SHARDS)
    ]
    try:
        # Open every connection before the flood, so connect time isn't
        # counted as server latency.
        await asyncio.gather(
            *(c.get("/healthz") for c in clients for _ in range(per_shard))
        )

        async def one(
            client: httpx.AsyncClient, body: dict[str, Any]
        ) -> tuple[int | str, float, Any]:
            started = time.perf_counter()
            try:
                # The network ID as the request ID, so the test can pick its
                # own lines out of the server log (see _server_durations).
                response = await client.post(
                    "/authorizations",
                    json=body,
                    headers={"X-Request-ID": body["network_request_id"]},
                )
            except httpx.HTTPError as exc:
                return type(exc).__name__, time.perf_counter() - started, None
            return response.status_code, time.perf_counter() - started, response.json()

        results = await asyncio.gather(
            *(one(clients[i % SHARDS], body) for i, body in enumerate(bodies))
        )

        # The same connections again. The server never read a shed swipe's
        # body; if that broke keep-alive, these would fail.
        probes = await asyncio.gather(
            *(c.get("/healthz") for c in clients for _ in range(per_shard))
        )
        assert all(p.status_code == 200 for p in probes)
        return results
    finally:
        for client in clients:
            await client.aclose()


def _server_durations(
    log_path: Path, status: int, request_ids: set[str]
) -> list[float]:
    """duration_ms of this flood's POST /authorizations logged with `status`.

    Only the lines for `request_ids`: the server, and so its log, is shared
    by the whole module, and CI runs each test 10 times (--count 10).
    """
    durations: list[float] = []
    for line in log_path.read_text().splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if (
            entry.get("msg") == "request completed"
            and entry.get("path") == "/authorizations"
            and entry.get("status") == status
            and entry.get("request_id") in request_ids
        ):
            durations.append(entry["duration_ms"])
    return durations


def _p99(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * 0.99))]


def test_a_flood_is_answered_fast_and_shed_swipes_have_no_effect(
    shedding_server: tuple[str, Path], make_card: MakeCard
) -> None:
    base_url, log_path = shedding_server
    ids = [f"flood-{uuid4().hex[:12]}" for _ in range(FLOOD)]
    initial_cents = FLOOD * AMOUNT_CENTS
    card_id = make_card(initial_cents)

    results = asyncio.run(_flood(base_url, [_swipe(card_id, i) for i in ids]))

    statuses = Counter(status for status, _, _ in results)
    # Only two answers, and every request got one: no timeouts, no 500s.
    assert set(statuses) <= {200, 503}, statuses
    assert statuses[200] >= MAX_IN_FLIGHT - RESERVED
    assert statuses[503] > 0
    # On the server, as its middleware measured: a 503 costs well under a
    # millisecond, and an accepted swipe waits behind at most a few others
    # instead of behind the whole flood.
    server_shed = _server_durations(log_path, 503, set(ids))
    server_accepted = _server_durations(log_path, 200, set(ids))
    assert len(server_shed) == statuses[503]
    assert len(server_accepted) == statuses[200]
    assert max(server_shed) < 50, f"slowest 503 took {max(server_shed)} ms"
    assert _p99(server_accepted) < 1000, f"accepted p99 {_p99(server_accepted)} ms"
    # As the client saw it, the server's queue and the network round trip
    # included. Loose, for slow CI runners; queueing all 300 swipes behind
    # 2 connections is what it rules out.
    accepted = [secs for status, secs, _ in results if status == 200]
    shed = [secs for status, secs, _ in results if status == 503]
    assert _p99(shed) < 2.0, f"shed p99 {_p99(shed):.3f}s"
    assert _p99(accepted) < 3.0, f"accepted p99 {_p99(accepted):.3f}s"
    for status, _, body in results:
        if status == 503:
            assert body == {"detail": "server overloaded, retry later"}

    # The health probe isn't shed and answers at once.
    started = time.monotonic()
    assert httpx.get(f"{base_url}/readyz", timeout=5).status_code == 200
    assert time.monotonic() - started < 2

    # A shed swipe wrote nothing: sent again (sequentially, so none is shed),
    # each one is a new approval, not a replay of an earlier one.
    authorizations: dict[str, str] = {
        body["network_request_id"]: body["authorization_id"]
        for status, _, body in results
        if status == 200 and body is not None
    }
    shed_ids = [
        i for i, (status, _, _) in zip(ids, results, strict=True) if status == 503
    ]
    with httpx.Client(base_url=base_url, headers=api_headers(), timeout=5) as client:
        for network_request_id in shed_ids:
            response = client.post(
                "/authorizations", json=_swipe(card_id, network_request_id)
            )
            assert response.status_code == 200
            body = response.json()
            assert body["decision"] == "approved"
            authorizations[network_request_id] = body["authorization_id"]
        card = client.get(f"/cards/{card_id}").json()

    assert len(authorizations) == FLOOD
    assert len(set(authorizations.values())) == FLOOD
    # One debit per network ID, so the card is exactly empty.
    assert card["available_cents"] == 0
