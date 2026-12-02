"""Database tables.

These are SQLModel classes with table=True: each one is both a Pydantic model
and a SQLAlchemy table. They stay separate from the API models in schemas.py,
so the database layout can change without changing the HTTP contract.
"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel


class CardRow(SQLModel, table=True):
    __tablename__ = "cards"  # pyright: ignore[reportAssignmentType]
    # CHECK constraints are a last line of defence: even buggy code can't
    # store a negative balance. Explicit names make migrations stable.
    __table_args__ = (
        CheckConstraint("limit_cents >= 0", name="ck_cards_limit_nonnegative"),
        CheckConstraint("available_cents >= 0", name="ck_cards_available_nonnegative"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    # sa_type=BigInteger: SQLModel maps a plain int to 32-bit INTEGER, which
    # tops out around $21 million in cents. Money columns are BIGINT.
    limit_cents: int = Field(sa_type=BigInteger)
    available_cents: int = Field(sa_type=BigInteger)


class AuthorizationRow(SQLModel, table=True):
    __tablename__ = "authorizations"  # pyright: ignore[reportAssignmentType]
    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ck_authorizations_amount_positive"),
        CheckConstraint(
            "decision IN ('approved', 'declined')", name="ck_authorizations_decision"
        ),
        # The idempotency key (hard rule 4). INSERT ... ON CONFLICT relies on
        # this; it also gives the index used to look a request up by its id.
        UniqueConstraint(
            "network_request_id", name="uq_authorizations_network_request_id"
        ),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    # Unique: see uq_authorizations_network_request_id above.
    network_request_id: str = Field(max_length=64)
    # SHA-256 hex of the validated request body. A repeat with the same id but
    # a different hash is a different request reusing the id: 409.
    request_hash: str = Field(max_length=64)
    # Deliberately no foreign key: declines for unknown cards are recorded too,
    # and their card_id doesn't exist in cards.
    card_id: UUID
    amount_cents: int = Field(sa_type=BigInteger)
    decision: str = Field(sa_type=Text)
    decline_reason: str | None = Field(default=None, sa_type=Text)
    # server_default: Postgres fills this in with now() on insert.
    # timezone=True gives TIMESTAMPTZ, which stores an absolute moment.
    created_at: datetime | None = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), nullable=False, server_default=func.now()
        ),
    )


# Every state a hold can be in. pending is the only one that can still change:
# the other four are final. models.py and schemas.py both list them; the unit
# tests check the two lists match.
HOLD_STATUSES = ("pending", "captured", "partially_captured", "reversed", "expired")


class HoldRow(SQLModel, table=True):
    """Money set aside by an approved authorization, until it is settled.

    The approval has already subtracted amount_cents from the card's
    available_cents. A capture keeps captured_cents of it and gives the rest
    back; a reversal gives all of it back.
    """

    __tablename__ = "holds"  # pyright: ignore[reportAssignmentType]
    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ck_holds_amount_positive"),
        CheckConstraint(
            "status IN ('pending', 'captured', 'partially_captured', "
            "'reversed', 'expired')",
            name="ck_holds_status",
        ),
        # captured_cents must agree with status, so a buggy update can't leave
        # a "captured" hold with nothing captured, or a reversed one that kept
        # money.
        CheckConstraint(
            "(status IN ('pending', 'reversed', 'expired') AND captured_cents = 0)"
            " OR (status = 'captured' AND captured_cents = amount_cents)"
            " OR (status = 'partially_captured'"
            " AND captured_cents > 0 AND captured_cents < amount_cents)",
            name="ck_holds_captured_matches_status",
        ),
        # One hold per authorization. Captures and reversals find the hold by
        # authorization_id, and this gives them the index to do it.
        UniqueConstraint("authorization_id", name="uq_holds_authorization_id"),
        # For the expiry worker's "oldest pending holds" query. Partial (WHERE
        # status = 'pending'): settled holds are never looked at again, so
        # leaving them out keeps the index small however many holds pile up.
        Index(
            "ix_holds_pending_created_at",
            "created_at",
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    # sa_column gives full control of the column, here to add a foreign key.
    authorization_id: UUID = Field(
        sa_column=Column(
            Uuid,
            ForeignKey("authorizations.id", name="fk_holds_authorization_id"),
            nullable=False,
        )
    )
    card_id: UUID = Field(
        sa_column=Column(
            Uuid, ForeignKey("cards.id", name="fk_holds_card_id"), nullable=False
        )
    )
    amount_cents: int = Field(sa_type=BigInteger)
    captured_cents: int = Field(default=0, sa_type=BigInteger)
    status: str = Field(default="pending", sa_type=Text)
    created_at: datetime | None = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), nullable=False, server_default=func.now()
        ),
    )
    # Set to now() by the service on every status change.
    updated_at: datetime | None = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), nullable=False, server_default=func.now()
        ),
    )


class CaptureRow(SQLModel, table=True):
    """A successful capture of a hold. Rejected captures aren't stored."""

    __tablename__ = "captures"  # pyright: ignore[reportAssignmentType]
    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ck_captures_amount_positive"),
        CheckConstraint("released_cents >= 0", name="ck_captures_released_nonnegative"),
        # The idempotency key (hard rule 4).
        UniqueConstraint("network_capture_id", name="uq_captures_network_capture_id"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    network_capture_id: str = Field(max_length=64)
    request_hash: str = Field(max_length=64)
    hold_id: UUID = Field(
        sa_column=Column(
            Uuid, ForeignKey("holds.id", name="fk_captures_hold_id"), nullable=False
        )
    )
    authorization_id: UUID
    amount_cents: int = Field(sa_type=BigInteger)
    # The part of the hold given back to the card: hold amount - amount_cents.
    released_cents: int = Field(sa_type=BigInteger)
    created_at: datetime | None = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), nullable=False, server_default=func.now()
        ),
    )


class ReversalRow(SQLModel, table=True):
    """A successful reversal of a hold. Rejected reversals aren't stored."""

    __tablename__ = "reversals"  # pyright: ignore[reportAssignmentType]
    __table_args__ = (
        CheckConstraint("released_cents > 0", name="ck_reversals_released_positive"),
        # The idempotency key (hard rule 4).
        UniqueConstraint(
            "network_reversal_id", name="uq_reversals_network_reversal_id"
        ),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    network_reversal_id: str = Field(max_length=64)
    request_hash: str = Field(max_length=64)
    hold_id: UUID = Field(
        sa_column=Column(
            Uuid, ForeignKey("holds.id", name="fk_reversals_hold_id"), nullable=False
        )
    )
    authorization_id: UUID
    released_cents: int = Field(sa_type=BigInteger)
    created_at: datetime | None = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), nullable=False, server_default=func.now()
        ),
    )


# The ledger. Every movement of money is one ledger transaction made of signed
# entries that sum to zero (hard rule 5): money leaves one account and arrives
# in another, so it is never created or destroyed. A capture posts
# card_spend -X (the card owes X) and merchant_settlement +X (the merchant is
# owed X). models.py and services/ledger.py both list the accounts and kinds;
# the unit tests check they match the CHECK constraints below.
LEDGER_ACCOUNTS = ("card_spend", "merchant_settlement")
LEDGER_TRANSACTION_KINDS = ("capture",)


class LedgerTransactionRow(SQLModel, table=True):
    """One balanced posting: the header its ledger entries belong to."""

    __tablename__ = "ledger_transactions"  # pyright: ignore[reportAssignmentType]
    __table_args__ = (
        CheckConstraint("kind IN ('capture')", name="ck_ledger_transactions_kind"),
        # A backstop: one capture can never post twice, even if the capture's
        # own idempotency check were broken.
        UniqueConstraint("capture_id", name="uq_ledger_transactions_capture_id"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    kind: str = Field(sa_type=Text)
    capture_id: UUID = Field(
        sa_column=Column(
            Uuid,
            ForeignKey("captures.id", name="fk_ledger_transactions_capture_id"),
            nullable=False,
        )
    )
    created_at: datetime | None = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), nullable=False, server_default=func.now()
        ),
    )


class LedgerEntryRow(SQLModel, table=True):
    """One signed line of a ledger transaction.

    Negative takes money out of the account, positive puts it in. Entries are
    only ever inserted, never updated or deleted: a mistake is corrected by a
    new transaction, so the history stays complete.

    The migration also adds a deferred constraint trigger that checks, at
    commit, that each transaction's entries sum to zero. A CHECK constraint
    can't do that: it only sees one row at a time.
    """

    __tablename__ = "ledger_entries"  # pyright: ignore[reportAssignmentType]
    __table_args__ = (
        CheckConstraint("amount_cents <> 0", name="ck_ledger_entries_amount_nonzero"),
        CheckConstraint(
            "account IN ('card_spend', 'merchant_settlement')",
            name="ck_ledger_entries_account",
        ),
        # card_spend entries belong to a card; merchant_settlement is one
        # shared system account, so it has none. (a = b on two booleans is
        # true when both are true or both are false.)
        CheckConstraint(
            "(account = 'card_spend') = (card_id IS NOT NULL)",
            name="ck_ledger_entries_card_matches_account",
        ),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    ledger_transaction_id: UUID = Field(
        sa_column=Column(
            Uuid,
            ForeignKey(
                "ledger_transactions.id",
                name="fk_ledger_entries_ledger_transaction_id",
            ),
            nullable=False,
            index=True,
        )
    )
    account: str = Field(sa_type=Text)
    card_id: UUID | None = Field(
        default=None,
        sa_column=Column(
            Uuid,
            ForeignKey("cards.id", name="fk_ledger_entries_card_id"),
            nullable=True,
            index=True,
        ),
    )
    # Signed, unlike every other *_cents column.
    amount_cents: int = Field(sa_type=BigInteger)
    created_at: datetime | None = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), nullable=False, server_default=func.now()
        ),
    )


# The transactional outbox. Every event belongs to one authorization (its
# aggregate), so a consumer sees each swipe's lifecycle as one ordered stream:
# approved or declined, then at most one of captured, reversed or expired.
# models.py and schemas.py both list the types; the unit tests check they match
# the CHECK constraints below.
OUTBOX_AGGREGATE_TYPES = ("authorization",)
OUTBOX_EVENT_TYPES = (
    "authorization.approved",
    "authorization.declined",
    "authorization.captured",
    "authorization.reversed",
    "authorization.expired",
)


class OutboxEventRow(SQLModel, table=True):
    """One event to publish, written in the same transaction as its change.

    The transactional outbox: because the event is an ordinary row, it commits
    or rolls back together with the balance change and authorization record.
    The delivery worker (services/delivery.py) sends unpublished rows.
    """

    __tablename__ = "outbox_events"  # pyright: ignore[reportAssignmentType]
    __table_args__ = (
        CheckConstraint(
            "aggregate_type IN ('authorization')",
            name="ck_outbox_events_aggregate_type",
        ),
        CheckConstraint(
            "event_type IN ('authorization.approved', 'authorization.declined', "
            "'authorization.captured', 'authorization.reversed', "
            "'authorization.expired')",
            name="ck_outbox_events_event_type",
        ),
        CheckConstraint("attempts >= 0", name="ck_outbox_events_attempts_nonnegative"),
        # A partial index: only unpublished rows are in it, so the delivery worker's
        # "next batch" query stays fast however many published rows pile up.
        Index(
            "ix_outbox_events_unpublished",
            "created_at",
            postgresql_where=text("published_at IS NULL"),
        ),
    )

    # Also the consumers' dedupe key: delivery will be at-least-once.
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    aggregate_type: str = Field(sa_type=Text)
    # The authorization's id. No foreign key: declines for unknown cards are
    # authorizations too, and events should outlive any future archiving.
    aggregate_id: UUID = Field(index=True)
    event_type: str = Field(sa_type=Text)
    # JSONB: Postgres stores parsed JSON, so it can be queried and indexed.
    # dict[str, Any] would be more precise, but SQLModel needs a concrete type.
    payload: dict[str, object] = Field(sa_column=Column(JSONB, nullable=False))
    created_at: datetime | None = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), nullable=False, server_default=func.now()
        ),
    )
    # NULL until the delivery worker has delivered the event.
    published_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    # Delivery retries (see services/delivery.py). attempts counts failed
    # deliveries; next_attempt_at is when a failed event may be tried again
    # (NULL means "now"), so a broken event backs off instead of being
    # reclaimed in a hot loop. last_error is the latest failure, for humans.
    attempts: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, server_default="0")
    )
    next_attempt_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    last_error: str | None = Field(default=None, sa_type=Text, nullable=True)
