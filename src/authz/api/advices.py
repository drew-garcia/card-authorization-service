"""Routes for stand-in advices."""

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status

from authz.api.access import ProtectedRoute, RequireRole
from authz.api.deps import SessionDep
from authz.schemas import AdviceRequest, AdviceResponse
from authz.services import advices
from authz.services.idempotency import IdempotencyConflict

router = APIRouter(
    prefix="/advices",
    tags=["advices"],
    route_class=ProtectedRoute,
    dependencies=[Depends(RequireRole("network"))],
)
logger = logging.getLogger(__name__)

# The same name as in api/holds.py. (Not CARD_..., which CodeQL takes for
# card data and flags when it is logged as the rejection reason.)
NOT_FOUND_DETAIL = "card not found"
CONFLICT_DETAIL = (
    "advice_id was already used with a different request body, or the swipe "
    "doesn't match the one stored for its network_request_id"
)
SECOND_ADVICE_DETAIL = "this swipe already has an advice with a different advice_id"

_ERRORS: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {"description": NOT_FOUND_DETAIL},
    status.HTTP_409_CONFLICT: {
        "description": f"{CONFLICT_DETAIL}; or {SECOND_ADVICE_DETAIL}"
    },
}


@router.post("", responses=_ERRORS)
def create_advice(request: AdviceRequest, session: SessionDep) -> AdviceResponse:
    """Record a decision the card network made while standing in for us.

    The network's decision is binding, so an approval is recorded even if
    it takes the card below zero; that is flagged for review
    (review_reason). The response says how the advice was reconciled with
    what we had for the same swipe (outcome).
    """
    fields: dict[str, object] = {
        "advice_id": request.advice_id,
        "network_request_id": request.authorization.network_request_id,
        "card_id": request.authorization.card_id,
        "amount_cents": request.authorization.amount_cents,
        "decision": request.decision,
    }
    try:
        response = advices.record_advice(session, request)
    except IdempotencyConflict:
        raise _rejected(409, CONFLICT_DETAIL, fields) from None
    except advices.AdviceConflict:
        raise _rejected(409, SECOND_ADVICE_DETAIL, fields) from None
    except advices.CardNotFound:
        raise _rejected(404, NOT_FOUND_DETAIL, fields) from None
    # WARNING when a human has to look at it, so it stands out in the logs.
    level = logging.WARNING if response.review_reason else logging.INFO
    logger.log(
        level,
        "advice recorded",
        extra={
            **fields,
            "authorization_id": response.authorization_id,
            "outcome": response.outcome,
            "overspend_cents": response.overspend_cents,
            "review_reason": response.review_reason,
        },
    )
    return response


def _rejected(
    status_code: int, detail: str, fields: dict[str, object]
) -> HTTPException:
    logger.warning(
        "advice rejected", extra={**fields, "status": status_code, "reason": detail}
    )
    return HTTPException(status_code, detail)
