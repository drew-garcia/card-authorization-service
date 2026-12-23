"""The invariant checker's database checks and CLI, against real Postgres.

A clean mix of every operation must pass every rule. Then each test breaks
the database in one specific way (as a bug would) and checks that the
checker reports exactly the rule that was broken.
"""

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from authz.checker import cli, db, repo
from authz.checker.report import VELOCITY_POLICY, Findings, Status
from authz.services.holds import expire_holds
from authz.services.velocity import VelocityLimits

MakeCard = Callable[[int], str]

REPO_ROOT = Path(__file__).resolve().parents[2]

# The limits `client` swipes with (UNREACHABLE_LIMITS in tests/conftest.py),
# so the velocity policy checks hold for ordinary tests, and the production
# defaults (5 per 10 minutes, $500 per day), which the tests below exceed on
# purpose.
TEST_LIMITS = VelocityLimits(
    max_authorizations=1_000_000_000,
    window_ms=600_000,
    daily_limit_cents=2**63 - 1,
    daily_window_ms=86_400_000,
)
PRODUCTION_LIMITS = VelocityLimits(
    max_authorizations=5,
    window_ms=600_000,
    daily_limit_cents=50_000,
    daily_window_ms=86_400_000,
)


def _swipe_body(card_id: str, request_id: str, cents: int) -> dict[str, Any]:
    return {
        "network_request_id": request_id,
        "card_id": card_id,
        "amount_cents": cents,
        "currency": "USD",
        "merchant_name": "Corner Coffee",
        "merchant_category_code": "5814",
    }


def _swipe(client: TestClient, card_id: str, request_id: str, cents: int) -> str:
    response = client.post(
        "/authorizations", json=_swipe_body(card_id, request_id, cents)
    )
    assert response.status_code == 200
    return response.json()["authorization_id"]


def _advise(
    client: TestClient,
    advice_id: str,
    decision: str,
    card_id: str,
    request_id: str,
    cents: int,
) -> str:
    """Send a stand-in advice; returns its outcome."""
    response = client.post(
        "/advices",
        json={
            "advice_id": advice_id,
            "decision": decision,
            "reason": "issuer_timeout",
            "authorization": _swipe_body(card_id, request_id, cents),
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["outcome"]


@pytest.fixture
def every_kind_of_change(
    client: TestClient, engine: Engine, make_card: MakeCard
) -> None:
    """Approvals, declines, full and partial captures, a reversal, an expiry,
    a hold left pending, and a stand-in advice of every outcome (two of them
    overspending a card): one of every row the checker looks at."""
    card = make_card(10_000)
    to_expire = _swipe(client, card, "req-expire", 500)
    with Session(engine) as s:
        assert expire_holds(s, older_than_seconds=0) == 1, to_expire
    full = _swipe(client, card, "req-full", 2_000)
    part = _swipe(client, card, "req-part", 2_000)
    rev = _swipe(client, card, "req-rev", 1_000)
    _swipe(client, card, "req-pending", 1_000)
    _swipe(client, card, "req-too-big", 1_000_000)  # insufficient funds
    _swipe(client, "00000000-0000-0000-0000-000000000000", "req-no-card", 100)
    for body, path in [
        (
            {
                "network_capture_id": "cap-full",
                "authorization_id": full,
                "amount_cents": 2_000,
            },
            "/captures",
        ),
        (
            {
                "network_capture_id": "cap-part",
                "authorization_id": part,
                "amount_cents": 500,
            },
            "/captures",
        ),
        ({"network_reversal_id": "rev-1", "authorization_id": rev}, "/reversals"),
    ]:
        assert client.post(path, json=body).status_code == 200

    # Stand-in advices, mostly on a card of their own that ends up negative.
    low = make_card(1_000)
    assert _advise(client, "adv-over", "approved", low, "req-adv-over", 3_000) == (
        "created"
    )
    assert _advise(client, "adv-no", "declined", low, "req-adv-no", 100) == "created"
    _swipe(client, low, "req-adv-override", 200)  # declined: the card is negative
    assert (
        _advise(client, "adv-override", "approved", low, "req-adv-override", 200)
        == "approved_override"
    )
    _swipe(client, card, "req-adv-match", 300)
    assert (
        _advise(client, "adv-match", "approved", card, "req-adv-match", 300)
        == "matched"
    )
    _swipe(client, card, "req-adv-release", 300)
    assert (
        _advise(client, "adv-release", "declined", card, "req-adv-release", 300)
        == "released_hold"
    )
    assert (
        _advise(client, "adv-unreconciled", "declined", card, "req-full", 2_000)
        == "unreconciled"
    )


def _db_findings(
    engine: Engine,
    *,
    strict: bool = True,
    velocity: VelocityLimits | None = TEST_LIMITS,
) -> Findings:
    findings = Findings()
    db.check_database(engine, findings, strict=strict, velocity=velocity)
    return findings


def _failed(findings: Findings) -> dict[str, list[str]]:
    """Failed check name -> its messages."""
    return {c.name: c.messages for c in findings.checks if c.status == Status.FAIL}


def _failed_rules(findings: Findings) -> set[int]:
    return {c.rule for c in findings.checks if c.status == Status.FAIL}


def _tamper(engine: Engine, sql: str, **params: object) -> None:
    with engine.begin() as conn:
        conn.execute(text(sql), params)


def test_every_rule_holds_after_every_kind_of_change(
    every_kind_of_change: None, engine: Engine
) -> None:
    findings = _db_findings(engine)
    assert findings.ok, findings.render()
    # Every database check ran, advice_id's included.
    skipped = [c.name for c in findings.checks if c.status == Status.SKIP]
    assert skipped == []


def test_the_checker_is_read_only(every_kind_of_change: None, engine: Engine) -> None:
    """READ ONLY: a write slipped into a check would fail, not commit."""
    with db.snapshot_session(engine) as s, pytest.raises(Exception, match="read-only"):
        s.execute(text("UPDATE cards SET available_cents = 0"))


# Rule 1


def test_a_float_amount_in_an_event_payload_breaks_rule_1(
    every_kind_of_change: None, engine: Engine
) -> None:
    # jsonb keeps 1000.0 as written; most JSON parsers would read a float.
    _tamper(
        engine,
        "UPDATE outbox_events SET payload = jsonb_set(payload, '{amount_cents}', "
        "'1000.0') WHERE payload->>'network_request_id' = 'req-rev'",
    )
    failed = _failed(_db_findings(engine))
    [message] = failed["every *_cents value in an event payload is a JSON integer"]
    assert "amount_cents = 1000.0" in message


# Rule 2


def test_an_event_from_another_transaction_breaks_rule_2(
    every_kind_of_change: None, engine: Engine
) -> None:
    """An event written by a separate transaction gets a different now()."""
    _tamper(
        engine,
        "UPDATE outbox_events SET created_at = created_at + interval '1 millisecond' "
        "WHERE event_type = 'authorization.captured' "
        "AND payload->>'network_capture_id' = 'cap-part'",
    )
    findings = _db_findings(engine)
    assert _failed_rules(findings) == {2}
    [message] = _failed(findings)[
        "each change and its writes share one transaction (equal now())"
    ]
    assert message.startswith("capture ") and "its event at" in message


def test_ledger_entries_from_another_transaction_break_rule_2(
    every_kind_of_change: None, engine: Engine
) -> None:
    _tamper(
        engine,
        "UPDATE ledger_transactions SET created_at = created_at - interval '1 second'",
    )
    failed = _failed(_db_findings(engine))
    messages = failed["each change and its writes share one transaction (equal now())"]
    assert any("its ledger transaction at" in m for m in messages)


def test_a_missing_event_breaks_rule_2_unless_legacy_rows_are_allowed(
    every_kind_of_change: None, engine: Engine
) -> None:
    _tamper(
        engine,
        "DELETE FROM outbox_events WHERE payload->>'network_request_id' = 'req-pending'",
    )
    strict = _db_findings(engine)
    assert _failed_rules(strict) == {2}
    [message] = _failed(strict)["each change has exactly one outbox event"]
    assert "has 0 events" in message
    assert _db_findings(engine, strict=False).ok


ONE_EVENT_CHECK = "each change has exactly one outbox event"
# Each kind of change, the event it writes, and how the checker names it.
EVENT_KINDS = pytest.mark.parametrize(
    ("event_type", "kind"),
    [
        ("authorization.approved", "authorization"),
        ("authorization.captured", "capture"),
        ("authorization.reversed", "reversal"),
        ("authorization.expired", "expired hold"),
        ("authorization.advised", "advice"),
    ],
)


@EVENT_KINDS
def test_a_missing_event_of_each_kind_breaks_rule_2(
    every_kind_of_change: None, engine: Engine, event_type: str, kind: str
) -> None:
    _tamper(engine, "DELETE FROM outbox_events WHERE event_type = :t", t=event_type)
    messages = _failed(_db_findings(engine))[ONE_EVENT_CHECK]
    assert messages and all(m.startswith(kind) for m in messages)
    assert all(m.endswith("has 0 events") for m in messages)


@EVENT_KINDS
def test_a_duplicated_event_of_each_kind_breaks_rule_2(
    every_kind_of_change: None, engine: Engine, event_type: str, kind: str
) -> None:
    """Two events for one change fail even when legacy rows (0 events) are allowed."""
    # A copy of one event under a new id, as a change committed twice would write.
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TEMP TABLE copy ON COMMIT DROP AS "
                "SELECT * FROM outbox_events WHERE event_type = :t LIMIT 1"
            ),
            {"t": event_type},
        )
        conn.execute(text("UPDATE copy SET id = gen_random_uuid()"))
        conn.execute(text("INSERT INTO outbox_events SELECT * FROM copy"))
    failed = _failed(_db_findings(engine, strict=False))
    [message] = failed["each change has at most one outbox event"]
    assert message.startswith(kind) and message.endswith("has 2 events")


def test_the_one_event_check_scales_linearly(engine: Engine) -> None:
    """No correlated subquery: Postgres runs one of those per row, so with
    thousands of expired holds the check passed its 60 s statement timeout
    (design-notes/bugs.md, bug 5). The plan must not contain a SubPlan."""
    [check] = [c for c in db._checks(strict=True) if c.name == ONE_EVENT_CHECK]
    with Session(engine) as s:
        plan = "\n".join(
            row[0] for row in s.execute(text(f"EXPLAIN {check.sql}")).all()
        )
    assert "SubPlan" not in plan, plan


HOLD_CHECK = (
    "an approval has exactly one matching hold; a decline has none "
    "(unless an advice overrode it)"
)
# The hold of req-pending, the one swipe left pending with no advice.
PENDING_HOLD_SQL = (
    "{action} WHERE authorization_id = (SELECT id FROM authorizations "
    "WHERE network_request_id = 'req-pending')"
)


def test_an_approval_without_a_hold_breaks_rule_2(
    every_kind_of_change: None, engine: Engine
) -> None:
    _tamper(engine, PENDING_HOLD_SQL.format(action="DELETE FROM holds"))
    failed = _failed(_db_findings(engine))
    [message] = failed[HOLD_CHECK]
    assert message.startswith("approved authorization") and "0 hold(s)" in message


def test_an_override_without_its_hold_breaks_rule_2(
    every_kind_of_change: None, engine: Engine
) -> None:
    _tamper(
        engine,
        "DELETE FROM holds WHERE authorization_id = (SELECT authorization_id "
        "FROM advices WHERE advice_id = 'adv-override')",
    )
    failed = _failed(_db_findings(engine))
    [message] = failed[HOLD_CHECK]
    assert message.startswith("overridden authorization") and "0 hold(s)" in message


def test_a_captured_hold_without_a_capture_breaks_rule_2(
    every_kind_of_change: None, engine: Engine
) -> None:
    _tamper(
        engine,
        PENDING_HOLD_SQL.format(
            action="UPDATE holds SET status = 'captured', captured_cents = amount_cents"
        ),
    )
    failed = _failed(_db_findings(engine))
    [message] = failed[HOLD_STATUS_CHECK]
    assert "is captured with 0 capture(s)" in message


def test_a_voided_hold_without_a_releasing_advice_breaks_rule_2(
    every_kind_of_change: None, engine: Engine
) -> None:
    _tamper(
        engine, PENDING_HOLD_SQL.format(action="UPDATE holds SET status = 'voided'")
    )
    failed = _failed(_db_findings(engine))
    messages = failed[HOLD_STATUS_CHECK]
    assert any("is voided with" in m and "0 releasing advice(s)" in m for m in messages)


HOLD_STATUS_CHECK = "a hold's status matches its captures and reversals"
ADVICE_CHECK = (
    "each advice matches its swipe, and its outcome follows from both decisions"
)


@pytest.mark.parametrize(
    ("sql", "problem"),
    [
        (
            "UPDATE advices SET outcome = 'matched' WHERE advice_id = 'adv-override'",
            "outcome does not follow",
        ),
        (
            (
                "UPDATE advices SET amount_cents = amount_cents + 1 "
                "WHERE advice_id = 'adv-match'"
            ),
            "another card, amount",
        ),
        (
            (
                "UPDATE advices SET overspend_cents = 1, review_reason = "
                "'stand_in_overspend' WHERE advice_id = 'adv-match'"
            ),
            "overspend without a debit",
        ),
        (
            "UPDATE advices SET review_reason = NULL WHERE advice_id = 'adv-over'",
            "review_reason missing",
        ),
    ],
)
def test_an_advice_that_contradicts_its_swipe_breaks_rule_2(
    every_kind_of_change: None, engine: Engine, sql: str, problem: str
) -> None:
    _tamper(engine, sql)
    failed = _failed(_db_findings(engine))
    assert any(problem in m for m in failed[ADVICE_CHECK]), failed


def test_an_advised_event_that_misstates_its_advice_breaks_rule_2(
    every_kind_of_change: None, engine: Engine
) -> None:
    _tamper(
        engine,
        "UPDATE outbox_events SET payload = jsonb_set(payload, '{overspend_cents}', "
        "'0') WHERE event_type = 'authorization.advised' "
        "AND payload->>'advice_id' = 'adv-over'",
    )
    failed = _failed(_db_findings(engine))
    [message] = failed["event payloads match the rows they describe"]
    assert message.startswith("advised event")


def test_an_override_hold_from_another_transaction_breaks_rule_2(
    every_kind_of_change: None, engine: Engine
) -> None:
    _tamper(
        engine,
        "UPDATE holds SET created_at = created_at + interval '1 second' "
        "WHERE authorization_id = (SELECT authorization_id FROM advices "
        "WHERE advice_id = 'adv-override')",
    )
    failed = _failed(_db_findings(engine))
    messages = failed["each change and its writes share one transaction (equal now())"]
    assert any("approved_override" in m for m in messages)


def test_an_event_that_misstates_its_change_breaks_rule_2(
    every_kind_of_change: None, engine: Engine
) -> None:
    _tamper(
        engine,
        "UPDATE outbox_events SET payload = jsonb_set(payload, '{released_cents}', "
        "'1') WHERE event_type = 'authorization.reversed'",
    )
    failed = _failed(_db_findings(engine))
    [message] = failed["event payloads match the rows they describe"]
    assert message.startswith("reversed event")


# Rule 3


def test_a_balance_above_the_limit_breaks_rule_3(
    every_kind_of_change: None, engine: Engine
) -> None:
    _tamper(engine, "UPDATE cards SET available_cents = limit_cents + 1")
    findings = _db_findings(engine)
    assert _failed_rules(findings) == {3}
    assert BOUNDS_CHECK in _failed(findings)


BOUNDS_CHECK = "-(stand-in overspends) <= available <= limit on every card"


def test_a_card_below_zero_is_fine_within_its_stand_in_overspends(
    every_kind_of_change: None, engine: Engine
) -> None:
    with engine.connect() as conn:
        [(available, overspent)] = conn.execute(
            text(
                "SELECT c.available_cents, SUM(v.overspend_cents) FROM cards c "
                "JOIN advices v ON v.card_id = c.id WHERE v.overspend_cents > 0 "
                "GROUP BY c.id"
            )
        ).all()
    # 1,000 - 3,000 - 200: exactly as far below zero as its overspends.
    assert available == -2_200 and overspent == 2_200
    assert _db_findings(engine).ok


def test_a_card_further_below_zero_than_its_overspends_breaks_rule_3(
    every_kind_of_change: None, engine: Engine
) -> None:
    _tamper(
        engine,
        "UPDATE cards SET available_cents = available_cents - 1 "
        "WHERE id IN (SELECT card_id FROM advices WHERE overspend_cents > 0)",
    )
    findings = _db_findings(engine)
    assert _failed_rules(findings) == {3}
    [message] = _failed(findings)[BOUNDS_CHECK]
    assert "available -2201" in message and "stand-in overspends 2200" in message


def test_a_negative_card_with_no_overspend_breaks_rule_3(
    every_kind_of_change: None, engine: Engine
) -> None:
    """The main card has advices too, but none that overspent: its floor is 0."""
    _tamper(
        engine,
        "UPDATE cards SET available_cents = -1 WHERE id NOT IN "
        "(SELECT card_id FROM advices WHERE overspend_cents > 0)",
    )
    assert BOUNDS_CHECK in _failed(_db_findings(engine))


# Fallback (stand-in) overspends: reported on their own, never a failure.


def test_fallback_overspends_are_reported_separately(
    every_kind_of_change: None, engine: Engine
) -> None:
    findings = _db_findings(engine)
    fallback = findings.fallback
    assert fallback is not None
    assert (fallback.advices, fallback.overspending_advices) == (6, 2)
    assert fallback.overspend_cents == 2_200
    [card] = fallback.cards
    assert card.overspend_cents == 2_200 and card.available_cents == -2_200
    assert card.advice_ids == ["adv-over", "adv-override"]
    assert fallback.flagged == {
        "stand_in_overspend": 2,
        "stand_in_override": 1,
        "stand_in_unreconciled": 1,
    }
    assert findings.ok
    text_report = findings.render()
    assert "fallback (stand-in) overspends: 2 of 6 advice(s), 2200 cents" in text_report
    assert text_report.endswith("all rules hold")
    assert findings.to_json()["fallback_overspends"]["overspend_cents"] == 2_200


# Rule 4


def test_a_malformed_request_hash_breaks_rule_4(
    every_kind_of_change: None, engine: Engine
) -> None:
    _tamper(
        engine,
        "UPDATE authorizations SET request_hash = 'not-a-hash' "
        "WHERE network_request_id = 'req-full'",
    )
    findings = _db_findings(engine)
    assert _failed_rules(findings) == {4}
    [message] = _failed(findings)["request_hash is a SHA-256 hex digest"]
    assert "req-full" in message


# Rule 5


@pytest.fixture
def disabled_ledger_trigger(engine: Engine) -> Iterator[None]:
    _tamper(
        engine, "ALTER TABLE ledger_entries DISABLE TRIGGER trg_ledger_entries_balanced"
    )
    try:
        yield
    finally:
        _tamper(
            engine,
            "ALTER TABLE ledger_entries ENABLE TRIGGER trg_ledger_entries_balanced",
        )


def test_a_disabled_ledger_trigger_breaks_rule_5(
    every_kind_of_change: None, engine: Engine, disabled_ledger_trigger: None
) -> None:
    findings = _db_findings(engine)
    assert _failed_rules(findings) == {5}
    assert "the deferred balance trigger is installed and enabled" in _failed(findings)


# Rule 6


@pytest.fixture
def wrong_schema_version(engine: Engine) -> Iterator[None]:
    with engine.connect() as conn:
        real = conn.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one()
    _tamper(engine, "UPDATE alembic_version SET version_num = 'deadbeef0000'")
    try:
        yield
    finally:
        _tamper(engine, "UPDATE alembic_version SET version_num = :v", v=real)


def test_the_schema_is_at_head_and_matches_the_models(engine: Engine) -> None:
    findings = Findings()
    db.check_schema_version(engine, repo.migration_script(REPO_ROOT), findings)
    assert findings.ok, findings.render()


def test_a_database_off_head_breaks_rule_6(
    engine: Engine, wrong_schema_version: None
) -> None:
    findings = Findings()
    db.check_schema_version(engine, repo.migration_script(REPO_ROOT), findings)
    [message] = _failed(findings)["database is migrated to head"]
    assert "deadbeef0000" in message


# Rule 7


def test_a_secret_in_an_event_payload_breaks_rule_7(
    every_kind_of_change: None, engine: Engine
) -> None:
    # Built at runtime, so this file itself doesn't contain a secret.
    leaked = "whsec_" + "Q" * 32
    _tamper(
        engine,
        "UPDATE outbox_events SET payload = jsonb_set(payload, '{merchant_name}', "
        "to_jsonb(CAST(:leaked AS text))) WHERE payload->>'network_request_id' = 'req-full'",
        leaked=leaked,
    )
    findings = _db_findings(engine)
    assert _failed_rules(findings) == {7}


# The velocity policy (Redis fail-open): not a hard rule, checked the same way

COUNT_CHECK = "checked approvals stay within the count limit"
AMOUNT_CHECK = "checked approvals stay within the daily amount limit"
FLAG_CHECK = "only approvals are flagged, and only velocity_unchecked"


def _flag(engine: Engine, request_id: str) -> None:
    """Flag an approval as the API does when Redis is down: row and event."""
    _tamper(
        engine,
        "UPDATE authorizations SET review_reason = 'velocity_unchecked' "
        "WHERE network_request_id = :r",
        r=request_id,
    )
    _tamper(
        engine,
        "UPDATE outbox_events SET payload = jsonb_set(payload, '{review_reason}', "
        "'\"velocity_unchecked\"') WHERE payload->>'network_request_id' = :r",
        r=request_id,
    )


def test_the_velocity_policy_holds_after_every_kind_of_change(
    every_kind_of_change: None, engine: Engine
) -> None:
    findings = _db_findings(engine)
    policy = [c for c in findings.checks if c.rule == VELOCITY_POLICY]
    assert [c.name for c in policy] == [FLAG_CHECK, COUNT_CHECK, AMOUNT_CHECK]
    assert all(c.status == Status.PASS for c in policy), findings.render()


def test_six_unflagged_approvals_in_a_window_break_the_count_limit(
    client: TestClient, engine: Engine, make_card: MakeCard
) -> None:
    """Five per 10 minutes: a sixth unflagged approval means a slot was lost."""
    card = make_card(100_000)
    for i in range(6):
        _swipe(client, card, f"req-{i}", 100)
    failed = _failed(_db_findings(engine, velocity=PRODUCTION_LIMITS))
    [message] = failed[COUNT_CHECK]
    assert message.startswith(f"card {card}: 6 approvals")
    assert set(failed) == {COUNT_CHECK}


def test_flagged_approvals_count_against_subsequent_checked_swipes(
    client: TestClient, engine: Engine, make_card: MakeCard
) -> None:
    """Only an approval made without Redis may exceed the limit."""
    card = make_card(100_000)
    for i in range(8):
        _swipe(client, card, f"req-{i}", 100)
    for i in range(3):
        _flag(engine, f"req-{i}")
    assert COUNT_CHECK in _failed(_db_findings(engine, velocity=PRODUCTION_LIMITS))
    for i in range(5, 8):
        _flag(engine, f"req-{i}")
    assert _db_findings(engine, velocity=PRODUCTION_LIMITS).ok


def test_declines_and_other_cards_dont_count(
    client: TestClient, engine: Engine, make_card: MakeCard
) -> None:
    rich, poor = make_card(100_000), make_card(50)
    for i in range(5):
        _swipe(client, rich, f"rich-{i}", 100)
        _swipe(client, poor, f"poor-{i}", 100)  # insufficient funds
    findings = _db_findings(engine, velocity=PRODUCTION_LIMITS)
    assert findings.ok, findings.render()


def test_approvals_further_apart_than_the_window_dont_add_up(
    client: TestClient, engine: Engine, make_card: MakeCard
) -> None:
    card = make_card(100_000)
    for i in range(6):
        _swipe(client, card, f"req-{i}", 100)
    # The first one, 11 minutes before the rest: a window of its own.
    _tamper(
        engine,
        "UPDATE authorizations SET velocity_at = created_at - interval '11 minutes' "
        "WHERE network_request_id = 'req-0'",
    )
    failed = _failed(_db_findings(engine, velocity=PRODUCTION_LIMITS))
    assert COUNT_CHECK not in failed and AMOUNT_CHECK not in failed


def test_unflagged_approvals_over_the_daily_amount_break_it(
    client: TestClient, engine: Engine, make_card: MakeCard
) -> None:
    card = make_card(100_000)
    _swipe(client, card, "req-a", 30_000)
    _swipe(client, card, "req-b", 30_000)  # $600 in a day, over $500
    failed = _failed(_db_findings(engine, velocity=PRODUCTION_LIMITS))
    [message] = failed[AMOUNT_CHECK]
    assert message.startswith(f"card {card}: 60000 cents")
    _flag(engine, "req-b")
    assert _db_findings(engine, velocity=PRODUCTION_LIMITS).ok


def test_stand_in_approval_can_cross_the_limit_but_later_swipes_cannot(
    client: TestClient, engine: Engine, make_card: MakeCard
) -> None:
    """Network decisions are binding even after the limit is exhausted."""
    card = make_card(100_000)
    for i in range(5):
        _swipe(client, card, f"req-{i}", 100)
    assert _advise(client, "adv-1", "approved", card, "req-adv", 100) == "created"
    findings = _db_findings(engine, velocity=PRODUCTION_LIMITS)
    assert findings.ok, findings.render()
    _swipe(client, card, "ordinary", 100)
    [message] = _failed(_db_findings(engine, velocity=PRODUCTION_LIMITS))[COUNT_CHECK]
    assert "7 approvals" in message


def test_a_flagged_decline_breaks_the_policy(
    client: TestClient, engine: Engine, make_card: MakeCard
) -> None:
    """A decline moved no money: nothing to review, so it's never flagged."""
    card = make_card(50)
    _swipe(client, card, "req-declined", 100)
    _flag(engine, "req-declined")
    findings = _db_findings(engine)
    [message] = _failed(findings)[FLAG_CHECK]
    assert "(declined) is flagged velocity_unchecked" in message
    assert _failed_rules(findings) == {VELOCITY_POLICY}


def test_a_flag_missing_from_the_event_breaks_rule_2(
    client: TestClient, engine: Engine, make_card: MakeCard
) -> None:
    """The fraud system reads the flag from the webhook: it must match the row."""
    card = make_card(1_000)
    _swipe(client, card, "req-1", 100)
    _tamper(
        engine,
        "UPDATE authorizations SET review_reason = 'velocity_unchecked' "
        "WHERE network_request_id = 'req-1'",
    )
    failed = _failed(_db_findings(engine))
    [message] = failed["event payloads match the rows they describe"]
    assert message.startswith("authorization.approved event")


def test_the_limit_checks_are_skipped_without_limits(
    every_kind_of_change: None, engine: Engine
) -> None:
    findings = _db_findings(engine, velocity=None)
    skipped = {c.name for c in findings.checks if c.status == Status.SKIP}
    assert skipped == {COUNT_CHECK, AMOUNT_CHECK}
    # The flag check needs no limits.
    assert any(
        c.name == FLAG_CHECK and c.status == Status.PASS for c in findings.checks
    )


def test_a_window_shorter_than_the_slack_is_skipped(engine: Engine) -> None:
    short = VelocityLimits(
        max_authorizations=5, window_ms=10_000, daily_limit_cents=1, daily_window_ms=1
    )
    findings = _db_findings(engine, velocity=short)
    reasons = {c.name: c.skipped for c in findings.checks if c.status == Status.SKIP}
    assert set(reasons) == {COUNT_CHECK, AMOUNT_CHECK}
    assert all("too short" in (r or "") for r in reasons.values())


def test_cli_reports_a_broken_policy(
    client: TestClient,
    engine: Engine,
    make_card: MakeCard,
    test_database_url: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = make_card(100_000)
    for i in range(6):
        _swipe(client, card, f"req-{i}", 100)
    monkeypatch.setattr(cli, "_velocity_limits", lambda: PRODUCTION_LIMITS)
    report = tmp_path / "report.json"
    code, out = _main(
        capsys, "--database-url", test_database_url, "--json", str(report)
    )
    assert code == 1
    assert "policy FAIL" in out and "FAILED: policy: Velocity limits" in out
    assert "all rules hold" not in out
    policy = json.loads(report.read_text())["policies"][str(VELOCITY_POLICY)]
    assert policy["status"] == "FAIL"


# The command line


@pytest.fixture(autouse=True)
def _cli_uses_the_test_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """The CLI reads the API's limits from the settings; here, the limits
    `client` swiped with, whatever the developer's .env says."""
    monkeypatch.setattr(cli, "_velocity_limits", lambda: TEST_LIMITS)


def _main(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str]:
    with pytest.raises(SystemExit) as exit_info:
        cli.main([*args, "--repo", str(REPO_ROOT)])
    code = exit_info.value.code
    assert isinstance(code, int)
    return code, capsys.readouterr().out


def test_cli_exits_0_when_every_rule_holds(
    every_kind_of_change: None,
    test_database_url: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    report = tmp_path / "report.json"
    code, out = _main(
        capsys, "--database-url", test_database_url, "--json", str(report)
    )
    assert code == 0, out
    assert "all rules hold" in out
    assert '"ok": true' in report.read_text()


def test_cli_exits_1_and_names_the_rule_when_one_breaks(
    every_kind_of_change: None,
    engine: Engine,
    test_database_url: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _tamper(engine, "UPDATE cards SET available_cents = available_cents + 1")
    code, out = _main(capsys, "--database-url", test_database_url)
    assert code == 1
    assert "rule 3 FAIL" in out and "FAILED: rule(s) 3" in out


def test_cli_exits_2_when_the_database_is_unreachable(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--database-url", "postgresql+psycopg://user:pass@127.0.0.1:1/none"])
    assert exit_info.value.code == 2
    assert "can't reach the database" in capsys.readouterr().err


def test_override_counts_once_against_next_checked_swipe(
    client: TestClient, engine: Engine, make_card: MakeCard
) -> None:
    card = make_card(100_000)
    # Simulate a decline by the issuer, then a release that restores funds.
    first = _swipe(client, card, "hold", 20_000)
    _swipe(client, card, "declined", 90_000)
    assert (
        client.post(
            "/reversals",
            json={
                "authorization_id": first,
                "network_reversal_id": "release",
            },
        ).status_code
        == 200
    )
    assert (
        _advise(client, "adv", "approved", card, "declined", 90_000)
        == "approved_override"
    )
    assert _db_findings(engine, velocity=PRODUCTION_LIMITS).ok
    _swipe(client, card, "extra", 1)
    [message] = _failed(_db_findings(engine, velocity=PRODUCTION_LIMITS))[AMOUNT_CHECK]
    assert "110001 cents" in message
