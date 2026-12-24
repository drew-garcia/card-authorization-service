"""Stage one replacement signing secret per webhook endpoint."""

from alembic import op

revision = "9bbce12f42a8"
down_revision = "f37b5c21e604"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE webhook_endpoints
        ADD COLUMN active_rotation_id uuid,
        ADD COLUMN pending_rotation_id uuid,
        ADD COLUMN pending_secret text,
        ADD CONSTRAINT ck_webhook_pending_rotation
            CHECK ((pending_rotation_id IS NULL) = (pending_secret IS NULL))
    """)


def downgrade() -> None:
    # Keep the active secret, including any completed replacement.
    op.drop_constraint("ck_webhook_pending_rotation", "webhook_endpoints")
    op.drop_column("webhook_endpoints", "pending_secret")
    op.drop_column("webhook_endpoints", "pending_rotation_id")
    op.drop_column("webhook_endpoints", "active_rotation_id")
