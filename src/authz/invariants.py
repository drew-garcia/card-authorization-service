"""The invariant checker: money rules that must hold however requests interleave.

check_invariants() reads the whole database and returns a description of
every rule that is broken, so an empty list means all is well. The
concurrency tests run it after a burst of random requests; it can also be
run against the dev database by hand.

The rules:

1. Every ledger transaction has at least two entries, and they sum to zero.
2. Every capture has exactly one ledger transaction, and it posts
   card_spend -X / merchant_settlement +X for the capture's amount.
3. For every card: available = limit - pending holds - captured, where
   captured comes from the ledger (minus the card's card_spend entries).
4. For every card, the ledger's captured total matches what its holds say
   was captured.
5. The outbox: no change has more than one event, every event matches its
   change, and every event points to a change that exists. Each
   authorization has at most one approved/declined event, matching its
   decision; each capture and reversal at most one event; each hold at most
   one expired event, and only if it is expired; each stand-in advice at
   most one advised event, on its authorization. "At most", not "exactly":
   rows written before the outbox existed have no event (there was no
   backfill). The tests start from an empty database, so they also check
   the counts are equal.

It uses plain SQL with GROUP BY: the database does the sums, so the check is
one query per rule however many rows there are. It only reads, so for a
consistent answer run it while nothing else is writing.
"""

from sqlalchemy import text
from sqlmodel import Session


def check_invariants(session: Session) -> list[str]:
    """Return one message per broken rule, or an empty list if all hold."""
    return [
        *ledger_balance_problems(session),
        *capture_ledger_problems(session),
        *card_balance_problems(session),
        *outbox_problems(session),
    ]


# The rules are separate functions so the invariant checker (authz.checker)
# can report each one under the hard rule it belongs to.


def ledger_balance_problems(session: Session) -> list[str]:
    """Rule 1: every ledger transaction has 2+ entries that sum to zero."""
    problems: list[str] = []
    unbalanced = session.execute(  # pyright: ignore[reportDeprecated]  # raw SQL
        text(
            """
            SELECT t.id, COUNT(e.id), COALESCE(SUM(e.amount_cents), 0)
            FROM ledger_transactions t
            LEFT JOIN ledger_entries e ON e.ledger_transaction_id = t.id
            GROUP BY t.id
            HAVING COUNT(e.id) < 2 OR COALESCE(SUM(e.amount_cents), 0) <> 0
            """
        )
    ).all()
    for txn_id, count, total in unbalanced:
        problems.append(
            f"ledger transaction {txn_id} has {count} entries summing to {total}"
        )
    return problems


def capture_ledger_problems(session: Session) -> list[str]:
    """Rule 2: each capture posts exactly once, for its amount."""
    problems: list[str] = []
    # For each capture: how many ledger transactions it has, and what they
    # post to each account. FILTER limits an aggregate to matching rows.
    bad_captures = session.execute(  # pyright: ignore[reportDeprecated]  # raw SQL
        text(
            """
            SELECT c.id, c.amount_cents,
                   COUNT(DISTINCT t.id),
                   COALESCE(SUM(e.amount_cents)
                            FILTER (WHERE e.account = 'card_spend'
                                    AND e.card_id = h.card_id), 0),
                   COALESCE(SUM(e.amount_cents)
                            FILTER (WHERE e.account = 'merchant_settlement'), 0)
            FROM captures c
            JOIN holds h ON h.id = c.hold_id
            LEFT JOIN ledger_transactions t ON t.capture_id = c.id
            LEFT JOIN ledger_entries e ON e.ledger_transaction_id = t.id
            GROUP BY c.id, c.amount_cents
            HAVING COUNT(DISTINCT t.id) <> 1
                OR COALESCE(SUM(e.amount_cents)
                            FILTER (WHERE e.account = 'card_spend'
                                    AND e.card_id = h.card_id), 0)
                   <> -c.amount_cents
                OR COALESCE(SUM(e.amount_cents)
                            FILTER (WHERE e.account = 'merchant_settlement'), 0)
                   <> c.amount_cents
            """
        )
    ).all()
    for capture_id, amount, txns, card_side, merchant_side in bad_captures:
        problems.append(
            f"capture {capture_id} of {amount} cents has {txns} ledger "
            f"transactions posting card_spend {card_side} and "
            f"merchant_settlement {merchant_side}"
        )
    return problems


def card_balance_problems(session: Session) -> list[str]:
    """Rules 3 and 4: each card's balance matches its holds and the ledger."""
    problems: list[str] = []
    # Each sum is grouped by card on its own (held, spend), then joined onto
    # cards. Joining holds and entries onto cards in one go would repeat each
    # hold once per entry and inflate both sums. Grouping first, not a
    # subquery per card: holds.card_id and ledger_entries.card_id have no
    # index (the API never looks them up that way), so per-card subqueries
    # scanned both tables once per card. That was 2.8 s for 3,400 cards and
    # 11k holds, growing as cards x holds (design-notes/results-100k.md).
    cards = session.execute(  # pyright: ignore[reportDeprecated]  # raw SQL
        text(
            """
            WITH held AS (
                SELECT card_id,
                       SUM(amount_cents) FILTER (WHERE status = 'pending') AS pending,
                       SUM(captured_cents) AS captured
                FROM holds GROUP BY card_id
            ),
            spend AS (
                SELECT card_id, -SUM(amount_cents) AS captured
                FROM ledger_entries WHERE account = 'card_spend'
                GROUP BY card_id
            )
            SELECT c.id, c.limit_cents, c.available_cents,
                   COALESCE(held.pending, 0),
                   COALESCE(spend.captured, 0),
                   COALESCE(held.captured, 0)
            FROM cards c
            LEFT JOIN held ON held.card_id = c.id
            LEFT JOIN spend ON spend.card_id = c.id
            """
        )
    ).all()
    for card_id, limit, available, held, ledger_captured, holds_captured in cards:
        expected = limit - held - ledger_captured
        if available != expected:
            problems.append(
                f"card {card_id}: available {available} != limit {limit} "
                f"- pending holds {held} - captured {ledger_captured} = {expected}"
            )
        if ledger_captured != holds_captured:
            problems.append(
                f"card {card_id}: ledger shows {ledger_captured} cents captured "
                f"but its holds show {holds_captured}"
            )
    return problems


# Rule 5. Each query returns (id, event count) for every row that breaks it.
# payload->>'capture_id' reads a JSONB field as text, hence the ::text casts.
_OUTBOX_CHECKS = [
    (
        """
        SELECT a.id, COUNT(o.id)
        FROM authorizations a
        JOIN outbox_events o ON o.aggregate_id = a.id
         AND o.event_type IN ('authorization.approved', 'authorization.declined')
        GROUP BY a.id, a.decision
        HAVING COUNT(o.id) > 1
            OR bool_or(o.event_type <> 'authorization.' || a.decision)
        """,
        "authorization {id} has {count} decision events, or one not matching its decision",
    ),
    (
        """
        SELECT c.id, COUNT(o.id)
        FROM captures c
        JOIN outbox_events o ON o.event_type = 'authorization.captured'
         AND o.payload->>'capture_id' = c.id::text
        GROUP BY c.id, c.authorization_id
        HAVING COUNT(o.id) > 1 OR bool_or(o.aggregate_id <> c.authorization_id)
        """,
        "capture {id} has {count} captured events, or one on another authorization",
    ),
    (
        """
        SELECT r.id, COUNT(o.id)
        FROM reversals r
        JOIN outbox_events o ON o.event_type = 'authorization.reversed'
         AND o.payload->>'reversal_id' = r.id::text
        GROUP BY r.id, r.authorization_id
        HAVING COUNT(o.id) > 1 OR bool_or(o.aggregate_id <> r.authorization_id)
        """,
        "reversal {id} has {count} reversed events, or one on another authorization",
    ),
    (
        """
        SELECT h.id, COUNT(o.id)
        FROM holds h
        JOIN outbox_events o ON o.event_type = 'authorization.expired'
         AND o.payload->>'hold_id' = h.id::text
        GROUP BY h.id, h.status, h.authorization_id
        HAVING COUNT(o.id) > 1 OR h.status <> 'expired'
            OR bool_or(o.aggregate_id <> h.authorization_id)
        """,
        "hold {id} has {count} expired events, or isn't expired, or is on another authorization",
    ),
    (
        """
        SELECT v.id, COUNT(o.id)
        FROM advices v
        JOIN outbox_events o ON o.event_type = 'authorization.advised'
         AND o.payload->>'advice_record_id' = v.id::text
        GROUP BY v.id, v.authorization_id
        HAVING COUNT(o.id) > 1 OR bool_or(o.aggregate_id <> v.authorization_id)
        """,
        "advice {id} has {count} advised events, or one on another authorization",
    ),
    (
        # LEFT JOINs, not an EXISTS per event: id::text can't use the primary
        # key's index, so each EXISTS scanned its whole table once per event
        # (0.8 s at 25k events, quadratic: near the checker's 60 s statement
        # timeout at 100k swipes). A join on the same text equality is hashed
        # once per table. Each id is unique, so no event row is repeated, and
        # a malformed payload id still just finds nothing (a ::uuid cast would
        # raise instead of reporting it).
        """
        SELECT o.id, 1
        FROM outbox_events o
        LEFT JOIN captures c
            ON o.event_type = 'authorization.captured'
           AND c.id::text = o.payload->>'capture_id'
        LEFT JOIN reversals r
            ON o.event_type = 'authorization.reversed'
           AND r.id::text = o.payload->>'reversal_id'
        LEFT JOIN holds h
            ON o.event_type = 'authorization.expired'
           AND h.id::text = o.payload->>'hold_id'
        LEFT JOIN advices v
            ON o.event_type = 'authorization.advised'
           AND v.id::text = o.payload->>'advice_record_id'
        LEFT JOIN authorizations a ON a.id = o.aggregate_id
        WHERE NOT CASE o.event_type
            WHEN 'authorization.captured' THEN c.id IS NOT NULL
            WHEN 'authorization.reversed' THEN r.id IS NOT NULL
            WHEN 'authorization.expired' THEN h.id IS NOT NULL
            WHEN 'authorization.advised' THEN v.id IS NOT NULL
            ELSE a.id IS NOT NULL
        END
        """,
        "event {id} describes a change that doesn't exist",
    ),
]


def outbox_problems(session: Session) -> list[str]:
    """Rule 5: at most one matching event per change, none for missing changes."""
    problems: list[str] = []
    for sql, message in _OUTBOX_CHECKS:
        for row_id, count in session.execute(text(sql)).all():  # pyright: ignore[reportDeprecated]  # raw SQL
            problems.append("outbox: " + message.format(id=row_id, count=count))
    return problems
