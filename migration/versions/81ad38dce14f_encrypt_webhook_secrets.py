"""Encrypt active and pending webhook signing secrets in one transaction."""

from alembic import context, op
from sqlalchemy import text

from authz.services.webhook_secrets import get_webhook_cipher

revision = "81ad38dce14f"
down_revision = "9bbce12f42a8"
branch_labels = None
depends_on = None


def _rewrite(*, encrypt: bool) -> None:
    if context.is_offline_mode():
        raise RuntimeError("Webhook secret migration requires an online connection")
    connection = op.get_bind()
    connection.execute(text("LOCK TABLE webhook_endpoints IN ACCESS EXCLUSIVE MODE"))
    rows = connection.execute(
        text("""
        SELECT id, secret, active_rotation_id, pending_secret, pending_rotation_id
        FROM webhook_endpoints
    """)
    )
    for row in rows:
        cipher = get_webhook_cipher()
        transform = cipher.encrypt if encrypt else cipher.decrypt
        connection.execute(
            text("""
                UPDATE webhook_endpoints
                SET secret = :active, pending_secret = :pending
                WHERE id = :id
            """),
            {
                "id": row.id,
                "active": transform(row.secret, row.id, row.active_rotation_id),
                "pending": (
                    transform(row.pending_secret, row.id, row.pending_rotation_id)
                    if row.pending_secret is not None
                    else None
                ),
            },
        )


def upgrade() -> None:
    _rewrite(encrypt=True)
    op.create_check_constraint(
        "ck_webhook_secrets_encrypted",
        "webhook_endpoints",
        "secret LIKE 'enc:v1:%' AND (pending_secret IS NULL OR pending_secret LIKE 'enc:v1:%')",
    )


def downgrade() -> None:
    # Restores plaintext for the previous service version. Authentication
    # failure rolls back both the rewrite and removal of the constraint.
    op.drop_constraint("ck_webhook_secrets_encrypted", "webhook_endpoints")
    _rewrite(encrypt=False)
