"""The simulator's sender: a wall-clock timeout, then a retry with the same ID.

httpx.MockTransport answers requests with a function instead of a server, so
these tests control exactly which attempt is slow, fails or succeeds.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from simulator.client import Outcome, RetryPolicy, Sender, ShardedClient
from simulator.recorder import Recorder

Handler = Callable[[httpx.Request], Awaitable[httpx.Response]]
BODY = {"network_request_id": "sim-test-req-1", "amount_cents": 500}


def _send(
    tmp_path: Path,
    handler: Handler,
    *,
    timeout: float = 0.05,
    max_attempts: int = 3,
    retry: bool = True,
) -> tuple[Outcome, list[dict[str, Any]], list[bytes]]:
    """Send BODY once through a Sender; return its outcome, the log lines
    and the raw request bodies the 'server' received."""
    received: list[bytes] = []

    async def recording(request: httpx.Request) -> httpx.Response:
        received.append(request.content)
        return await handler(request)

    async def go() -> Outcome:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(recording), base_url="http://test"
        ) as client:
            with Recorder(tmp_path / "log.jsonl") as recorder:
                sender = Sender(
                    client,
                    recorder,
                    # backoff_base=0: no waiting between retries in tests.
                    RetryPolicy(
                        timeout=timeout, max_attempts=max_attempts, backoff_base=0
                    ),
                    asyncio.Semaphore(10),
                )
                return await sender.send(
                    kind="swipe",
                    network_id="sim-test-req-1",
                    method="POST",
                    path="/authorizations",
                    body=BODY,
                    retry=retry,
                )

    outcome = asyncio.run(go())
    lines = [
        json.loads(line) for line in (tmp_path / "log.jsonl").read_text().splitlines()
    ]
    return outcome, lines, received


def _sequence(*steps: int | str) -> Handler:
    """A handler that answers each attempt with the next step: a status
    code, "slow" (sleeps past any test timeout), or "refuse" (no connection)."""
    remaining = list(steps)

    async def handler(request: httpx.Request) -> httpx.Response:
        step = remaining.pop(0)
        if step == "slow":
            await asyncio.sleep(1)
            return httpx.Response(200, json={"late": True})
        if step == "refuse":
            raise httpx.ConnectError("refused", request=request)
        assert isinstance(step, int)
        return httpx.Response(step, json={"decision": "approved", "status": step})

    return handler


def test_a_slow_answer_times_out_and_is_retried_with_the_same_body(
    tmp_path: Path,
) -> None:
    outcome, lines, received = _send(tmp_path, _sequence("slow", 200))
    assert outcome == Outcome(
        status=200, body={"decision": "approved", "status": 200}, attempts=2
    )
    # Byte-for-byte the same request both times: a true repeat.
    assert len(received) == 2 and received[0] == received[1]
    assert [(r["attempt"], r["error"], r["status"]) for r in lines] == [
        (1, "timeout", None),
        (2, None, 200),
    ]
    assert lines[0]["latency_ms"] >= 50  # gave up at the timeout, not before
    assert all(r["network_id"] == "sim-test-req-1" for r in lines)


def test_a_5xx_is_retried(tmp_path: Path) -> None:
    outcome, lines, _ = _send(tmp_path, _sequence(503, 200))
    assert outcome.status == 200 and outcome.attempts == 2
    assert [r["status"] for r in lines] == [503, 200]


def test_a_dropped_connection_is_retried(tmp_path: Path) -> None:
    outcome, lines, _ = _send(tmp_path, _sequence("refuse", 200))
    assert outcome.status == 200
    assert lines[0]["error"] == "ConnectError"


def test_a_4xx_is_not_retried(tmp_path: Path) -> None:
    """The same request would get the same answer."""
    outcome, lines, received = _send(tmp_path, _sequence(409, 200))
    assert outcome.status == 409 and outcome.attempts == 1 and outcome.definite
    assert len(received) == 1 and len(lines) == 1


def test_giving_up_leaves_the_outcome_unknown(tmp_path: Path) -> None:
    outcome, lines, received = _send(tmp_path, _sequence("slow", "slow", "slow"))
    assert outcome.status is None and not outcome.definite
    assert outcome.attempts == 3
    assert len(received) == 3 and [r["attempt"] for r in lines] == [1, 2, 3]


def test_a_5xx_on_the_last_attempt_is_not_definite(tmp_path: Path) -> None:
    """A 500 doesn't say whether the change committed."""
    outcome, _, _ = _send(tmp_path, _sequence(500, 500), max_attempts=2)
    assert outcome.status == 500 and not outcome.definite


def test_retry_false_sends_once(tmp_path: Path) -> None:
    """For POST /cards, which has no idempotency key."""
    outcome, _, received = _send(tmp_path, _sequence("slow", 201), retry=False)
    assert outcome.status is None and outcome.attempts == 1
    assert len(received) == 1


def test_a_non_json_body_is_kept_as_text(tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="Bad Gateway")

    outcome, lines, _ = _send(tmp_path, handler, max_attempts=1)
    assert outcome.body == "Bad Gateway" and lines[0]["response"] == "Bad Gateway"


def test_a_sharded_client_spreads_requests_round_robin() -> None:
    """Each shard gets every third request, with the method, path and body intact."""
    seen: dict[str, list[tuple[str, str, Any]]] = {"a": [], "b": [], "c": []}

    def shard(name: str) -> httpx.AsyncClient:
        async def answer(request: httpx.Request) -> httpx.Response:
            seen[name].append(
                (request.method, request.url.path, json.loads(request.content))
            )
            return httpx.Response(200, json={"shard": name})

        return httpx.AsyncClient(
            transport=httpx.MockTransport(answer), base_url="http://test"
        )

    async def go() -> list[str]:
        clients = [shard(n) for n in "abc"]
        sharded = ShardedClient(clients)
        answers = [
            (await sharded.request("POST", "/authorizations", json={"n": i})).json()[
                "shard"
            ]
            for i in range(6)
        ]
        for c in clients:
            await c.aclose()
        return answers

    assert asyncio.run(go()) == ["a", "b", "c", "a", "b", "c"]
    assert seen["a"] == [
        ("POST", "/authorizations", {"n": 0}),
        ("POST", "/authorizations", {"n": 3}),
    ]
    assert [len(v) for v in seen.values()] == [2, 2, 2]


def test_a_sharded_client_needs_a_client() -> None:
    with pytest.raises(ValueError):
        ShardedClient([])


def _send_until_admitted(
    tmp_path: Path, handler: Handler, *, shed_attempts: int = 5
) -> tuple[Outcome, list[bytes]]:
    received: list[bytes] = []

    async def recording(request: httpx.Request) -> httpx.Response:
        received.append(request.content)
        return await handler(request)

    async def go() -> Outcome:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(recording), base_url="http://test"
        ) as client:
            with Recorder(tmp_path / "log.jsonl") as recorder:
                sender = Sender(
                    client,
                    recorder,
                    RetryPolicy(timeout=0.05, max_attempts=3, backoff_base=0),
                    asyncio.Semaphore(10),
                )
                return await sender.send_until_admitted(
                    kind="card",
                    network_id=None,
                    method="POST",
                    path="/cards",
                    body={"initial_balance_cents": 100},
                    shed_attempts=shed_attempts,
                    backoff_base=0,
                )

    return asyncio.run(go()), received


def test_a_shed_request_is_sent_again_until_admitted(tmp_path: Path) -> None:
    """A 503 means the server never read the request, so even POST /cards is resent."""
    outcome, received = _send_until_admitted(tmp_path, _sequence(503, 503, 201))
    assert outcome.status == 201
    assert len(received) == 3 and len(set(received)) == 1


def test_shedding_gives_up_after_its_attempts(tmp_path: Path) -> None:
    outcome, received = _send_until_admitted(
        tmp_path, _sequence(503, 503, 503), shed_attempts=3
    )
    assert outcome.status == 503
    assert len(received) == 3


@pytest.mark.parametrize("step", ["slow", 500])
def test_a_timeout_or_other_error_is_not_resent(
    tmp_path: Path, step: int | str
) -> None:
    """Unlike a 503, a timeout or a 500 may have created the card: send once only."""
    outcome, received = _send_until_admitted(tmp_path, _sequence(step, 201))
    assert outcome.status != 201
    assert len(received) == 1
