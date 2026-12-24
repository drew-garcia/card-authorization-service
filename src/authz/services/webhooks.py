"""Webhook endpoints, delivery history and replay.

Sending lives in services/delivery.py; this module is what the API needs.
"""

from collections import defaultdict
from uuid import UUID, uuid4

from sqlalchemy import update
from sqlmodel import Session, col, select

from authz.models import (
    OutboxEventRow,
    WebhookDeliveryAttemptRow,
    WebhookDeliveryRow,
    WebhookEndpointRow,
)
from authz.schemas import (
    DeliveryStatus,
    EventDeliveries,
    ReplayResponse,
    WebhookDelivery,
    WebhookDeliveryAttempt,
    WebhookEndpoint,
    WebhookEndpointCreate,
    WebhookEndpointCreated,
    WebhookRotation,
)
from authz.services.signing import generate_secret
from authz.services.webhook_secrets import get_webhook_cipher


class EventNotFound(Exception):
    """No outbox event has this id."""


class EndpointNotFound(Exception):
    """No webhook endpoint has this id."""


class EventNotFannedOut(Exception):
    """The event is still in the outbox: it has no deliveries to replay yet,
    and it will go to every endpoint anyway."""


def create_endpoint(
    session: Session, request: WebhookEndpointCreate
) -> WebhookEndpointCreated:
    """Register an endpoint with a fresh secret. The secret is only returned here."""
    endpoint_id = uuid4()
    secret = generate_secret()
    cipher = get_webhook_cipher()
    # Catch a misconfigured key before mixing keys in an existing database.
    existing = session.exec(select(WebhookEndpointRow).limit(1)).first()
    if existing is not None:
        cipher.decrypt(existing.secret, existing.id, existing.active_rotation_id)
    row = WebhookEndpointRow(
        id=endpoint_id,
        url=str(request.url),
        secret=cipher.encrypt(secret, endpoint_id, None),
        max_in_flight=request.max_in_flight,
    )
    session.add(row)
    session.commit()
    session.refresh(row)  # loads created_at, which Postgres filled in
    return WebhookEndpointCreated(**_endpoint_schema(row).model_dump(), secret=secret)


class RotationConflict(Exception):
    """Another request already changed the endpoint's rotation state."""


def _commit_rotation(session: Session, endpoint_id: UUID, changed: UUID | None) -> None:
    if changed is None:
        exists = session.exec(
            select(WebhookEndpointRow.id).where(WebhookEndpointRow.id == endpoint_id)
        ).first()
        session.rollback()
        if exists is None:
            raise EndpointNotFound(endpoint_id)
        raise RotationConflict(endpoint_id)
    session.commit()


def start_rotation(session: Session, endpoint_id: UUID) -> WebhookRotation:
    """A concurrent start must never replace the secret just handed to a caller."""
    e = WebhookEndpointRow
    current = session.get(e, endpoint_id)
    if current is None:
        raise EndpointNotFound(endpoint_id)
    cipher = get_webhook_cipher()
    cipher.decrypt(current.secret, endpoint_id, current.active_rotation_id)
    rotation = WebhookRotation(rotation_id=uuid4(), secret=generate_secret())
    changed = session.exec(
        update(e)
        .where(col(e.id) == endpoint_id, col(e.pending_rotation_id).is_(None))
        .values(
            pending_secret=cipher.encrypt(
                rotation.secret, endpoint_id, rotation.rotation_id
            ),
            pending_rotation_id=rotation.rotation_id,
        )
        .returning(col(e.id))
    ).scalar_one_or_none()
    _commit_rotation(session, endpoint_id, changed)
    return rotation


def finish_rotation(
    session: Session, endpoint_id: UUID, rotation_id: UUID, *, complete: bool
) -> None:
    """Compare the rotation ID in the write so stale retries cannot affect a later key."""
    e = WebhookEndpointRow
    statement = (
        update(e)
        .where(col(e.id) == endpoint_id, col(e.pending_rotation_id) == rotation_id)
        .values(pending_secret=None, pending_rotation_id=None)
    )
    if complete:
        # Verify the candidate and promote only that exact ciphertext.
        candidate = session.exec(
            select(e.pending_secret).where(
                col(e.id) == endpoint_id, col(e.pending_rotation_id) == rotation_id
            )
        ).first()
        if candidate is None:
            if session.get(e, endpoint_id) is None:
                raise EndpointNotFound(endpoint_id)
            raise RotationConflict(endpoint_id)
        get_webhook_cipher().decrypt(candidate, endpoint_id, rotation_id)
        statement = statement.where(col(e.pending_secret) == candidate)
        # SQL reads both values from the row before this UPDATE clears them.
        statement = statement.values(
            secret=col(e.pending_secret), active_rotation_id=rotation_id
        )
    changed = session.exec(statement.returning(col(e.id))).scalar_one_or_none()
    _commit_rotation(session, endpoint_id, changed)


def get_endpoint(session: Session, endpoint_id: UUID) -> WebhookEndpoint | None:
    row = session.get(WebhookEndpointRow, endpoint_id)
    return None if row is None else _endpoint_schema(row)


def get_deliveries(session: Session, event_id: UUID) -> EventDeliveries:
    """Every delivery of an event, each with its attempts. Raises EventNotFound."""
    event = session.get(OutboxEventRow, event_id)
    if event is None:
        raise EventNotFound(event_id)
    result = EventDeliveries(
        event_id=event_id,
        fanned_out=event.published_at is not None,
        deliveries=_deliveries(session, event_id, None),
    )
    session.rollback()  # ends the read-only transaction
    return result


def replay(
    session: Session, event_id: UUID, endpoint_id: UUID | None = None
) -> ReplayResponse:
    """Queue an event again, for every endpoint or just one.

    Delivered and dead deliveries go back to pending with a fresh retry
    budget (attempts = 0), due now. Pending ones are left alone: they're on
    their way already, and resetting one mid-retry would only lose its
    backoff. So replaying twice in a row queues one extra send, not two.

    A row a worker is delivering is still pending, so the UPDATE skips it
    and leaves it to the worker. Two racing replays reset a row once: the
    second waits for the first's row lock, and Postgres then re-checks
    WHERE status IN (...) on the new version, which is pending, and skips it. The attempt history is kept, and webhook-id stays the
    event id, so a receiver that already applied the event will drop it.

    Raises EventNotFound, EndpointNotFound (also when that endpoint never
    got this event) or EventNotFannedOut.
    """
    event = session.get(OutboxEventRow, event_id)
    if event is None:
        raise EventNotFound(event_id)
    if event.published_at is None:
        raise EventNotFannedOut(event_id)
    d = WebhookDeliveryRow
    targets = [col(d.event_id) == event_id]
    if endpoint_id is not None:
        targets.append(col(d.endpoint_id) == endpoint_id)
        exists_for_endpoint = session.exec(select(d.id).where(*targets)).first()
        if exists_for_endpoint is None:
            raise EndpointNotFound(endpoint_id)
    replayed = list(
        session.exec(
            update(d)
            .where(*targets, col(d.status).in_(("delivered", "dead")))
            .values(
                status="pending",
                attempts=0,
                next_attempt_at=None,
                last_error=None,
                delivered_at=None,
            )
            .returning(col(d.id))
        ).scalars()
    )
    session.commit()
    deliveries = _deliveries(session, event_id, endpoint_id)
    session.rollback()
    return ReplayResponse(event_id=event_id, replayed=replayed, deliveries=deliveries)


def _deliveries(
    session: Session, event_id: UUID, endpoint_id: UUID | None
) -> list[WebhookDelivery]:
    d = WebhookDeliveryRow
    a = WebhookDeliveryAttemptRow
    query = select(d).where(col(d.event_id) == event_id)
    if endpoint_id is not None:
        query = query.where(col(d.endpoint_id) == endpoint_id)
    rows = session.exec(query.order_by(col(d.created_at), col(d.endpoint_id))).all()
    # One query for every attempt, grouped in Python, rather than one query
    # per delivery (the "N+1 queries" problem).
    attempts: defaultdict[UUID, list[WebhookDeliveryAttempt]] = defaultdict(list)
    for attempt in session.exec(
        select(a)
        .where(col(a.delivery_id).in_([r.id for r in rows]))
        .order_by(col(a.attempted_at), col(a.attempt_number))
    ).all():
        attempts[attempt.delivery_id].append(
            WebhookDeliveryAttempt(
                attempt_number=attempt.attempt_number,
                succeeded=attempt.succeeded,
                status_code=attempt.status_code,
                error=attempt.error,
                duration_ms=attempt.duration_ms,
                attempted_at=attempt.attempted_at,  # pyright: ignore[reportArgumentType]  # NOT NULL
            )
        )
    return [
        WebhookDelivery(
            id=r.id,
            endpoint_id=r.endpoint_id,
            status=_status(r.status),
            attempts=r.attempts,
            next_attempt_at=r.next_attempt_at,
            last_error=r.last_error,
            delivered_at=r.delivered_at,
            attempt_history=attempts[r.id],
        )
        for r in rows
    ]


def _status(value: str) -> DeliveryStatus:
    # The CHECK constraint guarantees one of the three; this tells pyright.
    if value == "pending" or value == "delivered" or value == "dead":
        return value
    raise ValueError(f"unknown delivery status {value!r}")


def _endpoint_schema(row: WebhookEndpointRow) -> WebhookEndpoint:
    return WebhookEndpoint(
        id=row.id,
        url=row.url,
        active_rotation_id=row.active_rotation_id,
        pending_rotation_id=row.pending_rotation_id,
        max_in_flight=row.max_in_flight,
        created_at=row.created_at,  # pyright: ignore[reportArgumentType]  # NOT NULL
    )


__all__ = [
    "EndpointNotFound",
    "EventNotFannedOut",
    "EventNotFound",
    "RotationConflict",
    "create_endpoint",
    "finish_rotation",
    "get_deliveries",
    "get_endpoint",
    "replay",
    "start_rotation",
]
