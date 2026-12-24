"""One trace per swipe, from the API request to the customer's webhook handler.

The done criterion for tracing, against the real thing: `uvicorn --workers 4`,
a delivery worker process and the fake customer, each exporting spans over
OTLP/HTTP, as they do to Jaeger in Compose. Here they export to a tiny
collector in this test instead, which decodes what it receives, so the test
can check the traces themselves rather than a UI.

For every one of 50 concurrent swipes, the same trace must hold: the API's
server span (tagged with the swipe's request ID), its SQL and Redis spans,
the delivery worker's webhook.deliver span, its HTTP POST, and the fake
customer's server span for that POST. The API and the worker never share
memory: the context crosses the database on the outbox row, then the wire in
the traceparent header. With 50 at once, a context leaking between threads
or requests would put some swipe's webhook in another swipe's trace, and
the isolation check catches it.
"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from opentelemetry.proto.common.v1.common_pb2 import AnyValue
from opentelemetry.proto.trace.v1.trace_pb2 import Span as ProtoSpan
from simulator.client import api_headers
from sqlalchemy import Engine, text

from authz.schemas import WebhookEndpointCreated
from authz.services.webhook_secrets import get_webhook_cipher

MakeCard = Callable[[int], str]
MakeEndpoint = Callable[..., WebhookEndpointCreated]
# The concurrency conftest's fixture types (a conftest can't be imported).
StartServer = Callable[..., AbstractContextManager[tuple[str, Path]]]
StartCustomer = Callable[..., AbstractContextManager[str]]

SWIPES = 50
# Two swipes per card: under the production velocity limit (5 per 10
# minutes), so every swipe is approved and the real limits still run.
CARDS = 25
BALANCE_CENTS = 1_000_000
TIMEOUT_SECONDS = 60
# Export each batch after 100 ms, not the default 5 s, so the test isn't
# waiting on timers.
TRACING_ENV = {"OTEL_BSP_SCHEDULE_DELAY": "100"}


@dataclass(frozen=True)
class SpanRecord:
    service: str
    trace_id: str
    span_id: str
    parent_span_id: str
    name: str
    kind: int
    attributes: dict[str, Any]


def _value(v: AnyValue) -> Any:
    kind = v.WhichOneof("value")
    return getattr(v, kind) if kind else None


class Collector:
    """An OTLP/HTTP receiver (POST /v1/traces, protobuf) that keeps every span."""

    def __init__(self) -> None:
        self.spans: list[SpanRecord] = []
        self._lock = threading.Lock()
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # the stdlib's naming
                body = self.rfile.read(int(self.headers["Content-Length"]))
                collector.receive(body)
                self.send_response(200)
                self.send_header("Content-Type", "application/x-protobuf")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:
                pass  # quiet

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def receive(self, body: bytes) -> None:
        request = ExportTraceServiceRequest.FromString(body)
        records: list[SpanRecord] = []
        for resource_spans in request.resource_spans:
            resource = {
                kv.key: _value(kv.value) for kv in resource_spans.resource.attributes
            }
            for scope_spans in resource_spans.scope_spans:
                for span in scope_spans.spans:
                    records.append(
                        SpanRecord(
                            service=resource.get("service.name", ""),
                            trace_id=span.trace_id.hex(),
                            span_id=span.span_id.hex(),
                            parent_span_id=span.parent_span_id.hex(),
                            name=span.name,
                            kind=span.kind,
                            attributes={
                                kv.key: _value(kv.value) for kv in span.attributes
                            },
                        )
                    )
        with self._lock:
            self.spans.extend(records)

    def snapshot(self) -> list[SpanRecord]:
        with self._lock:
            return list(self.spans)


@pytest.fixture
def collector() -> Iterator[Collector]:
    c = Collector()
    thread = threading.Thread(target=c.server.serve_forever, daemon=True)
    thread.start()
    yield c
    c.server.shutdown()
    c.server.server_close()


def _stop(proc: subprocess.Popen[bytes]) -> None:
    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


def _swipe_body(card_id: str, i: int) -> dict[str, Any]:
    return {
        "network_request_id": f"otel-net-{i}-{uuid4().hex[:6]}",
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
                    json=_swipe_body(card_ids[i % len(card_ids)], i),
                    headers={"X-Request-ID": f"otel-{run}-{i}"},
                )
                for i in range(SWIPES)
            )
        )


def _undelivered(engine: Engine) -> int:
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT COUNT(*) FROM outbox_events o WHERE NOT EXISTS"
                " (SELECT 1 FROM webhook_deliveries d"
                "  WHERE d.event_id = o.id AND d.status = 'delivered')"
            )
        ).scalar_one()


def _complete(spans: list[SpanRecord], request_ids: set[str]) -> bool:
    """Every swipe's customer-side span has arrived (the last to be exported)."""
    by_trace: dict[str, set[str]] = defaultdict(set)
    for s in spans:
        by_trace[s.trace_id].add(s.service)
    roots = {
        s.attributes["authz.request_id"]: s.trace_id
        for s in spans
        if s.service == "authz-api" and "authz.request_id" in s.attributes
    }
    return request_ids <= roots.keys() and all(
        {"authz-delivery", "fake-customer"} <= by_trace[roots[r]] for r in request_ids
    )


def test_one_trace_links_each_authorization_to_its_webhook(
    collector: Collector,
    start_server: StartServer,
    start_customer: StartCustomer,
    customer_secret: str,
    server_env_default_limits: dict[str, str],
    engine: Engine,
    make_card: MakeCard,
    make_endpoint: MakeEndpoint,
    test_database_url: str,
    tmp_path: Path,
) -> None:
    tracing = {**TRACING_ENV, "OTEL_EXPORTER_OTLP_ENDPOINT": collector.url}
    card_ids = [make_card(BALANCE_CENTS) for _ in range(CARDS)]
    run = uuid4().hex[:8]
    worker_log = tmp_path / "delivery.log"
    with (
        start_customer(env=tracing) as customer_url,
        start_server(workers=4, env={**server_env_default_limits, **tracing}) as (
            api_url,
            _api_log,
        ),
    ):
        endpoint = make_endpoint(f"{customer_url}/events", 8)
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE webhook_endpoints SET secret = :s WHERE id = :id"),
                {
                    "s": get_webhook_cipher().encrypt(
                        customer_secret, endpoint.id, None
                    ),
                    "id": endpoint.id,
                },
            )

        responses = asyncio.run(_swipe_all(api_url, card_ids, run))
        assert [r.status_code for r in responses] == [200] * SWIPES
        assert all(r.json()["decision"] == "approved" for r in responses)
        authorization_ids = {
            f"otel-{run}-{i}": r.json()["authorization_id"]
            for i, r in enumerate(responses)
        }

        with worker_log.open("w") as log:
            worker = subprocess.Popen(
                [sys.executable, "-m", "authz.workers.delivery"],
                env={
                    **os.environ,
                    **tracing,
                    "DATABASE_URL": test_database_url,
                    "WEBHOOK_ALLOWED_URLS": json.dumps([f"{customer_url}/events"]),
                    "REDIS_URL": server_env_default_limits["REDIS_URL"],
                    "DELIVERY_POLL_INTERVAL_SECONDS": "0.05",
                },
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        try:
            deadline = time.monotonic() + TIMEOUT_SECONDS
            while _undelivered(engine) and time.monotonic() < deadline:
                assert worker.poll() is None, worker_log.read_text()
                time.sleep(0.05)
            assert _undelivered(engine) == 0, "timed out waiting for deliveries"
            while not _complete(collector.snapshot(), set(authorization_ids)):
                assert time.monotonic() < deadline, "timed out waiting for spans"
                time.sleep(0.1)
        finally:
            _stop(worker)
            # A clean exit: SIGTERM finishes the batch and flushes the spans.
            assert worker.returncode == 0, worker_log.read_text()

    spans = collector.snapshot()
    by_trace: dict[str, list[SpanRecord]] = defaultdict(list)
    for s in spans:
        by_trace[s.trace_id].append(s)
    by_id = {s.span_id: s for s in spans}

    # No trace of their own for the worker's poll queries or the claim and
    # fan-out SQL (the sampler drops parentless client spans): every root is
    # a request the API or the customer served, and only swipes (plus the
    # fixtures' readiness probes) are among them.
    roots = [s for s in spans if not s.parent_span_id]
    assert {(s.service, s.name) for s in roots} <= {
        ("authz-api", "POST /authorizations"),
        ("authz-api", "GET /openapi.json"),
        ("fake-customer", "GET /openapi.json"),
    }, sorted({(s.service, s.name, s.kind) for s in roots})
    assert sum(s.name == "POST /authorizations" for s in roots) == SWIPES

    for request_id, authorization_id in authorization_ids.items():
        [server] = [
            s
            for s in spans
            if s.kind == ProtoSpan.SPAN_KIND_SERVER
            and s.attributes.get("authz.request_id") == request_id
        ]
        assert server.service == "authz-api"
        trace = by_trace[server.trace_id]

        # The API side: its SQL statements and the velocity check in Redis.
        api = [s for s in trace if s.service == "authz-api"]
        db_systems = {
            s.attributes.get("db.system") or s.attributes.get("db.system.name")
            for s in api
            if s.kind == ProtoSpan.SPAN_KIND_CLIENT
        }
        assert {"postgresql", "redis"} <= db_systems, (request_id, db_systems)

        # The delivery, in the same trace, for this authorization only.
        [deliver] = [s for s in trace if s.name.startswith("webhook.deliver")]
        assert deliver.service == "authz-delivery"
        assert deliver.kind == ProtoSpan.SPAN_KIND_CONSUMER
        assert deliver.attributes["authz.authorization_id"] == authorization_id
        assert deliver.attributes["authz.request_id"] == request_id
        assert deliver.attributes["authz.endpoint_id"] == str(endpoint.id)
        assert deliver.attributes["authz.webhook_status_code"] == 204
        # Its parent is the API span the outbox row was written under.
        assert by_id[deliver.parent_span_id].service == "authz-api"

        # Its POST, a child of it, never naming the webhook path.
        [post] = [s for s in trace if s.parent_span_id == deliver.span_id]
        assert post.kind == ProtoSpan.SPAN_KIND_CLIENT
        assert all("/events" not in str(v) for v in post.attributes.values())

        # And the customer's handling of that POST, from the traceparent header.
        [received] = [
            s
            for s in trace
            if s.service == "fake-customer" and s.kind == ProtoSpan.SPAN_KIND_SERVER
        ]
        assert received.parent_span_id == post.span_id

        # No per-ASGI-message spans (exclude_spans in main.py and customer.py).
        assert not [
            s for s in trace if s.name.endswith((" http send", " http receive"))
        ]

        # Isolation: nothing from another swipe ended up in this trace.
        assert {
            s.attributes["authz.request_id"]
            for s in trace
            if "authz.request_id" in s.attributes
        } == {request_id}
        assert {
            s.attributes["authz.authorization_id"]
            for s in trace
            if "authz.authorization_id" in s.attributes
        } == {authorization_id}
