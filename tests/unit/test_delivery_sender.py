"""The signed HTTP sender and backoff schedule, with no database or network.

httpx.MockTransport answers requests with a function instead of a server,
so these tests see exactly what the worker would send.
"""

import dataclasses
import json
import secrets
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier
from typing import Any
from uuid import uuid4

import httpx
import pytest
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanContext, SpanKind, StatusCode
from standardwebhooks.webhooks import Webhook

from authz.services.delivery import (
    DeliveryError,
    Endpoint,
    OutboxMessage,
    Send,
    backoff_seconds,
)
from authz.services.signing import generate_secret, verify
from authz.tracing import instrument_httpx_client
from authz.workers.delivery import delivery_client, event_body, make_sender

URL = "http://customer.test/events"
JsonLogs = Callable[[], list[dict[str, Any]]]


def _ctx(span: ReadableSpan) -> SpanContext:
    """A finished span's context (Optional in the SDK's types, never None here)."""
    ctx = span.context
    assert ctx is not None
    return ctx


def _approved_sender(client: httpx.Client) -> Send:
    return make_sender(client, "w1", allowed_urls=frozenset({URL}))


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
        assert _approved_sender(client)(endpoint, message) == 204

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
        _approved_sender(client)(endpoint, message)
    [request] = seen
    assert request.content == event_body(message)
    headers = dict(request.headers)
    assert verify(endpoint.secret, headers, request.content) == str(message.id)
    Webhook(endpoint.secret).verify(request.content, headers)


def test_each_endpoint_gets_its_own_signature() -> None:
    seen, transport = _capture()
    a, b, message = _endpoint(), _endpoint(), _message()
    with _sender(transport) as client:
        send = _approved_sender(client)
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
        send = _approved_sender(client)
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
        assert _approved_sender(client)(_endpoint(), _message()) == status


@pytest.mark.parametrize("status", [301, 302, 400, 401, 404, 409, 429, 500, 503])
def test_non_2xx_is_a_failure_with_its_status(status: int) -> None:
    """Redirects included: httpx doesn't follow them by default, and a
    webhook that moved should be reconfigured, not chased."""
    transport = httpx.MockTransport(lambda _r: httpx.Response(status))
    with (
        _sender(transport) as client,
        pytest.raises(DeliveryError, match=str(status)) as e,
    ):
        _approved_sender(client)(_endpoint(), _message())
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
        _approved_sender(client)(_endpoint(), _message())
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
        assert _approved_sender(client)(_endpoint(), _message()) == 200


def test_backoff_doubles_from_two_seconds() -> None:
    assert [backoff_seconds(n, 3_600) for n in range(1, 6)] == [2, 4, 8, 16, 32]


def test_backoff_is_capped() -> None:
    assert backoff_seconds(12, 3_600) == 3_600
    assert backoff_seconds(10_000, 60) == 60  # no overflow: Python ints are unbounded


# --- Request ID: header and log lines ---------------------------------------


def test_the_events_request_id_is_sent_as_a_header() -> None:
    seen, transport = _capture()
    message = dataclasses.replace(_message(), request_id="req-abc")
    with _sender(transport) as client:
        _approved_sender(client)(_endpoint(), message)
    [request] = seen
    assert request.headers["X-Request-ID"] == "req-abc"


def test_the_header_is_not_part_of_the_signed_body() -> None:
    """The customer-facing body is the same with or without a request ID."""
    message = _message()
    assert event_body(dataclasses.replace(message, request_id="r1")) == event_body(
        message
    )


def test_an_event_without_a_request_id_sends_no_header() -> None:
    """Events written before the column existed have none."""
    seen, transport = _capture()
    with _sender(transport) as client:
        _approved_sender(client)(_endpoint(), _message())
    [request] = seen
    assert "X-Request-ID" not in request.headers


def test_a_delivered_attempt_logs_one_line_with_the_events_request_id(
    json_logs: JsonLogs,
) -> None:
    _, transport = _capture()
    endpoint = _endpoint()
    message = dataclasses.replace(_message(), request_id="req-ok", attempts=2)
    with _sender(transport) as client:
        _approved_sender(client)(endpoint, message)

    [line] = [ln for ln in json_logs() if ln["logger"] == "authz.workers.delivery"]
    assert line["msg"] == "webhook delivered"
    assert line["level"] == "INFO"
    assert line["request_id"] == "req-ok"
    assert line["event_id"] == str(message.id)
    assert line["event_type"] == "authorization.captured"
    assert line["authorization_id"] == str(message.aggregate_id)
    assert line["endpoint_id"] == str(endpoint.id)
    assert line["attempt"] == 3
    assert line["status_code"] == 204
    assert line["duration_ms"] >= 0
    # The endpoint URL can hold a token, so it's never logged.
    assert URL not in json.dumps(line)


def test_a_failed_attempt_logs_a_warning_with_the_status(json_logs: JsonLogs) -> None:
    transport = httpx.MockTransport(lambda _r: httpx.Response(503))
    message = dataclasses.replace(_message(), request_id="req-503")
    with _sender(transport) as client, pytest.raises(DeliveryError):
        _approved_sender(client)(_endpoint(), message)

    [line] = [ln for ln in json_logs() if ln["logger"] == "authz.workers.delivery"]
    assert line["msg"] == "webhook delivery failed"
    assert line["level"] == "WARNING"
    assert line["request_id"] == "req-503"
    assert line["status_code"] == 503
    assert line["error"] == "HTTP 503"


def test_a_transport_error_logs_a_warning_without_a_status(
    json_logs: JsonLogs,
) -> None:
    def handler(_r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    message = dataclasses.replace(_message(), request_id="req-down")
    with (
        _sender(httpx.MockTransport(handler)) as client,
        pytest.raises(DeliveryError),
    ):
        _approved_sender(client)(_endpoint(), message)

    [line] = [ln for ln in json_logs() if ln["logger"] == "authz.workers.delivery"]
    assert line["request_id"] == "req-down"
    assert line["status_code"] is None
    assert line["error"] == "ConnectError"


# --- Tracing ------------------------------------------------------------------

TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
TRACE_ID = 0x0AF7651916CD43DD8448EB211C80319C


def _traced_message(**changes: Any) -> OutboxMessage:
    return dataclasses.replace(_message(), **{"traceparent": TRACEPARENT, **changes})


def test_the_delivery_span_joins_the_trace_stored_on_the_event(
    spans: InMemorySpanExporter,
) -> None:
    seen, transport = _capture()
    endpoint, message = _endpoint(), _traced_message(attempts=2, request_id="req-7")
    with _sender(transport) as client:
        instrument_httpx_client(client)
        _approved_sender(client)(endpoint, message)

    by_name = {s.name: s for s in spans.get_finished_spans()}
    deliver = by_name["webhook.deliver authorization.captured"]
    assert deliver.kind == SpanKind.CONSUMER
    assert _ctx(deliver).trace_id == TRACE_ID
    assert deliver.parent is not None
    assert deliver.parent.span_id == 0xB7AD6B7169203331
    attributes = dict(deliver.attributes or {})
    assert attributes["authz.event_id"] == str(message.id)
    assert attributes["authz.endpoint_id"] == str(endpoint.id)
    assert attributes["authz.delivery_attempt"] == 3
    assert attributes["authz.request_id"] == "req-7"
    assert attributes["authz.webhook_status_code"] == 204
    assert deliver.status.status_code == StatusCode.UNSET

    # The HTTP POST is its child, and tells the customer about the trace.
    [http] = [s for s in spans.get_finished_spans() if s.kind == SpanKind.CLIENT]
    assert http.parent is not None and http.parent.span_id == _ctx(deliver).span_id
    _version, trace_id, span_id, _flags = seen[0].headers["traceparent"].split("-")
    assert int(trace_id, 16) == TRACE_ID
    assert int(span_id, 16) == _ctx(http).span_id


def test_traceparent_is_sent_but_not_signed() -> None:
    """The signed body is the customer contract; the header rides alongside."""
    seen, transport = _capture()
    endpoint, message = _endpoint(), _traced_message()
    with _sender(transport) as client:
        _approved_sender(client)(endpoint, message)
    [request] = seen
    assert request.content == event_body(message)
    verify(endpoint.secret, dict(request.headers), request.content)


def test_a_failed_delivery_marks_its_span_as_an_error(
    spans: InMemorySpanExporter,
) -> None:
    transport = httpx.MockTransport(lambda _request: httpx.Response(503))
    with _sender(transport) as client, pytest.raises(DeliveryError):
        _approved_sender(client)(_endpoint(), _traced_message())
    [deliver] = spans.get_finished_spans()
    assert deliver.status.status_code == StatusCode.ERROR
    assert dict(deliver.attributes or {})["authz.webhook_status_code"] == 503


def test_a_transport_error_marks_its_span_as_an_error(
    spans: InMemorySpanExporter,
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with _sender(httpx.MockTransport(refuse)) as client, pytest.raises(DeliveryError):
        _approved_sender(client)(_endpoint(), _traced_message())
    [deliver] = spans.get_finished_spans()
    assert deliver.status.status_code == StatusCode.ERROR
    assert "authz.webhook_status_code" not in dict(deliver.attributes or {})


def test_an_event_without_trace_context_starts_its_own_trace(
    spans: InMemorySpanExporter,
) -> None:
    """Events written before tracing (or with it off) are still delivered."""
    _seen, transport = _capture()
    with _sender(transport) as client:
        _approved_sender(client)(_endpoint(), _message())
    [deliver] = spans.get_finished_spans()
    assert deliver.parent is None
    assert _ctx(deliver).trace_id != TRACE_ID


def test_an_unsampled_authorization_leaves_its_delivery_unsampled(
    spans: InMemorySpanExporter,
) -> None:
    seen, transport = _capture()
    with _sender(transport) as client:
        instrument_httpx_client(client)
        _approved_sender(client)(
            _endpoint(), _traced_message(traceparent=TRACEPARENT[:-2] + "00")
        )
    assert spans.get_finished_spans() == ()
    # The customer still gets the (unsampled) context, as W3C intends.
    assert seen[0].headers["traceparent"].endswith("-00")


@pytest.mark.parametrize("attempts", [0, 3])
def test_revoked_destination_fails_without_http_or_url_disclosure(
    attempts: int, json_logs: JsonLogs
) -> None:
    seen, transport = _capture()
    with _sender(transport) as client:
        send = make_sender(client, "w1", allowed_urls=frozenset())
        with pytest.raises(DeliveryError, match="destination not allowed") as exc:
            send(_endpoint(), dataclasses.replace(_message(), attempts=attempts))
    assert exc.value.status_code is None
    assert not seen
    assert URL not in str(exc.value)
    assert URL not in json.dumps(json_logs())


def test_redirect_is_never_followed_even_if_client_would_follow() -> None:
    seen: list[str] = []

    def redirect(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(307, headers={"Location": "https://other.test/"})

    with (
        httpx.Client(
            transport=httpx.MockTransport(redirect), follow_redirects=True
        ) as client,
        pytest.raises(DeliveryError, match="307"),
    ):
        _approved_sender(client)(_endpoint(), _message())
    assert seen == [URL]


@pytest.mark.parametrize(
    "error_type",
    [httpx.RemoteProtocolError, httpx.ReadTimeout, httpx.InvalidURL, RuntimeError],
)
def test_transport_details_stay_out_of_logs_and_traces(
    error_type: type[Exception], json_logs: JsonLogs, spans: InMemorySpanExporter
) -> None:
    token = secrets.token_urlsafe(32)
    endpoint = dataclasses.replace(_endpoint(), url=f"{URL}/{token}?token={token}")

    def fail(request: httpx.Request) -> httpx.Response:
        raise error_type(f"problem contacting {request.url}")

    with delivery_client(1, transport=httpx.MockTransport(fail)) as client:
        send = make_sender(client, "test", allowed_urls=frozenset({endpoint.url}))
        with pytest.raises(DeliveryError) as failure:
            send(endpoint, _traced_message())

    assert str(failure.value) == error_type.__name__
    assert failure.value.status_code is None
    assert token not in str(json_logs())
    finished = spans.get_finished_spans()
    assert {span.kind for span in finished} == {SpanKind.CLIENT, SpanKind.CONSUMER}
    for span in finished:
        assert span.status.status_code == StatusCode.ERROR
        assert token not in span.to_json()


@pytest.mark.parametrize("status", [204, 307, 503])
def test_receiver_cookies_never_reach_other_deliveries_or_retries(status: int) -> None:
    first = _endpoint()
    other = dataclasses.replace(_endpoint(), url="http://customer.test/other")
    seen: list[httpx.Request] = []

    def receive(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(
                status,
                headers=[
                    ("Set-Cookie", "session=first; Path=/"),
                    ("set-cookie", "tenant=first; Path=/"),
                    ("Location", other.url),
                ],
            )
        return httpx.Response(204)

    with delivery_client(1, transport=httpx.MockTransport(receive)) as client:
        send = make_sender(
            client, "test", allowed_urls=frozenset({first.url, other.url})
        )
        message = _message()
        if status == 204:
            assert send(first, message) == status
        else:
            with pytest.raises(DeliveryError) as error:
                send(first, message)
            assert error.value.status_code == status
        assert send(other, message) == 204
        assert send(first, dataclasses.replace(message, attempts=1)) == 204
        assert [str(req.url) for req in seen] == [first.url, other.url, first.url]
        assert all("cookie" not in req.headers for req in seen)
        assert not client.cookies
        for endpoint, request in zip((first, other, first), seen, strict=True):
            verify(endpoint.secret, dict(request.headers), request.content)


def test_worker_drops_preexisting_cookie_headers() -> None:
    seen, transport = _capture()
    with delivery_client(1, transport=transport) as client:
        client.cookies.set("session", "unrelated", domain="customer.test")
        assert _approved_sender(client)(_endpoint(), _message()) == 204
    [request] = seen
    assert "cookie" not in request.headers


def test_concurrent_receivers_cannot_share_domain_cookies() -> None:
    endpoints = [
        dataclasses.replace(_endpoint(), url=f"https://{name}.customer.test/events")
        for name in ("one", "two")
    ]
    barrier = Barrier(2, timeout=10)

    def receive(request: httpx.Request) -> httpx.Response:
        assert "cookie" not in request.headers
        return httpx.Response(
            204,
            headers={
                "Set-Cookie": f"session={request.url.host}; Domain=customer.test; Path=/; Secure"
            },
        )

    with delivery_client(1, transport=httpx.MockTransport(receive)) as client:
        send = make_sender(
            client, "test", allowed_urls=frozenset(ep.url for ep in endpoints)
        )

        def deliver(endpoint: Endpoint) -> None:
            assert send(endpoint, _message()) == 204
            # Both receivers have replied before either thread sends again.
            barrier.wait()
            assert send(endpoint, _message()) == 204

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(deliver, endpoints))
        assert not client.cookies
