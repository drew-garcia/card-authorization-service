"""Business logic for approving or declining card swipes."""

from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert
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
from authz.services.velocity import Admitted, Exceeded, Unavailable, VelocityLimiter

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

    Velocity limits (services/velocity.py), unless limiter is None: before
    the transaction, a Lua script in Redis atomically takes a slot in the
    card's sliding windows, or says the card is over a limit, in which case
    the swipe is declined with velocity_exceeded without touching the
    balance (and still recorded, so its retries are idempotent). Only
    approvals count: if this call took a slot and the swipe didn't end up
    approved in Postgres (a decline, or any exception, even from commit()),
    the finally below gives the slot back. "The swipe", not "this call": a
    concurrent repeat may win the slot in Redis but lose the row lock in
    Postgres, so the slot's owner keeps it when the other copy approved. If Redis is down the
    check is skipped (fail open) and an approval is recorded with
    review_reason velocity_unchecked. design-notes/velocity-limits.md and
    design-notes/redis-failure-policy.md.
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
    if limiter is not None:
        # End the lookup's read transaction first, so this request doesn't
        # hold a pooled connection idle in a transaction while it waits on
        # Redis (design-notes/bugs.md, bug 1). Nothing relies on that
        # snapshot: under READ COMMITTED each statement sees fresh data.
        session.rollback()
        reservation = limiter.reserve(
            request.card_id, request.network_request_id, request.amount_cents
        )
    # Only a slot this call added is this call's to give back. new=False
    # means a concurrent repeat of this swipe holds it; that one decides.
    owns_slot = isinstance(reservation, Admitted) and reservation.new
    verdict = _Verdict()
    try:
        return _decide(
            session,
            request,
            hash_hex,
            over_velocity_limit=isinstance(reservation, Exceeded),
            velocity_unchecked=isinstance(reservation, Unavailable),
            verdict=verdict,
        )
    finally:
        # finally runs on return and on any exception alike.
        if owns_slot and not verdict.approved:
            assert limiter is not None  # owns_slot implies a reservation
            limiter.release(request.card_id, request.network_request_id)


@dataclass
class _Verdict:
    """Whether this network_request_id ended up approved in Postgres.

    Whoever committed it: this call, or a concurrent repeat answered from its
    row. Filled in as soon as it is known, so authorize() can read it even
    when an exception (an IdempotencyConflict) comes after. Unknown (an
    error before anything committed) stays False: the slot is given back.
    """

    approved: bool = False


def _decide(
    session: Session,
    request: AuthorizationRequest,
    hash_hex: str,
    *,
    over_velocity_limit: bool,
    velocity_unchecked: bool,
    verdict: _Verdict,
) -> AuthorizationResponse:
    """The transaction: debit (unless over the velocity limit), record, event."""
    if over_velocity_limit:
        # No debit: the card is over its velocity limit whatever its balance.
        return _record(session, request, hash_hex, "velocity_exceeded", None, verdict)

    # update() rather than text(): the column names are checked by pyright and
    # follow the model. col() tells pyright these are SQL columns, not ints.
    # The session begins a transaction on this first statement.
    statement = (
        update(CardRow)
        .where(
            col(CardRow.id) == request.card_id,
            col(CardRow.available_cents) >= request.amount_cents,
        )
        .values(available_cents=col(CardRow.available_cents) - request.amount_cents)
        .returning(col(CardRow.available_cents))
    )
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
        "velocity_unchecked" if velocity_unchecked and decline_reason is None else None
    )
    return _record(session, request, hash_hex, decline_reason, review_reason, verdict)


def _record(
    session: Session,
    request: AuthorizationRequest,
    hash_hex: str,
    decline_reason: DeclineReason | None,
    review_reason: ReviewReason | None,
    verdict: _Verdict,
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
        # Before _replay, which raises on a different body.
        verdict.approved = original.decision == "approved"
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
    # commit() flushes the pending HoldRow INSERT first.
    session.commit()
    verdict.approved = decision == "approved"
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
