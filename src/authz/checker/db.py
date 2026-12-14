"""Database checks for the hard rules.

All of them run in one REPEATABLE READ, READ ONLY transaction: every query
sees the same snapshot, as of the first one. That makes the answer consistent
even while the service is still writing (each of its changes is one
transaction, so a snapshot holds all of a change or none of it), and
READ ONLY makes Postgres refuse any write by mistake.

Each check is one set-based query that returns a row per violation, so the
database does the work and the cost doesn't grow with Python loops.

The rule 2 checks rest on one Postgres fact: now() is the time the current
transaction *started*, the same for every statement in it. Every created_at
defaults to now() and every hold update sets updated_at = now(), so two rows
with equal timestamps were written by the same transaction. A capture whose
ledger entries or outbox event carry a different timestamp was split across
transactions.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlmodel import Session, SQLModel

import authz.models  # noqa: F401  # registers the tables on SQLModel.metadata
from authz import invariants
from authz.checker.leaks import LEAK_PATTERNS
from authz.checker.report import (
    MAX_CARDS_LISTED,
    VELOCITY_POLICY,
    CardOverspend,
    FallbackReport,
    Findings,
)
from authz.services.velocity import VelocityLimits

# A long-running check shouldn't hang CI; a minute is far more than any of
# these queries needs at simulator scale.
STATEMENT_TIMEOUT = "60s"

# Hard rule 4's network IDs: (column, table it should be unique in). The
# table is None where the feature doesn't exist yet.
NETWORK_ID_KEYS: list[tuple[str, str | None]] = [
    ("network_request_id", "authorizations"),
    ("network_capture_id", "captures"),
    ("network_reversal_id", "reversals"),
    ("advice_id", "advices"),
]

DECISION_EVENTS = "('authorization.approved', 'authorization.declined')"


@dataclass(frozen=True)
class SqlCheck:
    rule: int
    name: str
    # Returns one row per violation; the first column is the message.
    sql: str


def _checks(strict: bool) -> list[SqlCheck]:
    """The SQL checks. strict: exactly one event (and hold) per change.

    With strict=False ("legacy rows allowed"), it's at most one: rows
    written before the outbox, or before holds, existed have none.
    """
    exactly_or_at_most = "<> 1" if strict else "> 1"
    # Approvals from before holds existed got their hold from a migration
    # backfill, at migration time. With legacy rows allowed, only compare
    # authorizations that have a decision event: those were written after
    # the outbox existed, and so after holds did.
    legacy_hold_filter = (
        ""
        if strict
        else f"""
              AND EXISTS (SELECT 1 FROM outbox_events o
                          WHERE o.aggregate_id = a.id
                            AND o.event_type IN {DECISION_EVENTS})"""
    )
    checks = [
        # Rule 1: integer cents.
        SqlCheck(
            1,
            "every *_cents column is BIGINT",
            r"""
            SELECT format('%s.%s is %s, not bigint', table_name, column_name, data_type)
            FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND column_name LIKE '%\_cents' AND data_type <> 'bigint'
            """,
        ),
        SqlCheck(
            1,
            "no fractional column types",
            """
            SELECT format('%s.%s is %s', table_name, column_name, data_type)
            FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND data_type IN ('real', 'double precision', 'numeric', 'money')
            """,
        ),
        SqlCheck(
            1,
            "every *_cents value in an event payload is a JSON integer",
            # jsonb_each turns an object into (key, value) rows. A value like
            # 100.0 is still a "number" to jsonb, but most JSON parsers read
            # it as a float, so the text must be digits only.
            r"""
            SELECT format('event %s: %s = %s', o.id, kv.key, kv.value)
            FROM outbox_events o, jsonb_each(o.payload) kv
            WHERE kv.key LIKE '%\_cents'
              AND (jsonb_typeof(kv.value) <> 'number'
                   OR kv.value::text !~ '^-?[0-9]+$')
            """,
        ),
        # Rule 2: one transaction per change, with its event.
        SqlCheck(
            2,
            f"each change has {'exactly' if strict else 'at most'} one outbox event",
            # Events are counted once per key (one pass over outbox_events),
            # then joined to the rows. A correlated subquery per row instead
            # (SELECT COUNT(*) ... WHERE payload->>'hold_id' = h.id::text)
            # has no index to use, so it scanned every event for every row:
            # with 7,605 expired holds it passed the statement timeout
            # (design-notes/bugs.md, bug 5).
            f"""
            WITH counts AS (
                SELECT CASE WHEN event_type IN {DECISION_EVENTS} THEN 'authorization'
                            WHEN event_type = 'authorization.captured' THEN 'capture'
                            WHEN event_type = 'authorization.reversed' THEN 'reversal'
                            WHEN event_type = 'authorization.expired' THEN 'expired hold'
                            WHEN event_type = 'authorization.advised' THEN 'advice'
                       END AS kind,
                       CASE WHEN event_type IN {DECISION_EVENTS} THEN aggregate_id::text
                            WHEN event_type = 'authorization.captured'
                                THEN payload->>'capture_id'
                            WHEN event_type = 'authorization.reversed'
                                THEN payload->>'reversal_id'
                            WHEN event_type = 'authorization.expired'
                                THEN payload->>'hold_id'
                            WHEN event_type = 'authorization.advised'
                                THEN payload->>'advice_record_id'
                       END AS key,
                       COUNT(*) AS events
                FROM outbox_events
                GROUP BY 1, 2
            ),
            changes AS (
                SELECT 'authorization' AS kind, id FROM authorizations
                UNION ALL
                SELECT 'capture', id FROM captures
                UNION ALL
                SELECT 'reversal', id FROM reversals
                UNION ALL
                SELECT 'expired hold', id FROM holds WHERE status = 'expired'
                UNION ALL
                SELECT 'advice', id FROM advices
            )
            SELECT format('%s %s has %s events', ch.kind, ch.id,
                          COALESCE(n.events, 0))
            FROM changes ch
            LEFT JOIN counts n ON n.kind = ch.kind AND n.key = ch.id::text
            WHERE COALESCE(n.events, 0) {exactly_or_at_most}
            """,
        ),
        SqlCheck(
            2,
            "each change and its writes share one transaction (equal now())",
            f"""
            SELECT format('authorization %s at %s, its %s event at %s',
                          a.id, a.created_at, o.event_type, o.created_at)
            FROM authorizations a
            JOIN outbox_events o ON o.aggregate_id = a.id
             AND o.event_type IN {DECISION_EVENTS}
            WHERE o.created_at <> a.created_at
            UNION ALL
            SELECT format('authorization %s at %s, its hold at %s',
                          a.id, a.created_at, h.created_at)
            FROM holds h JOIN authorizations a ON a.id = h.authorization_id
            WHERE h.created_at <> a.created_at {legacy_hold_filter}
              -- An override's hold was placed later, by its advice (below).
              AND NOT EXISTS (SELECT 1 FROM advices v
                              WHERE v.authorization_id = a.id
                                AND v.outcome = 'approved_override')
            UNION ALL
            SELECT format('advice %s at %s, its %s event at %s',
                          v.id, v.created_at, o.event_type, o.created_at)
            FROM advices v
            JOIN outbox_events o ON o.event_type = 'authorization.advised'
             AND o.payload->>'advice_record_id' = v.id::text
            WHERE o.created_at <> v.created_at
            UNION ALL
            SELECT format('advice %s at %s created authorization %s at %s',
                          v.id, v.created_at, a.id, a.created_at)
            FROM advices v JOIN authorizations a ON a.id = v.authorization_id
            WHERE v.outcome = 'created' AND a.created_at <> v.created_at
            UNION ALL
            SELECT format('advice %s at %s (%s), its hold %s at %s / %s',
                          v.id, v.created_at, v.outcome, h.id, h.created_at,
                          h.updated_at)
            FROM advices v JOIN holds h ON h.authorization_id = v.authorization_id
            WHERE (v.outcome = 'approved_override' AND h.created_at <> v.created_at)
               OR (v.outcome = 'released_hold' AND h.updated_at <> v.created_at)
            UNION ALL
            SELECT format('capture %s at %s, its event at %s',
                          c.id, c.created_at, o.created_at)
            FROM captures c
            JOIN outbox_events o ON o.event_type = 'authorization.captured'
             AND o.payload->>'capture_id' = c.id::text
            WHERE o.created_at <> c.created_at
            UNION ALL
            SELECT format('capture %s at %s, its ledger transaction at %s',
                          c.id, c.created_at, t.created_at)
            FROM captures c JOIN ledger_transactions t ON t.capture_id = c.id
            WHERE t.created_at <> c.created_at
            UNION ALL
            SELECT format('ledger transaction %s at %s, its entry %s at %s',
                          t.id, t.created_at, e.id, e.created_at)
            FROM ledger_entries e
            JOIN ledger_transactions t ON t.id = e.ledger_transaction_id
            WHERE e.created_at <> t.created_at
            UNION ALL
            SELECT format('capture %s at %s, its hold settled at %s',
                          c.id, c.created_at, h.updated_at)
            FROM captures c JOIN holds h ON h.id = c.hold_id
            WHERE h.updated_at <> c.created_at
            UNION ALL
            SELECT format('reversal %s at %s, its event at %s',
                          r.id, r.created_at, o.created_at)
            FROM reversals r
            JOIN outbox_events o ON o.event_type = 'authorization.reversed'
             AND o.payload->>'reversal_id' = r.id::text
            WHERE o.created_at <> r.created_at
            UNION ALL
            SELECT format('reversal %s at %s, its hold settled at %s',
                          r.id, r.created_at, h.updated_at)
            FROM reversals r JOIN holds h ON h.id = r.hold_id
            WHERE h.updated_at <> r.created_at
            UNION ALL
            SELECT format('hold %s expired at %s, its event at %s',
                          h.id, h.updated_at, o.created_at)
            FROM holds h
            JOIN outbox_events o ON o.event_type = 'authorization.expired'
             AND o.payload->>'hold_id' = h.id::text
            WHERE o.created_at <> h.updated_at
            """,
        ),
        SqlCheck(
            2,
            f"an approval has {'exactly' if strict else 'at most'} one matching "
            "hold; a decline has none (unless an advice overrode it)",
            # holder: who placed the hold. Our approval, or a stand-in
            # advice that approved what we had declined.
            f"""
            SELECT format('%s authorization %s has %s hold(s)%s',
                          a.holder, a.id, COUNT(h.id),
                          CASE WHEN bool_or(h.card_id <> a.card_id
                                            OR h.amount_cents <> a.amount_cents)
                               THEN ' for another card or amount' ELSE '' END)
            FROM (
                SELECT a.id, a.card_id, a.amount_cents,
                       CASE WHEN a.decision = 'approved' THEN 'approved'
                            WHEN EXISTS (SELECT 1 FROM advices v
                                         WHERE v.authorization_id = a.id
                                           AND v.outcome = 'approved_override')
                                THEN 'overridden'
                            ELSE 'declined'
                       END AS holder
                FROM authorizations a
            ) a
            LEFT JOIN holds h ON h.authorization_id = a.id
            GROUP BY a.id, a.holder
            HAVING (a.holder = 'approved' AND COUNT(h.id) {exactly_or_at_most})
                OR (a.holder = 'overridden' AND COUNT(h.id) <> 1)
                OR (a.holder = 'declined' AND COUNT(h.id) > 0)
                OR COALESCE(bool_or(h.card_id <> a.card_id
                                    OR h.amount_cents <> a.amount_cents), false)
            """,
        ),
        SqlCheck(
            2,
            "a hold's status matches its captures and reversals",
            """
            -- Counted once per table, then joined: captures.hold_id and
            -- reversals.hold_id have no index (the API never needs one), so
            -- a COUNT subquery per hold scanned both tables once per hold:
            -- 7 s at 11k holds, quadratic, and past the 60 s statement
            -- timeout well before 100k swipes (design-notes/results-100k.md).
            WITH caps AS (
                SELECT hold_id, COUNT(*) AS n FROM captures GROUP BY hold_id
            ),
            revs AS (
                SELECT hold_id, COUNT(*) AS n FROM reversals GROUP BY hold_id
            ),
            voids AS (
                SELECT authorization_id, COUNT(*) AS n FROM advices
                WHERE outcome = 'released_hold' GROUP BY authorization_id
            ),
            settled AS (
                SELECT h.id, h.status,
                       COALESCE(caps.n, 0) AS caps,
                       COALESCE(revs.n, 0) AS revs,
                       COALESCE(voids.n, 0) AS voids
                FROM holds h
                LEFT JOIN caps ON caps.hold_id = h.id
                LEFT JOIN revs ON revs.hold_id = h.id
                LEFT JOIN voids ON voids.authorization_id = h.authorization_id
            )
            SELECT format('hold %s is %s with %s capture(s), %s reversal(s) '
                          'and %s releasing advice(s)', id, status, caps, revs, voids)
            FROM settled
            WHERE NOT (
                (status IN ('captured', 'partially_captured')
                 AND caps = 1 AND revs = 0 AND voids = 0)
                OR (status = 'reversed' AND caps = 0 AND revs = 1 AND voids = 0)
                OR (status IN ('pending', 'expired')
                    AND caps = 0 AND revs = 0 AND voids = 0)
                OR (status = 'voided' AND caps = 0 AND revs = 0 AND voids = 1)
            )
            """,
        ),
        SqlCheck(
            2,
            "capture and reversal amounts match their hold",
            """
            SELECT format('capture %s keeps %s and releases %s of hold %s '
                          '(amount %s, captured %s)', c.id, c.amount_cents,
                          c.released_cents, h.id, h.amount_cents, h.captured_cents)
            FROM captures c JOIN holds h ON h.id = c.hold_id
            WHERE c.amount_cents <> h.captured_cents
               OR c.released_cents <> h.amount_cents - c.amount_cents
               OR c.authorization_id <> h.authorization_id
            UNION ALL
            SELECT format('reversal %s releases %s of hold %s (amount %s)',
                          r.id, r.released_cents, h.id, h.amount_cents)
            FROM reversals r JOIN holds h ON h.id = r.hold_id
            WHERE r.released_cents <> h.amount_cents
               OR r.authorization_id <> h.authorization_id
            """,
        ),
        SqlCheck(
            2,
            "each advice matches its swipe, and its outcome follows from both decisions",
            # The reconciliation table in services/advices.py, as SQL. An
            # overspend can only come from a debit the advice made: a
            # created approval or an override.
            """
            SELECT format('advice %s (%s, %s) on %s authorization %s: %s', v.id,
                          v.decision, v.outcome, a.decision, a.id, problem)
            FROM advices v
            JOIN authorizations a ON a.id = v.authorization_id
            CROSS JOIN LATERAL (VALUES
                (v.card_id <> a.card_id OR v.amount_cents <> a.amount_cents
                 OR v.network_request_id <> a.network_request_id,
                 'another card, amount or network_request_id than its swipe'),
                (NOT CASE v.outcome
                    WHEN 'created' THEN a.decision = v.decision
                    WHEN 'matched' THEN a.decision = v.decision
                    WHEN 'approved_override'
                        THEN a.decision = 'declined' AND v.decision = 'approved'
                    ELSE a.decision = 'approved' AND v.decision = 'declined'
                 END,
                 'outcome does not follow from the two decisions'),
                (v.overspend_cents > v.amount_cents
                 OR (v.overspend_cents > 0
                     AND NOT (v.decision = 'approved'
                              AND v.outcome IN ('created', 'approved_override'))),
                 'overspend without a debit, or more than the amount'),
                (v.review_reason IS DISTINCT FROM CASE
                    WHEN v.overspend_cents > 0 THEN 'stand_in_overspend'
                    WHEN v.outcome IN ('approved_override', 'released_hold')
                        THEN 'stand_in_override'
                    WHEN v.outcome = 'unreconciled' THEN 'stand_in_unreconciled'
                 END,
                 format('review_reason %s', COALESCE(v.review_reason, 'missing')))
            ) AS checks(broken, problem)
            WHERE broken
            """,
        ),
        SqlCheck(
            2,
            "event payloads match the rows they describe",
            # Compared as text (->> gives text), so a payload with a
            # non-integer amount is reported here and by rule 1 instead of
            # failing the query on a cast.
            f"""
            SELECT format('%s event %s does not match authorization %s',
                          o.event_type, o.id, a.id)
            FROM authorizations a
            JOIN outbox_events o ON o.aggregate_id = a.id
             AND o.event_type IN {DECISION_EVENTS}
            WHERE o.payload->>'amount_cents' IS DISTINCT FROM a.amount_cents::text
               OR o.payload->>'card_id' IS DISTINCT FROM a.card_id::text
               OR o.payload->>'network_request_id'
                  IS DISTINCT FROM a.network_request_id
               OR o.payload->>'decision' IS DISTINCT FROM a.decision
               OR o.payload->>'review_reason' IS DISTINCT FROM a.review_reason
               OR o.event_type <> 'authorization.' || a.decision
            UNION ALL
            SELECT format('captured event %s does not match capture %s', o.id, c.id)
            FROM captures c
            JOIN holds h ON h.id = c.hold_id
            JOIN outbox_events o ON o.event_type = 'authorization.captured'
             AND o.payload->>'capture_id' = c.id::text
            WHERE o.payload->>'amount_cents' IS DISTINCT FROM c.amount_cents::text
               OR o.payload->>'released_cents'
                  IS DISTINCT FROM c.released_cents::text
               OR o.payload->>'card_id' IS DISTINCT FROM h.card_id::text
               OR o.payload->>'network_capture_id'
                  IS DISTINCT FROM c.network_capture_id
               OR o.payload->>'hold_status' IS DISTINCT FROM h.status
            UNION ALL
            SELECT format('reversed event %s does not match reversal %s', o.id, r.id)
            FROM reversals r
            JOIN holds h ON h.id = r.hold_id
            JOIN outbox_events o ON o.event_type = 'authorization.reversed'
             AND o.payload->>'reversal_id' = r.id::text
            WHERE o.payload->>'released_cents'
                  IS DISTINCT FROM r.released_cents::text
               OR o.payload->>'card_id' IS DISTINCT FROM h.card_id::text
               OR o.payload->>'network_reversal_id'
                  IS DISTINCT FROM r.network_reversal_id
            UNION ALL
            SELECT format('expired event %s does not match hold %s', o.id, h.id)
            FROM holds h
            JOIN outbox_events o ON o.event_type = 'authorization.expired'
             AND o.payload->>'hold_id' = h.id::text
            WHERE o.payload->>'released_cents' IS DISTINCT FROM h.amount_cents::text
               OR o.payload->>'card_id' IS DISTINCT FROM h.card_id::text
            UNION ALL
            SELECT format('advised event %s does not match advice %s', o.id, v.id)
            FROM advices v
            JOIN outbox_events o ON o.event_type = 'authorization.advised'
             AND o.payload->>'advice_record_id' = v.id::text
            LEFT JOIN holds h ON h.authorization_id = v.authorization_id
            WHERE o.payload->>'advice_id' IS DISTINCT FROM v.advice_id
               OR o.payload->>'amount_cents' IS DISTINCT FROM v.amount_cents::text
               OR o.payload->>'card_id' IS DISTINCT FROM v.card_id::text
               OR o.payload->>'decision' IS DISTINCT FROM v.decision
               OR o.payload->>'outcome' IS DISTINCT FROM v.outcome
               OR o.payload->>'overspend_cents'
                  IS DISTINCT FROM v.overspend_cents::text
               OR o.payload->>'released_cents' IS DISTINCT FROM
                  (CASE WHEN v.outcome = 'released_hold' THEN h.amount_cents
                        ELSE 0 END)::text
            """,
        ),
        # Rule 3: no read-check-write. A lost update or a double release shows
        # up as a balance outside its bounds or off the books (the balance
        # equation, added below from authz.invariants).
        #
        # The lower bound is 0, except on a card that stand-in advices took
        # below zero: no further than the sum of their overspends. Ordinary
        # debits only succeed when the balance covers them, so they never go
        # below zero, and each advice goes at most its own overspend further.
        # Those overspends are reported on their own (fallback_overspends),
        # and are not violations.
        SqlCheck(
            3,
            "-(stand-in overspends) <= available <= limit on every card",
            """
            SELECT format('card %s: available %s, limit %s, stand-in overspends %s',
                          c.id, c.available_cents, c.limit_cents,
                          COALESCE(v.overspent, 0))
            FROM cards c
            LEFT JOIN (SELECT card_id, SUM(overspend_cents) AS overspent
                       FROM advices GROUP BY card_id) v ON v.card_id = c.id
            WHERE c.available_cents < -COALESCE(v.overspent, 0)
               OR c.available_cents > c.limit_cents
            """,
        ),
        # Rule 4: idempotency keys.
        SqlCheck(
            4,
            "request_hash is a SHA-256 hex digest",
            """
            SELECT format('%s %s has request_hash %L', kind, key, request_hash)
            FROM (
                SELECT 'authorization' AS kind, network_request_id AS key, request_hash
                FROM authorizations
                UNION ALL
                SELECT 'capture', network_capture_id, request_hash FROM captures
                UNION ALL
                SELECT 'reversal', network_reversal_id, request_hash FROM reversals
                UNION ALL
                SELECT 'advice', advice_id, request_hash FROM advices
            ) t
            WHERE request_hash !~ '^[0-9a-f]{64}$'
            """,
        ),
        # Rule 5: the ledger's own safety net is still installed.
        SqlCheck(
            5,
            "the deferred balance trigger is installed and enabled",
            """
            SELECT 'trigger trg_ledger_entries_balanced is missing, disabled '
                   'or not deferred'
            WHERE NOT EXISTS (
                SELECT 1 FROM pg_trigger
                WHERE tgname = 'trg_ledger_entries_balanced'
                  AND tgrelid = 'ledger_entries'::regclass
                  AND tgenabled <> 'D' AND tgdeferrable AND tginitdeferred
            )
            """,
        ),
        # Rule 7: secrets never end up in events or delivery errors, which
        # are sent to (or shown to) customers.
        SqlCheck(
            7,
            "no secrets in event payloads or delivery errors",
            """
            SELECT format('event %s payload contains a secret', id)
            FROM outbox_events WHERE payload::text ~ :pattern
            UNION ALL
            SELECT format('delivery %s last_error contains a secret', id)
            FROM webhook_deliveries WHERE last_error ~ :pattern
            UNION ALL
            SELECT format('delivery attempt %s error contains a secret', id)
            FROM webhook_delivery_attempts WHERE error ~ :pattern
            """,
        ),
    ]
    return checks


# The existing check_invariants() rules, filed under their hard rule.
INVARIANT_CHECKS: list[tuple[int, str, Callable[[Session], list[str]]]] = [
    (
        3,
        "available = limit - pending holds - captured",
        invariants.card_balance_problems,
    ),
    (
        5,
        "each ledger transaction has 2+ entries summing to zero",
        invariants.ledger_balance_problems,
    ),
    (
        5,
        "each capture posts once: card_spend -X, merchant_settlement +X",
        invariants.capture_ledger_problems,
    ),
    (2, "outbox events match the change they describe", invariants.outbox_problems),
]


def _network_id_checks(session: Session, findings: Findings) -> None:
    """Rule 4: each network ID column has a unique index and no duplicates."""
    present = {
        (table, column)
        for table, column in session.execute(
            text(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema()"
            )
        ).all()
    }
    for column, table in NETWORK_ID_KEYS:
        name = f"{column} is a unique key"
        tables = sorted(t for t, c in present if c == column)
        if table is None and not tables:
            findings.skipped(4, name, "no table has this column yet")
            continue
        expected = [table] if table is not None else tables
        problems: list[str] = []
        for t in expected:
            if (t, column) not in present:
                problems.append(f"{t}.{column} is missing")
                continue
            # A unique, non-partial index on exactly this one column. pg_index
            # lists the column numbers it covers in indkey.
            unique = session.execute(
                text(
                    """
                    SELECT 1 FROM pg_index i
                    JOIN pg_class c ON c.oid = i.indrelid
                    JOIN pg_attribute a ON a.attrelid = c.oid
                     AND a.attnum = i.indkey[0]
                    WHERE c.oid = to_regclass(:table)
                      AND i.indisunique AND i.indnatts = 1 AND i.indpred IS NULL
                      AND a.attname = :column
                    """
                ),
                {"table": t, "column": column},
            ).first()
            if unique is None:
                problems.append(f"{t}.{column} has no unique index")
            # Identifiers can't be bind parameters; both names come from the
            # constant list above, never from input.
            for key, count in session.execute(
                text(
                    f"SELECT {column}, COUNT(*) FROM {t} "
                    f"GROUP BY {column} HAVING COUNT(*) > 1"
                )
            ).all():
                problems.append(f"{t}.{column} {key!r} appears {count} times")
        findings.ran(4, name, problems)


def snapshot_session(engine: Engine) -> Session:
    """A session whose transaction is REPEATABLE READ and READ ONLY.

    execution_options returns a copy of the engine that shares its pool and
    applies these settings to every transaction it begins.
    """
    return Session(
        engine.execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True
        )
    )


def check_database(
    engine: Engine,
    findings: Findings,
    *,
    strict: bool = True,
    velocity: VelocityLimits | None = None,
) -> None:
    """Run every database check in one snapshot and record the results.

    velocity: the limits the API ran with, to check the fail-open policy
    (velocity_checks below); None skips those checks.
    """
    secret_pattern = "|".join(f"(?:{p.pattern})" for _, p in LEAK_PATTERNS)
    with snapshot_session(engine) as session:
        # SET LOCAL lasts until the end of this transaction only.
        session.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'"))
        for check in _checks(strict):
            params = {"pattern": secret_pattern} if ":pattern" in check.sql else {}
            rows = session.execute(text(check.sql), params).all()
            findings.ran(check.rule, check.name, [str(r[0]) for r in rows])
        for rule, name, fn in INVARIANT_CHECKS:
            findings.ran(rule, name, fn(session))
        _network_id_checks(session, findings)
        velocity_checks(session, findings, velocity)
        findings.fallback = fallback_overspends(session)
        session.rollback()  # read-only: nothing to keep


# How much shorter than the real windows the velocity checks look. The
# limiter admits a swipe by Redis's clock, before the transaction; created_at
# is Postgres's now() when the transaction starts, a little later (waiting
# for a pooled connection can take up to the pool timeout, 30 s). Approvals
# within W - slack of each other by created_at were admitted within W of each
# other by Redis's clock, so Redis saw them all in one window. A shorter
# window can only hold fewer approvals, so the check never reports a swipe
# the limiter rightly admitted; what it gives up is the last 30 s of each
# window.
VELOCITY_SLACK_SECONDS = 30

# Approvals the API decided itself. A stand-in approval (an advice that
# created its authorization) never went through the limiter: the network
# approved it, so it holds no slot and isn't held to the limits.
_LIMITED_APPROVALS = """
    SELECT a.id, a.card_id, a.amount_cents, a.created_at
    FROM authorizations a
    WHERE a.decision = 'approved' AND a.review_reason IS NULL
      AND NOT EXISTS (SELECT 1 FROM advices v
                      WHERE v.authorization_id = a.id AND v.outcome = 'created')
"""


def velocity_checks(
    session: Session, findings: Findings, limits: VelocityLimits | None
) -> None:
    """The Redis fail-open policy (design-notes/redis-failure-policy.md).

    1. Only an approval can be flagged, and only with velocity_unchecked.
    2. Every approval that isn't flagged went through the limiter, so it
       holds a slot in the card's windows: no window of unflagged approvals
       is over the count or the amount limit. A violation means a slot was
       lost (Redis restarted without its data, a slot released for an
       approved swipe) or an approval skipped the check without its flag.

    Approvals flagged velocity_unchecked are out of both windows by design:
    Redis wasn't asked. The limits must be the ones the API ran with (the
    stack and simulate_and_check.sh share one environment); a database whose
    Redis was emptied without emptying Postgres too will fail check 2.
    """
    flag_name = "only approvals are flagged, and only velocity_unchecked"
    findings.ran(
        VELOCITY_POLICY,
        flag_name,
        [
            str(r[0])
            for r in session.execute(
                text(
                    """
                    SELECT format('authorization %s (%s) is flagged %s',
                                  id, decision, review_reason)
                    FROM authorizations
                    WHERE review_reason IS NOT NULL
                      AND (review_reason <> 'velocity_unchecked'
                           OR decision <> 'approved')
                    """
                )
            ).all()
        ],
    )

    count_name = "unflagged approvals stay within the count limit"
    amount_name = "unflagged approvals stay within the daily amount limit"
    if limits is None:
        reason = "velocity limits are off (or the settings couldn't be read)"
        findings.skipped(VELOCITY_POLICY, count_name, reason)
        findings.skipped(VELOCITY_POLICY, amount_name, reason)
        return
    checks = (
        # name, window, what is summed over it, the limit, what the total is
        (
            count_name,
            limits.window_ms,
            "1",
            limits.max_authorizations,
            "unflagged approvals",
        ),
        (
            amount_name,
            limits.daily_window_ms,
            "amount_cents",
            limits.daily_limit_cents,
            "cents of unflagged approvals",
        ),
    )
    for name, window_ms, summed, limit, unit in checks:
        seconds = window_ms // 1000 - VELOCITY_SLACK_SECONDS
        if seconds <= 0:
            findings.skipped(
                VELOCITY_POLICY,
                name,
                f"the window is too short to check with {VELOCITY_SLACK_SECONDS} s "
                "of slack",
            )
            continue
        # For each approval, the total of the card's unflagged approvals in
        # the `seconds` up to and including it (RANGE ... PRECEDING is a
        # time-based window frame). DISTINCT ON keeps the first time each
        # card went over: one message per card. `summed` is one of two
        # constants above, never input.
        rows = session.execute(
            text(
                f"""
                SELECT DISTINCT ON (card_id)
                       format('card %s: %s {unit} in the '
                              '%s s up to %s (limit %s)',
                              card_id, total, :seconds, created_at, :limit)
                FROM (SELECT card_id, created_at,
                             sum({summed}) OVER (
                                 PARTITION BY card_id ORDER BY created_at
                                 RANGE BETWEEN make_interval(secs => :seconds)
                                 PRECEDING AND CURRENT ROW) AS total
                      FROM ({_LIMITED_APPROVALS}) approvals) totals
                WHERE total > :limit
                ORDER BY card_id, created_at
                """
            ),
            {"seconds": seconds, "limit": limit},
        ).all()
        findings.ran(VELOCITY_POLICY, name, [str(r[0]) for r in rows])


# Advice IDs listed per card in the fallback section.
MAX_ADVICE_IDS_PER_CARD = 5


def fallback_overspends(session: Session) -> FallbackReport:
    """Stand-in advices and what they overspent, for the report's own section."""
    advices, overspending, overspend_cents = session.execute(
        text(
            """
            SELECT COUNT(*), COUNT(*) FILTER (WHERE overspend_cents > 0),
                   COALESCE(SUM(overspend_cents), 0)::bigint
            FROM advices
            """
        )
    ).one()
    rows = session.execute(
        text(
            """
            -- SUM of a bigint is numeric in Postgres; ::bigint keeps it an int.
            SELECT v.card_id, SUM(v.overspend_cents)::bigint, c.available_cents,
                   (array_agg(v.advice_id ORDER BY v.created_at, v.advice_id))
                       [1:CAST(:ids AS int)],
                   COUNT(*) OVER ()
            FROM advices v JOIN cards c ON c.id = v.card_id
            WHERE v.overspend_cents > 0
            GROUP BY v.card_id, c.available_cents
            ORDER BY SUM(v.overspend_cents) DESC, v.card_id
            LIMIT :cards
            """
        ),
        {"ids": MAX_ADVICE_IDS_PER_CARD, "cards": MAX_CARDS_LISTED},
    ).all()
    flagged = session.execute(
        text(
            "SELECT review_reason, COUNT(*) FROM advices "
            "WHERE review_reason IS NOT NULL GROUP BY review_reason"
        )
    ).all()
    return FallbackReport(
        advices=advices,
        overspending_advices=overspending,
        overspend_cents=overspend_cents,
        cards=[
            CardOverspend(str(card_id), total, available, list(ids))
            for card_id, total, available, ids, _ in rows
        ],
        cards_total=rows[0][4] if rows else 0,
        flagged={reason: n for reason, n in flagged},
    )


def check_schema_version(
    engine: Engine, script: ScriptDirectory, findings: Findings
) -> None:
    """Rule 6: the database is at the single head, and matches the models.

    compare_metadata is what `alembic check` runs: it diffs the live schema
    against the SQLModel tables. Any difference means a model changed
    without a migration, or a migration was edited after it was applied.
    """
    heads = script.get_heads()
    with engine.connect() as conn:
        context = MigrationContext.configure(conn)
        current = set(context.get_current_heads())
        problems: list[str] = []
        if current != set(heads):
            problems.append(
                f"database is at {sorted(current) or 'no revision'}, "
                f"migrations' head is {sorted(heads)}"
            )
        findings.ran(6, "database is migrated to head", problems)
        diffs = compare_metadata(context, SQLModel.metadata)
        findings.ran(
            6,
            "schema matches the models (alembic check)",
            [_describe_diff(d) for d in diffs],
        )


def _describe_diff(diff: object) -> str:
    """compare_metadata returns tuples (or lists of them); keep it short."""
    return re.sub(r"\s+", " ", repr(diff))[:200]
