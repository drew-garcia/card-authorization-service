"""The HTTP sender and backoff schedule, with no database or network.

httpx.MockTransport answers requests with a function instead of a server,
so these tests see exactly what the worker would send.
"""

import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest

from authz.services.delivery import DeliveryError, OutboxMessage, backoff_seconds
from authz.workers.delivery import make_sender

URL = "http://customer.test/events"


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


def test_posts_the_event_with_its_id_as_dedupe_header() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    message = _message()
    with _sender(httpx.MockTransport(handler)) as client:
        make_sender(client, URL, "w1")(message)

    [request] = seen
    assert request.method == "POST"
    assert str(request.url) == URL
    assert request.headers["X-Event-Id"] == str(message.id)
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


@pytest.mark.parametrize("status", [200, 201, 202, 204])
def test_any_2xx_is_success(status: int) -> None:
    transport = httpx.MockTransport(lambda _r: httpx.Response(status))
    with _sender(transport) as client:
        make_sender(client, URL, "w1")(_message())


@pytest.mark.parametrize("status", [301, 302, 400, 404, 409, 429, 500, 503])
def test_non_2xx_is_a_failure(status: int) -> None:
    """Redirects included: httpx doesn't follow them by default, and a
    webhook that moved should be reconfigured, not chased."""
    transport = httpx.MockTransport(lambda _r: httpx.Response(status))
    with _sender(transport) as client, pytest.raises(DeliveryError, match=str(status)):
        make_sender(client, URL, "w1")(_message())


@pytest.mark.parametrize(
    "error", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow")]
)
def test_transport_errors_become_delivery_errors(error: httpx.HTTPError) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise error

    with _sender(httpx.MockTransport(handler)) as client, pytest.raises(DeliveryError):
        make_sender(client, URL, "w1")(_message())


def test_backoff_doubles_from_two_seconds() -> None:
    assert [backoff_seconds(n, 3_600) for n in range(1, 6)] == [2, 4, 8, 16, 32]


def test_backoff_is_capped() -> None:
    assert backoff_seconds(12, 3_600) == 3_600
    assert backoff_seconds(10_000, 60) == 60  # no overflow: Python ints are unbounded
