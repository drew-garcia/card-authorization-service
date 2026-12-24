"""Routes for webhook endpoints, delivery history and replay."""

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status

from authz.api.access import require
from authz.api.deps import SessionClosingRoute, SessionDep
from authz.schemas import (
    EventDeliveries,
    ReplayResponse,
    WebhookEndpoint,
    WebhookEndpointCreate,
    WebhookEndpointCreated,
)
from authz.services import webhooks
from authz.settings import get_settings

router = APIRouter(tags=["webhooks"], route_class=SessionClosingRoute)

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
    dependencies=[Depends(require("webhook"))],
    status_code=status.HTTP_201_CREATED,
)
def create_endpoint(
    body: WebhookEndpointCreate, session: SessionDep
) -> WebhookEndpointCreated:
    """Register a URL to receive every event, signed (Standard Webhooks).

    The response holds the endpoint's secret. Store it: it is never shown
    again. Events created from now on are delivered to this endpoint.
    """
    if str(body.url) not in get_settings().webhook_allowed_urls:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Webhook destination not allowed"
        )
    return webhooks.create_endpoint(session, body)


@router.get(
    "/webhook-endpoints/{endpoint_id}",
    dependencies=[Depends(require("webhook", "reader"))],
    responses={status.HTTP_404_NOT_FOUND: {"description": ENDPOINT_NOT_FOUND}},
)
def get_endpoint(endpoint_id: UUID, session: SessionDep) -> WebhookEndpoint:
    endpoint = webhooks.get_endpoint(session, endpoint_id)
    if endpoint is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, ENDPOINT_NOT_FOUND)
    return endpoint


@router.get(
    "/events/{event_id}/deliveries",
    dependencies=[Depends(require("webhook", "reader"))],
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
    dependencies=[Depends(require("webhook"))],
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
