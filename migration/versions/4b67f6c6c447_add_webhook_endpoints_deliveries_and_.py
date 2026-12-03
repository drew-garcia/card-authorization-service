"""add webhook endpoints, deliveries and attempts

Revision ID: 4b67f6c6c447
Revises: 4dc5645c42e6
Create Date: 2026-12-03 19:32:10.814446

Signed webhooks to many endpoints. Retry state moves from outbox_events to
webhook_deliveries (one row per event and endpoint), so outbox_events loses
attempts, next_attempt_at and last_error, and published_at now means "fanned
out into webhook_deliveries" rather than "sent".

Upgrade: events the old worker already sent keep their published_at and are
not sent again. Unsent events lose their retry count and are fanned out to
every endpoint once one exists. Retry bookkeeping is the only data dropped.

Downgrade: an event that wasn't delivered to any endpoint gets published_at
back to NULL, so the old single-URL worker sends it. Autogenerate doesn't
detect CHECK constraints, so the outbox attempts check is restored by hand.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "4b67f6c6c447"
down_revision: str | Sequence[str] | None = "4dc5645c42e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "webhook_endpoints",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("secret", sa.Text(), nullable=False),
        sa.Column("max_in_flight", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "max_in_flight BETWEEN 1 AND 100", name="ck_webhook_endpoints_max_in_flight"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "webhook_deliveries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("endpoint_id", sa.Uuid(), nullable=False),
        sa.Column("aggregate_id", sa.Uuid(), nullable=False),
        sa.Column("event_created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(status = 'delivered') = (delivered_at IS NOT NULL)",
            name="ck_webhook_deliveries_delivered_at_matches_status",
        ),
        sa.CheckConstraint(
            "status = 'pending' OR next_attempt_at IS NULL",
            name="ck_webhook_deliveries_next_attempt_only_when_pending",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'delivered', 'dead')",
            name="ck_webhook_deliveries_status",
        ),
        sa.CheckConstraint(
            "attempts >= 0", name="ck_webhook_deliveries_attempts_nonnegative"
        ),
        sa.ForeignKeyConstraint(
            ["endpoint_id"],
            ["webhook_endpoints.id"],
            name="fk_webhook_deliveries_endpoint_id",
        ),
        sa.ForeignKeyConstraint(
            ["event_id"], ["outbox_events.id"], name="fk_webhook_deliveries_event_id"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "event_id", "endpoint_id", name="uq_webhook_deliveries_event_endpoint"
        ),
    )
    op.create_index(
        "ix_webhook_deliveries_pending",
        "webhook_deliveries",
        ["endpoint_id", "event_created_at"],
        unique=False,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        "ix_webhook_deliveries_pending_aggregate",
        "webhook_deliveries",
        ["aggregate_id", "endpoint_id", "event_created_at", "event_id"],
        unique=False,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_table(
        "webhook_delivery_attempts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("delivery_id", sa.Uuid(), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("succeeded", sa.Boolean(), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column(
            "attempted_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["delivery_id"],
            ["webhook_deliveries.id"],
            name="fk_webhook_delivery_attempts_delivery_id",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_webhook_delivery_attempts_delivery_id"),
        "webhook_delivery_attempts",
        ["delivery_id"],
        unique=False,
    )
    op.drop_column("outbox_events", "attempts")
    op.drop_column("outbox_events", "next_attempt_at")
    op.drop_column("outbox_events", "last_error")


def downgrade() -> None:
    """Downgrade schema."""
    op.add_column(
        "outbox_events",
        sa.Column("last_error", sa.TEXT(), autoincrement=False, nullable=True),
    )
    op.add_column(
        "outbox_events",
        sa.Column(
            "next_attempt_at",
            postgresql.TIMESTAMP(timezone=True),
            autoincrement=False,
            nullable=True,
        ),
    )
    op.add_column(
        "outbox_events",
        sa.Column(
            "attempts",
            sa.INTEGER(),
            server_default=sa.text("0"),
            autoincrement=False,
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_outbox_events_attempts_nonnegative", "outbox_events", "attempts >= 0"
    )
    op.execute(
        """
        UPDATE outbox_events o SET published_at = NULL
        WHERE EXISTS (SELECT 1 FROM webhook_deliveries d WHERE d.event_id = o.id)
          AND NOT EXISTS (SELECT 1 FROM webhook_deliveries d
                          WHERE d.event_id = o.id AND d.status = 'delivered')
        """
    )
    op.drop_index(
        op.f("ix_webhook_delivery_attempts_delivery_id"),
        table_name="webhook_delivery_attempts",
    )
    op.drop_table("webhook_delivery_attempts")
    op.drop_index(
        "ix_webhook_deliveries_pending_aggregate",
        table_name="webhook_deliveries",
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.drop_index(
        "ix_webhook_deliveries_pending",
        table_name="webhook_deliveries",
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.drop_table("webhook_deliveries")
    op.drop_table("webhook_endpoints")
