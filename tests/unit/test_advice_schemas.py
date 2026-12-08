"""Stand-in advice request and response models, checked without a database."""

from typing import Any, get_args

import pytest
from pydantic import ValidationError

from authz.models import ADVICE_OUTCOMES, ADVICE_REVIEW_REASONS
from authz.schemas import (
    AdviceOutcome,
    AdviceRequest,
    AdviceReviewReason,
    AuthorizationRequest,
)
from authz.services.idempotency import request_hash

SWIPE: dict[str, Any] = {
    "network_request_id": "req-1",
    "card_id": "3f2b8c1e-9a4d-4e6f-8b7a-1c2d3e4f5a6b",
    "amount_cents": 4_000,
    "currency": "USD",
    "merchant_name": "Corner Coffee",
    "merchant_category_code": "5814",
}
ADVICE: dict[str, Any] = {
    "advice_id": "adv-1",
    "decision": "approved",
    "reason": "issuer_timeout",
    "authorization": SWIPE,
}


def test_model_and_schema_list_the_same_outcomes_and_reasons() -> None:
    # The CHECK constraints are written from ADVICE_*; the service is
    # type-checked against the Literals. They must agree.
    assert set(get_args(AdviceOutcome)) == set(ADVICE_OUTCOMES)
    assert set(get_args(AdviceReviewReason)) == set(ADVICE_REVIEW_REASONS)


def test_a_valid_advice_parses_and_embeds_the_swipe() -> None:
    advice = AdviceRequest.model_validate(ADVICE)
    assert advice.authorization == AuthorizationRequest.model_validate(SWIPE)


def test_the_embedded_swipe_hashes_like_the_swipe_itself() -> None:
    """What lets a late swipe be answered as a repeat of its advice."""
    advice = AdviceRequest.model_validate(ADVICE)
    assert request_hash(advice.authorization) == request_hash(
        AuthorizationRequest.model_validate(SWIPE)
    )


def test_the_advice_hash_covers_the_decision() -> None:
    declined = AdviceRequest.model_validate({**ADVICE, "decision": "declined"})
    assert request_hash(declined) != request_hash(AdviceRequest.model_validate(ADVICE))


@pytest.mark.parametrize(
    "change",
    [
        {"decision": "maybe"},
        {"reason": "bored"},
        {"advice_id": ""},
        {"advice_id": "x" * 65},
        {"extra": 1},
        {"authorization": {**SWIPE, "amount_cents": 40.0}},
        {"authorization": {**SWIPE, "amount_cents": 0}},
        {"authorization": {**SWIPE, "extra": 1}},
    ],
)
def test_a_malformed_advice_is_rejected(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        AdviceRequest.model_validate({**ADVICE, **change})
