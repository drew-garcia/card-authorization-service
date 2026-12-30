"""Request and response models for the HTTP API."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
    UrlConstraints,
    field_validator,
)

# Largest value a Postgres BIGINT can hold. Amounts above this could never be stored.
BIGINT_MAX = 2**63 - 1


class AuthorizationRequest(BaseModel):
    """A card network asking us to approve or decline a swipe."""

    # extra="forbid": unknown fields are a 422, not silently dropped.
    # str_strip_whitespace: trim strings before the length checks run.
    # frozen: validated requests can't be mutated afterwards.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)

    # Idempotency key from the network (hard rule 4).
    network_request_id: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    card_id: UUID
    # strict=True rejects floats, numeric strings and bools instead of coercing them.
    amount_cents: Annotated[int, Field(gt=0, le=BIGINT_MAX, strict=True)]
    currency: Literal["USD"]
    merchant_name: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    # A string, not an int: real MCCs have leading zeros (e.g. "0742").
    # [0-9] rather than \d, because \d also matches non-ASCII digits like "٤".
    merchant_category_code: Annotated[str, StringConstraints(pattern=r"^[0-9]{4}$")]


class CardCreate(BaseModel):
    """Body for POST /cards: open a card with a starting balance."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # ge=0: a card may start empty, but never negative.
    initial_balance_cents: Annotated[int, Field(ge=0, le=BIGINT_MAX, strict=True)]


class Card(BaseModel):
    """A card as the API returns it."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    available_cents: int


class ReviewItem(BaseModel):
    source_type: Literal["authorization", "advice"]
    source_id: UUID
    authorization_id: UUID
    card_id: UUID
    network_request_id: str
    amount_cents: int
    review_reason: str
    created_at: datetime
    resolution: "ReviewResolution | None" = None


class ReviewResolutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    outcome: Literal["confirmed", "dismissed", "escalated"]
    note: Annotated[str, StringConstraints(min_length=1, max_length=1000)]


class ReviewResolution(BaseModel):
    id: UUID
    source_type: Literal["authorization", "advice"]
    source_id: UUID
    reviewer_id: str
    outcome: Literal["confirmed", "dismissed", "escalated"]
    note: str
    created_at: datetime


# Literal types give a closed set of values: pyright flags typos, and /docs
# lists the allowed strings in the response schema.
Decision = Literal["approved", "declined"]
DeclineReason = Literal[
    "insufficient_funds",
    "card_not_found",
    "velocity_exceeded",
    # Not ours: the network declined it while standing in for us, and the
    # advice reached us before (or instead of) the swipe itself.
    "stand_in_declined",
]
# Why an approval was flagged for review (authorizations.review_reason).
ReviewReason = Literal["velocity_unchecked"]


class AuthorizationResponse(BaseModel):
    """Our answer to an AuthorizationRequest."""

    model_config = ConfigDict(frozen=True)

    authorization_id: UUID
    network_request_id: str
    card_id: UUID
    amount_cents: int
    decision: Decision
    # None when approved; set when declined.
    decline_reason: DeclineReason | None


# A hold's state. Only pending can change; the other four are final.
HoldStatus = Literal[
    "pending", "captured", "partially_captured", "reversed", "expired", "voided"
]


class CaptureRequest(BaseModel):
    """The network settling an approved authorization for all or part of its hold."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)

    # Idempotency key from the network (hard rule 4).
    network_capture_id: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    # The authorization_id we returned when we approved the swipe.
    authorization_id: UUID
    # How much of the hold to keep. The rest goes back to the card.
    amount_cents: Annotated[int, Field(gt=0, le=BIGINT_MAX, strict=True)]


class CaptureResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    capture_id: UUID
    network_capture_id: str
    authorization_id: UUID
    amount_cents: int
    # Hold amount minus amount_cents, added back to the card's available_cents.
    released_cents: int
    hold_status: HoldStatus


class ReversalRequest(BaseModel):
    """The network cancelling an approved authorization, releasing its whole hold."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)

    # Idempotency key from the network (hard rule 4).
    network_reversal_id: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    authorization_id: UUID


class ReversalResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    reversal_id: UUID
    network_reversal_id: str
    authorization_id: UUID
    released_cents: int
    hold_status: HoldStatus


# Outbox events. Each event type lists here and in models.py (OUTBOX_EVENT_TYPES,
# mirrored by a CHECK constraint); the unit tests check the lists match.
AggregateType = Literal["authorization"]
EventType = Literal[
    "authorization.approved",
    "authorization.declined",
    "authorization.captured",
    "authorization.reversed",
    "authorization.expired",
    "authorization.advised",
]

# Event bodies are a contract with consumers: change one by adding a new
# schema_version, not by editing it in place.


class AuthorizationDecided(BaseModel):
    """Payload of the authorization.approved and authorization.declined events."""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal[1] = 1
    authorization_id: UUID
    network_request_id: str
    card_id: UUID
    amount_cents: int
    currency: Literal["USD"]
    merchant_name: str
    merchant_category_code: str
    decision: Decision
    decline_reason: DeclineReason | None
    # Added after schema_version 1 shipped, with a default, so it stays
    # additive: older consumers ignore it. Set on approvals made while the
    # velocity check couldn't run (Redis down), for fraud review.
    review_reason: ReviewReason | None = None


class AuthorizationCaptured(BaseModel):
    """Payload of authorization.captured: the hold was settled for amount_cents."""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal[1] = 1
    authorization_id: UUID
    capture_id: UUID
    network_capture_id: str
    card_id: UUID
    amount_cents: int
    released_cents: int
    hold_status: HoldStatus


class AuthorizationReversed(BaseModel):
    """Payload of authorization.reversed: the whole hold went back to the card."""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal[1] = 1
    authorization_id: UUID
    reversal_id: UUID
    network_reversal_id: str
    card_id: UUID
    released_cents: int


class AuthorizationExpired(BaseModel):
    """Payload of authorization.expired: the hold timed out and was released."""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal[1] = 1
    authorization_id: UUID
    hold_id: UUID
    card_id: UUID
    released_cents: int


# Stand-in advices. AdviceOutcome and AdviceReviewReason mirror ADVICE_OUTCOMES
# and ADVICE_REVIEW_REASONS in models.py; the unit tests check they match.
#
# How an advice was reconciled with what we had (design-notes/stand-in-advices.md):
#   created            we had no record of the swipe; the advice created it
#   matched            we had decided the same way; nothing moved
#   approved_override  we had declined, the network approved: debited now
#   released_hold      we had approved, the network declined: hold voided
#   unreconciled       the network declined, but our hold was already
#                      settled, so nothing could be undone automatically
AdviceOutcome = Literal[
    "created", "matched", "approved_override", "released_hold", "unreconciled"
]
AdviceReviewReason = Literal[
    "stand_in_overspend", "stand_in_override", "stand_in_unreconciled"
]


class AdviceRequest(BaseModel):
    """The card network telling us what it decided while standing in for us.

    authorization is the swipe exactly as the network sent it to us (or
    tried to), so an advice and the swipe it is about hash the same way.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)

    # Idempotency key from the network (hard rule 4).
    advice_id: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    decision: Decision
    # Why the network stood in. Only one reason today: we didn't answer in time.
    reason: Literal["issuer_timeout"]
    authorization: AuthorizationRequest


class AdviceResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    advice_id: str
    authorization_id: UUID
    network_request_id: str
    card_id: UUID
    amount_cents: int
    decision: Decision
    outcome: AdviceOutcome
    # How far past zero this advice took the card's balance.
    overspend_cents: int
    review_reason: AdviceReviewReason | None


class AuthorizationAdvised(BaseModel):
    """Payload of authorization.advised: the network's stand-in decision, recorded."""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal[1] = 1
    authorization_id: UUID
    # Our id for the advice row; advice_id is the network's.
    advice_record_id: UUID
    advice_id: str
    network_request_id: str
    card_id: UUID
    amount_cents: int
    decision: Decision
    outcome: AdviceOutcome
    overspend_cents: int
    review_reason: AdviceReviewReason | None
    # Set when outcome is released_hold: the hold that was voided and the
    # cents given back to the card.
    hold_id: UUID | None
    released_cents: int


# Webhooks. DeliveryStatus mirrors WEBHOOK_DELIVERY_STATUSES in models.py
# (and its CHECK constraint); the unit tests check they match.
DeliveryStatus = Literal["pending", "delivered", "dead"]
# Mirrors MAX_IN_FLIGHT_LIMIT in models.py; the unit tests check they match.
MAX_IN_FLIGHT = 100

# http or https only (HttpUrl), and at most 2,048 characters.
WebhookUrl = Annotated[HttpUrl, UrlConstraints(max_length=2048)]


class WebhookEndpointCreate(BaseModel):
    """Body for POST /webhook-endpoints: where to send every event."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    url: WebhookUrl
    # How many deliveries to this endpoint may be in flight at once.
    max_in_flight: Annotated[int, Field(ge=1, le=MAX_IN_FLIGHT, strict=True)] = 4

    # A classmethod validator: pydantic calls it after parsing the URL.
    @field_validator("url")
    @classmethod
    def _no_credentials(cls, url: HttpUrl) -> HttpUrl:
        """user:password@ in a URL ends up in logs and error messages; the
        signature is how the receiver authenticates us."""
        if url.username or url.password:
            raise ValueError("the URL must not contain credentials")
        return url


class WebhookEndpoint(BaseModel):
    """An endpoint as the API returns it. The secret is never shown again."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    url: str
    max_in_flight: int
    created_at: datetime
    active_rotation_id: UUID | None = None
    pending_rotation_id: UUID | None = None


class WebhookEndpointCreated(WebhookEndpoint):
    """The response to POST /webhook-endpoints: the only time the secret is shown."""

    # whsec_... ; the receiver verifies webhook-signature with it.
    secret: str = Field(repr=False)


class WebhookRotation(BaseModel):
    """The replacement secret is only returned when rotation starts."""

    rotation_id: UUID
    secret: str = Field(repr=False)


class RotationDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["complete", "cancel"]


class WebhookDeliveryAttempt(BaseModel):
    """One HTTP request made for a delivery."""

    model_config = ConfigDict(frozen=True)

    attempt_number: int
    succeeded: bool
    status_code: int | None
    error: str | None
    duration_ms: int
    attempted_at: datetime


class WebhookDelivery(BaseModel):
    """One event's delivery to one endpoint, with every attempt, oldest first."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    endpoint_id: UUID
    status: DeliveryStatus
    attempts: int
    next_attempt_at: datetime | None
    last_error: str | None
    delivered_at: datetime | None
    attempt_history: list[WebhookDeliveryAttempt]


class EventDeliveries(BaseModel):
    """GET /events/{id}/deliveries: where an event has been sent, and how."""

    model_config = ConfigDict(frozen=True)

    event_id: UUID
    # False while the event is still waiting in the outbox to be fanned out.
    fanned_out: bool
    deliveries: list[WebhookDelivery]


class ReplayResponse(BaseModel):
    """POST /events/{id}/replay: which deliveries were queued again."""

    model_config = ConfigDict(frozen=True)

    event_id: UUID
    # Ids of the deliveries moved from delivered or dead back to pending.
    # Ones already pending were left as they were: they're going anyway.
    replayed: list[UUID]
    deliveries: list[WebhookDelivery]
