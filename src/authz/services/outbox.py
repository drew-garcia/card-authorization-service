"""The transactional outbox: record events to publish later.

Appending never commits. It runs inside the caller's transaction, so an event
commits or rolls back together with the change it describes (hard rule 2):
no event is ever published for a change that didn't happen, and no committed
change is ever missing its event. The delivery worker (services/delivery.py)
reads rows WHERE published_at IS NULL and delivers them.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID, uuid4

from pydantic import BaseModel
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Session

from authz.logging import request_id_var
from authz.models import OutboxEventRow
from authz.schemas import AggregateType, EventType
from authz.tracing import inject_trace_context


@dataclass(frozen=True)
class NewEvent:
    """One event to append, before it is written."""

    aggregate_type: AggregateType
    aggregate_id: UUID
    event_type: EventType
    payload: BaseModel


def append_event(
    session: Session,
    *,
    aggregate_type: AggregateType,
    aggregate_id: UUID,
    event_type: EventType,
    payload: BaseModel,
) -> UUID:
    """Add one event to the outbox inside the caller's open transaction.

    It never commits or rolls back: the event must succeed or fail together
    with the change it describes, so the caller decides. The `*` makes every
    argument after session keyword-only, so two UUIDs can't be swapped by
    position. Returns the event id.
    """
    [event_id] = append_events(
        session, [NewEvent(aggregate_type, aggregate_id, event_type, payload)]
    )
    return event_id


def append_events(session: Session, events: Sequence[NewEvent]) -> list[UUID]:
    """Add several events with one multi-row INSERT; returns their ids in order.

    Used by the hold expiry batch, which settles up to a hundred holds in one
    transaction. Like append_event, it never commits.
    """
    if not events:
        return []
    # ids are made here, not by the INSERT, so they come back in input order
    # (RETURNING doesn't promise an order for a multi-row INSERT).
    ids = [uuid4() for _ in events]
    # The request ID bound by the API middleware (or the hold expiry batch),
    # read from its ContextVar rather than passed in, so no service has to
    # thread it through. Only stored: it plays no part in the transaction.
    request_id = request_id_var.get()
    # Likewise the current trace span's W3C context (None, None when tracing
    # is off), so the delivery worker's webhook POST joins this trace.
    traceparent, tracestate = inject_trace_context()
    session.exec(
        insert(OutboxEventRow).values(
            [
                {
                    "id": event_id,
                    "aggregate_type": e.aggregate_type,
                    "aggregate_id": e.aggregate_id,
                    "event_type": e.event_type,
                    # mode="json" turns UUIDs into strings so the dict fits
                    # in JSONB.
                    "payload": e.payload.model_dump(mode="json"),
                    "request_id": request_id,
                    "traceparent": traceparent,
                    "tracestate": tracestate,
                }
                for event_id, e in zip(ids, events, strict=True)
            ]
        )
    )
    return ids


__all__ = ["NewEvent", "append_event", "append_events"]
