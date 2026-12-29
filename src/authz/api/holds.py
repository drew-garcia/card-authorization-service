"""Routes for settling holds: captures and reversals."""

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status

from authz.api.access import ProtectedRoute, RequireRole
from authz.api.deps import SessionDep
from authz.schemas import (
    CaptureRequest,
    CaptureResponse,
    ReversalRequest,
    ReversalResponse,
)
from authz.services import holds
from authz.services.idempotency import IdempotencyConflict

router = APIRouter(
    tags=["holds"],
    route_class=ProtectedRoute,
    dependencies=[Depends(RequireRole("network"))],
)
logger = logging.getLogger(__name__)

NOT_FOUND_DETAIL = "authorization not found"
NOT_APPROVED_DETAIL = "authorization was declined, so it has no hold"
CAPTURE_CONFLICT_DETAIL = (
    "network_capture_id was already used with a different request body"
)
REVERSAL_CONFLICT_DETAIL = (
    "network_reversal_id was already used with a different request body"
)

# Listed so /docs shows them; FastAPI only documents 200 and 422 itself.
# Annotated because dict is invariant: pyright would infer dict[int, ...] and
# reject it where FastAPI expects dict[int | str, ...].
_ERRORS: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {"description": NOT_FOUND_DETAIL},
    status.HTTP_409_CONFLICT: {
        "description": "the hold can't make this move, or the network ID was "
        "reused with a different body"
    },
}


@router.post("/captures", responses=_ERRORS)
def create_capture(request: CaptureRequest, session: SessionDep) -> CaptureResponse:
    """Capture all or part of an approved authorization's hold.

    The captured amount stays spent; the rest of the hold goes back to the
    card. Only a pending hold can be captured, once, for at most its amount.
    """
    fields: dict[str, object] = {
        "network_capture_id": request.network_capture_id,
        "authorization_id": request.authorization_id,
        "amount_cents": request.amount_cents,
    }
    try:
        response = holds.capture(session, request)
    except IdempotencyConflict:
        raise _rejected(409, CAPTURE_CONFLICT_DETAIL, "capture", fields) from None
    except (holds.InvalidHoldTransition, holds.CaptureExceedsHold) as e:
        raise _rejected(409, str(e), "capture", fields) from None
    except holds.AuthorizationNotApproved:
        raise _rejected(409, NOT_APPROVED_DETAIL, "capture", fields) from None
    except holds.AuthorizationNotFound:
        raise _rejected(404, NOT_FOUND_DETAIL, "capture", fields) from None
    logger.info(
        "capture recorded",
        extra={
            **fields,
            "capture_id": response.capture_id,
            "released_cents": response.released_cents,
            "hold_status": response.hold_status,
        },
    )
    return response


@router.post("/reversals", responses=_ERRORS)
def create_reversal(request: ReversalRequest, session: SessionDep) -> ReversalResponse:
    """Release the whole hold of an approved authorization.

    Only a pending hold can be reversed.
    """
    fields: dict[str, object] = {
        "network_reversal_id": request.network_reversal_id,
        "authorization_id": request.authorization_id,
    }
    try:
        response = holds.reverse(session, request)
    except IdempotencyConflict:
        raise _rejected(409, REVERSAL_CONFLICT_DETAIL, "reversal", fields) from None
    except holds.InvalidHoldTransition as e:
        raise _rejected(409, str(e), "reversal", fields) from None
    except holds.AuthorizationNotApproved:
        raise _rejected(409, NOT_APPROVED_DETAIL, "reversal", fields) from None
    except holds.AuthorizationNotFound:
        raise _rejected(404, NOT_FOUND_DETAIL, "reversal", fields) from None
    logger.info(
        "reversal recorded",
        extra={
            **fields,
            "reversal_id": response.reversal_id,
            "released_cents": response.released_cents,
            "hold_status": response.hold_status,
        },
    )
    return response


def _rejected(
    status_code: int, detail: str, operation: str, fields: dict[str, object]
) -> HTTPException:
    """Log a refused capture or reversal at WARNING and build its HTTP error.

    A 404 or 409 here usually means the network and we disagree about a
    hold's state, which is worth a look, so it is a WARNING, not just the
    middleware's INFO line.
    """
    logger.warning(
        f"{operation} rejected",
        extra={**fields, "status": status_code, "reason": detail},
    )
    return HTTPException(status_code, detail)
