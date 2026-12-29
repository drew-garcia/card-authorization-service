"""The webhook API: endpoints, delivery history and replay, over HTTP."""

import secrets
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from authz.schemas import WebhookEndpointCreated
from authz.services.delivery import (
    DeliveryError,
    Endpoint,
    OutboxMessage,
    Send,
    deliver_batch,
    fan_out,
)
from authz.services.signing import InvalidSignature, verify
from authz.services.webhook_secrets import UnreadableSecret
from authz.workers.delivery import delivery_client, make_sender

SeedEvents = Callable[[int, int], list[UUID]]
MakeEndpoint = Callable[..., WebhookEndpointCreated]


class Recorder:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.sent: list[tuple[UUID, UUID]] = []  # (endpoint, event)

    def __call__(self, endpoint: Endpoint, message: OutboxMessage) -> int:
        if self.fail:
            raise DeliveryError("HTTP 500", status_code=500)
        self.sent.append((endpoint.id, message.id))
        return 200


def _drain(engine: Engine, send: Send, max_attempts: int = 8) -> None:
    """Fan out, then deliver until nothing is claimable."""
    with Session(engine) as s:
        fan_out(s, limit=1_000)
    while True:
        with Session(engine) as s:
            result = deliver_batch(
                s, send, limit=50, max_backoff_seconds=1, max_attempts=max_attempts
            )
        if result.claimed == 0:
            return


def _kill(engine: Engine, send_fail_until_dead: int = 1) -> None:
    _drain(engine, Recorder(fail=True), max_attempts=send_fail_until_dead)


def _statuses(body: dict[str, Any]) -> list[str]:
    return [d["status"] for d in body["deliveries"]]


# --- endpoints ------------------------------------------------------------------


def test_create_endpoint_returns_its_secret_once(client: TestClient) -> None:
    response = client.post(
        "/webhook-endpoints",
        json={"url": "https://example.com/hooks", "max_in_flight": 2},
    )
    assert response.status_code == 201
    created = response.json()
    assert created["url"] == "https://example.com/hooks"
    assert created["max_in_flight"] == 2
    assert created["secret"].startswith("whsec_")

    fetched = client.get(f"/webhook-endpoints/{created['id']}")
    assert fetched.status_code == 200
    assert "secret" not in fetched.json()
    assert fetched.json() == {k: v for k, v in created.items() if k != "secret"}


def test_each_endpoint_gets_its_own_secret(client: TestClient) -> None:
    body = {"url": "https://example.com/hooks"}
    a = client.post("/webhook-endpoints", json=body).json()
    b = client.post("/webhook-endpoints", json=body).json()
    assert a["secret"] != b["secret"]
    assert a["max_in_flight"] == 4  # the default


@pytest.mark.parametrize(
    "body",
    [
        {"url": "ftp://example.com"},
        {"url": "https://user:pw@example.com"},
        {"url": "https://example.com", "max_in_flight": 0},
        {"url": "https://example.com", "max_in_flight": 101},
        {"url": "https://example.com", "secret": "whsec_chosen"},
        {},
    ],
)
def test_invalid_endpoint_is_refused(client: TestClient, body: dict[str, Any]) -> None:
    assert client.post("/webhook-endpoints", json=body).status_code == 422


def test_unknown_endpoint_is_404(client: TestClient) -> None:
    assert client.get(f"/webhook-endpoints/{uuid4()}").status_code == 404


# --- delivery history -----------------------------------------------------------


def test_deliveries_show_every_attempt(
    client: TestClient,
    engine: Engine,
    seed_events: SeedEvents,
    make_endpoint: MakeEndpoint,
) -> None:
    endpoint = make_endpoint()
    [event_id] = seed_events(1, 1)
    assert client.get(f"/events/{event_id}/deliveries").json() == {
        "event_id": str(event_id),
        "fanned_out": False,
        "deliveries": [],
    }

    _drain(engine, Recorder(fail=True))
    with engine.begin() as conn:
        conn.execute(text("UPDATE webhook_deliveries SET next_attempt_at = now()"))
    _drain(engine, Recorder())

    body = client.get(f"/events/{event_id}/deliveries").json()
    assert body["fanned_out"] is True
    [delivery] = body["deliveries"]
    assert delivery["endpoint_id"] == str(endpoint.id)
    assert delivery["status"] == "delivered"
    assert delivery["attempts"] == 1
    assert [
        (a["attempt_number"], a["succeeded"], a["status_code"])
        for a in delivery["attempt_history"]
    ] == [(1, False, 500), (2, True, 200)]


def test_deliveries_of_unknown_event_is_404(client: TestClient) -> None:
    assert client.get(f"/events/{uuid4()}/deliveries").status_code == 404


# --- replay -----------------------------------------------------------------------


def test_replay_requeues_a_dead_delivery_with_fresh_attempts(
    client: TestClient,
    engine: Engine,
    seed_events: SeedEvents,
    make_endpoint: MakeEndpoint,
) -> None:
    endpoint = make_endpoint()
    [event_id] = seed_events(1, 1)
    _kill(engine)

    response = client.post(f"/events/{event_id}/replay")
    assert response.status_code == 202
    body = response.json()
    [delivery] = body["deliveries"]
    assert body["replayed"] == [delivery["id"]]
    assert (delivery["status"], delivery["attempts"]) == ("pending", 0)
    assert delivery["next_attempt_at"] is None
    assert delivery["last_error"] is None
    # The failed attempt is still in the history.
    assert len(delivery["attempt_history"]) == 1

    send = Recorder()
    _drain(engine, send)
    assert send.sent == [(endpoint.id, event_id)]
    [after] = client.get(f"/events/{event_id}/deliveries").json()["deliveries"]
    assert after["status"] == "delivered"
    # Attempt numbers start again after a replay.
    assert [a["attempt_number"] for a in after["attempt_history"]] == [1, 1]


def test_replay_resends_a_delivered_event(
    client: TestClient,
    engine: Engine,
    seed_events: SeedEvents,
    make_endpoint: MakeEndpoint,
) -> None:
    """For a customer who lost data. webhook-id is the same, so a receiver
    that dedupes and still has the event will drop it."""
    make_endpoint()
    [event_id] = seed_events(1, 1)
    _drain(engine, Recorder())
    assert client.post(f"/events/{event_id}/replay").status_code == 202
    send = Recorder()
    _drain(engine, send)
    assert [e for _, e in send.sent] == [event_id]


def test_replay_leaves_a_pending_delivery_alone(
    client: TestClient,
    engine: Engine,
    seed_events: SeedEvents,
    make_endpoint: MakeEndpoint,
) -> None:
    """It's on its way; resetting it would only throw away its backoff."""
    make_endpoint()
    [event_id] = seed_events(1, 1)
    _drain(engine, Recorder(fail=True))  # one failure, backing off
    body = client.post(f"/events/{event_id}/replay").json()
    assert body["replayed"] == []
    [delivery] = body["deliveries"]
    assert (delivery["status"], delivery["attempts"]) == ("pending", 1)
    assert delivery["next_attempt_at"] is not None


def test_replaying_twice_queues_one_send(
    client: TestClient,
    engine: Engine,
    seed_events: SeedEvents,
    make_endpoint: MakeEndpoint,
) -> None:
    make_endpoint()
    [event_id] = seed_events(1, 1)
    _kill(engine)
    first = client.post(f"/events/{event_id}/replay").json()
    second = client.post(f"/events/{event_id}/replay").json()
    assert len(first["replayed"]) == 1
    assert second["replayed"] == []
    send = Recorder()
    _drain(engine, send)
    assert len(send.sent) == 1


def test_replay_to_one_endpoint(
    client: TestClient,
    engine: Engine,
    seed_events: SeedEvents,
    make_endpoint: MakeEndpoint,
) -> None:
    a, b = make_endpoint(), make_endpoint()
    [event_id] = seed_events(1, 1)
    _kill(engine)

    body = client.post(
        f"/events/{event_id}/replay", params={"endpoint_id": str(b.id)}
    ).json()
    [delivery] = body["deliveries"]
    assert delivery["endpoint_id"] == str(b.id)
    send = Recorder()
    _drain(engine, send)
    assert send.sent == [(b.id, event_id)]
    statuses = {
        d["endpoint_id"]: d["status"]
        for d in client.get(f"/events/{event_id}/deliveries").json()["deliveries"]
    }
    assert statuses == {str(a.id): "dead", str(b.id): "delivered"}


def test_replay_to_every_endpoint_by_default(
    client: TestClient,
    engine: Engine,
    seed_events: SeedEvents,
    make_endpoint: MakeEndpoint,
) -> None:
    make_endpoint()
    make_endpoint()
    [event_id] = seed_events(1, 1)
    _kill(engine)
    body = client.post(f"/events/{event_id}/replay").json()
    assert len(body["replayed"]) == 2
    assert _statuses(body) == ["pending", "pending"]


def test_replayed_event_blocks_later_ones_until_it_is_sent(
    client: TestClient,
    engine: Engine,
    seed_events: SeedEvents,
    make_endpoint: MakeEndpoint,
) -> None:
    """Ordering still holds for what is pending: a replayed `approved` goes
    out before a still-pending `captured` of the same authorization."""
    make_endpoint()
    first, second = seed_events(2, 1)
    with Session(engine) as s:
        fan_out(s, limit=10)
    # first dies; second waits behind nothing and would go next...
    with Session(engine) as s:
        deliver_batch(
            s, Recorder(fail=True), limit=1, max_backoff_seconds=1, max_attempts=1
        )
    # ...but first is replayed before second is sent.
    client.post(f"/events/{first}/replay")
    send = Recorder()
    _drain(engine, send)
    assert [e for _, e in send.sent] == [first, second]


def test_replay_of_unknown_event_is_404(client: TestClient) -> None:
    assert client.post(f"/events/{uuid4()}/replay").status_code == 404


def test_replay_to_an_endpoint_that_never_got_the_event_is_404(
    client: TestClient,
    engine: Engine,
    seed_events: SeedEvents,
    make_endpoint: MakeEndpoint,
) -> None:
    make_endpoint()
    [event_id] = seed_events(1, 1)
    _kill(engine)
    later = make_endpoint()
    for endpoint_id in (later.id, uuid4()):
        response = client.post(
            f"/events/{event_id}/replay", params={"endpoint_id": str(endpoint_id)}
        )
        assert response.status_code == 404
        assert "never sent" in response.json()["detail"]


def test_replay_before_fan_out_is_409(
    client: TestClient, seed_events: SeedEvents
) -> None:
    """Still in the outbox: it will reach every endpoint without a replay."""
    [event_id] = seed_events(1, 1)
    response = client.post(f"/events/{event_id}/replay")
    assert response.status_code == 409


def test_replay_with_malformed_ids_is_422(client: TestClient) -> None:
    assert client.post("/events/not-a-uuid/replay").status_code == 422
    response = client.post(f"/events/{uuid4()}/replay", params={"endpoint_id": "nope"})
    assert response.status_code == 422


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/hooks",
        "https://example.com:444/hooks",
        "https://example.com/hooks/other",
        "https://example.com/hooks?extra=1",
        "https://example.com/hooks#fragment",
        "https://example.com.other.test/hooks",
        "http://127.0.0.1:9000/events",
    ],
)
def test_unapproved_destination_is_refused_before_registration(
    client: TestClient, engine: Engine, url: str
) -> None:
    response = client.post("/webhook-endpoints", json={"url": url})
    assert response.status_code == 403
    assert response.json() == {"detail": "Webhook destination not allowed"}
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM webhook_endpoints")) == 0


def test_replay_cannot_bypass_revocation(
    client: TestClient, engine: Engine, seed_events: SeedEvents
) -> None:
    url = "https://example.com/hooks"
    assert client.post("/webhook-endpoints", json={"url": url}).status_code == 201
    [event_id] = seed_events(1, 1)
    _drain(engine, Recorder())
    assert client.post(f"/events/{event_id}/replay").status_code == 202

    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("revoked destination contacted")

    with httpx.Client(transport=httpx.MockTransport(unexpected)) as http:
        send = make_sender(http, "test", allowed_urls=frozenset())
        _drain(engine, send, max_attempts=1)
    [delivery] = client.get(f"/events/{event_id}/deliveries").json()["deliveries"]
    assert delivery["status"] == "dead"
    attempt = delivery["attempt_history"][-1]
    assert attempt["status_code"] is None
    assert attempt["error"] == "DeliveryError: Webhook destination not allowed"


@pytest.mark.parametrize("action", ["complete", "cancel"])
def test_rotation_signs_replays_with_the_keys_for_each_phase(
    client: TestClient,
    engine: Engine,
    seed_events: SeedEvents,
    json_logs: Callable[[], list[dict[str, Any]]],
    action: str,
) -> None:
    url = "https://example.com/hooks"
    created = client.post("/webhook-endpoints", json={"url": url})
    assert created.headers["cache-control"] == "no-store"
    original = created.json()["secret"]
    path = f"/webhook-endpoints/{created.json()['id']}"
    [event] = seed_events(1, 1)
    requests: list[httpx.Request] = []

    def receive(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(204)

    with httpx.Client(transport=httpx.MockTransport(receive)) as http:
        send = make_sender(http, "test", allowed_urls=frozenset({url}))
        _drain(engine, send)
        response = client.post(f"{path}/rotations")
        assert response.status_code == 201
        assert response.headers["cache-control"] == "no-store"
        rotation_id = response.json()["rotation_id"]
        replacement = response.json()["secret"]
        assert replacement != original
        metadata = client.get(path)
        assert metadata.json()["pending_rotation_id"] == rotation_id
        assert metadata.json()["active_rotation_id"] is None
        assert original not in metadata.text and replacement not in metadata.text
        assert client.post(f"{path}/rotations").status_code == 409
        assert client.post(f"/events/{event}/replay").status_code == 202
        _drain(engine, send)

        finish = f"{path}/rotations/{rotation_id}"
        assert client.post(finish, json={"action": action}).status_code == 204
        assert client.post(finish, json={"action": action}).status_code == 409
        final = client.get(path).json()
        assert final["pending_rotation_id"] is None
        assert final["active_rotation_id"] == (
            rotation_id if action == "complete" else None
        )
        assert client.post(f"/events/{event}/replay").status_code == 202
        _drain(engine, send)

    before, overlap, after = requests
    assert before.content == overlap.content == after.content
    assert verify(original, before.headers, before.content) == str(event)
    for key in (original, replacement):
        assert verify(key, overlap.headers, overlap.content) == str(event)
    active, retired = (
        (replacement, original) if action == "complete" else (original, replacement)
    )
    assert verify(active, after.headers, after.content) == str(event)
    with pytest.raises(InvalidSignature):
        verify(retired, after.headers, after.content)
    for key in (original, replacement):
        assert key not in str(final)
        assert key not in str(json_logs())


def test_stale_or_foreign_rotation_cannot_change_another_key(
    client: TestClient, make_endpoint: MakeEndpoint
) -> None:
    path = f"/webhook-endpoints/{make_endpoint().id}"
    other = f"/webhook-endpoints/{make_endpoint().id}"
    old = client.post(f"{path}/rotations").json()["rotation_id"]
    cancel = {"action": "cancel"}
    assert client.post(f"{path}/rotations/{old}", json=cancel).status_code == 204
    current = client.post(f"{path}/rotations").json()["rotation_id"]
    complete = {"action": "complete"}
    assert client.post(f"{path}/rotations/{old}", json=complete).status_code == 409
    assert client.post(f"{other}/rotations/{current}", json=complete).status_code == 409
    assert (
        client.post(
            f"/webhook-endpoints/{uuid4()}/rotations/{current}", json=complete
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"{path}/rotations/{current}", json={"action": "invalid"}
        ).status_code
        == 422
    )
    assert client.get(path).json()["pending_rotation_id"] == current


def test_corrupted_replacement_cannot_overwrite_working_secret(
    client: TestClient, engine: Engine, make_endpoint: MakeEndpoint
) -> None:
    endpoint = make_endpoint()
    path = f"/webhook-endpoints/{endpoint.id}/rotations"
    started = client.post(path).json()
    finish = f"{path}/{started['rotation_id']}"
    with engine.begin() as conn:
        active, pending = conn.execute(
            text("SELECT secret, pending_secret FROM webhook_endpoints")
        ).one()
        assert endpoint.secret not in active
        assert started["secret"] not in pending
        conn.execute(text("UPDATE webhook_endpoints SET pending_secret = secret"))
    with pytest.raises(UnreadableSecret):
        client.post(finish, json={"action": "complete"})
    assert client.post(finish, json={"action": "cancel"}).status_code == 204
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT secret, pending_secret FROM webhook_endpoints")
        ).one()
        assert tuple(row) == (active, None)


def test_transport_failure_history_omits_private_details(
    client: TestClient,
    engine: Engine,
    seed_events: SeedEvents,
    make_endpoint: MakeEndpoint,
    json_logs: Callable[[], list[dict[str, Any]]],
) -> None:
    token = secrets.token_urlsafe(32)
    url = f"https://example.com/hooks/{token}"
    make_endpoint(url)
    [event_id] = seed_events(1, 1)

    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError(
            f"bad response from {request.url}", request=request
        )

    with delivery_client(1, transport=httpx.MockTransport(fail)) as http:
        send = make_sender(http, "test", allowed_urls=frozenset({url}))
        _drain(engine, send, max_attempts=1)

    response = client.get(f"/events/{event_id}/deliveries")
    assert response.status_code == 200
    assert token not in response.text
    assert token not in str(json_logs())
    [delivery] = response.json()["deliveries"]
    assert delivery["status"] == "dead"
    [attempt] = delivery["attempt_history"]
    assert attempt["status_code"] is None
    assert (
        delivery["last_error"]
        == attempt["error"]
        == "DeliveryError: RemoteProtocolError"
    )
    with engine.connect() as conn:
        assert (
            conn.scalar(text("SELECT last_error FROM webhook_deliveries"))
            == delivery["last_error"]
        )
        assert (
            conn.scalar(text("SELECT error FROM webhook_delivery_attempts"))
            == attempt["error"]
        )
