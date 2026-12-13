"""The transactional outbox: one event per change, and none without it.

The done criterion for the outbox is that a rolled-back transaction leaves no
event behind. That is checked three ways: append_event and rollback directly;
a commit that Postgres itself refuses after every row is written; and an event
write that fails part way, which must undo the balance change as well.
"""

import json
from collections.abc import Callable, Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError
from sqlmodel import Session, SQLModel

from authz.invariants import check_invariants
from authz.schemas import (
    AuthorizationDecided,
    AuthorizationRequest,
    CaptureRequest,
    ReversalRequest,
)
from authz.services import outbox
from authz.services.authorizations import authorize
from authz.services.holds import (
    AuthorizationNotApproved,
    AuthorizationNotFound,
    CaptureExceedsHold,
    InvalidHoldTransition,
    capture,
    expire_holds,
    reverse,
)
from authz.services.idempotency import IdempotencyConflict

# The fixtures in tests/conftest.py.
MakeCard = Callable[[int], str]
MakeHold = Callable[[str, int, int], str]

BALANCE_CENTS = 10_000
HOLD_CENTS = 3_000
WINDOW_SECONDS = 3_600
OLD = WINDOW_SECONDS + 60


def auth_request(
    card_id: str, amount_cents: int = HOLD_CENTS, request_id: str = "req-1"
) -> AuthorizationRequest:
    return AuthorizationRequest(
        network_request_id=request_id,
        card_id=UUID(card_id),
        amount_cents=amount_cents,
        currency="USD",
        merchant_name="Corner Coffee",
        merchant_category_code="5814",
    )


def capture_request(
    authorization_id: str, amount_cents: int = HOLD_CENTS, capture_id: str = "cap-1"
) -> CaptureRequest:
    return CaptureRequest(
        network_capture_id=capture_id,
        authorization_id=UUID(authorization_id),
        amount_cents=amount_cents,
    )


def reversal_request(
    authorization_id: str, reversal_id: str = "rev-1"
) -> ReversalRequest:
    return ReversalRequest(
        network_reversal_id=reversal_id, authorization_id=UUID(authorization_id)
    )


def events(engine: Engine, event_type: str | None = None) -> list[dict[str, Any]]:
    """Every outbox row (optionally of one type), oldest first, as plain dicts."""
    sql = "SELECT * FROM outbox_events"
    if event_type is not None:
        sql += " WHERE event_type = :t"
    with engine.connect() as conn:
        rows = conn.execute(text(sql + " ORDER BY created_at, id"), {"t": event_type})
        return [dict(row._mapping) for row in rows]  # pyright: ignore[reportPrivateUsage]


def snapshot(engine: Engine) -> dict[str, object]:
    """Row counts of every table, plus every balance and hold state.

    Two equal snapshots mean a failed operation left nothing behind.
    """
    with engine.connect() as conn:
        counts = {
            t.name: conn.execute(text(f"SELECT COUNT(*) FROM {t.name}")).scalar_one()
            for t in SQLModel.metadata.sorted_tables
        }
        cards = conn.execute(text("SELECT id, available_cents FROM cards")).all()
        holds = conn.execute(text("SELECT id, status, captured_cents FROM holds")).all()
    return {"counts": counts, "cards": sorted(cards), "holds": sorted(holds)}


# append_event on its own.


def test_rolled_back_event_leaves_no_row(engine: Engine) -> None:
    with Session(engine) as s:
        outbox.append_event(
            s,
            aggregate_type="authorization",
            aggregate_id=uuid4(),
            event_type="authorization.declined",
            payload=_decided(),
        )
        s.rollback()
    assert events(engine) == []


def test_committed_event_round_trips(engine: Engine) -> None:
    payload = _decided()
    with Session(engine) as s:
        event_id = outbox.append_event(
            s,
            aggregate_type="authorization",
            aggregate_id=payload.authorization_id,
            event_type="authorization.declined",
            payload=payload,
        )
        s.commit()

    [row] = events(engine)
    assert row["id"] == event_id
    assert row["aggregate_type"] == "authorization"
    assert row["aggregate_id"] == payload.authorization_id
    assert row["payload"] == payload.model_dump(mode="json")
    assert row["created_at"] is not None
    assert row["published_at"] is None


def test_append_events_with_nothing_writes_nothing(engine: Engine) -> None:
    with Session(engine) as s:
        assert outbox.append_events(s, []) == []
        s.commit()
    assert events(engine) == []


def test_database_rejects_unknown_event_type(engine: Engine) -> None:
    with Session(engine) as s, pytest.raises(DBAPIError):
        outbox.append_event(
            s,
            aggregate_type="authorization",
            aggregate_id=uuid4(),
            event_type="authorization.refunded",  # pyright: ignore[reportArgumentType]
            payload=_decided(),
        )


# Each operation writes exactly one event, with the right payload.


def test_approval_writes_approved_event(engine: Engine, make_card: MakeCard) -> None:
    card_id = make_card(BALANCE_CENTS)
    with Session(engine) as s:
        response = authorize(s, auth_request(card_id), limiter=None)

    [row] = events(engine)
    assert row["event_type"] == "authorization.approved"
    assert row["aggregate_id"] == response.authorization_id
    assert row["payload"] == {
        "schema_version": 1,
        "authorization_id": str(response.authorization_id),
        "network_request_id": "req-1",
        "card_id": card_id,
        "amount_cents": HOLD_CENTS,
        "currency": "USD",
        "merchant_name": "Corner Coffee",
        "merchant_category_code": "5814",
        "decision": "approved",
        "decline_reason": None,
        # Added later (additive, schema_version stays 1); set only when Redis
        # was down: design-notes/redis-failure-policy.md.
        "review_reason": None,
    }


@pytest.mark.parametrize("known_card", [True, False])
def test_decline_writes_declined_event(
    engine: Engine, make_card: MakeCard, known_card: bool
) -> None:
    card_id = make_card(100) if known_card else str(uuid4())
    with Session(engine) as s:
        response = authorize(s, auth_request(card_id), limiter=None)

    [row] = events(engine)
    assert row["event_type"] == "authorization.declined"
    assert row["aggregate_id"] == response.authorization_id
    assert row["payload"]["decision"] == "declined"
    assert row["payload"]["decline_reason"] == (
        "insufficient_funds" if known_card else "card_not_found"
    )


def test_repeats_and_conflicting_reuse_write_no_more_events(
    engine: Engine, make_card: MakeCard
) -> None:
    card_id = make_card(BALANCE_CENTS)
    with Session(engine) as s:
        authorize(s, auth_request(card_id), limiter=None)
    with Session(engine) as s:
        authorize(s, auth_request(card_id), limiter=None)
    with Session(engine) as s, pytest.raises(IdempotencyConflict):
        authorize(s, auth_request(card_id, amount_cents=1), limiter=None)

    assert len(events(engine)) == 1


@pytest.mark.parametrize(
    ("amount_cents", "hold_status"),
    [(HOLD_CENTS, "captured"), (1_000, "partially_captured")],
)
def test_capture_writes_captured_event(
    engine: Engine,
    make_card: MakeCard,
    make_hold: MakeHold,
    amount_cents: int,
    hold_status: str,
) -> None:
    card_id = make_card(BALANCE_CENTS)
    authorization_id = make_hold(card_id, HOLD_CENTS, 0)
    with Session(engine) as s:
        response = capture(s, capture_request(authorization_id, amount_cents))
    # A replay answers from the stored capture and writes nothing.
    with Session(engine) as s:
        capture(s, capture_request(authorization_id, amount_cents))

    [row] = events(engine, "authorization.captured")
    assert row["aggregate_id"] == UUID(authorization_id)
    assert row["payload"] == {
        "schema_version": 1,
        "authorization_id": authorization_id,
        "capture_id": str(response.capture_id),
        "network_capture_id": "cap-1",
        "card_id": card_id,
        "amount_cents": amount_cents,
        "released_cents": HOLD_CENTS - amount_cents,
        "hold_status": hold_status,
    }


def test_reversal_writes_reversed_event(
    engine: Engine, make_card: MakeCard, make_hold: MakeHold
) -> None:
    card_id = make_card(BALANCE_CENTS)
    authorization_id = make_hold(card_id, HOLD_CENTS, 0)
    with Session(engine) as s:
        response = reverse(s, reversal_request(authorization_id))
    with Session(engine) as s:
        reverse(s, reversal_request(authorization_id))

    [row] = events(engine, "authorization.reversed")
    assert row["aggregate_id"] == UUID(authorization_id)
    assert row["payload"] == {
        "schema_version": 1,
        "authorization_id": authorization_id,
        "reversal_id": str(response.reversal_id),
        "network_reversal_id": "rev-1",
        "card_id": card_id,
        "released_cents": HOLD_CENTS,
    }


def test_expiry_writes_one_event_per_expired_hold(
    engine: Engine, make_card: MakeCard, make_hold: MakeHold
) -> None:
    cards = [make_card(BALANCE_CENTS), make_card(BALANCE_CENTS)]
    old = {
        make_hold(cards[0], 1_000, OLD): cards[0],
        make_hold(cards[0], 2_000, OLD): cards[0],
        make_hold(cards[1], 3_000, OLD): cards[1],
    }
    young = make_hold(cards[1], 500, 0)

    with Session(engine) as s:
        assert expire_holds(s, older_than_seconds=WINDOW_SECONDS) == 3

    expired = events(engine, "authorization.expired")
    assert {str(row["aggregate_id"]) for row in expired} == set(old)
    assert young not in {str(row["aggregate_id"]) for row in expired}
    for row in expired:
        payload = row["payload"]
        assert payload["authorization_id"] == str(row["aggregate_id"])
        assert payload["card_id"] == old[payload["authorization_id"]]
        assert payload["hold_id"]
    assert sorted(row["payload"]["released_cents"] for row in expired) == [
        1_000,
        2_000,
        3_000,
    ]
    with Session(engine) as s:
        assert check_invariants(s) == []


def test_expiry_with_nothing_due_writes_nothing(
    engine: Engine, make_card: MakeCard, make_hold: MakeHold
) -> None:
    make_hold(make_card(BALANCE_CENTS), HOLD_CENTS, 0)
    with Session(engine) as s:
        assert expire_holds(s, older_than_seconds=WINDOW_SECONDS) == 0
    assert events(engine, "authorization.expired") == []


# Rejected requests change nothing, so they write no event.


def test_rejected_settlements_write_no_events(
    engine: Engine, make_card: MakeCard, make_hold: MakeHold
) -> None:
    card_id = make_card(BALANCE_CENTS)
    authorization_id = make_hold(card_id, HOLD_CENTS, 0)
    with Session(engine) as s:
        declined_id = str(
            authorize(
                s, auth_request(card_id, 10**9, "big"), limiter=None
            ).authorization_id
        )
    before = len(events(engine))

    with Session(engine) as s, pytest.raises(CaptureExceedsHold):
        capture(s, capture_request(authorization_id, HOLD_CENTS + 1))
    with Session(engine) as s, pytest.raises(AuthorizationNotApproved):
        capture(s, capture_request(declined_id))
    with Session(engine) as s, pytest.raises(AuthorizationNotFound):
        reverse(s, reversal_request(str(uuid4())))
    assert len(events(engine)) == before

    with Session(engine) as s:
        reverse(s, reversal_request(authorization_id))
    with Session(engine) as s, pytest.raises(InvalidHoldTransition):
        capture(s, capture_request(authorization_id, capture_id="cap-late"))
    with Session(engine) as s, pytest.raises(InvalidHoldTransition):
        reverse(s, reversal_request(authorization_id, "rev-again"))
    with Session(engine) as s, pytest.raises(IdempotencyConflict):
        reverse(s, reversal_request(str(uuid4()), "rev-1"))
    assert len(events(engine)) == before + 1


# Atomicity: when the transaction fails, neither the change nor the event stays.

Operation = Callable[[Engine, str, str], object]


def _authorize(engine: Engine, card_id: str, _authorization_id: str) -> object:
    with Session(engine) as s:
        return authorize(s, auth_request(card_id, 100, "new-1"), limiter=None)


def _capture(engine: Engine, _card_id: str, authorization_id: str) -> object:
    with Session(engine) as s:
        return capture(s, capture_request(authorization_id, 1_000))


def _reverse(engine: Engine, _card_id: str, authorization_id: str) -> object:
    with Session(engine) as s:
        return reverse(s, reversal_request(authorization_id))


def _expire(engine: Engine, _card_id: str, _authorization_id: str) -> object:
    with Session(engine) as s:
        return expire_holds(s, older_than_seconds=WINDOW_SECONDS)


OPERATIONS = pytest.mark.parametrize(
    "operation",
    [_authorize, _capture, _reverse, _expire],
    ids=["authorize", "capture", "reverse", "expire"],
)


@pytest.fixture
def pending_hold(make_card: MakeCard, make_hold: MakeHold) -> tuple[str, str]:
    """(card_id, authorization_id) of a pending hold old enough to expire."""
    card_id = make_card(BALANCE_CENTS)
    return card_id, make_hold(card_id, HOLD_CENTS, OLD)


@pytest.fixture
def failing_commit(engine: Engine) -> Iterator[Callable[[], None]]:
    """Returns arm(): after it, any commit that wrote an outbox row fails in Postgres.

    A deferred constraint trigger runs at COMMIT, after every statement of
    the transaction has succeeded, and its exception makes Postgres roll the
    whole transaction back. That is the latest a transaction can fail, so if
    the event and the change were in separate transactions, one would
    survive. The trigger is always dropped, so it can't leak into other tests.
    """

    def arm() -> None:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE FUNCTION test_fail_commit() RETURNS trigger"
                    " LANGUAGE plpgsql AS"
                    " $$ BEGIN RAISE EXCEPTION 'simulated commit failure'; END $$"
                )
            )
            conn.execute(
                text(
                    "CREATE CONSTRAINT TRIGGER test_fail_commit"
                    " AFTER INSERT ON outbox_events"
                    " DEFERRABLE INITIALLY DEFERRED FOR EACH ROW"
                    " EXECUTE FUNCTION test_fail_commit()"
                )
            )

    yield arm
    with engine.begin() as conn:
        conn.execute(text("DROP TRIGGER IF EXISTS test_fail_commit ON outbox_events"))
        conn.execute(text("DROP FUNCTION IF EXISTS test_fail_commit()"))


@OPERATIONS
def test_commit_failure_leaves_no_event_and_no_change(
    engine: Engine,
    pending_hold: tuple[str, str],
    failing_commit: Callable[[], None],
    operation: Operation,
) -> None:
    before = snapshot(engine)
    failing_commit()

    with pytest.raises(DBAPIError, match="simulated commit failure"):
        operation(engine, *pending_hold)

    assert snapshot(engine) == before


@OPERATIONS
def test_event_write_failure_undoes_the_change(
    engine: Engine,
    pending_hold: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
    operation: Operation,
) -> None:
    before = snapshot(engine)

    def broken_append(*_args: object, **_kwargs: object) -> list[UUID]:
        raise RuntimeError("outbox write failed")

    # append_event calls append_events, so this breaks both.
    monkeypatch.setattr(outbox, "append_events", broken_append)

    with pytest.raises(RuntimeError, match="outbox write failed"):
        operation(engine, *pending_hold)

    assert snapshot(engine) == before


@OPERATIONS
def test_each_operation_writes_exactly_one_event_when_it_commits(
    engine: Engine, pending_hold: tuple[str, str], operation: Operation
) -> None:
    """The control for the two tests above: the same calls, with nothing broken."""
    before = len(events(engine))
    operation(engine, *pending_hold)
    assert len(events(engine)) == before + 1
    with Session(engine) as s:
        assert check_invariants(s) == []


# The invariant checker's outbox rule catches what it should.


def test_invariants_report_duplicate_and_orphan_events(
    engine: Engine, make_card: MakeCard, make_hold: MakeHold
) -> None:
    authorization_id = make_hold(make_card(BALANCE_CENTS), HOLD_CENTS, 0)
    [approved] = events(engine)
    orphan = _decided()
    with Session(engine) as s:
        # A second decision event for the same authorization...
        outbox.append_event(
            s,
            aggregate_type="authorization",
            aggregate_id=UUID(authorization_id),
            event_type="authorization.approved",
            payload=AuthorizationDecided.model_validate(approved["payload"]),
        )
        # ...and an event about an authorization that doesn't exist.
        outbox.append_event(
            s,
            aggregate_type="authorization",
            aggregate_id=orphan.authorization_id,
            event_type="authorization.declined",
            payload=orphan,
        )
        s.commit()

    with Session(engine) as s:
        problems = check_invariants(s)
    assert any(authorization_id in p and "2 decision events" in p for p in problems)
    assert any("doesn't exist" in p for p in problems)
    assert len(problems) == 2


def test_invariants_report_expired_event_on_hold_that_is_not_expired(
    engine: Engine, make_card: MakeCard, make_hold: MakeHold
) -> None:
    card_id = make_card(BALANCE_CENTS)
    authorization_id = make_hold(card_id, HOLD_CENTS, OLD)
    with Session(engine) as s:
        expire_holds(s, older_than_seconds=WINDOW_SECONDS)
    # Corrupt it: the hold now says reversed, but the outbox said expired.
    with engine.begin() as conn:
        conn.execute(text("UPDATE holds SET status = 'reversed'"))

    with Session(engine) as s:
        problems = [p for p in check_invariants(s) if p.startswith("outbox")]
    assert len(problems) == 1
    assert "isn't expired" in problems[0]
    assert authorization_id not in problems[0]  # it names the hold, not the auth


def _decided() -> AuthorizationDecided:
    return AuthorizationDecided(
        authorization_id=uuid4(),
        network_request_id="req-x",
        card_id=uuid4(),
        amount_cents=100,
        currency="USD",
        merchant_name="Corner Coffee",
        merchant_category_code="5814",
        decision="declined",
        decline_reason="card_not_found",
    )


@pytest.mark.parametrize(
    ("event_type", "key", "value"),
    [
        ("authorization.captured", "capture_id", str(uuid4())),
        ("authorization.reversed", "reversal_id", str(uuid4())),
        ("authorization.expired", "hold_id", str(uuid4())),
        ("authorization.advised", "advice_record_id", str(uuid4())),
        # Not a UUID at all: reported as missing, not a crash of the check.
        ("authorization.captured", "capture_id", "not-a-uuid"),
    ],
)
def test_invariants_report_an_event_about_a_missing_capture_reversal_hold_or_advice(
    engine: Engine,
    make_card: MakeCard,
    make_hold: MakeHold,
    event_type: str,
    key: str,
    value: str,
) -> None:
    """Each event type's lookup (the joins in invariants._OUTBOX_CHECKS)."""
    authorization_id = make_hold(make_card(BALANCE_CENTS), HOLD_CENTS, 0)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO outbox_events (id, aggregate_type, aggregate_id, "
                "event_type, payload) VALUES (:id, 'authorization', :agg, :type, "
                "CAST(:payload AS jsonb))"
            ),
            {
                "id": uuid4(),
                "agg": authorization_id,
                "type": event_type,
                "payload": json.dumps({key: value}),
            },
        )

    with Session(engine) as s:
        problems = check_invariants(s)
    # Only the orphan: the hold's own decision event still finds its row.
    [problem] = problems
    assert problem.startswith("outbox: event ")
    assert problem.endswith("describes a change that doesn't exist")
