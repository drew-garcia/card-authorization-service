"""add stand-in advices

Revision ID: ea3621f7afc9
Revises: 4f2e7b079bff
Create Date: 2026-12-07 10:00:00.000000

When we don't answer a swipe in time, the card network stands in: it
decides by itself and later tells us with an advice (POST /advices). Its
decision is binding, so an approved advice is recorded even when it takes
the card's balance below zero (design-notes/stand-in-advices.md).

- advices: one row per advice, unique on the network's advice_id (the
  idempotency key) and on authorization_id (one advice per swipe), with a
  partial index as the review queue.
- cards: drop ck_cards_available_nonnegative, which would refuse that
  overspend. Ordinary debits are still the conditional UPDATE, and the
  invariant checker bounds a negative balance by the card's recorded
  overspends.
- holds: a new final status, voided (a declined advice released a hold we
  had approved).
- outbox_events: a new event type, authorization.advised.

CHECK constraints can't be altered in place: each changed one is dropped
and created again, in this one transaction.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "ea3621f7afc9"
down_revision: str | Sequence[str] | None = "4f2e7b079bff"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_HOLD_STATUSES = "'pending', 'captured', 'partially_captured', 'reversed', 'expired'"
NEW_HOLD_STATUSES = OLD_HOLD_STATUSES + ", 'voided'"
OLD_EVENT_TYPES = (
    "'authorization.approved', 'authorization.declined', "
    "'authorization.captured', 'authorization.reversed', "
    "'authorization.expired'"
)
NEW_EVENT_TYPES = OLD_EVENT_TYPES + ", 'authorization.advised'"


def _captured_matches_status(no_capture_statuses: str) -> str:
    return (
        f"(status IN ({no_capture_statuses}) AND captured_cents = 0)"
        " OR (status = 'captured' AND captured_cents = amount_cents)"
        " OR (status = 'partially_captured'"
        " AND captured_cents > 0 AND captured_cents < amount_cents)"
    )


def _replace_check(name: str, table: str, condition: str) -> None:
    op.drop_constraint(name, table, type_="check")
    op.create_check_constraint(name, table, condition)


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "advices",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("advice_id", sa.String(length=64), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("authorization_id", sa.Uuid(), nullable=False),
        sa.Column("network_request_id", sa.String(length=64), nullable=False),
        sa.Column("card_id", sa.Uuid(), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("decision", sa.Text(), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("overspend_cents", sa.BigInteger(), nullable=False),
        sa.Column("review_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("amount_cents > 0", name="ck_advices_amount_positive"),
        sa.CheckConstraint(
            "overspend_cents >= 0", name="ck_advices_overspend_nonnegative"
        ),
        sa.CheckConstraint(
            "decision IN ('approved', 'declined')", name="ck_advices_decision"
        ),
        sa.CheckConstraint(
            "decision = 'approved' OR overspend_cents = 0",
            name="ck_advices_overspend_needs_approval",
        ),
        sa.CheckConstraint(
            "outcome IN ('created', 'matched', 'approved_override', "
            "'released_hold', 'unreconciled')",
            name="ck_advices_outcome",
        ),
        sa.CheckConstraint(
            "review_reason IN ('stand_in_overspend', 'stand_in_override', "
            "'stand_in_unreconciled')",
            name="ck_advices_review_reason",
        ),
        sa.ForeignKeyConstraint(
            ["authorization_id"],
            ["authorizations.id"],
            name="fk_advices_authorization_id",
        ),
        sa.ForeignKeyConstraint(["card_id"], ["cards.id"], name="fk_advices_card_id"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("advice_id", name="uq_advices_advice_id"),
        sa.UniqueConstraint("authorization_id", name="uq_advices_authorization_id"),
    )
    op.create_index(
        "ix_advices_review_created_at",
        "advices",
        ["created_at"],
        unique=False,
        postgresql_where=sa.text("review_reason IS NOT NULL"),
    )
    op.drop_constraint("ck_cards_available_nonnegative", "cards", type_="check")
    _replace_check("ck_holds_status", "holds", f"status IN ({NEW_HOLD_STATUSES})")
    _replace_check(
        "ck_holds_captured_matches_status",
        "holds",
        _captured_matches_status("'pending', 'reversed', 'expired', 'voided'"),
    )
    _replace_check(
        "ck_outbox_events_event_type",
        "outbox_events",
        f"event_type IN ({NEW_EVENT_TYPES})",
    )


def downgrade() -> None:
    """Downgrade schema.

    Fails, on purpose, if any card is below zero, any hold is voided or any
    authorization.advised event exists: the old constraints can't hold them,
    and deleting money records to make them fit would be worse.
    """
    _replace_check(
        "ck_outbox_events_event_type",
        "outbox_events",
        f"event_type IN ({OLD_EVENT_TYPES})",
    )
    _replace_check(
        "ck_holds_captured_matches_status",
        "holds",
        _captured_matches_status("'pending', 'reversed', 'expired'"),
    )
    _replace_check("ck_holds_status", "holds", f"status IN ({OLD_HOLD_STATUSES})")
    op.create_check_constraint(
        "ck_cards_available_nonnegative", "cards", "available_cents >= 0"
    )
    op.drop_index(
        "ix_advices_review_created_at",
        table_name="advices",
        postgresql_where=sa.text("review_reason IS NOT NULL"),
    )
    op.drop_table("advices")
