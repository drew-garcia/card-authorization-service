"""Read-only investigation endpoints."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query

from authz.api.access import ProtectedRoute, RequireRole
from authz.api.deps import SessionDep
from authz.services import investigation

router = APIRouter(
    tags=["investigation"],
    route_class=ProtectedRoute,
    dependencies=[Depends(RequireRole("reader"))],
)


def _check_card(session: SessionDep, card_id: UUID) -> None:
    from authz.services.cards import get_card

    if get_card(session, card_id) is None:
        raise HTTPException(404, "Card not found")


@router.get("/authorizations/{authorization_id}")
def get_authorization(authorization_id: UUID, session: SessionDep) -> dict[str, object]:
    result = investigation.authorization(session, authorization_id)
    if result is None:
        raise HTTPException(404, "Authorization not found")
    return result


@router.get("/authorizations/{authorization_id}/events")
def get_events(authorization_id: UUID, session: SessionDep) -> list[dict[str, object]]:
    if investigation.authorization(session, authorization_id) is None:
        raise HTTPException(404, "Authorization not found")
    return investigation.events(session, authorization_id)


@router.get("/cards/{card_id}/authorizations")
def card_authorizations(
    card_id: UUID,
    session: SessionDep,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> list[dict[str, object]]:
    _check_card(session, card_id)
    return investigation.card_authorizations(session, card_id, limit, offset)


@router.get("/cards/{card_id}/holds")
def card_holds(
    card_id: UUID,
    session: SessionDep,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> list[dict[str, object]]:
    _check_card(session, card_id)
    return investigation.card_holds(session, card_id, limit, offset)


@router.get("/cards/{card_id}/transactions")
def card_transactions(
    card_id: UUID,
    session: SessionDep,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> list[dict[str, object]]:
    _check_card(session, card_id)
    return investigation.card_transactions(session, card_id, limit, offset)
