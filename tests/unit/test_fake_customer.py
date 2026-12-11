"""The fake customer counts every delivery, so duplicates and reordering show.

It also verifies signatures when given a secret, applies each event once,
and can fail each event's first N attempts.
"""

import asyncio
import json
import time
from collections.abc import Iterator
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from authz.services.signing import generate_secret, webhook_headers
from authz.simulator.customer import CustomerConfig, app, bind_address


@pytest.fixture
def customer() -> Iterator[TestClient]:
    """Its counters are module-level, so reset before each test."""
    client = TestClient(app)
    client.post("/reset")
    yield client
    client.post("/reset")


def _deliver(
    client: TestClient,
    event_id: str,
    aggregate_id: str,
    created_at: str,
    worker: str = "w1",
) -> int:
    body = {"id": event_id, "aggregate_id": aggregate_id, "created_at": created_at}
    headers = {"webhook-id": event_id, "User-Agent": worker}
    return client.post("/events", json=body, headers=headers).status_code


def _signed(
    client: TestClient, secret: str, event_id: str, body_override: bytes | None = None
) -> int:
    """Deliver one event signed with `secret`, as the worker would."""
    body = json.dumps(
        {
            "id": event_id,
            "aggregate_id": str(uuid4()),
            "created_at": "2026-12-02T12:00:00Z",
        }
    ).encode()
    headers = webhook_headers([secret], event_id, body)
    sent = body if body_override is None else body_override
    return client.post("/events", content=sent, headers=headers).status_code


def test_counts_deliveries_and_duplicates(customer: TestClient) -> None:
    a, e1, e2 = str(uuid4()), str(uuid4()), str(uuid4())
    assert _deliver(customer, e1, a, "2026-12-02T12:00:00Z", "w1") == 204
    assert _deliver(customer, e2, a, "2026-12-02T12:00:01Z", "w2") == 204
    assert _deliver(customer, e2, a, "2026-12-02T12:00:01Z", "w2") == 204
    stats = customer.get("/stats").json()
    assert stats["total"] == 3
    assert stats["unique"] == 2
    # The duplicate was accepted (2xx) but applied only once.
    assert stats["applied"] == 2
    assert stats["duplicates"] == {e2: 2}
    assert stats["by_worker"] == {"w1": 1, "w2": 2}
    assert stats["out_of_order"] == 0


def test_spots_an_older_event_after_a_newer_one(customer: TestClient) -> None:
    a = str(uuid4())
    _deliver(customer, str(uuid4()), a, "2026-12-02T12:00:05Z")
    _deliver(customer, str(uuid4()), a, "2026-12-02T12:00:01Z")
    # Another authorization's older event isn't out of order.
    _deliver(customer, str(uuid4()), str(uuid4()), "2026-12-02T11:00:00Z")
    assert customer.get("/stats").json()["out_of_order"] == 1


def test_failures_are_counted_apart_from_deliveries(customer: TestClient) -> None:
    customer.post("/config", json={"fail_rate": 1.0})
    assert _deliver(customer, str(uuid4()), str(uuid4()), "2026-12-02T12:00:00Z") == 500
    stats = customer.get("/stats").json()
    assert (stats["total"], stats["failures"]) == (0, 1)


def test_missing_webhook_id_header_is_rejected(customer: TestClient) -> None:
    body = {
        "id": str(uuid4()),
        "aggregate_id": str(uuid4()),
        "created_at": "2026-12-02T12:00:00Z",
    }
    assert customer.post("/events", json=body).status_code == 422


def test_config_is_validated(customer: TestClient) -> None:
    assert customer.post("/config", json={"fail_rate": 1.5}).status_code == 422
    assert customer.post("/config", json={"delay_ms": -1}).status_code == 422
    assert customer.post("/config", json={"fail_first_n": -1}).status_code == 422


def test_fail_first_n_fails_each_event_n_times_then_accepts(
    customer: TestClient,
) -> None:
    customer.post("/config", json={"fail_first_n": 3})
    a, e1, e2 = str(uuid4()), str(uuid4()), str(uuid4())
    codes = [_deliver(customer, e1, a, "2026-12-02T12:00:00Z") for _ in range(5)]
    assert codes == [500, 500, 500, 204, 204]
    assert _deliver(customer, e2, a, "2026-12-02T12:00:01Z") == 500  # counted per event
    stats = customer.get("/stats").json()
    assert stats["failures"] == 4
    assert stats["applied"] == 1
    assert stats["attempts_per_event"] == {"5": 1, "1": 1}  # JSON keys are strings


def test_valid_signature_is_accepted(customer: TestClient) -> None:
    secret = generate_secret()
    customer.post("/config", json={"secret": secret})
    assert _signed(customer, secret, str(uuid4())) == 204
    stats = customer.get("/stats").json()
    assert (stats["applied"], stats["bad_signatures"]) == (1, 0)


def test_bad_signature_is_refused_and_not_applied(customer: TestClient) -> None:
    secret = generate_secret()
    customer.post("/config", json={"secret": secret})
    assert _signed(customer, generate_secret(), str(uuid4())) == 401  # wrong key
    assert _signed(customer, secret, str(uuid4()), body_override=b'{"x":1}') == 401
    # Unsigned: no webhook-signature header at all.
    assert _deliver(customer, str(uuid4()), str(uuid4()), "2026-12-02T12:00:00Z") == 401
    stats = customer.get("/stats").json()
    assert (stats["applied"], stats["total"], stats["bad_signatures"]) == (0, 0, 3)


def test_secret_can_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = generate_secret()
    monkeypatch.setenv("FAKE_CUSTOMER_SECRET", secret)
    client = TestClient(app)
    client.post("/reset")  # picks the secret up
    try:
        assert _signed(client, generate_secret(), str(uuid4())) == 401
        assert _signed(client, secret, str(uuid4())) == 204
    finally:
        monkeypatch.delenv("FAKE_CUSTOMER_SECRET")
        client.post("/reset")


def test_malformed_body_is_rejected(customer: TestClient) -> None:
    event_id = str(uuid4())
    response = customer.post(
        "/events", content=b"not json", headers={"webhook-id": event_id}
    )
    assert response.status_code == 422


def test_binds_to_localhost_9000_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FAKE_CUSTOMER_HOST", raising=False)
    monkeypatch.delenv("FAKE_CUSTOMER_PORT", raising=False)
    assert bind_address() == ("127.0.0.1", 9000)


def test_bind_address_comes_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_CUSTOMER_HOST", "0.0.0.0")
    monkeypatch.setenv("FAKE_CUSTOMER_PORT", "9100")
    assert bind_address() == ("0.0.0.0", 9100)


def test_delay_default_comes_from_the_environment_and_survives_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The simulate run's registration resets the receiver and replaces its
    config, so a chaos run sets the delay here instead."""
    monkeypatch.setenv("FAKE_CUSTOMER_DELAY_MS", "50")
    client = TestClient(app)
    try:
        client.post("/reset")
        assert client.post("/config", json={"secret": None}).json()["delay_ms"] == 50
        client.post("/reset")
        assert client.post("/config", json={}).json()["delay_ms"] == 50
    finally:
        monkeypatch.delenv("FAKE_CUSTOMER_DELAY_MS")
        client.post("/reset")
    assert client.post("/config", json={}).json()["delay_ms"] == 0


def test_a_negative_delay_in_the_environment_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_CUSTOMER_DELAY_MS", "-5")
    with pytest.raises(ValueError, match="FAKE_CUSTOMER_DELAY_MS"):
        CustomerConfig()


def test_in_flight_counts_requests_being_answered_per_worker(
    customer: TestClient,
) -> None:
    """A chaos run waits for a worker to have a request in flight, then kills it."""
    customer.post("/config", json={"delay_ms": 300})

    async def scenario() -> tuple[dict[str, int], dict[str, int]]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://customer"
        ) as client:
            body = {
                "id": str(uuid4()),
                "aggregate_id": str(uuid4()),
                "created_at": "2026-12-02T12:00:00Z",
            }
            headers = {"webhook-id": body["id"], "User-Agent": "authz-delivery/w1"}
            sending = asyncio.create_task(
                client.post("/events", json=body, headers=headers)
            )
            await asyncio.sleep(0.1)  # inside the receiver's 300 ms delay
            during = (await client.get("/stats")).json()["in_flight"]
            assert (await sending).status_code == 204
            after = (await client.get("/stats")).json()["in_flight"]
            return during, after

    during, after = asyncio.run(scenario())
    assert during == {"authz-delivery/w1": 1}
    assert after == {}  # back down, and the worker's key is gone


def test_an_event_whose_sender_dies_mid_request_still_counts(
    customer: TestClient,
) -> None:
    """A worker killed while the customer works on its event: the customer
    has the event and applies it, the worker never sees the 2xx and sends it
    again. That is the redelivery a crash causes, so it must show in the
    counts. Driven as raw ASGI so the client can vanish mid-request."""
    customer.post("/config", json={"delay_ms": 50})
    event_id = str(uuid4())
    body = json.dumps(
        {
            "id": event_id,
            "aggregate_id": str(uuid4()),
            "created_at": "2026-12-02T12:00:00Z",
        }
    ).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/events",
        "raw_path": b"/events",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"webhook-id", event_id.encode()),
            (b"user-agent", b"authz-delivery/w1"),
            (b"content-type", b"application/json"),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 9000),
    }
    started = time.monotonic()

    async def receive() -> dict[str, object]:
        # The worker dies 20 ms in, inside the customer's 50 ms delay; after
        # that, reading gets only a disconnect, as with uvicorn.
        if time.monotonic() - started < 0.02:
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(_message: dict[str, object]) -> None:
        return None  # nobody is listening

    asyncio.run(app(scope, receive, send))  # pyright: ignore[reportArgumentType]
    stats = customer.get("/stats").json()
    assert (stats["total"], stats["applied"], stats["in_flight"]) == (1, 1, {})
