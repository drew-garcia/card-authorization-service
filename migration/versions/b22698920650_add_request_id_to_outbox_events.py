"""add request_id to outbox events

Revision ID: b22698920650
Revises: 4b67f6c6c447
Create Date: 2026-12-05 00:22:17.713306

Each event records the request ID of the API request (or hold expiry batch)
that wrote it, so the delivery worker can log and send it with the webhook:
one ID follows an authorization from the swipe to its deliveries.

Nullable with no default, so Postgres only changes the catalog: existing rows
aren't rewritten, and they read as NULL. The CHECK constraint does scan the
table once to validate, but every existing row is NULL, which passes.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b22698920650"
down_revision: str | Sequence[str] | None = "4b67f6c6c447"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("outbox_events", sa.Column("request_id", sa.Text(), nullable=True))
    op.create_check_constraint(
        "ck_outbox_events_request_id_length",
        "outbox_events",
        "length(request_id) <= 128",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(
        "ck_outbox_events_request_id_length", "outbox_events", type_="check"
    )
    op.drop_column("outbox_events", "request_id")
