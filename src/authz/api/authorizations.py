"""Routes for card authorizations."""

import logging

from fastapi import APIRouter, HTTPException, status

from authz.api.deps import SessionClosingRoute, SessionDep
from authz.schemas import AuthorizationRequest, AuthorizationResponse
from authz.services.authorizations import IdempotencyConflict, authorize

router = APIRouter(
    prefix="/authorizations", tags=["authorizations"], route_class=SessionClosingRoute
)
logger = logging.getLogger(__name__)

CONFLICT_DETAIL = "network_request_id was already used with a different request body"


@router.post(
    "",
    # Listed so /docs shows the 409; FastAPI only documents 200 and 422 itself.
    responses={status.HTTP_409_CONFLICT: {"description": CONFLICT_DETAIL}},
)
def create_authorization(
    request: AuthorizationRequest, session: SessionDep
) -> AuthorizationResponse:
    """Approve or decline a card swipe.

    Both outcomes are 200: a decline is a valid answer, not an error. An
    unknown card is a decline with reason card_not_found. A repeat of a
    network_request_id with the same body returns the original response; with
    a different body it is a 409.
    """
    try:
        response = authorize(session, request)
    except IdempotencyConflict:
        logger.warning(
            "idempotency conflict",
            extra={
                "network_request_id": request.network_request_id,
                "card_id": request.card_id,
            },
        )
        # The service doesn't know about HTTP; the route maps its error.
        raise HTTPException(status.HTTP_409_CONFLICT, detail=CONFLICT_DETAIL) from None
    # Logged here, not in the service, so the correctness core stays free of
    # logging. A repeat logs this too, with its own request ID and the
    # original authorization_id, which is how a retry is linked to the first.
    logger.info(
        "authorization decided",
        extra={
            "network_request_id": response.network_request_id,
            "authorization_id": response.authorization_id,
            "card_id": response.card_id,
            "amount_cents": response.amount_cents,
            "decision": response.decision,
            "decline_reason": response.decline_reason,
        },
    )
    return response
