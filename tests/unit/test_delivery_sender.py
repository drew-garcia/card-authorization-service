"""The signed HTTP sender and backoff schedule, with no database or network.

httpx.MockTransport answers requests with a function instead of a server,
so these tests see exactly what the worker would send.
"""

import json
import time
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from standardwebhooks.webhooks import Webhook

from authz.services.delivery import (
    DeliveryError,
    Endpoint,
    OutboxMessage,
    backoff_seconds,
)
from authz.services.signing import generate_secret, verify
from authz.workers.delivery import event_body, make_sender

URL = "http://customer.test/events"


def _endpoint() -> Endpoint:
    return Endpoint(id=uuid4(), url=URL, secret=generate_secret())


def _message() -> OutboxMessage:
    return OutboxMessage(
        id=uuid4(),
        aggregate_type="authorization",
        aggregate_id=uuid4(),
        event_type="authorization.captured",
        payload={"capture_id": "c1", "amount_cents": 1234},
        created_at=datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
        attempts=0,
    )


def _sender(handler: httpx.MockTransport) -> httpx.Client:
    return httpx.Client(transport=handler)


def _capture() -> tuple[list[httpx.Request], httpx.MockTransport]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request.read()  # the body is streamed; load it so tests can look
        seen.append(request)
        return httpx.Response(204)

    return seen, httpx.MockTransport(handler)


def test_posts_the_event_signed_with_standard_webhooks_headers() -> None:
    seen, transport = _capture()
    endpoint, message = _endpoint(), _message()
    with _sender(transport) as client:
        assert make_sender(client, "w1")(endpoint, message) == 204

    [request] = seen
    assert request.method == "POST"
    assert str(request.url) == URL
    assert request.headers["webhook-id"] == str(message.id)
    assert abs(int(request.headers["webhook-timestamp"]) - time.time()) < 5
    assert request.headers["webhook-signature"].startswith("v1,")
    assert request.headers["Content-Type"] == "application/json"
    assert request.headers["X-Event-Type"] == "authorization.captured"
    assert request.headers["User-Agent"] == "authz-delivery/w1"
    assert json.loads(request.content) == {
        "id": str(message.id),
        "aggregate_type": "authorization",
        "aggregate_id": str(message.aggregate_id),
        "event_type": "authorization.captured",
        "created_at": "2026-12-02T12:00:00+00:00",
        "payload": {"capture_id": "c1", "amount_cents": 1234},
    }


def test_signature_covers_the_exact_bytes_sent() -> None:
    """What the receiver gets verifies, with our verify() and the reference."""
    seen, transport = _capture()
    endpoint, message = _endpoint(), _message()
    with _sender(transport) as client:
        make_sender(client, "w1")(endpoint, message)
    [request] = seen
    assert request.content == event_body(message)
    headers = dict(request.headers)
    assert verify(endpoint.secret, headers, request.content) == str(message.id)
    Webhook(endpoint.secret).verify(request.content, headers)


def test_each_endpoint_gets_its_own_signature() -> None:
    seen, transport = _capture()
    a, b, message = _endpoint(), _endpoint(), _message()
    with _sender(transport) as client:
        send = make_sender(client, "w1")
        send(a, message)
        send(b, message)
    assert seen[0].headers["webhook-signature"] != seen[1].headers["webhook-signature"]
    verify(b.secret, dict(seen[1].headers), seen[1].content)


def test_every_attempt_is_signed_afresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """A retry an hour later carries a new timestamp, so it passes the
    receiver's five-minute freshness check; the id stays the same."""
    seen, transport = _capture()
    endpoint, message = _endpoint(), _message()
    clock = [1_800_000_000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    with _sender(transport) as client:
        send = make_sender(client, "w1")
        send(endpoint, message)
        clock[0] += 3_600
        send(endpoint, message)
    first, retry = seen
    assert first.headers["webhook-id"] == retry.headers["webhook-id"]
    assert int(retry.headers["webhook-timestamp"]) == 1_800_003_600
    verify(endpoint.secret, dict(retry.headers), retry.content, now=clock[0])


@pytest.mark.parametrize("status", [200, 201, 202, 204])
def test_any_2xx_is_success(status: int) -> None:
    transport = httpx.MockTransport(lambda _r: httpx.Response(status))
    with _sender(transport) as client:
        assert make_sender(client, "w1")(_endpoint(), _message()) == status


@pytest.mark.parametrize("status", [301, 302, 400, 401, 404, 409, 429, 500, 503])
def test_non_2xx_is_a_failure_with_its_status(status: int) -> None:
    """Redirects included: httpx doesn't follow them by default, and a
    webhook that moved should be reconfigured, not chased."""
    transport = httpx.MockTransport(lambda _r: httpx.Response(status))
    with (
        _sender(transport) as client,
        pytest.raises(DeliveryError, match=str(status)) as e,
    ):
        make_sender(client, "w1")(_endpoint(), _message())
    assert e.value.status_code == status


@pytest.mark.parametrize(
    "error", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow")]
)
def test_transport_errors_become_delivery_errors(error: httpx.HTTPError) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise error

    with (
        _sender(httpx.MockTransport(handler)) as client,
        pytest.raises(DeliveryError) as e,
    ):
        make_sender(client, "w1")(_endpoint(), _message())
    assert e.value.status_code is None


def test_response_body_is_never_read() -> None:
    """Only the status matters; a huge reply mustn't be buffered."""

    def endless() -> object:
        while True:
            yield b"x" * 65_536

    transport = httpx.MockTransport(
        lambda _r: httpx.Response(200, content=endless())  # pyright: ignore[reportArgumentType]
    )
    with _sender(transport) as client:
        assert make_sender(client, "w1")(_endpoint(), _message()) == 200


def test_backoff_doubles_from_two_seconds() -> None:
    assert [backoff_seconds(n, 3_600) for n in range(1, 6)] == [2, 4, 8, 16, 32]


def test_backoff_is_capped() -> None:
    assert backoff_seconds(12, 3_600) == 3_600
    assert backoff_seconds(10_000, 60) == 60  # no overflow: Python ints are unbounded
