"""Follow one authorization through the logs, across real processes.

The done criterion for structured logging: with only a request ID, find the
request, its decision and every webhook delivery it caused. Here that runs
against the real thing: `uvicorn --workers 4` (four processes, each setting up
JSON logging in its lifespan), a delivery worker process and the fake
customer, with 50 concurrent swipes, each sent with its own X-Request-ID.
Every line is read back from the processes' output files, as an operator
would read `docker compose logs`.

Concurrency matters because the request ID lives in a ContextVar: if one
request's ID ever leaked into another's lines (threadpool reuse, a missing
reset), some authorization would be logged or stored under the wrong ID.
"""

import asyncio
import json
import os
import secrets
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from simulator.client import api_headers
from sqlalchemy import Engine, text

from authz.schemas import WebhookEndpointCreated
from authz.services.webhook_secrets import get_webhook_cipher

MakeCard = Callable[[int], str]
MakeEndpoint = Callable[..., WebhookEndpointCreated]

SWIPES = 50
BALANCE_CENTS = 1_000_000
DRAIN_TIMEOUT_SECONDS = 60


def _body(card_id: str, i: int) -> dict[str, Any]:
    return {
        "network_request_id": f"trace-net-{i}",
        "card_id": card_id,
        "amount_cents": 100 + i,
        "currency": "USD",
        "merchant_name": "Corner Coffee",
        "merchant_category_code": "5814",
    }


async def _swipe_all(
    base_url: str, card_ids: list[str], run: str
) -> list[httpx.Response]:
    async with httpx.AsyncClient(
        headers=api_headers(), base_url=base_url, timeout=30
    ) as client:
        return await asyncio.gather(
            *(
                client.post(
                    "/authorizations",
                    json=_body(card_ids[i % len(card_ids)], i),
                    headers={"X-Request-ID": f"trace-{run}-{i}"},
                )
                for i in range(SWIPES)
            )
        )


def _json_lines(path: Path) -> list[dict[str, Any]]:
    """Every line of a process's output, which must all be JSON."""
    lines = []
    for raw in path.read_text().splitlines():
        try:
            lines.append(json.loads(raw))
        except json.JSONDecodeError:
            raise AssertionError(
                f"not a JSON log line in {path.name}: {raw!r}"
            ) from None
    return lines


def _undelivered(engine: Engine) -> int:
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT COUNT(*) FROM outbox_events o WHERE NOT EXISTS"
                " (SELECT 1 FROM webhook_deliveries d"
                "  WHERE d.event_id = o.id AND d.status = 'delivered')"
            )
        ).scalar_one()


def test_one_request_id_follows_each_swipe_from_request_to_webhook(
    live_server: str,
    live_server_log: Path,
    customer_url: str,
    customer_secret: str,
    engine: Engine,
    make_card: MakeCard,
    make_endpoint: MakeEndpoint,
    test_database_url: str,
    tmp_path: Path,
) -> None:
    # A few cards, so swipes also queue on each other's row locks.
    card_ids = [make_card(BALANCE_CENTS) for _ in range(5)]
    endpoint = make_endpoint(f"{customer_url}/events", 8)
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE webhook_endpoints SET secret = :s WHERE id = :id"),
            {
                "s": get_webhook_cipher().encrypt(customer_secret, endpoint.id, None),
                "id": endpoint.id,
            },
        )

    # The live server is module-scoped, so with `--count 10` its log file
    # holds every earlier repeat's lines too. A fresh prefix per run keeps
    # this run's request IDs from matching theirs.
    run = uuid4().hex[:8]
    responses = asyncio.run(_swipe_all(live_server, card_ids, run))
    assert all(r.status_code == 200 for r in responses)
    authorization_ids = {
        f"trace-{run}-{i}": r.json()["authorization_id"]
        for i, r in enumerate(responses)
    }
    for i, r in enumerate(responses):
        assert r.headers["X-Request-ID"] == f"trace-{run}-{i}"

    # Each event stores the ID of the request that wrote it.
    with engine.connect() as conn:
        stored = dict(
            conn.execute(
                text("SELECT aggregate_id::text, request_id FROM outbox_events")
            ).all()
        )
    assert stored == {a: rid for rid, a in authorization_ids.items()}

    # Deliver them with a real worker process.
    worker_log = tmp_path / "delivery.log"
    with worker_log.open("w") as log:
        worker = subprocess.Popen(
            [sys.executable, "-m", "authz.workers.delivery"],
            env={
                **os.environ,
                "DATABASE_URL": test_database_url,
                "WEBHOOK_ALLOWED_URLS": json.dumps([f"{customer_url}/events"]),
                "DELIVERY_POLL_INTERVAL_SECONDS": "0.05",
            },
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    try:
        deadline = time.monotonic() + DRAIN_TIMEOUT_SECONDS
        while _undelivered(engine) and time.monotonic() < deadline:
            assert worker.poll() is None, worker_log.read_text()
            time.sleep(0.05)
        assert _undelivered(engine) == 0, "timed out waiting for deliveries"
    finally:
        worker.send_signal(signal.SIGTERM)
        assert worker.wait(timeout=30) == 0, worker_log.read_text()

    api_lines = _json_lines(live_server_log)
    worker_lines = _json_lines(worker_log)

    for request_id, authorization_id in authorization_ids.items():
        trail = [
            line
            for line in api_lines + worker_lines
            if line["request_id"] == request_id
        ]
        msgs = [line["msg"] for line in trail]
        assert msgs == [
            "authorization decided",
            "request completed",
            "webhook delivered",
        ], (request_id, trail)
        # Every line about this request names the same authorization.
        assert trail[0]["authorization_id"] == authorization_id
        assert trail[2]["authorization_id"] == authorization_id
        assert trail[2]["endpoint_id"] == str(endpoint.id)
        assert trail[2]["event_type"] == "authorization.approved"


async def _mixed_access(
    base_url: str, run: str, tokens: tuple[str, ...]
) -> list[httpx.Response]:
    async with httpx.AsyncClient(base_url=base_url, timeout=30) as client:
        return await asyncio.gather(
            *(
                client.get(
                    f"/cards/{uuid4()}",
                    headers={
                        "Authorization": f"Bearer {tokens[i % len(tokens)]}",
                        "X-Request-ID": f"{run}-{i}",
                    },
                )
                for i in range(30)
            )
        )


def test_concurrent_access_logs_keep_identities_separate(
    start_server: Callable[..., AbstractContextManager[tuple[str, Path]]],
    tmp_path: Path,
) -> None:
    run = str(uuid4())
    a, b = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    path = tmp_path / "clients.json"
    path.write_text(
        json.dumps(
            [
                {"id": "reader-a", "role": "reader", "key": a},
                {"id": "reader-b", "role": "reader", "key": b},
            ]
        )
    )
    tokens = (a, b, os.environ["API_NETWORK_KEY"], "invalid")
    with start_server(workers=4, env={"API_CLIENTS_FILE": str(path)}) as (url, log):
        responses = asyncio.run(_mixed_access(url, run, tokens))

    # Wait for shutdown above so even the last response has its log line.
    lines = {
        line["request_id"]: line
        for line in _json_lines(log)
        if line["msg"] == "request completed"
    }
    expected = (
        (404, "granted", "reader-a", "reader"),
        (404, "granted", "reader-b", "reader"),
        (403, "role_denied", "network", "network"),
        (401, "invalid", None, None),
    )
    for i, response in enumerate(responses):
        line = lines[f"{run}-{i}"]
        status, access, identity, role = expected[i % len(tokens)]
        assert line["status"] == response.status_code == status
        assert line["api_access"] == access
        assert line.get("api_client_id") == identity
        assert line.get("api_role") == role
