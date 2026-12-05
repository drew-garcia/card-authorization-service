"""add review_reason to authorizations

Revision ID: 4f2e7b079bff
Revises: b22698920650
Create Date: 2026-12-05 17:48:04.707625

An approval made while Redis was unreachable skipped the velocity check, so
it is flagged with review_reason = 'velocity_unchecked' for fraud review
(design-notes/redis-failure-policy.md). The partial index is the review
queue: only flagged rows, oldest first.

Adding a nullable column with no default only changes the catalog in
Postgres (no table rewrite). The CHECK and the index each scan the table
once; fine at this size. On a large live table they would be
ADD CONSTRAINT ... NOT VALID plus VALIDATE, and CREATE INDEX CONCURRENTLY
outside a transaction.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4f2e7b079bff"
down_revision: str | Sequence[str] | None = "b22698920650"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "authorizations", sa.Column("review_reason", sa.Text(), nullable=True)
    )
    # Autogenerate doesn't detect CHECK constraints; written by hand.
    op.create_check_constraint(
        "ck_authorizations_review_reason",
        "authorizations",
        "review_reason IN ('velocity_unchecked')",
    )
    op.create_index(
        "ix_authorizations_review_created_at",
        "authorizations",
        ["created_at"],
        unique=False,
        postgresql_where=sa.text("review_reason IS NOT NULL"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        "ix_authorizations_review_created_at",
        table_name="authorizations",
        postgresql_where=sa.text("review_reason IS NOT NULL"),
    )
    op.drop_constraint(
        "ck_authorizations_review_reason", "authorizations", type_="check"
    )
    op.drop_column("authorizations", "review_reason")
