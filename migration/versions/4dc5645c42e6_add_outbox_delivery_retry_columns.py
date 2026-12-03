"""add outbox delivery retry columns

Revision ID: 4dc5645c42e6
Revises: 47ac9ef83857
Create Date: 2026-12-02 23:02:17.399647

The delivery worker retries failed events with exponential backoff. attempts
counts failed deliveries, next_attempt_at is when an event may be tried again
(NULL means now), and last_error keeps the latest failure for debugging.

attempts has a server default of 0, so existing rows get a valid value and
the ADD COLUMN needs no backfill. Autogenerate doesn't detect CHECK
constraints, so the attempts >= 0 check is written by hand.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4dc5645c42e6"
down_revision: str | Sequence[str] | None = "47ac9ef83857"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "outbox_events",
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "outbox_events",
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("outbox_events", sa.Column("last_error", sa.Text(), nullable=True))
    op.create_check_constraint(
        "ck_outbox_events_attempts_nonnegative", "outbox_events", "attempts >= 0"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(
        "ck_outbox_events_attempts_nonnegative", "outbox_events", type_="check"
    )
    op.drop_column("outbox_events", "last_error")
    op.drop_column("outbox_events", "next_attempt_at")
    op.drop_column("outbox_events", "attempts")
