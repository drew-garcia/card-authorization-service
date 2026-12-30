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
    Identity,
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
    # CHECK constraints are a last line of defence. Explicit names make
    # migrations stable. available_cents has no CHECK any more: a stand-in
    # advice records what the network already approved, even past zero
    # (design-notes/stand-in-advices.md). Every other debit is still the
    # conditional UPDATE ... WHERE available_cents >= :amount, and the
    # invariant checker bounds how negative a card may go.
    __table_args__ = (
        CheckConstraint("limit_cents >= 0", name="ck_cards_limit_nonnegative"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    # sa_type=BigInteger: SQLModel maps a plain int to 32-bit INTEGER, which
    # tops out around $21 million in cents. Money columns are BIGINT.
    limit_cents: int = Field(sa_type=BigInteger)
    available_cents: int = Field(sa_type=BigInteger)
    # Bumped atomically with debits that skipped Redis admission.
    velocity_revision: int = Field(
        default=0, sa_column=Column(BigInteger, nullable=False, server_default="0")
    )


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
        CheckConstraint(
            "review_reason IN ('velocity_unchecked')",
            name="ck_authorizations_review_reason",
        ),
        Index(
            "ix_authorizations_card_window",
            "card_id",
            text("coalesce(velocity_at, created_at)"),
            postgresql_where=text("decision = 'approved'"),
        ),
        # The review queue: flagged authorizations, oldest first. Partial, so
        # the index holds only the (rare) flagged rows however many
        # authorizations pile up.
        Index(
            "ix_authorizations_review_created_at",
            "created_at",
            postgresql_where=text("review_reason IS NOT NULL"),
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
    # Set when an approval needs a human (fraud ops) to look at it. Today the
    # only reason is velocity_unchecked: Redis was unreachable, so the swipe
    # was approved on balance alone (design-notes/redis-failure-policy.md).
    # NULL for everything else, including every decline.
    review_reason: str | None = Field(default=None, sa_type=Text)
    # Redis's admission time, independent of the shared transaction timestamp.
    # Older approvals and approvals without Redis fall back to created_at.
    velocity_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    # server_default: Postgres fills this in with now() on insert.
    # timezone=True gives TIMESTAMPTZ, which stores an absolute moment.
    created_at: datetime | None = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), nullable=False, server_default=func.now()
        ),
    )


# Every state a hold can be in. pending is the only one that can still change:
# the others are final. voided: a stand-in advice said the network declined a
# swipe we had approved, so the hold was released (services/advices.py).
# models.py and schemas.py both list them; the unit tests check they match.
HOLD_STATUSES = (
    "pending",
    "captured",
    "partially_captured",
    "reversed",
    "expired",
    "voided",
)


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
            "'reversed', 'expired', 'voided')",
            name="ck_holds_status",
        ),
        # captured_cents must agree with status, so a buggy update can't leave
        # a "captured" hold with nothing captured, or a reversed one that kept
        # money.
        CheckConstraint(
            "(status IN ('pending', 'reversed', 'expired', 'voided')"
            " AND captured_cents = 0)"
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


# Stand-in advices (services/advices.py, design-notes/stand-in-advices.md).
# models.py and schemas.py both list these; the unit tests check they match.
ADVICE_OUTCOMES = (
    "created",
    "matched",
    "approved_override",
    "released_hold",
    "unreconciled",
)
ADVICE_REVIEW_REASONS = (
    "stand_in_overspend",
    "stand_in_override",
    "stand_in_unreconciled",
)


class AdviceRow(SQLModel, table=True):
    """A decision the card network made for us while we were too slow.

    The network "stood in": it approved or declined the swipe itself, then
    told us with an advice. Its decision is binding, so it is recorded even
    when it overspends the card. The authorization row keeps our own
    decision (if we made one); this row is the network's final word, and
    how it was reconciled with ours (outcome).
    """

    __tablename__ = "advices"  # pyright: ignore[reportAssignmentType]
    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ck_advices_amount_positive"),
        CheckConstraint(
            "overspend_cents >= 0", name="ck_advices_overspend_nonnegative"
        ),
        CheckConstraint(
            "decision IN ('approved', 'declined')", name="ck_advices_decision"
        ),
        # Only an approval can overspend.
        CheckConstraint(
            "decision = 'approved' OR overspend_cents = 0",
            name="ck_advices_overspend_needs_approval",
        ),
        CheckConstraint(
            "outcome IN ('created', 'matched', 'approved_override', "
            "'released_hold', 'unreconciled')",
            name="ck_advices_outcome",
        ),
        CheckConstraint(
            "review_reason IN ('stand_in_overspend', 'stand_in_override', "
            "'stand_in_unreconciled')",
            name="ck_advices_review_reason",
        ),
        # The idempotency key (hard rule 4).
        UniqueConstraint("advice_id", name="uq_advices_advice_id"),
        # One advice per swipe: the network decides a swipe once.
        UniqueConstraint("authorization_id", name="uq_advices_authorization_id"),
        Index(
            "ix_advices_override_window",
            "card_id",
            "created_at",
            postgresql_where=text("outcome = 'approved_override'"),
        ),
        # The review queue, like ix_authorizations_review_created_at.
        Index(
            "ix_advices_review_created_at",
            "created_at",
            postgresql_where=text("review_reason IS NOT NULL"),
        ),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    advice_id: str = Field(max_length=64)
    request_hash: str = Field(max_length=64)
    authorization_id: UUID = Field(
        sa_column=Column(
            Uuid,
            ForeignKey("authorizations.id", name="fk_advices_authorization_id"),
            nullable=False,
        )
    )
    network_request_id: str = Field(max_length=64)
    card_id: UUID = Field(
        sa_column=Column(
            Uuid, ForeignKey("cards.id", name="fk_advices_card_id"), nullable=False
        )
    )
    amount_cents: int = Field(sa_type=BigInteger)
    decision: str = Field(sa_type=Text)
    outcome: str = Field(sa_type=Text)
    # How far past zero this advice took the card: the part of the amount
    # the balance didn't cover when it was debited. 0 for everything else.
    overspend_cents: int = Field(default=0, sa_type=BigInteger)
    review_reason: str | None = Field(default=None, sa_type=Text)
    created_at: datetime | None = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), nullable=False, server_default=func.now()
        ),
    )


class ReviewResolutionRow(SQLModel, table=True):
    """Immutable operator decision for one flagged authorization or advice."""

    __tablename__ = "review_resolutions"  # pyright: ignore[reportAssignmentType]
    __table_args__ = (
        CheckConstraint(
            "source_type IN ('authorization', 'advice')", name="ck_review_source_type"
        ),
        CheckConstraint(
            "outcome IN ('confirmed', 'dismissed', 'escalated')",
            name="ck_review_outcome",
        ),
        UniqueConstraint(
            "source_type", "source_id", name="uq_review_resolution_source"
        ),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    source_type: str = Field(sa_type=Text)
    source_id: UUID
    reviewer_id: str = Field(sa_type=Text)
    outcome: str = Field(sa_type=Text)
    note: str = Field(sa_type=Text)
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
    "authorization.advised",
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
            "'authorization.expired', 'authorization.advised')",
            name="ck_outbox_events_event_type",
        ),
        # Same limit as authz.logging.MAX_REQUEST_ID_LENGTH; the middleware
        # never lets a longer one through, this is the database's guard.
        CheckConstraint(
            "length(request_id) <= 128",
            name="ck_outbox_events_request_id_length",
        ),
        # Same limits as authz.tracing.MAX_TRACEPARENT_LENGTH and
        # MAX_TRACESTATE_LENGTH (512 is the W3C cap on tracestate).
        CheckConstraint(
            "length(traceparent) <= 128",
            name="ck_outbox_events_traceparent_length",
        ),
        CheckConstraint(
            "length(tracestate) <= 512",
            name="ck_outbox_events_tracestate_length",
        ),
        # A partial index: only unpublished rows are in it, so the fan-out
        # query stays fast however many published rows pile up.
        Index(
            "ix_outbox_events_unpublished",
            "event_sequence",
            postgresql_where=text("published_at IS NULL"),
        ),
    )

    # Allocated at INSERT, even for two events in the same transaction.
    event_sequence: int | None = Field(
        default=None, sa_column=Column(BigInteger, Identity(), nullable=False)
    )
    # Also the consumers' dedupe key (the webhook-id header): delivery is
    # at-least-once.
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
    # The ID of the API request (or worker batch) that wrote this event, so
    # the delivery worker's logs and the webhook's X-Request-ID header can be
    # matched with the request that caused it. NULL for events written
    # before it existed, or outside any request.
    request_id: str | None = Field(default=None, sa_type=Text, nullable=True)
    # The W3C trace context of the span that wrote this event (the API
    # request's, or the hold expiry batch's), so the delivery worker can put
    # its webhook POST in the same trace (authz/tracing.py). NULL when
    # tracing was off, outside any span, or for events written before it.
    traceparent: str | None = Field(default=None, sa_type=Text, nullable=True)
    tracestate: str | None = Field(default=None, sa_type=Text, nullable=True)
    # NULL until the delivery worker has fanned the event out: copied it into
    # one webhook_deliveries row per endpoint. Retry state lives on those rows.
    published_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


# Webhooks. Every outbox event is delivered to every endpoint: the worker fans
# an event out into one webhook_deliveries row per endpoint, then sends each
# row on its own schedule. One slow or broken endpoint only delays its own rows.
WEBHOOK_DELIVERY_STATUSES = ("pending", "delivered", "dead")
# Upper bound on an endpoint's max_in_flight. Each in-flight delivery holds a
# worker thread and a database connection, so this also caps what one
# customer can take from everyone else.
MAX_IN_FLIGHT_LIMIT = 100


class WebhookEndpointRow(SQLModel, table=True):
    """A customer URL that receives every event, signed with its secret."""

    __tablename__ = "webhook_endpoints"  # pyright: ignore[reportAssignmentType]
    __table_args__ = (
        CheckConstraint(
            f"max_in_flight BETWEEN 1 AND {MAX_IN_FLIGHT_LIMIT}",
            name="ck_webhook_endpoints_max_in_flight",
        ),
        CheckConstraint(
            "(pending_rotation_id IS NULL) = (pending_secret IS NULL)",
            name="ck_webhook_pending_rotation",
        ),
        CheckConstraint(
            "secret LIKE 'enc:v1:%' AND (pending_secret IS NULL OR pending_secret LIKE 'enc:v1:%')",
            name="ck_webhook_secrets_encrypted",
        ),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    url: str = Field(sa_type=Text)
    # Active and pending signing keys are authenticated ciphertext in Postgres.
    secret: str = Field(sa_type=Text, repr=False)
    active_rotation_id: UUID | None = None
    pending_rotation_id: UUID | None = None
    pending_secret: str | None = Field(default=None, sa_type=Text, repr=False)
    # How many deliveries to this endpoint may be in flight at once, across
    # every worker process and thread.
    max_in_flight: int = Field(sa_type=Integer)
    created_at: datetime | None = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), nullable=False, server_default=func.now()
        ),
    )


class WebhookDeliveryRow(SQLModel, table=True):
    """One event on its way to one endpoint, with its retry state.

    pending: due at next_attempt_at (NULL means now). delivered: the endpoint
    answered 2xx. dead: it failed max_attempts times in a row; only a replay
    (POST /events/{id}/replay) sends it again.
    """

    __tablename__ = "webhook_deliveries"  # pyright: ignore[reportAssignmentType]
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'delivered', 'dead')",
            name="ck_webhook_deliveries_status",
        ),
        CheckConstraint(
            "attempts >= 0", name="ck_webhook_deliveries_attempts_nonnegative"
        ),
        # delivered_at is set exactly when the delivery is delivered, and only
        # a pending delivery can be scheduled for later.
        CheckConstraint(
            "(status = 'delivered') = (delivered_at IS NOT NULL)",
            name="ck_webhook_deliveries_delivered_at_matches_status",
        ),
        CheckConstraint(
            "status = 'pending' OR next_attempt_at IS NULL",
            name="ck_webhook_deliveries_next_attempt_only_when_pending",
        ),
        # Fan-out inserts with ON CONFLICT DO NOTHING on this, so an event
        # can never be queued twice for one endpoint.
        UniqueConstraint(
            "event_id", "endpoint_id", name="uq_webhook_deliveries_event_endpoint"
        ),
        # The claim: an endpoint's due rows, oldest event first.
        Index(
            "ix_webhook_deliveries_pending",
            "endpoint_id",
            "event_created_at",
            postgresql_where=text("status = 'pending'"),
        ),
        # The ordering rule: "what is the oldest pending delivery of this
        # authorization to this endpoint?" (see _claim in services/delivery.py).
        # Match the equality predicates and sequence order for LIMIT 1.
        Index(
            "ix_webhook_deliveries_pending_aggregate",
            "aggregate_id",
            "endpoint_id",
            "event_sequence",
            postgresql_where=text("status = 'pending'"),
        ),
        # Dead deliveries, for the metrics scrape's count (services/backlog.py)
        # and for finding what to replay. Partial: dead rows are few, while
        # delivered ones pile up forever, so the index stays tiny and the
        # count never scans the table.
        Index(
            "ix_webhook_deliveries_dead",
            "event_created_at",
            postgresql_where=text("status = 'dead'"),
        ),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    event_id: UUID = Field(
        sa_column=Column(
            Uuid,
            ForeignKey("outbox_events.id", name="fk_webhook_deliveries_event_id"),
            nullable=False,
        )
    )
    endpoint_id: UUID = Field(
        sa_column=Column(
            Uuid,
            ForeignKey(
                "webhook_endpoints.id", name="fk_webhook_deliveries_endpoint_id"
            ),
            nullable=False,
        )
    )
    # Copied from the event, so the ordering rule needs no join.
    aggregate_id: UUID
    event_sequence: int = Field(sa_type=BigInteger)
    event_created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    status: str = Field(default="pending", sa_type=Text)
    # Failed attempts since the delivery was created or last replayed.
    attempts: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, server_default="0")
    )
    next_attempt_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    last_error: str | None = Field(default=None, sa_type=Text, nullable=True)
    delivered_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    created_at: datetime | None = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), nullable=False, server_default=func.now()
        ),
    )


class WebhookDeliveryAttemptRow(SQLModel, table=True):
    """One HTTP request for a delivery, successful or not. Insert-only.

    Written in the same transaction as the delivery's new state, so a worker
    killed mid-batch leaves no attempt rows for that batch (its sends are
    then repeated, and recorded, by the next worker).
    """

    __tablename__ = "webhook_delivery_attempts"  # pyright: ignore[reportAssignmentType]

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    delivery_id: UUID = Field(
        sa_column=Column(
            Uuid,
            ForeignKey(
                "webhook_deliveries.id",
                name="fk_webhook_delivery_attempts_delivery_id",
            ),
            nullable=False,
            index=True,
        )
    )
    # 1 for the first try; starts again at 1 after a replay.
    attempt_number: int = Field(sa_type=Integer)
    succeeded: bool
    # NULL when there was no HTTP response (refused, timed out).
    status_code: int | None = Field(default=None, sa_type=Integer, nullable=True)
    error: str | None = Field(default=None, sa_type=Text, nullable=True)
    duration_ms: int = Field(sa_type=Integer)
    attempted_at: datetime | None = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), nullable=False, server_default=func.now()
        ),
    )
