"""Outbox delivery: claim a batch of unpublished events, send them, mark them sent.

The guarantee is at-least-once. An event is marked published in the same
transaction that claimed it, after the customer accepted it. If the worker
dies between the customer's 2xx and the COMMIT, the claim's row locks vanish
with its connection, published_at is still NULL, and another worker sends the
event again. So consumers must dedupe on the event id (it is the outbox row's
primary key and goes out as X-Event-Id). Outside such a crash, including a
SIGTERM, every event is sent exactly once.

HTTP stays out of this module: deliver_batch takes a `send` function. The
worker passes a real HTTP sender; tests pass a fake one and still use a real
database.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import and_, exists, func, or_, tuple_, update
from sqlalchemy.orm import aliased
from sqlmodel import Session, col, select

from authz.models import OutboxEventRow

# Long enough to see what went wrong; short enough not to bloat the table.
MAX_ERROR_LENGTH = 500


class DeliveryError(Exception):
    """The customer didn't accept an event (refused, timed out or non-2xx)."""


@dataclass(frozen=True)
class OutboxMessage:
    """An outbox row as handed to `send`.

    A plain frozen dataclass, not the ORM row: the row belongs to the
    session and its attributes expire at commit, while this is just data.
    """

    id: UUID
    aggregate_type: str
    aggregate_id: UUID
    event_type: str
    payload: dict[str, Any]
    created_at: datetime
    attempts: int


Send = Callable[[OutboxMessage], None]


@dataclass(frozen=True)
class BatchResult:
    claimed: int
    delivered: int
    failed: int


def backoff_seconds(failed_attempts: int, max_backoff_seconds: int) -> int:
    """Seconds to wait after the nth failed attempt: 2, 4, 8, ... capped.

    Python ints don't overflow, so 2 ** 500 is fine; min() caps it.
    """
    return min(2**failed_attempts, max_backoff_seconds)


def deliver_batch(
    session: Session, send: Send, *, limit: int, max_backoff_seconds: int
) -> BatchResult:
    """Send up to `limit` due events, in one transaction. See _deliver_batch."""
    try:
        return _deliver_batch(session, send, limit, max_backoff_seconds)
    except Exception:
        session.rollback()
        raise


def _claim(session: Session, limit: int) -> list[OutboxMessage]:
    """Lock the oldest due events that are first in line for their authorization.

    - FOR UPDATE SKIP LOCKED: rows another worker has claimed are left out,
      not waited for, so concurrent workers get disjoint batches. If another
      worker published a row after our query's snapshot was taken, Postgres
      re-checks the WHERE clause on the locked, current row version, sees
      published_at is no longer NULL, and drops it: no double send.
    - next_attempt_at: an event that failed recently is backing off.
    - NOT EXISTS: an event is only claimable when no earlier event for the
      same authorization is still unpublished. So `captured` never overtakes
      `approved`, even when another worker holds `approved` or it is backing
      off. Only that authorization waits; others keep flowing. (created_at,
      id) is a row comparison, with id breaking ties deterministically.
    """
    earlier = aliased(OutboxEventRow)
    o = OutboxEventRow
    blocked = exists().where(
        # col() tells pyright these are columns, not plain Python values.
        col(earlier.aggregate_id) == col(o.aggregate_id),
        col(earlier.published_at).is_(None),
        tuple_(earlier.created_at, earlier.id) < tuple_(o.created_at, o.id),
    )
    rows = session.exec(
        select(o)
        .where(
            col(o.published_at).is_(None),
            or_(col(o.next_attempt_at).is_(None), col(o.next_attempt_at) <= func.now()),
            ~blocked,
        )
        .order_by(col(o.created_at), col(o.id))
        .limit(limit)
        .with_for_update(skip_locked=True)
    ).all()
    return [
        OutboxMessage(
            id=r.id,
            aggregate_type=r.aggregate_type,
            aggregate_id=r.aggregate_id,
            event_type=r.event_type,
            payload=dict(r.payload),
            created_at=r.created_at,  # pyright: ignore[reportArgumentType]  # NOT NULL in the db
            attempts=r.attempts,
        )
        for r in rows
    ]


def _deliver_batch(
    session: Session, send: Send, limit: int, max_backoff_seconds: int
) -> BatchResult:
    """Claim, send in order, record the outcome, commit.

    It stops at the first failure: that event gets attempts + 1 and a
    next_attempt_at in the future, and the events after it are released
    untouched (no attempt counted) for the next batch. If the customer is
    down, that costs one timeout per batch rather than one per event, and the
    row locks are let go quickly.

    The row locks are held while sending. That keeps it simple (no lease
    column, no reclaim logic), and it is bounded by the HTTP timeout times
    the batch size, at worst.
    """
    batch = _claim(session, limit)
    if not batch:
        session.rollback()  # ends the read-only transaction
        return BatchResult(claimed=0, delivered=0, failed=0)

    delivered: list[UUID] = []
    failed = 0
    for message in batch:
        try:
            send(message)
        except Exception as exc:  # noqa: BLE001  # any failure, not only DeliveryError
            # Catching everything here keeps what was already delivered: if an
            # unexpected error escaped instead, the rollback would forget those
            # sends and they'd all go out a second time.
            failed = 1
            n = message.attempts + 1
            session.exec(
                update(OutboxEventRow)
                .where(col(OutboxEventRow.id) == message.id)
                .values(
                    attempts=n,
                    next_attempt_at=func.now()
                    + timedelta(seconds=backoff_seconds(n, max_backoff_seconds)),
                    last_error=f"{type(exc).__name__}: {exc}"[:MAX_ERROR_LENGTH],
                )
            )
            break
        delivered.append(message.id)

    if delivered:
        # published_at IS NULL is a second guard: we hold the locks, so it is
        # always true, but a mark can then never overwrite an earlier one.
        session.exec(
            update(OutboxEventRow)
            .where(
                and_(
                    col(OutboxEventRow.id).in_(delivered),
                    col(OutboxEventRow.published_at).is_(None),
                )
            )
            .values(published_at=func.now(), last_error=None)
        )
    session.commit()
    return BatchResult(claimed=len(batch), delivered=len(delivered), failed=failed)


__all__ = [
    "BatchResult",
    "DeliveryError",
    "OutboxMessage",
    "Send",
    "backoff_seconds",
    "deliver_batch",
]
