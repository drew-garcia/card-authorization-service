"""Record a single audited resolution for each flagged authorization or advice."""

import sqlalchemy as sa
from alembic import op

revision = "d5e41c9b7a02"
down_revision = "c89f0a7e31d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "review_resolutions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("source_type", sa.Text(), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("reviewer_id", sa.Text(), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "source_type IN ('authorization', 'advice')", name="ck_review_source_type"
        ),
        sa.CheckConstraint(
            "outcome IN ('confirmed', 'dismissed', 'escalated')",
            name="ck_review_outcome",
        ),
        sa.UniqueConstraint(
            "source_type", "source_id", name="uq_review_resolution_source"
        ),
    )
    op.execute("""
        CREATE FUNCTION review_resolution_immutable() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'review resolutions are immutable';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_review_resolution_immutable
        BEFORE UPDATE OR DELETE ON review_resolutions
        FOR EACH ROW EXECUTE FUNCTION review_resolution_immutable()
    """)


def downgrade() -> None:
    op.execute("DROP FUNCTION review_resolution_immutable() CASCADE")
    op.drop_table("review_resolutions")
