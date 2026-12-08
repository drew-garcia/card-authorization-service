"""add trace context to outbox events

Revision ID: 25192fc67fe2
Revises: ea3621f7afc9
Create Date: 2026-12-08 18:00:00.000000

Each event records the W3C trace context (traceparent, tracestate) of the
span that wrote it, so the delivery worker can resume that trace when it
sends the webhook: one trace in Jaeger runs from the swipe to its deliveries
(authz/tracing.py, design-notes/tracing.md).

The same shape as the request_id migration (b22698920650): nullable with no
default, so Postgres only changes the catalog and existing rows read as NULL
(they are delivered as new root spans). The CHECK constraints scan the table
once to validate, and NULL passes them.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "25192fc67fe2"
down_revision: str | Sequence[str] | None = "ea3621f7afc9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("outbox_events", sa.Column("traceparent", sa.Text(), nullable=True))
    op.add_column("outbox_events", sa.Column("tracestate", sa.Text(), nullable=True))
    op.create_check_constraint(
        "ck_outbox_events_traceparent_length",
        "outbox_events",
        "length(traceparent) <= 128",
    )
    op.create_check_constraint(
        "ck_outbox_events_tracestate_length",
        "outbox_events",
        "length(tracestate) <= 512",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(
        "ck_outbox_events_tracestate_length", "outbox_events", type_="check"
    )
    op.drop_constraint(
        "ck_outbox_events_traceparent_length", "outbox_events", type_="check"
    )
    op.drop_column("outbox_events", "tracestate")
    op.drop_column("outbox_events", "traceparent")
