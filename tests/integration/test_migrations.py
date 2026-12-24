"""Checks that the Alembic migrations and the SQLModel models agree."""

from uuid import UUID, uuid4

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import Engine, inspect, text
from sqlmodel import SQLModel

import authz.models  # noqa: F401  # registers the tables on SQLModel.metadata
from authz.services.signing import generate_secret
from authz.services.webhook_secrets import get_webhook_cipher


def test_models_match_migrations(engine: Engine) -> None:
    """The migrated schema has nothing autogenerate would change.

    Fails if a model changed without a new migration (the same check as
    `alembic check`).
    """
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), SQLModel.metadata)
    assert diff == []


def test_downgrade_then_upgrade(engine: Engine, alembic_config: Config) -> None:
    """Every downgrade() runs cleanly, and upgrading again rebuilds the tables."""
    try:
        command.downgrade(alembic_config, "base")
        assert inspect(engine).get_table_names() == ["alembic_version"]
    finally:
        # Always rebuild, so the tests after this one still have a schema.
        command.upgrade(alembic_config, "head")
    assert set(inspect(engine).get_table_names()) >= {"cards", "authorizations"}


def test_upgrade_backfills_holds_for_approved_authorizations(
    engine: Engine, alembic_config: Config
) -> None:
    """Approvals made before holds existed get a pending hold; declines don't."""
    try:
        command.downgrade(alembic_config, "daa7aa521fce")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO cards (id, limit_cents, available_cents)"
                    " VALUES (:card, 1000, 400)"
                ),
                {"card": CARD_ID},
            )
            conn.execute(
                text(
                    "INSERT INTO authorizations (id, network_request_id,"
                    " request_hash, card_id, amount_cents, decision, decline_reason)"
                    " VALUES (:a, 'old-ok', 'h1', :card, 600, 'approved', NULL),"
                    " (:d, 'old-no', 'h2', :card, 900, 'declined',"
                    " 'insufficient_funds')"
                ),
                {"a": APPROVED_ID, "d": DECLINED_ID, "card": CARD_ID},
            )
        command.upgrade(alembic_config, "head")

        with engine.connect() as conn:
            holds = conn.execute(
                text(
                    "SELECT authorization_id, card_id, amount_cents, captured_cents,"
                    " status FROM holds"
                )
            ).all()
        assert [tuple(map(str, h)) for h in holds] == [
            (APPROVED_ID, CARD_ID, "600", "0", "pending")
        ]
    finally:
        # Leave the schema at head and empty for the tests after this one.
        command.upgrade(alembic_config, "head")
        with engine.begin() as conn:
            conn.execute(text("TRUNCATE cards, authorizations, holds CASCADE"))


def test_upgrade_backfills_ledger_transactions_for_captures(
    engine: Engine, alembic_config: Config
) -> None:
    """Captures made before the ledger existed get their two balanced entries."""
    try:
        command.downgrade(alembic_config, "a68e6b177851")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO cards (id, limit_cents, available_cents)"
                    " VALUES (:card, 1000, 600)"
                ),
                {"card": CARD_ID},
            )
            conn.execute(
                text(
                    "INSERT INTO authorizations (id, network_request_id,"
                    " request_hash, card_id, amount_cents, decision)"
                    " VALUES (:a, 'old-ok', 'h1', :card, 600, 'approved')"
                ),
                {"a": APPROVED_ID, "card": CARD_ID},
            )
            conn.execute(
                text(
                    "INSERT INTO holds (id, authorization_id, card_id, amount_cents,"
                    " captured_cents, status)"
                    " VALUES (:h, :a, :card, 600, 400, 'partially_captured')"
                ),
                {"h": HOLD_ID, "a": APPROVED_ID, "card": CARD_ID},
            )
            conn.execute(
                text(
                    "INSERT INTO captures (id, network_capture_id, request_hash,"
                    " hold_id, authorization_id, amount_cents, released_cents)"
                    " VALUES (:c, 'old-cap', 'h2', :h, :a, 400, 200)"
                ),
                {"c": CAPTURE_ID, "h": HOLD_ID, "a": APPROVED_ID},
            )
        command.upgrade(alembic_config, "head")

        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT t.kind, t.capture_id, e.account, e.card_id,"
                    " e.amount_cents FROM ledger_entries e"
                    " JOIN ledger_transactions t ON t.id = e.ledger_transaction_id"
                    " ORDER BY e.amount_cents"
                )
            ).all()
        assert [tuple(map(str, r)) for r in rows] == [
            ("capture", CAPTURE_ID, "card_spend", CARD_ID, "-400"),
            ("capture", CAPTURE_ID, "merchant_settlement", "None", "400"),
        ]
    finally:
        command.upgrade(alembic_config, "head")
        with engine.begin() as conn:
            conn.execute(text("TRUNCATE cards, authorizations, holds CASCADE"))


def test_webhook_migration_keeps_sent_events_sent_and_downgrade_resends(
    engine: Engine, alembic_config: Config
) -> None:
    """Upgrade: events the old worker sent stay published (no resend), unsent
    ones stay in the outbox for fan-out. Downgrade: an event that reached no
    endpoint goes back to unpublished, so the old worker sends it."""
    sent, unsent, undelivered = (
        "66666666-6666-4666-8666-666666666666",
        "77777777-7777-4777-8777-777777777777",
        "88888888-8888-4888-8888-888888888888",
    )
    insert_event = text(
        "INSERT INTO outbox_events (id, aggregate_type, aggregate_id, event_type,"
        " payload, published_at)"
        " VALUES (:id, 'authorization', :id, 'authorization.approved', '{}', :pub)"
    )
    try:
        command.downgrade(alembic_config, "4dc5645c42e6")
        with engine.begin() as conn:
            conn.execute(insert_event, {"id": sent, "pub": "2026-12-01T00:00:00Z"})
            conn.execute(insert_event, {"id": unsent, "pub": None})
            conn.execute(
                text("UPDATE outbox_events SET attempts = 3 WHERE id = :id"),
                {"id": unsent},
            )
        command.upgrade(alembic_config, "head")

        with engine.connect() as conn:
            published = dict(
                conn.execute(
                    text("SELECT id::text, published_at IS NOT NULL FROM outbox_events")
                ).all()
            )
        assert published == {sent: True, unsent: False}
        columns = {c["name"] for c in inspect(engine).get_columns("outbox_events")}
        assert not columns & {"attempts", "next_attempt_at", "last_error"}

        # Fan the unsent event out and fail it; add one that was delivered.
        with engine.begin() as conn:
            conn.execute(insert_event, {"id": undelivered, "pub": None})
            conn.execute(
                text(
                    "INSERT INTO webhook_endpoints (id, url, secret, max_in_flight)"
                    " VALUES (:e, 'https://example.com', :encrypted, 1)"
                ),
                {
                    "e": CARD_ID,
                    "encrypted": get_webhook_cipher().encrypt(
                        generate_secret(), UUID(CARD_ID), None
                    ),
                },
            )
            conn.execute(
                text(
                    "INSERT INTO webhook_deliveries (id, event_id, endpoint_id,"
                    " aggregate_id, event_created_at, event_sequence, status, attempts, delivered_at)"
                    " SELECT gen_random_uuid(), o.id, :e, o.aggregate_id, o.created_at, o.event_sequence,"
                    " CASE WHEN o.id = :ok THEN 'delivered' ELSE 'dead' END, 0,"
                    " CASE WHEN o.id = :ok THEN now() END"
                    " FROM outbox_events o WHERE o.id IN (:ok, :bad)"
                ),
                {"e": CARD_ID, "ok": unsent, "bad": undelivered},
            )
            conn.execute(text("UPDATE outbox_events SET published_at = now()"))
        command.downgrade(alembic_config, "4dc5645c42e6")

        with engine.connect() as conn:
            published = dict(
                conn.execute(
                    text("SELECT id::text, published_at IS NOT NULL FROM outbox_events")
                ).all()
            )
        assert published == {sent: True, unsent: True, undelivered: False}
    finally:
        command.upgrade(alembic_config, "head")
        with engine.begin() as conn:
            conn.execute(text("TRUNCATE outbox_events, webhook_endpoints CASCADE"))


CARD_ID = "11111111-1111-4111-8111-111111111111"
APPROVED_ID = "22222222-2222-4222-8222-222222222222"
DECLINED_ID = "33333333-3333-4333-8333-333333333333"
HOLD_ID = "44444444-4444-4444-8444-444444444444"
CAPTURE_ID = "55555555-5555-4555-8555-555555555555"


def test_legacy_advice_and_queued_deliveries_get_decision_first(
    engine: Engine, alembic_config: Config
) -> None:
    try:
        command.downgrade(alembic_config, "607da4e737a2")
        with engine.begin() as conn:
            conn.execute(
                text("""
                INSERT INTO webhook_endpoints (id, url, secret, max_in_flight)
                VALUES (:endpoint, 'https://example.com', 'whsec_AAAA', 1)
            """),
                {"endpoint": CARD_ID},
            )
            conn.execute(
                text("""
                INSERT INTO outbox_events (id, aggregate_type, aggregate_id,
                                           event_type, payload, published_at)
                VALUES (:later, 'authorization', :card, 'authorization.approved', '{}', now()),
                       (:earlier, 'authorization', :card, 'authorization.advised', '{}', now())
            """),
                {"later": DECLINED_ID, "earlier": APPROVED_ID, "card": CARD_ID},
            )
            conn.execute(
                text("""
                INSERT INTO webhook_deliveries (id, event_id, endpoint_id,
                    aggregate_id, event_created_at, status, attempts)
                SELECT gen_random_uuid(), id, :endpoint, aggregate_id, created_at, 'pending', 0
                FROM outbox_events
            """),
                {"endpoint": CARD_ID},
            )
        command.upgrade(alembic_config, "head")
        with engine.connect() as conn:
            assert conn.execute(
                text("""
                SELECT o.event_type FROM webhook_deliveries d JOIN outbox_events o
                  ON o.id = d.event_id AND o.event_sequence = d.event_sequence
                ORDER BY d.event_sequence
            """)
            ).scalars().all() == ["authorization.approved", "authorization.advised"]
    finally:
        command.upgrade(alembic_config, "head")
        with engine.begin() as conn:
            conn.execute(text("TRUNCATE outbox_events, webhook_endpoints CASCADE"))


def test_rotation_migration_preserves_existing_signing_secret(
    engine: Engine, alembic_config: Config
) -> None:
    secret = generate_secret()
    endpoint_id = uuid4()
    try:
        command.downgrade(alembic_config, "f37b5c21e604")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO webhook_endpoints (id, url, secret, max_in_flight) VALUES (:id, 'https://example.com/hooks', :secret, 1)"
                ),
                {"id": endpoint_id, "secret": secret},
            )
        command.upgrade(alembic_config, "9bbce12f42a8")
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT secret, active_rotation_id, pending_rotation_id, pending_secret FROM webhook_endpoints"
                )
            ).one()
            assert tuple(row) == (secret, None, None, None)
        command.upgrade(alembic_config, "head")
        with engine.connect() as conn:
            encrypted = conn.execute(
                text("SELECT secret FROM webhook_endpoints")
            ).scalar_one()
        assert encrypted != secret
        assert get_webhook_cipher().decrypt(encrypted, endpoint_id, None) == secret
    finally:
        command.upgrade(alembic_config, "head")


def test_storage_migration_preserves_a_rotation_in_progress(
    engine: Engine, alembic_config: Config
) -> None:
    endpoint, active_id, pending_id = uuid4(), uuid4(), uuid4()
    active, pending = generate_secret(), generate_secret()
    query = text("SELECT secret, pending_secret FROM webhook_endpoints")
    try:
        command.downgrade(alembic_config, "9bbce12f42a8")
        with engine.begin() as conn:
            conn.execute(
                text("""
                    INSERT INTO webhook_endpoints
                    (id, url, secret, active_rotation_id, pending_secret, pending_rotation_id, max_in_flight)
                    VALUES (:id, 'https://example.com/hooks', :active, :aid, :pending, :pid, 1)
                """),
                {
                    "id": endpoint,
                    "active": active,
                    "aid": active_id,
                    "pending": pending,
                    "pid": pending_id,
                },
            )
        command.upgrade(alembic_config, "head")
        with engine.connect() as conn:
            first, second = conn.execute(query).one()
        cipher = get_webhook_cipher()
        assert active not in first and pending not in second
        assert cipher.decrypt(first, endpoint, active_id) == active
        assert cipher.decrypt(second, endpoint, pending_id) == pending
        command.downgrade(alembic_config, "9bbce12f42a8")
        with engine.connect() as conn:
            assert tuple(conn.execute(query).one()) == (active, pending)
    finally:
        command.upgrade(alembic_config, "head")
