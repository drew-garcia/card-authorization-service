"""A repeat of an already decided swipe is answered without touching the card.

design-notes/bugs.md, bug 4. In the 25 swipes/s run, 59% of authorize calls
were repeats (client retries after a 1 s timeout, plus duplicates). Each one
used to take its card's row lock and debit it, only to find the network ID
taken and roll back. On a hot card those repeats queued behind live swipes and
made them slower, which caused more timeouts and more retries.

The test holds the card's row lock in another transaction, as a live swipe
would, and gives the repeat a 1 s lock_timeout: a repeat that still reaches
for the lock fails with LockNotAvailable instead of answering.
"""

from collections.abc import Callable, Iterator
from uuid import UUID

import pytest
from sqlalchemy import Engine, text
from sqlmodel import Session

from authz.schemas import AuthorizationRequest
from authz.services.authorizations import IdempotencyConflict, authorize
from authz.services.velocity import VelocityLimiter

# The make_card fixture in tests/conftest.py: balance in cents -> new card id.
MakeCard = Callable[[int], str]


def _request(card_id: str, amount_cents: int = 600) -> AuthorizationRequest:
    return AuthorizationRequest.model_validate(
        {
            "network_request_id": "req-fast-1",
            "card_id": card_id,
            "amount_cents": amount_cents,
            "currency": "USD",
            "merchant_name": "Corner Coffee",
            "merchant_category_code": "5814",
        }
    )


@pytest.fixture
def card_locked(engine: Engine, make_card: MakeCard) -> Iterator[tuple[str, int]]:
    """A card with one decided swipe, whose row another transaction now holds.

    Yields (card id, available cents after the swipe). The lock is the same
    kind authorize() takes (UPDATE takes FOR NO KEY UPDATE on the row).
    """
    # Enough left after the swipe that a repeat's debit would match the row
    # and so wait for its lock (with too little, the UPDATE's WHERE fails on
    # the committed balance and never waits).
    card_id = make_card(10_000)
    with Session(engine) as s:
        first = authorize(s, _request(card_id), limiter=None)
    assert first.decision == "approved"
    with engine.connect() as holder:
        holder.execute(
            text("UPDATE cards SET available_cents = available_cents WHERE id = :id"),
            {"id": card_id},
        )
        yield card_id, 9_400
        holder.rollback()


def _session_with_lock_timeout(engine: Engine) -> Session:
    session = Session(engine)
    # SET LOCAL lasts until the transaction ends; authorize's first statement
    # runs in this same transaction.
    session.execute(text("SET LOCAL lock_timeout = '1s'"))
    return session


def test_a_repeat_is_answered_while_the_card_is_locked(
    engine: Engine, card_locked: tuple[str, int]
) -> None:
    card_id, available_cents = card_locked
    with _session_with_lock_timeout(engine) as s:
        repeat = authorize(s, _request(card_id), limiter=None)
        # The repeat left no transaction open behind it.
        assert not s.in_transaction()
    assert repeat.decision == "approved"
    assert repeat.card_id == UUID(card_id)
    with Session(engine) as s:
        balance = s.execute(
            text("SELECT available_cents FROM cards WHERE id = :id"), {"id": card_id}
        ).scalar_one()
    assert balance == available_cents  # debited once, by the original


def test_a_conflicting_repeat_is_refused_while_the_card_is_locked(
    engine: Engine, card_locked: tuple[str, int]
) -> None:
    card_id, _ = card_locked
    with (
        _session_with_lock_timeout(engine) as s,
        pytest.raises(IdempotencyConflict),
    ):
        authorize(s, _request(card_id, amount_cents=700), limiter=None)


def test_velocity_lock_allows_advice_foreign_key_checks(
    engine: Engine,
    make_card: MakeCard,
    unreachable_limiter: VelocityLimiter,
) -> None:
    # A declined advice can hold the request ID while taking KEY SHARE on
    # the card. An exclusive FOR UPDATE here would form a deadlock cycle.
    card = make_card(10_000)
    with engine.connect() as holder, _session_with_lock_timeout(engine) as session:
        holder.execute(
            text("SELECT id FROM cards WHERE id = :id FOR KEY SHARE"), {"id": card}
        )
        assert (
            authorize(session, _request(card), limiter=unreachable_limiter).decision
            == "approved"
        )
