"""The invariant checker's database checks and CLI, against real Postgres.

A clean mix of every operation must pass every rule. Then each test breaks
the database in one specific way (as a bug would) and checks that the
checker reports exactly the rule that was broken.
"""

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from authz.checker import cli, db, repo
from authz.checker.report import Findings, Status
from authz.services.holds import expire_holds

MakeCard = Callable[[int], str]

REPO_ROOT = Path(__file__).resolve().parents[2]


def _swipe(client: TestClient, card_id: str, request_id: str, cents: int) -> str:
    response = client.post(
        "/authorizations",
        json={
            "network_request_id": request_id,
            "card_id": card_id,
            "amount_cents": cents,
            "currency": "USD",
            "merchant_name": "Corner Coffee",
            "merchant_category_code": "5814",
        },
    )
    assert response.status_code == 200
    return response.json()["authorization_id"]


@pytest.fixture
def every_kind_of_change(
    client: TestClient, engine: Engine, make_card: MakeCard
) -> None:
    """Approvals, declines, full and partial captures, a reversal, an expiry
    and a hold left pending: one of every row the checker looks at."""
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


def _db_findings(engine: Engine, *, strict: bool = True) -> Findings:
    findings = Findings()
    db.check_database(engine, findings, strict=strict)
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
    # Every database check ran; only advice_id (not built yet) is skipped.
    skipped = [c.name for c in findings.checks if c.status == Status.SKIP]
    assert skipped == ["advice_id is a unique key"]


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
    [check] = [c for c in db._checks(strict=True) if c.name == ONE_EVENT_CHECK]  # pyright: ignore[reportPrivateUsage]
    with Session(engine) as s:
        plan = "\n".join(
            row[0] for row in s.execute(text(f"EXPLAIN {check.sql}")).all()
        )
    assert "SubPlan" not in plan, plan


def test_an_approval_without_a_hold_breaks_rule_2(
    every_kind_of_change: None, engine: Engine
) -> None:
    _tamper(engine, "DELETE FROM holds WHERE status = 'pending'")
    failed = _failed(_db_findings(engine))
    [message] = failed["an approval has exactly one matching hold; a decline has none"]
    assert message.startswith("approved authorization") and "0 hold(s)" in message


def test_a_captured_hold_without_a_capture_breaks_rule_2(
    every_kind_of_change: None, engine: Engine
) -> None:
    _tamper(
        engine,
        "UPDATE holds SET status = 'captured', captured_cents = amount_cents "
        "WHERE status = 'pending'",
    )
    failed = _failed(_db_findings(engine))
    [message] = failed["a hold's status matches its captures and reversals"]
    assert "is captured with 0 capture(s)" in message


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
    assert "0 <= available <= limit on every card" in _failed(findings)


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


# The command line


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
