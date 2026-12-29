"""Routes for webhook endpoints, delivery history and replay."""

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status

from authz.api.access import ProtectedRoute, RequireRole
from authz.api.deps import SessionDep
from authz.schemas import (
    EventDeliveries,
    ReplayResponse,
    RotationDecision,
    WebhookEndpoint,
    WebhookEndpointCreate,
    WebhookEndpointCreated,
    WebhookRotation,
)
from authz.services import webhooks
from authz.settings import get_settings

router = APIRouter(tags=["webhooks"], route_class=ProtectedRoute)

EVENT_NOT_FOUND = "event not found"
ENDPOINT_NOT_FOUND = "webhook endpoint not found"
DELIVERY_NOT_FOUND = "this event was never sent to that endpoint"
NOT_FANNED_OUT = (
    "the event hasn't been sent yet; it will go to every endpoint without a replay"
)

_REPLAY_ERRORS: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "no such event, or it was never sent to that endpoint"
    },
    status.HTTP_409_CONFLICT: {"description": NOT_FANNED_OUT},
}


@router.post(
    "/webhook-endpoints",
    dependencies=[Depends(RequireRole("webhook"))],
    status_code=status.HTTP_201_CREATED,
)
def create_endpoint(
    body: WebhookEndpointCreate, session: SessionDep, response: Response
) -> WebhookEndpointCreated:
    """Register a URL to receive every event, signed (Standard Webhooks).

    The response holds the endpoint's secret. Store it: it is never shown
    again. Events created from now on are delivered to this endpoint.
    """
    if str(body.url) not in get_settings().webhook_allowed_urls:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Webhook destination not allowed"
        )
    response.headers["Cache-Control"] = "no-store"
    return webhooks.create_endpoint(session, body)


@router.get(
    "/webhook-endpoints/{endpoint_id}",
    dependencies=[Depends(RequireRole("webhook", "reader"))],
    responses={status.HTTP_404_NOT_FOUND: {"description": ENDPOINT_NOT_FOUND}},
)
def get_endpoint(endpoint_id: UUID, session: SessionDep) -> WebhookEndpoint:
    endpoint = webhooks.get_endpoint(session, endpoint_id)
    if endpoint is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, ENDPOINT_NOT_FOUND)
    return endpoint


_ROTATION_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"description": ENDPOINT_NOT_FOUND},
    409: {"description": "Rotation already pending or no longer current"},
}


@router.post(
    "/webhook-endpoints/{endpoint_id}/rotations",
    dependencies=[Depends(RequireRole("webhook"))],
    status_code=201,
    responses=_ROTATION_ERRORS,
)
def start_rotation(
    endpoint_id: UUID, session: SessionDep, response: Response
) -> WebhookRotation:
    """Start signing with both secrets. Save the new secret from this response."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return webhooks.start_rotation(session, endpoint_id)
    except webhooks.EndpointNotFound:
        raise HTTPException(404, ENDPOINT_NOT_FOUND) from None
    except webhooks.RotationConflict:
        raise HTTPException(409, "Rotation already pending") from None


@router.post(
    "/webhook-endpoints/{endpoint_id}/rotations/{rotation_id}",
    dependencies=[Depends(RequireRole("webhook"))],
    status_code=204,
    responses=_ROTATION_ERRORS,
)
def finish_rotation(
    endpoint_id: UUID, rotation_id: UUID, body: RotationDecision, session: SessionDep
) -> None:
    """Complete to keep the replacement, or cancel to keep the original secret."""
    try:
        webhooks.finish_rotation(
            session, endpoint_id, rotation_id, complete=body.action == "complete"
        )
    except webhooks.EndpointNotFound:
        raise HTTPException(404, ENDPOINT_NOT_FOUND) from None
    except webhooks.RotationConflict:
        raise HTTPException(409, "Rotation is not pending") from None


@router.get(
    "/events/{event_id}/deliveries",
    dependencies=[Depends(RequireRole("webhook", "reader"))],
    responses={status.HTTP_404_NOT_FOUND: {"description": EVENT_NOT_FOUND}},
)
def get_deliveries(event_id: UUID, session: SessionDep) -> EventDeliveries:
    """Where an event has been sent, and every attempt."""
    try:
        return webhooks.get_deliveries(session, event_id)
    except webhooks.EventNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, EVENT_NOT_FOUND) from None


@router.post(
    "/events/{event_id}/replay",
    dependencies=[Depends(RequireRole("webhook"))],
    status_code=status.HTTP_202_ACCEPTED,
    responses=_REPLAY_ERRORS,
)
def replay_event(
    event_id: UUID, session: SessionDep, endpoint_id: UUID | None = None
) -> ReplayResponse:
    """Send an event again: to every endpoint, or only `?endpoint_id=...`.

    Delivered and dead deliveries are queued again with a fresh set of
    attempts; pending ones are already on their way and are left alone.
    202 Accepted: the worker sends them shortly, this call doesn't wait.
    webhook-id stays the event id, so receivers that dedupe will drop an
    event they already applied.
    """
    try:
        return webhooks.replay(session, event_id, endpoint_id)
    except webhooks.EventNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, EVENT_NOT_FOUND) from None
    except webhooks.EndpointNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, DELIVERY_NOT_FOUND) from None
    except webhooks.EventNotFannedOut:
        raise HTTPException(status.HTTP_409_CONFLICT, NOT_FANNED_OUT) from None
