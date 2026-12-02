"""Outbox event types and payloads, checked without a database."""

from typing import get_args
from uuid import uuid4

import pytest
from pydantic import ValidationError

from authz.models import OUTBOX_AGGREGATE_TYPES, OUTBOX_EVENT_TYPES
from authz.schemas import (
    AggregateType,
    AuthorizationCaptured,
    AuthorizationDecided,
    EventType,
)


def test_model_and_schema_list_the_same_event_types() -> None:
    # The CHECK constraints are written from OUTBOX_*; the services are
    # type-checked against the Literals. They must agree.
    assert set(get_args(EventType)) == set(OUTBOX_EVENT_TYPES)
    assert set(get_args(AggregateType)) == set(OUTBOX_AGGREGATE_TYPES)


def test_payload_dumps_to_json_types_and_keeps_cents_as_int() -> None:
    authorization_id, card_id = uuid4(), uuid4()
    payload = AuthorizationDecided(
        authorization_id=authorization_id,
        network_request_id="req-1",
        card_id=card_id,
        amount_cents=2**40,
        currency="USD",
        merchant_name="Corner Coffee",
        merchant_category_code="0742",
        decision="approved",
        decline_reason=None,
    ).model_dump(mode="json")

    assert payload["schema_version"] == 1
    assert payload["authorization_id"] == str(authorization_id)
    assert payload["card_id"] == str(card_id)
    # An int, not a float: hard rule 1 applies to events too.
    assert payload["amount_cents"] == 2**40
    assert type(payload["amount_cents"]) is int
    # A string, so the MCC's leading zero survives.
    assert payload["merchant_category_code"] == "0742"


def test_payloads_are_frozen() -> None:
    payload = AuthorizationCaptured(
        authorization_id=uuid4(),
        capture_id=uuid4(),
        network_capture_id="cap-1",
        card_id=uuid4(),
        amount_cents=100,
        released_cents=0,
        hold_status="captured",
    )
    with pytest.raises(ValidationError):
        payload.amount_cents = 1  # pyright: ignore[reportAttributeAccessIssue]
