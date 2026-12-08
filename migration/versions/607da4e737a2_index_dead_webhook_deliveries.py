"""index dead webhook deliveries

Revision ID: 607da4e737a2
Revises: 25192fc67fe2
Create Date: 2026-12-08 20:54:23.182210

The delivery worker's /metrics counts dead deliveries on every scrape
(services/backlog.py, design-notes/metrics.md), every 5 s per replica.
Without an index that count reads the whole webhook_deliveries table, which
grows by one row per event per endpoint and is never trimmed. A partial
index holds only the dead rows, so it stays tiny and the count is cheap.
Pending rows already have ix_webhook_deliveries_pending.

CREATE INDEX scans the table once and blocks writes to it meanwhile; fine
at this size. On a large live table it would be CREATE INDEX CONCURRENTLY,
outside a transaction.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "607da4e737a2"
down_revision: str | Sequence[str] | None = "25192fc67fe2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_index(
        "ix_webhook_deliveries_dead",
        "webhook_deliveries",
        ["event_created_at"],
        unique=False,
        postgresql_where=sa.text("status = 'dead'"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        "ix_webhook_deliveries_dead",
        table_name="webhook_deliveries",
        postgresql_where=sa.text("status = 'dead'"),
    )
