"""Trace context on outbox events, against real Postgres.

Each event stores the W3C traceparent of the span that wrote it, in the same
INSERT, so the delivery worker can put the webhook in the same trace. These
tests check what lands in the row: from an API request, from the hold expiry
batch, from no span at all, and that the database refuses junk.
"""

from collections.abc import Callable
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanContext, SpanKind
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from authz.schemas import AuthorizationDecided
from authz.services import outbox
from authz.settings import Settings
from authz.workers.hold_expiry import run_once

MakeCard = Callable[[int], str]
MakeHold = Callable[[str, int, int], str]

WINDOW_SECONDS = 3_600


def _ctx(span: ReadableSpan) -> SpanContext:
    """A finished span's context (Optional in the SDK's types, never None here)."""
    ctx = span.context
    assert ctx is not None
    return ctx


def _rows(engine: Engine) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT event_type, request_id, traceparent, tracestate"
                " FROM outbox_events ORDER BY created_at, id"
            )
        )
        return [dict(row._mapping) for row in rows]  # pyright: ignore[reportPrivateUsage]


def _trace_id(traceparent: str) -> int:
    return int(traceparent.split("-")[1], 16)


def _append(session: Session) -> None:
    payload = AuthorizationDecided(
        authorization_id=uuid4(),
        card_id=uuid4(),
        decision="declined",
        decline_reason="card_not_found",
        amount_cents=100,
        currency="USD",
        merchant_name="Corner Coffee",
        merchant_category_code="5814",
        network_request_id=f"net-{uuid4()}",
    )
    outbox.append_event(
        session,
        aggregate_type="authorization",
        aggregate_id=payload.authorization_id,
        event_type="authorization.declined",
        payload=payload,
    )


def test_an_event_written_inside_a_span_stores_that_span(engine: Engine) -> None:
    tracer = TracerProvider().get_tracer("test")
    with tracer.start_as_current_span("request") as span, Session(engine) as s:
        _append(s)
        s.commit()

    [row] = _rows(engine)
    ctx = span.get_span_context()
    version, trace_id, span_id, flags = row["traceparent"].split("-")
    assert (version, trace_id, span_id) == (
        "00",
        f"{ctx.trace_id:032x}",
        f"{ctx.span_id:016x}",
    )
    # Bit 0 is "sampled" (the SDK also sets bit 1, W3C level 2's "random").
    assert int(flags, 16) & 1
    assert row["tracestate"] is None


def test_an_event_written_outside_any_span_stores_none(engine: Engine) -> None:
    with Session(engine) as s:
        _append(s)
        s.commit()
    [row] = _rows(engine)
    assert row["traceparent"] is None
    assert row["tracestate"] is None


@pytest.mark.parametrize(
    ("column", "length"), [("traceparent", 129), ("tracestate", 513)]
)
def test_the_database_refuses_an_oversized_trace_context(
    engine: Engine, column: str, length: int
) -> None:
    """The app never writes one (inject_trace_context drops it); this is the
    database's own guard, like the request_id length check."""
    with engine.connect() as conn, pytest.raises(IntegrityError):
        conn.execute(
            text(
                "INSERT INTO outbox_events"
                " (id, aggregate_type, aggregate_id, event_type, payload, "
                f"{column})"
                " VALUES (:id, 'authorization', :agg, 'authorization.declined',"
                " '{}', :value)"
            ),
            {"id": uuid4(), "agg": uuid4(), "value": "x" * length},
        )


def test_an_authorization_event_carries_the_requests_server_span(
    client: TestClient, make_card: MakeCard, engine: Engine, spans: InMemorySpanExporter
) -> None:
    """The API side of the done criterion: the event's stored trace is the
    trace of the POST /authorizations that wrote it."""
    card_id = make_card(10_000)
    response = client.post(
        "/authorizations",
        json={
            "network_request_id": "net-trace-1",
            "card_id": card_id,
            "amount_cents": 1_234,
            "currency": "USD",
            "merchant_name": "Corner Coffee",
            "merchant_category_code": "5814",
        },
        headers={"X-Request-ID": "req-trace-1"},
    )
    assert response.status_code == 200

    [server] = [s for s in spans.get_finished_spans() if s.kind == SpanKind.SERVER]
    assert server.attributes is not None
    assert server.attributes["authz.request_id"] == "req-trace-1"
    [row] = _rows(engine)
    assert row["event_type"] == "authorization.approved"
    assert row["request_id"] == "req-trace-1"
    assert _trace_id(row["traceparent"]) == _ctx(server).trace_id


def test_a_caller_traceparent_is_continued(
    client: TestClient, make_card: MakeCard, engine: Engine, spans: InMemorySpanExporter
) -> None:
    """A network that traces can send its own traceparent; the swipe and its
    webhooks then sit inside the network's trace."""
    caller_trace = "4bf92f3577b34da6a3ce929d0e0e4736"
    card_id = make_card(10_000)
    response = client.post(
        "/authorizations",
        json={
            "network_request_id": "net-trace-2",
            "card_id": card_id,
            "amount_cents": 500,
            "currency": "USD",
            "merchant_name": "Corner Coffee",
            "merchant_category_code": "5814",
        },
        headers={
            "traceparent": f"00-{caller_trace}-00f067aa0ba902b7-01",
            # Baggage from the caller never reaches the database.
            "baggage": "user=alice@example.com",
        },
    )
    assert response.status_code == 200
    [row] = _rows(engine)
    assert _trace_id(row["traceparent"]) == int(caller_trace, 16)
    assert "alice" not in (row["tracestate"] or "")


def test_expired_hold_events_carry_their_batch_span(
    engine: Engine,
    make_card: MakeCard,
    make_hold: MakeHold,
    spans: InMemorySpanExporter,
) -> None:
    card_id = make_card(100_000)
    make_hold(card_id, 3_000, WINDOW_SECONDS + 60)
    make_hold(card_id, 2_000, WINDOW_SECONDS + 60)
    settings = Settings(
        database_url="unused",
        redis_url="unused",
        hold_expiry_seconds=WINDOW_SECONDS,
        hold_expiry_batch_size=100,
    )  # pyright: ignore[reportCallIssue]

    assert run_once(engine, settings) == 2

    [batch] = [s for s in spans.get_finished_spans() if s.name == "hold_expiry.batch"]
    assert batch.attributes is not None
    assert batch.attributes["authz.holds_expired"] == 2
    expired = [r for r in _rows(engine) if r["event_type"] == "authorization.expired"]
    assert len(expired) == 2
    for row in expired:
        assert _trace_id(row["traceparent"]) == _ctx(batch).trace_id
        assert row["request_id"] == batch.attributes["authz.request_id"]
