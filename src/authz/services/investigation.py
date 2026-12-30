"""Read-only views of an authorization and a card's financial history."""

from uuid import UUID

from sqlalchemy import text
from sqlmodel import Session


def _rows(session: Session, sql: str, **params: object) -> list[dict[str, object]]:
    return [dict(row) for row in session.execute(text(sql), params).mappings()]  # pyright: ignore[reportDeprecated]  # raw SQL


def authorization(session: Session, authorization_id: UUID) -> dict[str, object] | None:
    rows = _rows(
        session,
        "SELECT id, network_request_id, card_id, amount_cents, decision, decline_reason, review_reason, created_at FROM authorizations WHERE id = :id",
        id=authorization_id,
    )
    if not rows:
        return None
    item = rows[0]
    item["holds"] = _rows(
        session,
        "SELECT id, amount_cents, captured_cents, status, created_at FROM holds WHERE authorization_id = :id",
        id=authorization_id,
    )
    item["captures"] = _rows(
        session,
        "SELECT c.id, c.network_capture_id, c.amount_cents, c.created_at FROM captures c JOIN holds h ON h.id = c.hold_id WHERE h.authorization_id = :id ORDER BY c.created_at, c.id",
        id=authorization_id,
    )
    item["reversals"] = _rows(
        session,
        "SELECT r.id, r.network_reversal_id, r.created_at FROM reversals r JOIN holds h ON h.id = r.hold_id WHERE h.authorization_id = :id ORDER BY r.created_at, r.id",
        id=authorization_id,
    )
    item["advices"] = _rows(
        session,
        "SELECT id, advice_id, decision, outcome, overspend_cents, review_reason, created_at FROM advices WHERE authorization_id = :id",
        id=authorization_id,
    )
    return item


def events(session: Session, authorization_id: UUID) -> list[dict[str, object]]:
    return _rows(
        session,
        "SELECT id, event_type, event_sequence, created_at, published_at FROM outbox_events WHERE aggregate_id = :id ORDER BY event_sequence",
        id=authorization_id,
    )


def card_authorizations(
    session: Session, card_id: UUID, limit: int, offset: int
) -> list[dict[str, object]]:
    return _rows(
        session,
        "SELECT id, network_request_id, amount_cents, decision, decline_reason, review_reason, created_at FROM authorizations WHERE card_id = :id ORDER BY created_at DESC, id DESC LIMIT :limit OFFSET :offset",
        id=card_id,
        limit=limit,
        offset=offset,
    )


def card_holds(
    session: Session, card_id: UUID, limit: int, offset: int
) -> list[dict[str, object]]:
    return _rows(
        session,
        "SELECT h.id, h.authorization_id, h.amount_cents, h.captured_cents, h.status, h.created_at FROM holds h JOIN authorizations a ON a.id = h.authorization_id WHERE a.card_id = :id ORDER BY h.created_at DESC, h.id DESC LIMIT :limit OFFSET :offset",
        id=card_id,
        limit=limit,
        offset=offset,
    )


def card_transactions(
    session: Session, card_id: UUID, limit: int, offset: int
) -> list[dict[str, object]]:
    return _rows(
        session,
        "SELECT t.id, t.capture_id, t.kind, e.amount_cents AS card_spend_cents, t.created_at FROM ledger_transactions t JOIN ledger_entries e ON e.ledger_transaction_id = t.id WHERE e.card_id = :id ORDER BY t.created_at DESC, t.id DESC LIMIT :limit OFFSET :offset",
        id=card_id,
        limit=limit,
        offset=offset,
    )
