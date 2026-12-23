"""Business logic for stand-in advices (design-notes/stand-in-advices.md).

When we don't answer a swipe in time, the card network "stands in": it
approves or declines the swipe by itself (approving up to a small limit) and
later tells us with an advice. The network's decision is binding: the
merchant has already been told. So an approved advice is recorded even when
it takes the card's balance below zero, and flagged for review.

The delayed swipe usually still reaches us, before or after the advice. So
an advice is reconciled with whatever we already have for the same
network_request_id:

    ours          advice     outcome            money
    -----------   --------   -----------------  ----------------------------
    nothing       approved   created            debit (may go negative), hold
    nothing       declined   created            none
    approved      approved   matched            none
    declined      declined   matched            none
    declined      approved   approved_override  debit (may go negative), hold
    approved,     declined   released_hold      hold voided, cents given back
      hold pending
    approved,     declined   unreconciled       none: flagged for a human
      hold settled

Our authorization row is never changed: it records what we decided. The
advice row records what the network decided, and the hold follows the
network.

Idempotent on advice_id (hard rule 4): the same body returns the original
response, a different body raises IdempotencyConflict (409). A second advice
for a swipe that already has one raises AdviceConflict (409).

Lock order, which keeps this deadlock-free with the other operations:

- No authorization yet: card (the debit), then the new authorization's
  unique key. The same order as authorize(), so an authorize and an advice
  for the same swipe can't wait on each other in a cycle. Whoever inserts
  the authorization second rolls back (undoing its debit) and goes again.
- Authorization exists: its hold (FOR UPDATE), then the card. The same
  order as captures, reversals and hold expiry. authorize() never locks an
  existing hold, so it can't close a cycle either.
"""

from uuid import UUID, uuid4

from sqlalchemy import func, update
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Session, col, select

from authz.models import AdviceRow, AuthorizationRow, CardRow, HoldRow
from authz.schemas import (
    AdviceOutcome,
    AdviceRequest,
    AdviceResponse,
    AdviceReviewReason,
    AuthorizationAdvised,
    AuthorizationDecided,
    AuthorizationRequest,
    DeclineReason,
)
from authz.services import outbox
from authz.services.idempotency import IdempotencyConflict, request_hash


class CardNotFound(Exception):
    """The advice is for a card we don't have, so there is nothing to debit."""


class AdviceConflict(Exception):
    """The swipe already has an advice with a different advice_id."""


def record_advice(session: Session, request: AdviceRequest) -> AdviceResponse:
    """Record the network's stand-in decision and reconcile it with ours.

    One transaction: the advice row, any debit, hold change and their
    outbox events commit together (hard rule 2).
    """
    try:
        return _record_advice(session, request)
    except Exception:
        # Ends the transaction and frees its locks straight away, rather
        # than when the request's session is closed.
        session.rollback()
        raise


def _record_advice(session: Session, request: AdviceRequest) -> AdviceResponse:
    hash_hex = request_hash(request)
    # The swipe's own hash, the one authorize() stores, so a late swipe
    # arriving after this advice is answered as a repeat.
    swipe_hash = request_hash(request.authorization)

    # Fast path for a repeat whose original has committed. An advice row
    # never changes, so a plain read is enough.
    existing = _find_advice(session, request.advice_id)
    if existing is not None:
        return _replay(session, existing, hash_hex)

    # Cards are never deleted, so a plain read is a safe answer.
    card_exists = session.exec(
        select(CardRow.id).where(CardRow.id == request.authorization.card_id)
    ).first()
    if card_exists is None:
        raise CardNotFound(request.authorization.card_id)

    # At most two rounds: if the first loses the race to insert the
    # authorization, the second finds it.
    authorization = _find_authorization(session, request)
    if authorization is None:
        response = _create(session, request, hash_hex, swipe_hash)
        if response is not None:
            return response
        authorization = _find_authorization(session, request)
        assert authorization is not None  # it just conflicted with us
    return _reconcile(session, request, hash_hex, swipe_hash, authorization)


def _create(
    session: Session, request: AdviceRequest, hash_hex: str, swipe_hash: str
) -> AdviceResponse | None:
    """No authorization yet: the advice creates it.

    Returns None if a concurrent authorize (or advice) inserted the same
    network_request_id first; this transaction is rolled back by then.
    """
    swipe = request.authorization
    approved = request.decision == "approved"
    overspend_cents = 0
    if approved:
        # Card first, as authorize() does. Unconditional: the network has
        # already approved it.
        overspend_cents = _debit(session, swipe.card_id, swipe.amount_cents)

    decline_reason: DeclineReason | None = None if approved else "stand_in_declined"
    authorization_id = session.exec(
        insert(AuthorizationRow)
        .values(
            id=uuid4(),
            network_request_id=swipe.network_request_id,
            request_hash=swipe_hash,
            card_id=swipe.card_id,
            amount_cents=swipe.amount_cents,
            decision=request.decision,
            decline_reason=decline_reason,
        )
        .on_conflict_do_nothing(index_elements=["network_request_id"])
        .returning(col(AuthorizationRow.id))
    ).scalar_one_or_none()
    if authorization_id is None:
        # The swipe (or another advice) committed it while we ran. Roll back,
        # which undoes the debit, and reconcile with it instead.
        session.rollback()
        return None

    outcome: AdviceOutcome = "created"
    advice = _insert_advice(
        session,
        request,
        hash_hex,
        authorization_id,
        outcome,
        overspend_cents,
    )
    if advice is None:
        # Only advice_id can clash here: the authorization is brand new, so
        # no other advice can point at it. The advice_id was used for
        # another swipe: answered from that row (a 409, as the body differs).
        return _replay_after_conflict(session, request.advice_id, hash_hex)
    advice_record_id, review_reason = advice

    hold_id = None
    if approved:
        hold_id = uuid4()
        session.add(
            HoldRow(
                id=hold_id,
                authorization_id=authorization_id,
                card_id=swipe.card_id,
                amount_cents=swipe.amount_cents,
            )
        )
    outbox.append_event(
        session,
        aggregate_type="authorization",
        aggregate_id=authorization_id,
        event_type=("authorization.approved" if approved else "authorization.declined"),
        payload=_decided(authorization_id, swipe, request, decline_reason),
    )
    _append_advised(
        session,
        request,
        authorization_id,
        advice_record_id,
        outcome,
        overspend_cents,
        review_reason,
        voided_hold_id=None,
        released_cents=0,
    )
    session.commit()
    return _response(request, authorization_id, outcome, overspend_cents, review_reason)


def _reconcile(
    session: Session,
    request: AdviceRequest,
    hash_hex: str,
    swipe_hash: str,
    authorization: AuthorizationRow,
) -> AdviceResponse:
    """The authorization exists: compare the network's decision with ours."""
    swipe = request.authorization
    # Read everything needed from the row now: a rollback below expires it.
    authorization_id = authorization.id
    our_decision = authorization.decision
    if authorization.request_hash != swipe_hash:
        # Same network_request_id, different swipe: the advice is about
        # something else than what we have.
        session.rollback()
        raise IdempotencyConflict(swipe.network_request_id)

    # Hold before card, as captures do. Every approval has a hold; a
    # decline has none (until an override below gives it one).
    hold = _lock_hold(session, authorization_id)
    # Look the advice up again only now, after the lock: a concurrent
    # duplicate that held the lock has committed by now (see holds.py).
    existing = _find_advice(session, request.advice_id)
    if existing is not None:
        return _replay(session, existing, hash_hex)
    if _authorization_has_advice(session, authorization_id):
        # Usually a different advice for this swipe (409). But a decline has
        # no hold to lock, so a concurrent duplicate of this very advice can
        # commit between the lookup above and this one: look again by
        # advice_id before refusing.
        return _replay_after_conflict(session, request.advice_id, hash_hex)

    outcome: AdviceOutcome
    overspend_cents = 0
    voided_hold_id: UUID | None = None
    released_cents = 0
    new_hold = False
    if request.decision == our_decision:
        outcome = "matched"
    elif request.decision == "approved":
        # We declined; the network approved. It's binding: debit it now.
        outcome = "approved_override"
        overspend_cents = _debit(session, swipe.card_id, swipe.amount_cents)
        new_hold = True
    elif hold is not None and hold.status == "pending":
        # We approved; the network declined, so the merchant was told no.
        # Give the money back.
        outcome = "released_hold"
        voided_hold_id = hold.id
        released_cents = hold.amount_cents
        session.exec(
            update(HoldRow)
            .where(col(HoldRow.id) == hold.id, col(HoldRow.status) == "pending")
            .values(status="voided", updated_at=func.now())
        )
        session.exec(
            update(CardRow)
            .where(col(CardRow.id) == hold.card_id)
            .values(available_cents=col(CardRow.available_cents) + released_cents)
        )
    else:
        # We approved and the hold was already captured, reversed or
        # expired. Nothing can be undone automatically: a human decides.
        outcome = "unreconciled"

    advice = _insert_advice(
        session, request, hash_hex, authorization_id, outcome, overspend_cents
    )
    if advice is None:
        # A concurrent advice won the race (on advice_id or on this swipe).
        # Rolling back undoes anything done above.
        return _replay_after_conflict(session, request.advice_id, hash_hex)
    advice_record_id, review_reason = advice

    if new_hold:
        session.add(
            HoldRow(
                authorization_id=authorization_id,
                card_id=swipe.card_id,
                amount_cents=swipe.amount_cents,
            )
        )
    _append_advised(
        session,
        request,
        authorization_id,
        advice_record_id,
        outcome,
        overspend_cents,
        review_reason,
        voided_hold_id=voided_hold_id,
        released_cents=released_cents,
    )
    session.commit()
    return _response(request, authorization_id, outcome, overspend_cents, review_reason)


def _debit(session: Session, card_id: UUID, amount_cents: int) -> int:
    """Subtract the amount even past zero; return how far past zero it went.

    Postgres does the subtraction under the row lock the UPDATE takes, and
    returns the new balance, so the overspend is computed from the balance
    the debit actually applied to, not from an earlier read (hard rule 3).
    """
    new_balance = session.exec(
        update(CardRow)
        .where(col(CardRow.id) == card_id)
        # Only created approvals and approved overrides debit here.
        # Matching advice and replays already have their original slot.
        .values(
            available_cents=col(CardRow.available_cents) - amount_cents,
            velocity_revision=col(CardRow.velocity_revision) + 1,
        )
        .returning(col(CardRow.available_cents))
    ).scalar_one()
    return overspend(new_balance + amount_cents, amount_cents)


def overspend(balance_before_cents: int, amount_cents: int) -> int:
    """The part of amount_cents the balance didn't cover.

    A balance already below zero covers none of it.
    """
    covered = min(max(balance_before_cents, 0), amount_cents)
    return amount_cents - covered


def review_reason_for(
    outcome: AdviceOutcome, overspend_cents: int
) -> AdviceReviewReason | None:
    """Why a human should look at this advice, or None if nobody needs to.

    An overspend is the most urgent (money we don't have), so it wins.
    """
    if overspend_cents > 0:
        return "stand_in_overspend"
    if outcome in ("approved_override", "released_hold"):
        return "stand_in_override"
    if outcome == "unreconciled":
        return "stand_in_unreconciled"
    return None


def _insert_advice(
    session: Session,
    request: AdviceRequest,
    hash_hex: str,
    authorization_id: UUID,
    outcome: AdviceOutcome,
    overspend_cents: int,
) -> tuple[UUID, AdviceReviewReason | None] | None:
    """Insert the advice row; None if a unique key (advice_id or swipe) clashed.

    ON CONFLICT DO NOTHING with no columns named covers both unique
    constraints. A concurrent insert of either makes this one wait until
    that transaction commits, then insert nothing.
    """
    swipe = request.authorization
    review_reason = review_reason_for(outcome, overspend_cents)
    advice_record_id = session.exec(
        insert(AdviceRow)
        .values(
            id=uuid4(),
            advice_id=request.advice_id,
            request_hash=hash_hex,
            authorization_id=authorization_id,
            network_request_id=swipe.network_request_id,
            card_id=swipe.card_id,
            amount_cents=swipe.amount_cents,
            decision=request.decision,
            outcome=outcome,
            overspend_cents=overspend_cents,
            review_reason=review_reason,
        )
        .on_conflict_do_nothing()
        .returning(col(AdviceRow.id))
    ).scalar_one_or_none()
    if advice_record_id is None:
        return None
    return advice_record_id, review_reason


def _replay_after_conflict(
    session: Session, advice_id: str, hash_hex: str
) -> AdviceResponse:
    """Our advice insert clashed with a committed one. Roll back, then answer.

    If the clash was on advice_id, it's a repeat: answered from that row. If
    it was on the swipe, a different advice got there first: 409.
    """
    session.rollback()
    original = _find_advice(session, advice_id)
    if original is None:
        session.rollback()
        raise AdviceConflict(advice_id)
    return _replay(session, original, hash_hex)


def _append_advised(
    session: Session,
    request: AdviceRequest,
    authorization_id: UUID,
    advice_record_id: UUID,
    outcome: AdviceOutcome,
    overspend_cents: int,
    review_reason: AdviceReviewReason | None,
    *,
    voided_hold_id: UUID | None,
    released_cents: int,
) -> None:
    swipe = request.authorization
    outbox.append_event(
        session,
        aggregate_type="authorization",
        aggregate_id=authorization_id,
        event_type="authorization.advised",
        payload=AuthorizationAdvised(
            authorization_id=authorization_id,
            advice_record_id=advice_record_id,
            advice_id=request.advice_id,
            network_request_id=swipe.network_request_id,
            card_id=swipe.card_id,
            amount_cents=swipe.amount_cents,
            decision=request.decision,
            outcome=outcome,
            overspend_cents=overspend_cents,
            review_reason=review_reason,
            hold_id=voided_hold_id,
            released_cents=released_cents,
        ),
    )


def _decided(
    authorization_id: UUID,
    swipe: AuthorizationRequest,
    request: AdviceRequest,
    decline_reason: DeclineReason | None,
) -> AuthorizationDecided:
    return AuthorizationDecided(
        authorization_id=authorization_id,
        network_request_id=swipe.network_request_id,
        card_id=swipe.card_id,
        amount_cents=swipe.amount_cents,
        currency=swipe.currency,
        merchant_name=swipe.merchant_name,
        merchant_category_code=swipe.merchant_category_code,
        decision=request.decision,
        decline_reason=decline_reason,
    )


def _response(
    request: AdviceRequest,
    authorization_id: UUID,
    outcome: AdviceOutcome,
    overspend_cents: int,
    review_reason: AdviceReviewReason | None,
) -> AdviceResponse:
    swipe = request.authorization
    return AdviceResponse(
        advice_id=request.advice_id,
        authorization_id=authorization_id,
        network_request_id=swipe.network_request_id,
        card_id=swipe.card_id,
        amount_cents=swipe.amount_cents,
        decision=request.decision,
        outcome=outcome,
        overspend_cents=overspend_cents,
        review_reason=review_reason,
    )


def _find_advice(session: Session, advice_id: str) -> AdviceRow | None:
    return session.exec(
        select(AdviceRow).where(AdviceRow.advice_id == advice_id)
    ).first()


def _authorization_has_advice(session: Session, authorization_id: UUID) -> bool:
    return (
        session.exec(
            select(AdviceRow.id).where(AdviceRow.authorization_id == authorization_id)
        ).first()
        is not None
    )


def _find_authorization(
    session: Session, request: AdviceRequest
) -> AuthorizationRow | None:
    return session.exec(
        select(AuthorizationRow).where(
            AuthorizationRow.network_request_id
            == request.authorization.network_request_id
        )
    ).first()


def _lock_hold(session: Session, authorization_id: UUID) -> HoldRow | None:
    return session.exec(
        select(HoldRow)
        .where(HoldRow.authorization_id == authorization_id)
        .with_for_update()
    ).first()


def _replay(session: Session, original: AdviceRow, hash_hex: str) -> AdviceResponse:
    """Answer a repeated advice_id from the stored row (or 409 on a new body).

    Built before rolling back: a rollback expires loaded rows.
    """
    stored_hash = original.request_hash
    response = AdviceResponse.model_validate(
        {
            "advice_id": original.advice_id,
            "authorization_id": original.authorization_id,
            "network_request_id": original.network_request_id,
            "card_id": original.card_id,
            "amount_cents": original.amount_cents,
            "decision": original.decision,
            "outcome": original.outcome,
            "overspend_cents": original.overspend_cents,
            "review_reason": original.review_reason,
        }
    )
    session.rollback()
    if stored_hash != hash_hex:
        raise IdempotencyConflict(response.advice_id)
    return response
