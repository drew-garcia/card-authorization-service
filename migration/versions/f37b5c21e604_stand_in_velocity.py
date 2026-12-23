"""Invalidate a card's cached velocity history on stand-in approval."""

from alembic import op

revision = "f37b5c21e604"
down_revision = "a8e73c01d915"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE cards ADD COLUMN velocity_revision bigint NOT NULL DEFAULT 0"
    )
    op.execute("""
        CREATE INDEX ix_advices_override_window ON advices (card_id, created_at)
        WHERE outcome = 'approved_override'
    """)


def downgrade() -> None:
    op.drop_index("ix_advices_override_window", table_name="advices")
    op.drop_column("cards", "velocity_revision")
