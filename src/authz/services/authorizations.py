"""Business logic for approving or declining card swipes."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, col, select

from authz.models import AuthorizationRow, CardRow, HoldRow
from authz.schemas import (
    AuthorizationDecided,
    AuthorizationRequest,
    AuthorizationResponse,
    Decision,
    DeclineReason,
    ReviewReason,
)
from authz.services import outbox

# Re-exported: they lived here before captures and reversals needed them too.
from authz.services.idempotency import IdempotencyConflict, request_hash
from authz.services.velocity import (
    Admitted,
    Exceeded,
    Reservation,
    Unavailable,
    VelocityLimiter,
)

__all__ = ["IdempotencyConflict", "authorize", "request_hash"]


def authorize(
    session: Session,
    request: AuthorizationRequest,
    *,
    limiter: VelocityLimiter | None,
) -> AuthorizationResponse:
    """Approve the swipe if it fits the card's available balance, then subtract it.

    Every decision is recorded in the authorizations table. The balance change
    and that record are committed together, in one transaction.

    The check and the subtraction are one conditional UPDATE (hard rule 3):
    Postgres only subtracts if the balance still covers the amount, and
    returns the new balance. No row back means decline. A concurrent swipe on
    the same card waits on the row lock the UPDATE takes, then re-checks the
    WHERE clause against the committed balance. There is no read-then-write
    gap in Python, and no retries. design-notes/race-fixes.md compares this
    with SELECT ... FOR UPDATE and SERIALIZABLE.

    Idempotent on network_request_id (hard rule 4). A repeat whose original
    has already committed is found by a first lookup and answered from the
    stored row, without touching the card. For one whose original is still in
    flight, the record is written with INSERT ... ON CONFLICT DO NOTHING
    against a unique constraint. If another transaction holds the same id,
    Postgres makes this INSERT wait until that one commits, then inserts
    nothing. Nothing back means this is a repeat: we roll back, which undoes
    the debit above, and answer from the stored row. Either way the same body
    hash gets the original response; a different one raises
    IdempotencyConflict (409). Only that in-flight case takes the card's row
    lock and debits briefly before rolling back; that was the trade-off chosen
    over claiming the id first, which would need a nullable decision column.

    Every decision also appends an authorization.approved or
    authorization.declined event to the outbox, in the same transaction.

    An approval also places a pending hold for the amount, in the same
    transaction, so the debit and the hold always commit (or roll back)
    together. A repeat rolls back before the hold is written, so it never
    makes a second one.

    With velocity enabled, serialize the reservation and its outcome on
    the card row. A flush between reservation and commit cannot give the
    next swipe a fresh window: it waits for this decision before restoring
    history. The guarded debit remains the final balance check.
    """
    hash_hex = request_hash(request)

    # Fast path for a repeat whose original has already committed (most of
    # them: a network retries after its timeout, by when the original is
    # usually done). It is answered from the stored row without touching the
    # card. Before this, every repeat took the card's row lock and debited it
    # below, only to roll back at the INSERT; under load most authorize calls
    # were repeats, queued on hot cards' locks behind live swipes
    # (design-notes/bugs.md, bug 4). A plain read is enough here: a row that
    # exists never changes, and if it doesn't exist yet the unique key below
    # still settles the race with an original that is still in flight.
    original = _find(session, request.network_request_id)
    if original is not None:
        return _replay(session, original, hash_hex)

    # `limiter` is keyword-only with no default, so no caller can forget
    # it; None is an explicit "no velocity limits".
    reservation = None
    revision = 0
    if limiter is not None:
        # A bounded Redis wait now costs one connection. Keep the fast replay
        # above lock-free, and recheck after waiting for a concurrent winner.
        revision = _lock_card(session, request.card_id)
        original = _find(session, request.network_request_id)
        if original is not None:
            return _replay(session, original, hash_hex)
        reservation = limiter.reserve(
            request.card_id,
            request.network_request_id,
            request.amount_cents,
            revision=revision,
            history=lambda: _window(
                session, request.card_id, limiter.limits.daily_window_ms
            ),
        )
    owns_slot = isinstance(reservation, Admitted) and reservation.new
    try:
        response = _decide(session, request, hash_hex, reservation)
    except Exception:
        if owns_slot and limiter is not None:
            _reconcile_slot(session, request, limiter, revision)
        raise
    if owns_slot and limiter is not None and response.decision == "declined":
        limiter.release(request.card_id, request.network_request_id, revision=revision)
    return response


def _reconcile_slot(
    session: Session,
    request: AuthorizationRequest,
    limiter: VelocityLimiter,
    revision: int,
) -> None:
    """A connection failure can mean either rollback or a lost COMMIT reply.

    Reacquire the card lock in a fresh transaction. This waits for the first
    transaction to finish and prevents another copy from adopting the slot
    between our lookup and release. Preserve the original exception.
    """
    try:
        session.rollback()
        with session.begin():
            _lock_card(session, request.card_id)
            stored = _find(session, request.network_request_id)
            if (
                stored is None
                or stored.card_id != request.card_id
                or stored.decision != "approved"
            ):
                limiter.release(
                    request.card_id, request.network_request_id, revision=revision
                )
    except SQLAlchemyError:
        # Still uncertain. Keep the reservation until its normal expiry.
        return


def _lock_card(session: Session, card_id: UUID) -> int:
    # SQLAlchemy renders key_share=True without read=True as FOR NO KEY UPDATE.
    # Serialize writers but allow the KEY SHARE foreign-key check when a
    # declined advice inserts the same network ID before we do.
    return (
        session.exec(
            select(CardRow.velocity_revision)
            .where(CardRow.id == card_id)
            .with_for_update(key_share=True)
        ).first()
        or 0
    )


def _window(session: Session, card_id: UUID, day_ms: int) -> list[tuple[str, int, int]]:
    """Use one row per approval. Created and matched approvals already have
    an approved authorization. An override has only a declined authorization,
    so its window starts at the advice, even for a much older swipe."""
    rows = session.execute(  # pyright: ignore[reportDeprecated]  # raw SQL
        text("""
            SELECT network_request_id, amount_cents, coalesce(velocity_at, created_at)
            FROM authorizations a
            WHERE card_id = :card AND decision = 'approved'
              AND coalesce(velocity_at, created_at) > now() - make_interval(secs => :seconds)
            UNION ALL
            SELECT network_request_id, amount_cents, created_at
            FROM advices
            WHERE card_id = :card AND outcome = 'approved_override'
              AND created_at > now() - make_interval(secs => :seconds)
        """),
        {"card": card_id, "seconds": day_ms / 1000},
    )
    return [(rid, amount, int(at.timestamp() * 1000)) for rid, amount, at in rows]


def _decide(
    session: Session,
    request: AuthorizationRequest,
    hash_hex: str,
    reservation: Reservation | None,
) -> AuthorizationResponse:
    """The transaction: debit (unless over the velocity limit), record, event."""
    if isinstance(reservation, Exceeded):
        # No debit: the card is over its velocity limit whatever its balance.
        return _record(session, request, hash_hex, "velocity_exceeded", None, None)

    # update() rather than text(): the column names are checked by pyright and
    # follow the model. col() tells pyright these are SQL columns, not ints.
    statement = (
        update(CardRow)
        .where(
            col(CardRow.id) == request.card_id,
            col(CardRow.available_cents) >= request.amount_cents,
        )
        .values(available_cents=col(CardRow.available_cents) - request.amount_cents)
        .returning(col(CardRow.available_cents))
    )
    # Each committed approval advances the durable revision. Redis may lose
    # only some recent writes while retaining a nonempty, internally consistent
    # window. The next swipe then sees a stale marker and restores from Postgres.
    statement = statement.values(velocity_revision=col(CardRow.velocity_revision) + 1)
    new_balance_cents = session.exec(statement).scalar_one_or_none()

    if new_balance_cents is not None:
        decline_reason: DeclineReason | None = None
    else:
        # Only a decline needs to know why. Reading here is safe: a decline
        # changes nothing, so a stale answer can't move money.
        card_exists = session.exec(
            select(CardRow.id).where(CardRow.id == request.card_id)
        ).first()
        decline_reason = "insufficient_funds" if card_exists else "card_not_found"
    # Only an approval is flagged: a decline moved no money, so there's
    # nothing for fraud review to look at.
    review_reason: ReviewReason | None = (
        "velocity_unchecked"
        if isinstance(reservation, Unavailable) and decline_reason is None
        else None
    )
    reserved_at = reservation.at if isinstance(reservation, Admitted) else None
    return _record(
        session, request, hash_hex, decline_reason, review_reason, reserved_at
    )


def _record(
    session: Session,
    request: AuthorizationRequest,
    hash_hex: str,
    decline_reason: DeclineReason | None,
    review_reason: ReviewReason | None,
    reserved_at: datetime | None,
) -> AuthorizationResponse:
    """Write the decision, its hold and its event, and commit (or replay a repeat)."""
    decision: Decision = "approved" if decline_reason is None else "declined"
    # A Core insert rather than session.add(): the ORM can't express
    # ON CONFLICT. id is passed explicitly because the model's default_factory
    # only runs when a model object is built, not for a Core insert.
    authorization_id = session.exec(
        insert(AuthorizationRow)
        .values(
            id=uuid4(),
            network_request_id=request.network_request_id,
            request_hash=hash_hex,
            card_id=request.card_id,
            amount_cents=request.amount_cents,
            decision=decision,
            decline_reason=decline_reason,
            review_reason=review_reason,
            velocity_at=reserved_at if decision == "approved" else None,
        )
        .on_conflict_do_nothing(index_elements=["network_request_id"])
        .returning(col(AuthorizationRow.id))
    ).scalar_one_or_none()

    if authorization_id is None:
        # A repeat whose original committed while we ran. Roll back first so
        # the debit above never commits, then read the original. It is
        # visible: ON CONFLICT only resolves once the other transaction has
        # committed, and under READ COMMITTED each new statement sees
        # everything committed before it starts.
        session.rollback()
        original = _find(session, request.network_request_id)
        assert original is not None  # it just conflicted with us
        return _replay(session, original, hash_hex)

    if decision == "approved":
        session.add(
            HoldRow(
                authorization_id=authorization_id,
                card_id=request.card_id,
                amount_cents=request.amount_cents,
            )
        )
    # The event, in the same transaction (hard rule 2). It comes after the
    # repeat check above, so a retry never writes a second one, and a
    # decline gets one too: consumers hear about every decision.
    outbox.append_event(
        session,
        aggregate_type="authorization",
        aggregate_id=authorization_id,
        # Spelled out rather than f"authorization.{decision}": pyright can
        # check a literal string against EventType, but not an f-string.
        event_type=(
            "authorization.approved"
            if decision == "approved"
            else "authorization.declined"
        ),
        payload=AuthorizationDecided(
            authorization_id=authorization_id,
            network_request_id=request.network_request_id,
            card_id=request.card_id,
            amount_cents=request.amount_cents,
            currency=request.currency,
            merchant_name=request.merchant_name,
            merchant_category_code=request.merchant_category_code,
            decision=decision,
            decline_reason=decline_reason,
            review_reason=review_reason,
        ),
    )
    session.commit()
    return AuthorizationResponse(
        authorization_id=authorization_id,
        network_request_id=request.network_request_id,
        card_id=request.card_id,
        amount_cents=request.amount_cents,
        decision=decision,
        decline_reason=decline_reason,
    )


def _find(session: Session, network_request_id: str) -> AuthorizationRow | None:
    return session.exec(
        select(AuthorizationRow).where(
            AuthorizationRow.network_request_id == network_request_id
        )
    ).first()


def _replay(
    session: Session, original: AuthorizationRow, hash_hex: str
) -> AuthorizationResponse:
    """Answer a repeated network_request_id from the stored authorization.

    Same body: the original response. Different body: IdempotencyConflict.
    The response is built before rolling back, because a rollback expires
    loaded rows and reading one again would run another SELECT. Rolling back
    ends the read's transaction (nothing was written), so the connection goes
    back to the pool now rather than when the request's session is closed.
    """
    stored_hash = original.request_hash
    response = _to_response(original)
    session.rollback()
    if stored_hash != hash_hex:
        raise IdempotencyConflict(response.network_request_id)
    return response


def _to_response(row: AuthorizationRow) -> AuthorizationResponse:
    """Rebuild the original response from its stored row.

    model_validate checks decision and decline_reason against the Literal
    types, since the row stores them as plain text.
    """
    return AuthorizationResponse.model_validate(
        {
            "authorization_id": row.id,
            "network_request_id": row.network_request_id,
            "card_id": row.card_id,
            "amount_cents": row.amount_cents,
            "decision": row.decision,
            "decline_reason": row.decline_reason,
        }
    )
