"""Request validation should identify the problem without returning submitted data."""

import secrets
from collections.abc import Callable
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from authz.main import app


def test_webhook_credentials_never_return_in_validation_errors(
    client: TestClient, json_logs: Callable[[], list[dict[str, Any]]]
) -> None:
    password = secrets.token_urlsafe(32)
    response = client.post(
        "/webhook-endpoints",
        json={"url": f"https://user:{password}@example.com/hooks"},
    )
    assert response.status_code == 422
    assert password not in response.text
    assert password not in str(json_logs())
    [error] = response.json()["detail"]
    assert error["loc"] == ["body", "url"]
    assert error["type"] == "value_error"
    assert error["msg"] == "Webhook URLs must not contain credentials"
    assert set(error) == {"type", "loc", "msg"}
    assert response.headers["X-Request-ID"]


def test_nested_missing_and_unknown_fields_do_not_echo_input(
    client: TestClient,
) -> None:
    key = secrets.token_urlsafe(32)
    value = secrets.token_urlsafe(32)
    response = client.post("/advices", json={"authorization": {key: value}})
    assert response.status_code == 422
    assert key not in response.text and value not in response.text
    errors = response.json()["detail"]
    assert all(set(error) == {"type", "loc", "msg"} for error in errors)
    assert any(
        error["loc"] == ["body", "authorization", "amount_cents"]
        and error["type"] == "missing"
        for error in errors
    )
    assert any(
        error["loc"] == ["body", "authorization"] and error["type"] == "extra_forbidden"
        for error in errors
    )


@pytest.mark.parametrize("source", ["path", "query"])
def test_invalid_uuid_does_not_return_value_or_parser_context(
    client: TestClient, source: str
) -> None:
    value = "!" + secrets.token_urlsafe(32)
    if source == "path":
        response = client.get(f"/cards/{value}")
    else:
        response = client.post(
            f"/events/{uuid4()}/replay", params={"endpoint_id": value}
        )
    assert response.status_code == 422
    assert value not in response.text
    [error] = response.json()["detail"]
    assert error["loc"] == [source, "card_id" if source == "path" else "endpoint_id"]
    assert error["type"] == "uuid_parsing"
    assert error["msg"] == "Invalid UUID"
    assert set(error) == {"type", "loc", "msg"}


def test_malformed_json_keeps_offset_without_context(client: TestClient) -> None:
    response = client.post(
        "/cards", content=b"{", headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 422
    [error] = response.json()["detail"]
    assert error["loc"] == ["body", 1]
    assert error["type"] == "json_invalid"
    assert set(error) == {"type", "loc", "msg"}


@pytest.mark.parametrize("payload", [b"\xff", b"\x00\x80"])
def test_binary_input_returns_422_without_decoding_bytes(
    client: TestClient, payload: bytes
) -> None:
    response = client.post(
        "/cards", content=payload, headers={"Content-Type": "application/octet-stream"}
    )
    assert response.status_code == 422
    [error] = response.json()["detail"]
    assert error["loc"] == ["body"]
    assert set(error) == {"type", "loc", "msg"}


def test_openapi_validation_fields_match_response() -> None:
    spec = app.openapi()
    schemas = spec["components"]["schemas"]
    response = spec["paths"]["/cards"]["post"]["responses"]["422"]
    ref = response["content"]["application/json"]["schema"]["$ref"]
    errors = schemas[ref.split("/")[-1]]["properties"]["detail"]
    item = schemas[errors["items"]["$ref"].split("/")[-1]]
    assert set(item["properties"]) == {"type", "loc", "msg"}
