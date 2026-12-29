"""The delivery worker: sends outbox events to every webhook endpoint, signed.

Run it with `uv run authz-delivery` (or `python -m authz.workers.delivery`).
Register endpoints first with POST /webhook-endpoints; until one exists,
events wait in the outbox.

Each process runs DELIVERY_CONCURRENCY threads, and you can run as many
processes as you like. Batches are claimed with FOR UPDATE SKIP LOCKED, so no
two threads send the same delivery at once, and each endpoint's max_in_flight
caps how many of them can be busy with that endpoint. The claim, slot, retry
and ordering rules are in services/delivery.py.

This module only schedules, signs and does HTTP. On SIGTERM or Ctrl-C every
thread finishes the batch in hand (sends the rest, records them, commits) and
then the process exits, so a deploy or scale-down doesn't cause a pile of
redeliveries.
"""

import json
import logging
import os
import signal
import socket
import sys
import threading
import time
from datetime import UTC, datetime
from types import FrameType

import httpx
from opentelemetry.trace import Span, SpanKind
from sqlalchemy import Engine
from sqlmodel import Session

from authz import metrics
from authz.db import get_engine
from authz.logging import bind_request_id, configure_logging
from authz.services.delivery import (
    DeliveryError,
    Endpoint,
    OutboxMessage,
    Send,
    deliver_batch,
    fan_out,
)
from authz.services.signing import webhook_headers
from authz.services.webhook_secrets import get_webhook_cipher
from authz.settings import Settings, get_settings
from authz.tracing import (
    configure_tracing_from,
    extract_trace_context,
    instrument_httpx_client,
    shutdown_tracing,
    tracer,
)
from authz.workers.heartbeat import supervise
from authz.workers.metrics import serve_metrics

logger = logging.getLogger(__name__)


def event_body(message: OutboxMessage) -> bytes:
    """The JSON body of a delivery, as the exact bytes that get signed.

    Serialised once, here, and sent with `content=` rather than `json=`, so
    the bytes on the wire are the bytes the signature covers. Compact
    separators just save space.
    """
    body = {
        "id": str(message.id),
        "aggregate_type": message.aggregate_type,
        "aggregate_id": str(message.aggregate_id),
        "event_type": message.event_type,
        "created_at": message.created_at.isoformat(),
        "payload": message.payload,
    }
    return json.dumps(body, separators=(",", ":")).encode()


class _TransportFailure(Exception):
    """Only the exception category may cross the HTTP tracing boundary."""

    def __init__(self, cause: Exception) -> None:
        self.category = type(cause).__name__
        super().__init__(self.category)


class _WebhookTransport(httpx.BaseTransport):
    def __init__(self, inner: httpx.BaseTransport) -> None:
        self.inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        try:
            # Strip every Set-Cookie before HTTPX traces the response or
            # updates its shared cookie jar. Clearing the jar later would race
            # other delivery threads using the same connection pool.
            response = self.inner.handle_request(request)
            if "set-cookie" in response.headers:
                del response.headers["set-cookie"]
            return response
        except Exception as exc:  # noqa: BLE001  # even unexpected transport failures can contain URLs
            # HTTPX instrumentation records exceptions before make_sender sees
            # them. Suppress the original chain as well as the raw message.
            raise _TransportFailure(exc) from None

    def close(self) -> None:
        self.inner.close()


def _remove_cookie(request: httpx.Request) -> None:
    # HTTPX merges client defaults before this hook, then starts the HTTP span.
    if "cookie" in request.headers:
        del request.headers["cookie"]


def delivery_client(
    timeout: float, *, transport: httpx.BaseTransport | None = None
) -> httpx.Client:
    """Place the privacy filter inside the instrumented transport."""
    if transport is None:
        transport = httpx.HTTPTransport(trust_env=False)
    client = httpx.Client(
        timeout=timeout,
        trust_env=False,
        transport=_WebhookTransport(transport),
        event_hooks={"request": [_remove_cookie]},
    )
    instrument_httpx_client(client)
    return client


def make_sender(
    client: httpx.Client, worker_id: str, *, allowed_urls: frozenset[str]
) -> Send:
    """Return a `send` function that POSTs one signed event to an endpoint.

    Anything but a 2xx is a failure, including a redirect (httpx doesn't
    follow redirects unless asked; a webhook that moved should be
    reconfigured, not chased). Transport errors and timeouts become
    DeliveryError too, so the service records them as a failed attempt.

    The response is streamed and its body never read: only the status
    matters, and an endpoint can't make the worker buffer a huge reply.
    """
    user_agent = f"authz-delivery/{worker_id}"

    def send(endpoint: Endpoint, message: OutboxMessage) -> int:
        # Everything logged while sending this event carries the request ID
        # of the API request that wrote it.
        with bind_request_id(message.request_id):
            # And the span joins that request's trace: its parent is the
            # context stored on the event, not anything current in this
            # thread. CONSUMER: it processes a message another process
            # produced. Each attempt is its own span, so retries show up in
            # the trace as repeated deliveries, minutes apart.
            parent = extract_trace_context(message.traceparent, message.tracestate)
            with tracer.start_as_current_span(
                f"webhook.deliver {message.event_type}",
                context=parent,
                kind=SpanKind.CONSUMER,
                attributes={
                    "authz.event_id": str(message.id),
                    "authz.event_type": message.event_type,
                    "authz.authorization_id": str(message.aggregate_id),
                    # The endpoint by id, never by URL (it can hold a token).
                    "authz.endpoint_id": str(endpoint.id),
                    "authz.delivery_attempt": message.attempts + 1,
                    "authz.request_id": message.request_id or "",
                },
            ) as span:
                # An exception leaving the `with` (DeliveryError) marks the
                # span as an error and records the exception on it.
                return _send(endpoint, message, span)

    def _send(endpoint: Endpoint, message: OutboxMessage, span: Span) -> int:
        body = event_body(message)
        keys = [endpoint.secret]
        if endpoint.pending_secret is not None:
            keys.append(endpoint.pending_secret)
        headers = {
            # webhook-id (the dedupe key), webhook-timestamp, webhook-signature.
            # Signed per attempt, so each retry has a fresh timestamp.
            **webhook_headers(keys, str(message.id), body),
            "Content-Type": "application/json",
            "X-Event-Type": message.event_type,
            "User-Agent": user_agent,
        }
        if message.request_id is not None:
            # A header, not a body field: the signed event body (the
            # customer-facing contract) stays the same. Customers can quote
            # it to support to find the request that caused the event.
            headers["X-Request-ID"] = message.request_id
        # message.attempts counts earlier failures, so this try is one more.
        fields: dict[str, object] = {
            "event_id": message.id,
            "event_type": message.event_type,
            "authorization_id": message.aggregate_id,
            "endpoint_id": endpoint.id,
            "attempt": message.attempts + 1,
        }
        started = time.perf_counter()
        # The row may predate the policy or have lost approval since registration.
        # Reject before any network I/O, including retries and manual replays.
        if endpoint.url not in allowed_urls:
            error = "Webhook destination not allowed"
            metrics.WEBHOOK_ATTEMPTS.labels(
                outcome="failed", status_class="error"
            ).inc()
            _log_attempt(
                logging.WARNING,
                "webhook delivery failed",
                fields,
                started,
                status_code=None,
                error=error,
            )
            raise DeliveryError(error)
        try:
            with client.stream(
                "POST",
                endpoint.url,
                content=body,
                headers=headers,
                follow_redirects=False,
            ) as response:
                status = response.status_code
            span.set_attribute("authz.webhook_status_code", status)
        except (_TransportFailure, httpx.HTTPError, httpx.InvalidURL) as exc:
            # URL construction and response handling can also fail outside
            # the transport. Never copy those exception messages into history.
            category = (
                exc.category
                if isinstance(exc, _TransportFailure)
                else type(exc).__name__
            )
            metrics.WEBHOOK_ATTEMPTS.labels(
                outcome="failed", status_class="error"
            ).inc()
            _log_attempt(
                logging.WARNING,
                "webhook delivery failed",
                fields,
                started,
                status_code=None,
                error=category,
            )
            raise DeliveryError(category) from None
        if not 200 <= status < 300:
            metrics.WEBHOOK_ATTEMPTS.labels(
                outcome="failed", status_class=metrics.status_class(status)
            ).inc()
            _log_attempt(
                logging.WARNING,
                "webhook delivery failed",
                fields,
                started,
                status_code=status,
                error=f"HTTP {status}",
            )
            raise DeliveryError(f"HTTP {status}", status_code=status)
        metrics.WEBHOOK_ATTEMPTS.labels(
            outcome="delivered", status_class=metrics.status_class(status)
        ).inc()
        metrics.WEBHOOK_EVENT_LAG.observe(event_lag_seconds(message))
        _log_attempt(
            logging.INFO, "webhook delivered", fields, started, status_code=status
        )
        return status

    return send


def event_lag_seconds(message: OutboxMessage, now: datetime | None = None) -> float:
    """Seconds from the event being written to now (its delivery), never negative.

    created_at comes from Postgres's clock and now from this machine's; in
    Compose they are the same clock, but a skewed worker could read a fresh
    event as written in the future, so the result is clamped at 0. (The
    oldest-waiting gauge avoids the question by computing ages in SQL.)
    """
    now = now if now is not None else datetime.now(UTC)
    return max((now - message.created_at).total_seconds(), 0.0)


def _log_attempt(
    level: int,
    msg: str,
    fields: dict[str, object],
    started: float,
    *,
    status_code: int | None,
    error: str | None = None,
) -> None:
    """One log line per delivery attempt, success or failure.

    The endpoint is logged by id, never by URL: a URL can hold a token.
    """
    extra = {
        **fields,
        "status_code": status_code,
        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
    }
    if error is not None:
        extra["error"] = error
    logger.log(level, msg, extra=extra)


def run(engine: Engine, settings: Settings, send: Send, stop: threading.Event) -> int:
    """Fan out and deliver until `stop` is set; return how many were delivered.

    One loop per thread. `stop` is only looked at between batches, never
    inside one, which is what makes shutdown finish the current batch. When
    there was work it goes straight round again; when there was none it
    sleeps for the poll interval (stop.wait returns early when stop is set).
    A failed batch also sleeps, so a dead endpoint isn't hammered by this
    thread. A database error is logged and retried: its transaction was
    rolled back, and anything it had sent goes out again (at-least-once).
    """
    total = 0
    while not stop.is_set():
        try:
            with Session(engine) as session:
                fanned = fan_out(session, limit=settings.delivery_fan_out_batch_size)
            with Session(engine) as session:
                result = deliver_batch(
                    session,
                    send,
                    limit=settings.delivery_batch_size,
                    max_backoff_seconds=settings.delivery_max_backoff_seconds,
                    max_attempts=settings.delivery_max_attempts,
                )
        except Exception:
            logger.exception("delivery batch failed; retrying next interval")
            stop.wait(settings.delivery_poll_interval_seconds)
            continue
        total += result.delivered
        if result.dead:
            metrics.WEBHOOK_DEAD.inc(result.dead)
        if result.delivered:
            logger.info("delivered %d events", result.delivered)
        if result.failed and not result.dead:
            logger.warning("a delivery failed; it will be retried with backoff")
        if result.failed or (result.claimed == 0 and fanned == 0):
            stop.wait(settings.delivery_poll_interval_seconds)
    return total


def main() -> None:
    """Entry point: run the worker threads until SIGTERM or SIGINT."""
    get_webhook_cipher()  # Validate the storage key before accepting work.
    settings = get_settings()
    # JSON lines, like the API; it also quiets httpx's per-request lines.
    configure_logging(settings.log_level)
    configure_tracing_from(settings, "authz-delivery")
    pool = settings.db_pool_size + settings.db_max_overflow
    if settings.delivery_concurrency > pool:
        # Each thread holds a connection while it sends; more threads than
        # connections would just queue for the pool and then time out.
        logger.error(
            "DELIVERY_CONCURRENCY (%d) is larger than the connection pool (%d)",
            settings.delivery_concurrency,
            pool,
        )
        sys.exit(2)

    stop = threading.Event()

    def _request_stop(signum: int, _frame: FrameType | None) -> None:
        logger.info(
            "received %s, finishing the current batch", signal.Signals(signum).name
        )
        stop.set()

    # Signal handlers always run in the main thread, which is why it only
    # waits below and leaves the work to the other threads.
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)

    worker_id = f"{socket.gethostname()}-{os.getpid()}"
    logger.info(
        "delivery worker %s started: %d threads, batches of %d",
        worker_id,
        settings.delivery_concurrency,
        settings.delivery_batch_size,
    )
    engine = get_engine()
    if settings.metrics_port is not None:
        # A daemon thread: it never holds up shutdown.
        serve_metrics(
            settings.metrics_port,
            engine,
            hold_expiry_seconds=settings.hold_expiry_seconds,
        )
    totals = [0] * settings.delivery_concurrency
    # One client for the whole process, shared by the threads (httpx.Client
    # is thread-safe), so connections are kept alive and reused.
    with delivery_client(settings.delivery_timeout_seconds) as client:
        send = make_sender(
            client, worker_id, allowed_urls=settings.webhook_allowed_urls
        )

        def _loop(i: int) -> None:
            totals[i] = run(engine, settings, send, stop)

        threads = [
            threading.Thread(target=_loop, args=(i,), name=f"delivery-{i}")
            for i in range(settings.delivery_concurrency)
        ]
        for t in threads:
            t.start()
        # Waits for the threads, waking every half second so the signal
        # handler runs promptly, and touches the heartbeat file while all of
        # them are alive.
        supervise(threads, settings.heartbeat_file)
    logger.info("delivery worker %s stopped after %d events", worker_id, sum(totals))
    # Every thread has finished its batch, so their spans are queued: send them.
    shutdown_tracing()


# `python -m authz.workers.delivery` runs the module as __main__.
if __name__ == "__main__":
    main()
