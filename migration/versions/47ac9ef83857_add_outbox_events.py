"""add outbox_events

Revision ID: 47ac9ef83857
Revises: 230f6c3c0ce8
Create Date: 2026-12-02 22:38:25.102490

The transactional outbox. Authorizations, captures, reversals and expiries
each write one event row in the same transaction as their change, so an event
exists exactly when its change committed. A relay (later) delivers rows where
published_at is NULL; the partial index keeps that query small.

No backfill: events start from this migration. Older authorizations don't
store the merchant fields an event payload carries, and re-announcing history
to consumers isn't wanted.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "47ac9ef83857"
down_revision: str | Sequence[str] | None = "230f6c3c0ce8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "outbox_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("aggregate_type", sa.Text(), nullable=False),
        sa.Column("aggregate_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "aggregate_type IN ('authorization')",
            name="ck_outbox_events_aggregate_type",
        ),
        sa.CheckConstraint(
            "event_type IN ('authorization.approved', 'authorization.declined', "
            "'authorization.captured', 'authorization.reversed', "
            "'authorization.expired')",
            name="ck_outbox_events_event_type",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_outbox_events_aggregate_id"),
        "outbox_events",
        ["aggregate_id"],
        unique=False,
    )
    op.create_index(
        "ix_outbox_events_unpublished",
        "outbox_events",
        ["created_at"],
        unique=False,
        postgresql_where=sa.text("published_at IS NULL"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        "ix_outbox_events_unpublished",
        table_name="outbox_events",
        postgresql_where=sa.text("published_at IS NULL"),
    )
    op.drop_index(op.f("ix_outbox_events_aggregate_id"), table_name="outbox_events")
    op.drop_table("outbox_events")
