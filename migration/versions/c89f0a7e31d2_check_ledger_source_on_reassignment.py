"""Check both ledger transactions when an entry changes transactions."""

from alembic import op

revision = "c89f0a7e31d2"
down_revision = "81ad38dce14f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE OR REPLACE FUNCTION ledger_entries_check_balanced() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            txn uuid;
            total numeric;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                txn := OLD.ledger_transaction_id;
            ELSE
                txn := NEW.ledger_transaction_id;
            END IF;
            SELECT COALESCE(SUM(amount_cents), 0) INTO total
            FROM ledger_entries WHERE ledger_transaction_id = txn;
            IF total <> 0 THEN
                RAISE EXCEPTION 'ledger transaction % is unbalanced: entries sum to %', txn, total
                    USING ERRCODE = 'check_violation';
            END IF;
            IF TG_OP = 'UPDATE' AND OLD.ledger_transaction_id IS DISTINCT FROM NEW.ledger_transaction_id THEN
                txn := OLD.ledger_transaction_id;
                SELECT COALESCE(SUM(amount_cents), 0) INTO total
                FROM ledger_entries WHERE ledger_transaction_id = txn;
                IF total <> 0 THEN
                    RAISE EXCEPTION 'ledger transaction % is unbalanced: entries sum to %', txn, total
                        USING ERRCODE = 'check_violation';
                END IF;
            END IF;
            RETURN NULL;
        END;
        $$
    """)


def downgrade() -> None:
    op.execute("""
        CREATE OR REPLACE FUNCTION ledger_entries_check_balanced() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            txn uuid;
            total bigint;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                txn := OLD.ledger_transaction_id;
            ELSE
                txn := NEW.ledger_transaction_id;
            END IF;
            SELECT COALESCE(SUM(amount_cents), 0) INTO total
            FROM ledger_entries WHERE ledger_transaction_id = txn;
            IF total <> 0 THEN
                RAISE EXCEPTION 'ledger transaction % is unbalanced: entries sum to %', txn, total
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NULL;
        END;
        $$
    """)
