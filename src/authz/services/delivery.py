"""Webhook delivery: fan events out to endpoints, then send them, signed.

Two steps, each its own short transaction:

1. fan_out: copy unpublished outbox events into webhook_deliveries, one row
   per (event, endpoint), and mark the events published. One statement, so
   an event is either fanned out to every endpoint or to none. One fan-out
   runs at a time.
2. deliver_batch: pick an endpoint with due work and a free concurrency slot,
   claim a batch of its deliveries, send them in order, record every attempt,
   and commit the outcome.

The guarantee is at-least-once, per endpoint. A delivery is marked delivered
in the same transaction that claimed it, after the endpoint answered 2xx. If
the worker dies between the 2xx and the COMMIT, the row locks vanish with its
connection, the delivery is still pending, and another worker sends it again.
So receivers dedupe on the webhook-id header (the event id). Outside such a
crash, SIGTERM included, every event reaches each endpoint once.

HTTP and signing stay out of this module: deliver_batch takes a `send`
function. The worker passes a real signed HTTP sender; tests pass a fake one
and still use a real database.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import and_, exists, func, insert, or_, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import aliased
from sqlmodel import Session, col, select

from authz.logging import bind_request_id
from authz.models import (
    OutboxEventRow,
    WebhookDeliveryAttemptRow,
    WebhookDeliveryRow,
    WebhookEndpointRow,
)
from authz.services.webhook_secrets import get_webhook_cipher

logger = logging.getLogger(__name__)

# Long enough to see what went wrong; short enough not to bloat the table.
MAX_ERROR_LENGTH = 500
# A delivery that has failed this many times in a row is marked dead.
DEFAULT_MAX_ATTEMPTS = 8


class DeliveryError(Exception):
    """The endpoint didn't accept an event (refused, timed out or non-2xx).

    status_code is the HTTP status when there was a response, else None.
    """

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class Endpoint:
    """Where and how to send: an endpoint row as handed to `send`."""

    id: UUID
    url: str
    secret: str = field(repr=False)
    pending_secret: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class OutboxMessage:
    """An event as handed to `send`.

    A plain frozen dataclass, not the ORM row: the row belongs to the
    session and its attributes expire at commit, while this is just data.
    attempts is the delivery's failed attempts so far, for this endpoint.
    """

    id: UUID
    aggregate_type: str
    aggregate_id: UUID
    event_type: str
    payload: dict[str, Any]
    created_at: datetime
    attempts: int
    # The request that wrote the event (see OutboxEventRow.request_id).
    # Defaults to None so existing callers that build one by hand still work.
    request_id: str | None = None
    # The W3C trace context of the span that wrote the event (see
    # OutboxEventRow.traceparent); the sender parents its span on it.
    traceparent: str | None = None
    tracestate: str | None = None


# Sends one event to one endpoint and returns the HTTP status, or raises.
Send = Callable[[Endpoint, OutboxMessage], int]


@dataclass(frozen=True)
class BatchResult:
    claimed: int
    delivered: int
    failed: int
    # Of the failed: how many reached max_attempts and were marked dead.
    dead: int = 0


def backoff_seconds(failed_attempts: int, max_backoff_seconds: int) -> int:
    """Seconds to wait after the nth failed attempt: 2, 4, 8, ... capped.

    Python ints don't overflow, so 2 ** 500 is fine; min() caps it.
    """
    return min(2**failed_attempts, max_backoff_seconds)


# --- Step 1: fan-out -------------------------------------------------------

# Fan-out runs one at a time: the first statement in its transaction is
# pg_try_advisory_xact_lock on a fixed key, and a fan-out that doesn't get it
# returns at once (another thread is already doing the work). One fan-out at
# a time, always taking the oldest events first, is what keeps the ordering
# rule cheap. An authorization's events commit together or in dependency
# order. Insertion sequence puts the decision first even when both events
# share a transaction. _claim only needs webhook_deliveries. (Checking
# the outbox there too, so fan-outs could run in parallel, was tried: under
# load that anti-join compared every candidate with every unfanned event and
# a claim took 30 s.) Fan-out is one bulk statement, so serialising it costs
# little. The single-bigint key space never overlaps the two-int4 one the
# endpoint slots use.
FAN_OUT_LOCK_KEY = 0x0A07_57A1_FA40_0001

_FAN_OUT_LOCK_SQL = text("SELECT pg_try_advisory_xact_lock(:key)")

# Data-modifying CTEs: Postgres runs the INSERT and the UPDATE in one
# statement, against one snapshot, so an event is never marked published
# without its deliveries (or the reverse).
# - EXISTS (endpoints): with no endpoint at all, events wait in the outbox
#   instead of being marked published to nobody. Once one is registered,
#   the backlog goes to it. After that, an endpoint receives events fanned
#   out after it was created.
# - FOR UPDATE: fan-outs are already serialised; the row locks also keep a
#   future second writer of published_at from interleaving with this one.
# - ON CONFLICT DO NOTHING: belt and braces; the unique (event, endpoint)
#   pair already makes a double fan-out impossible.
_FAN_OUT_SQL = text(
    """
    WITH batch AS (
        SELECT id, aggregate_id, created_at, event_sequence
        FROM outbox_events
        WHERE published_at IS NULL
          AND EXISTS (SELECT 1 FROM webhook_endpoints)
        ORDER BY event_sequence
        LIMIT :limit
        FOR UPDATE
    ), queued AS (
        INSERT INTO webhook_deliveries
            (id, event_id, endpoint_id, aggregate_id, event_created_at, event_sequence, status, attempts)
        SELECT gen_random_uuid(), b.id, e.id, b.aggregate_id, b.created_at, b.event_sequence, 'pending', 0
        FROM batch b CROSS JOIN webhook_endpoints e
        ON CONFLICT ON CONSTRAINT uq_webhook_deliveries_event_endpoint DO NOTHING
    )
    UPDATE outbox_events o SET published_at = now()
    FROM batch b
    WHERE o.id = b.id
    """
)


def fan_out(session: Session, *, limit: int) -> int:
    """Queue up to `limit` unpublished events for every endpoint; commit.

    Returns how many events were fanned out: 0 when there were none, or
    when another fan-out is running right now.
    """
    try:
        if not session.execute(_FAN_OUT_LOCK_SQL, {"key": FAN_OUT_LOCK_KEY}).scalar():  # pyright: ignore[reportDeprecated]  # raw SQL
            session.rollback()
            return 0
        result = session.execute(_FAN_OUT_SQL, {"limit": limit})  # pyright: ignore[reportDeprecated]  # raw SQL
        session.commit()  # also releases the fan-out lock
    except Exception:
        session.rollback()
        raise
    # rowcount exists on the CursorResult an UPDATE returns; pyright only
    # knows the general Result type. cast() does nothing at runtime: it only
    # tells pyright which type the value already is.
    return cast(CursorResult[Any], result).rowcount


# --- Step 2: delivery ------------------------------------------------------


def deliver_batch(
    session: Session,
    send: Send,
    *,
    limit: int,
    max_backoff_seconds: int,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> BatchResult:
    """Send up to `limit` due deliveries to one endpoint, in one transaction."""
    try:
        return _deliver_batch(session, send, limit, max_backoff_seconds, max_attempts)
    except Exception:
        session.rollback()
        raise


def _candidate_endpoints(session: Session) -> list[tuple[UUID, int]]:
    """Endpoints with at least one due delivery, in random order.

    Random, so concurrent threads spread over the endpoints instead of all
    queueing for the first one's slots. EXISTS stops at the first due row
    it finds through the partial index on pending deliveries.
    """
    d = WebhookDeliveryRow
    e = WebhookEndpointRow
    due = exists().where(
        col(d.endpoint_id) == col(e.id),
        col(d.status) == "pending",
        or_(col(d.next_attempt_at).is_(None), col(d.next_attempt_at) <= func.now()),
    )
    rows = session.exec(
        select(e.id, e.max_in_flight).where(due).order_by(func.random())
    ).all()
    return [(endpoint_id, max_in_flight) for endpoint_id, max_in_flight in rows]


# pg_try_advisory_xact_lock(key1, key2) takes a lock on the pair, or returns
# false at once if someone else holds it. Each endpoint has max_in_flight
# slots, (hash of endpoint id, 0..n-1); a batch must hold one to send, so at
# most max_in_flight batches (one request in flight each) run per endpoint,
# across every worker process and thread. The xact variant is released by
# Postgres at COMMIT or ROLLBACK, or when the connection dies, so a crashed
# worker can't leak a slot. LIMIT 1 stops at the first slot acquired; the
# false calls before it acquired nothing.
#
# hashtext() gives 32 bits. Two endpoints whose ids hash alike would share
# slots: that lowers their combined concurrency, never breaks correctness.
_TAKE_SLOT_SQL = text(
    """
    SELECT s FROM generate_series(0, :n - 1) AS s
    WHERE pg_try_advisory_xact_lock(hashtext(:endpoint_id), s)
    LIMIT 1
    """
)


def _take_slot(session: Session, endpoint_id: UUID, max_in_flight: int) -> bool:
    slot = session.execute(  # pyright: ignore[reportDeprecated]  # raw SQL
        _TAKE_SLOT_SQL, {"n": max_in_flight, "endpoint_id": str(endpoint_id)}
    ).scalar_one_or_none()
    return slot is not None


def _claim(
    session: Session, endpoint_id: UUID, limit: int
) -> list[tuple[UUID, OutboxMessage]]:
    """Lock this endpoint's oldest due deliveries that are first in line.

    - FOR UPDATE OF webhook_deliveries SKIP LOCKED: rows another batch (same
      endpoint, other slot) holds are left out, not waited for. Re-checked on
      the current row version, so a row delivered meanwhile is dropped.
    - head_of_line is the ordering rule: a delivery waits while an earlier
      event of the same authorization is still pending for this endpoint, so
      `captured` never overtakes `approved`, even when the earlier one is
      backing off or held by another slot. Delivered and dead ones don't
      block: a dead event must not stall its authorization forever.
    - Why a scalar subquery and not NOT EXISTS (as the old outbox claim
      did): Postgres turns NOT EXISTS into an anti-join, and right after a
      big fan-out, before autovacuum has re-ANALYZEd the table, the planner
      believed there was one pending row and rescanned every pending row of
      the endpoint for each candidate. That's O(n^2): 10 s+ per claim at
      10,000 events. A scalar subquery with LIMIT is never turned into a
      join. It runs per candidate with that row's aggregate_id bound, which
      is a few index entries whatever the statistics say.
      Fan-out is serialised and oldest first (see FAN_OUT_LOCK_KEY), so the
      earlier event's delivery always exists by the time the later one does.
    """
    d = WebhookDeliveryRow
    o = OutboxEventRow
    earlier = aliased(WebhookDeliveryRow)
    # The oldest pending delivery of the same authorization to the same
    # endpoint. A row is claimable only if it is that row.
    head_of_line = (
        select(earlier.id)
        .where(
            col(earlier.endpoint_id) == col(d.endpoint_id),
            col(earlier.aggregate_id) == col(d.aggregate_id),
            col(earlier.status) == "pending",
        )
        .order_by(col(earlier.event_sequence))
        .limit(1)
        .scalar_subquery()
    )
    rows = session.exec(
        select(d, o)
        .join(o, col(o.id) == col(d.event_id))
        .where(
            col(d.endpoint_id) == endpoint_id,
            col(d.status) == "pending",
            or_(col(d.next_attempt_at).is_(None), col(d.next_attempt_at) <= func.now()),
            col(d.id) == head_of_line,
        )
        .order_by(col(d.event_created_at), col(d.event_id))
        .limit(limit)
        .with_for_update(of=d, skip_locked=True)
    ).all()
    return [
        (
            delivery.id,
            OutboxMessage(
                id=event.id,
                aggregate_type=event.aggregate_type,
                aggregate_id=event.aggregate_id,
                event_type=event.event_type,
                payload=dict(event.payload),
                created_at=event.created_at,  # pyright: ignore[reportArgumentType]  # NOT NULL
                attempts=delivery.attempts,
                request_id=event.request_id,
                traceparent=event.traceparent,
                tracestate=event.tracestate,
            ),
        )
        for delivery, event in rows
    ]


def _endpoint(session: Session, endpoint_id: UUID) -> Endpoint:
    row = session.get_one(WebhookEndpointRow, endpoint_id)
    cipher = get_webhook_cipher()
    return Endpoint(
        id=row.id,
        url=row.url,
        secret=cipher.decrypt(row.secret, row.id, row.active_rotation_id),
        pending_secret=(
            cipher.decrypt(row.pending_secret, row.id, row.pending_rotation_id)
            if row.pending_secret is not None
            else None
        ),
    )


def _deliver_batch(
    session: Session,
    send: Send,
    limit: int,
    max_backoff_seconds: int,
    max_attempts: int,
) -> BatchResult:
    """Find an endpoint with work and a free slot, then claim and send.

    Endpoints whose slots are all taken (say, a slow customer already at its
    max_in_flight) are skipped, not waited for: that is what keeps one slow
    customer from holding up the others. A slot with nothing claimable (all
    due rows held by other slots, or blocked by ordering) is let go by the
    rollback, and the next endpoint is tried.
    """
    for endpoint_id, max_in_flight in _candidate_endpoints(session):
        if not _take_slot(session, endpoint_id, max_in_flight):
            continue
        batch = _claim(session, endpoint_id, limit)
        if not batch:
            session.rollback()  # releases the slot
            continue
        return _send_batch(
            session,
            send,
            _endpoint(session, endpoint_id),
            batch,
            max_backoff_seconds,
            max_attempts,
        )
    session.rollback()  # ends the read-only transaction
    return BatchResult(claimed=0, delivered=0, failed=0)


def _send_batch(
    session: Session,
    send: Send,
    endpoint: Endpoint,
    batch: list[tuple[UUID, OutboxMessage]],
    max_backoff_seconds: int,
    max_attempts: int,
) -> BatchResult:
    """Send in order, record each attempt, mark the outcome, commit.

    It stops at the first failure: that delivery gets attempts + 1 and either
    a next_attempt_at in the future or, at max_attempts, status dead. The
    ones after it are released untouched (no attempt counted) for the next
    batch. If the endpoint is down, that costs one timeout per batch rather
    than one per event.

    Times come from clock_timestamp(), not now(): now() is when the
    transaction began, and a batch of slow sends can take a while.
    """
    delivered: list[UUID] = []
    attempts: list[dict[str, Any]] = []
    failed = dead = 0
    for delivery_id, message in batch:
        attempted_at = datetime.now(UTC)
        started = time.monotonic()
        try:
            status_code = send(endpoint, message)
        except Exception as exc:  # noqa: BLE001  # any failure, not only DeliveryError
            # Catching everything here keeps what was already delivered: if an
            # unexpected error escaped instead, the rollback would forget those
            # sends and they'd all go out a second time.
            error = f"{type(exc).__name__}: {exc}"[:MAX_ERROR_LENGTH]
            attempts.append(
                _attempt(
                    delivery_id,
                    message,
                    attempted_at,
                    started,
                    succeeded=False,
                    status_code=getattr(exc, "status_code", None),
                    error=error,
                )
            )
            failed = 1
            n = message.attempts + 1
            if n >= max_attempts:
                dead = 1
                values: dict[str, Any] = {
                    "attempts": n,
                    "status": "dead",
                    "next_attempt_at": None,
                    "last_error": error,
                }
                # Bound to the event's request ID so this line turns up when
                # someone follows that authorization through the logs.
                with bind_request_id(message.request_id):
                    logger.error(
                        "event %s is dead for endpoint %s after %d attempts: %s",
                        message.id,
                        endpoint.id,
                        n,
                        error,
                        extra={
                            "event_id": message.id,
                            "event_type": message.event_type,
                            "authorization_id": message.aggregate_id,
                            "endpoint_id": endpoint.id,
                            "attempts": n,
                        },
                    )
            else:
                values = {
                    "attempts": n,
                    "next_attempt_at": func.clock_timestamp()
                    + timedelta(seconds=backoff_seconds(n, max_backoff_seconds)),
                    "last_error": error,
                }
            session.exec(
                update(WebhookDeliveryRow)
                .where(col(WebhookDeliveryRow.id) == delivery_id)
                .values(**values)
            )
            break
        attempts.append(
            _attempt(
                delivery_id,
                message,
                attempted_at,
                started,
                succeeded=True,
                status_code=status_code,
                error=None,
            )
        )
        delivered.append(delivery_id)

    if delivered:
        # status = 'pending' is a second guard: we hold the locks, so it is
        # always true, but a mark can then never overwrite another outcome.
        session.exec(
            update(WebhookDeliveryRow)
            .where(
                and_(
                    col(WebhookDeliveryRow.id).in_(delivered),
                    col(WebhookDeliveryRow.status) == "pending",
                )
            )
            .values(
                status="delivered",
                delivered_at=func.clock_timestamp(),
                next_attempt_at=None,
                last_error=None,
            )
        )
    session.exec(insert(WebhookDeliveryAttemptRow).values(attempts))
    session.commit()
    return BatchResult(
        claimed=len(batch), delivered=len(delivered), failed=failed, dead=dead
    )


def _attempt(
    delivery_id: UUID,
    message: OutboxMessage,
    attempted_at: datetime,
    started: float,
    *,
    succeeded: bool,
    status_code: int | None,
    error: str | None,
) -> dict[str, Any]:
    """One webhook_delivery_attempts row, as a dict for a multi-row INSERT."""
    return {
        "id": uuid4(),
        "delivery_id": delivery_id,
        "attempt_number": message.attempts + 1,
        "succeeded": succeeded,
        "status_code": status_code,
        "error": error,
        # time.monotonic() can't jump backwards when the wall clock is
        # adjusted, so it is the right clock for measuring a duration.
        "duration_ms": round((time.monotonic() - started) * 1000),
        "attempted_at": attempted_at,
    }


__all__ = [
    "DEFAULT_MAX_ATTEMPTS",
    "BatchResult",
    "DeliveryError",
    "Endpoint",
    "OutboxMessage",
    "Send",
    "backoff_seconds",
    "deliver_batch",
    "fan_out",
]
