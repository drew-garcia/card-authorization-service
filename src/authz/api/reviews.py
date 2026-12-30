"""Operator review queue and resolution endpoints."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from authz.api.access import ProtectedRoute, RequireRole
from authz.api.deps import SessionDep
from authz.schemas import ReviewItem, ReviewResolution, ReviewResolutionRequest
from authz.services import reviews

router = APIRouter(
    prefix="/reviews",
    tags=["reviews"],
    route_class=ProtectedRoute,
    dependencies=[Depends(RequireRole())],
)
SourceType = Literal["authorization", "advice"]


@router.get("")
def list_reviews(
    session: SessionDep,
    status: Literal["open", "resolved", "all"] = "open",
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> list[ReviewItem]:
    return reviews.list_reviews(session, status=status, limit=limit, offset=offset)


@router.get("/{source_type}/{source_id}")
def get_review(
    source_type: SourceType, source_id: UUID, session: SessionDep
) -> ReviewItem:
    item = reviews.get_review(session, source_type, source_id)
    if item is None:
        raise HTTPException(404, "Review not found")
    return item


@router.get("/{source_type}/{source_id}/history")
def get_review_history(
    source_type: SourceType, source_id: UUID, session: SessionDep
) -> list[ReviewResolution]:
    item = reviews.get_review(session, source_type, source_id)
    if item is None:
        raise HTTPException(404, "Review not found")
    return [item.resolution] if item.resolution else []


@router.post("/{source_type}/{source_id}/resolve", status_code=201)
def resolve_review(
    source_type: SourceType,
    source_id: UUID,
    body: ReviewResolutionRequest,
    request: Request,
    session: SessionDep,
) -> ReviewResolution:
    result = reviews.resolve_review(
        session, source_type, source_id, request.state.api_client_id, body
    )
    if result is None:
        if reviews.get_review(session, source_type, source_id) is None:
            raise HTTPException(404, "Review not found")
        raise HTTPException(409, "Review already resolved")
    return result
