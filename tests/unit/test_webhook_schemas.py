"""Webhook endpoint validation and model/schema agreement, without a database."""

from typing import get_args

import pytest
from pydantic import ValidationError

from authz.models import MAX_IN_FLIGHT_LIMIT, WEBHOOK_DELIVERY_STATUSES
from authz.schemas import MAX_IN_FLIGHT, DeliveryStatus, WebhookEndpointCreate


def test_model_and_schema_agree() -> None:
    # The CHECK constraints are written from the models' constants; the API
    # validates with the schemas'. They must agree.
    assert set(get_args(DeliveryStatus)) == set(WEBHOOK_DELIVERY_STATUSES)
    assert MAX_IN_FLIGHT == MAX_IN_FLIGHT_LIMIT


@pytest.mark.parametrize(
    "url", ["https://example.com/hooks", "http://127.0.0.1:9000/events"]
)
def test_http_and_https_urls_are_accepted(url: str) -> None:
    endpoint = WebhookEndpointCreate.model_validate({"url": url})
    assert str(endpoint.url) == url
    assert endpoint.max_in_flight == 4


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com/hooks",
        "file:///etc/passwd",
        "not a url",
        "https://user:pass@example.com/hooks",
        "https://token@example.com/hooks",
        "https://example.com/" + "a" * 2_048,
    ],
)
def test_bad_urls_are_refused(url: str) -> None:
    with pytest.raises(ValidationError):
        WebhookEndpointCreate.model_validate({"url": url})


@pytest.mark.parametrize("value", [0, -1, 101, 2.0, "4", True])
def test_max_in_flight_must_be_an_int_from_1_to_100(value: object) -> None:
    with pytest.raises(ValidationError):
        WebhookEndpointCreate.model_validate(
            {"url": "https://example.com", "max_in_flight": value}
        )


def test_unknown_fields_are_refused() -> None:
    """A client can't choose its own secret."""
    with pytest.raises(ValidationError):
        WebhookEndpointCreate.model_validate(
            {"url": "https://example.com", "secret": "whsec_mine"}
        )
