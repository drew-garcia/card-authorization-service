"""The service's permission matrix, through real requests to the assembled app."""

import json
import os
import secrets
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from authz.main import app
from authz.settings import get_api_credentials

# A valid key reaches body validation (422) or a lookup of a missing UUID (404).
ROUTES = [
    ("POST", "/cards", set(), 422),
    ("GET", "/cards/{card_id}", {"reader"}, 404),
    ("POST", "/authorizations", {"network"}, 422),
    ("POST", "/captures", {"network"}, 422),
    ("POST", "/reversals", {"network"}, 422),
    ("POST", "/advices", {"network"}, 422),
    ("POST", "/webhook-endpoints", {"webhook"}, 422),
    ("POST", "/webhook-endpoints/{endpoint_id}/rotations", {"webhook"}, 404),
    (
        "POST",
        "/webhook-endpoints/{endpoint_id}/rotations/{rotation_id}",
        {"webhook"},
        422,
    ),
    ("GET", "/webhook-endpoints/{endpoint_id}", {"reader", "webhook"}, 404),
    ("GET", "/events/{event_id}/deliveries", {"reader", "webhook"}, 404),
    ("POST", "/events/{event_id}/replay", {"webhook"}, 404),
]


def bearer(role: str) -> dict[str, str]:
    return {"Authorization": "Bearer " + os.environ[f"API_{role.upper()}_KEY"]}


@pytest.mark.parametrize("method,path,roles,allowed", ROUTES)
def test_access_matrix(
    client: TestClient, method: str, path: str, roles: set[str], allowed: int
) -> None:
    del client.headers["Authorization"]
    url = path.format(
        card_id=uuid4(), endpoint_id=uuid4(), event_id=uuid4(), rotation_id=uuid4()
    )
    missing = client.request(method, url)
    assert missing.status_code == 401
    assert missing.headers["WWW-Authenticate"] == "Bearer"
    for role in ("admin", "network", "reader", "webhook"):
        response = client.request(method, url, headers=bearer(role))
        assert response.status_code == (
            allowed if role == "admin" or role in roles else 403
        ), role


def test_all_business_operations_document_bearer_security() -> None:
    paths = app.openapi()["paths"]
    assert {
        (method.upper(), path)
        for path, operations in paths.items()
        for method in operations
        if path not in {"/healthz", "/readyz", "/metrics"}
    } == {(method, path) for method, path, _, _ in ROUTES}
    for method, path, _, _ in ROUTES:
        operation = paths[path][method.lower()]
        assert operation["security"] == [{"HTTPBearer": []}]
        assert {"401", "403"} <= operation["responses"].keys()


def test_probes_and_scrapes_remain_public(client: TestClient) -> None:
    del client.headers["Authorization"]
    for path in ("/healthz", "/readyz", "/metrics"):
        assert client.get(path).status_code == 200


def test_invalid_credentials_are_rejected_without_echoing_keys(
    client: TestClient, json_logs: Callable[[], list[dict[str, Any]]]
) -> None:
    del client.headers["Authorization"]
    key = os.environ["API_ADMIN_KEY"]
    unknown = secrets.token_urlsafe(32)
    for value in (
        "Basic " + key,
        "Bearer",
        "Bearer " + unknown,
        "Bearer " + key + ",other",
    ):
        response = client.post("/cards", headers={"Authorization": value})
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
        assert key not in response.text and unknown not in response.text
    duplicate = [("Authorization", "Bearer " + key)] * 2
    assert client.post("/cards", headers=duplicate).status_code == 401
    assert client.post("/cards", params={"api_key": key}).status_code == 401
    assert key not in str(json_logs()) and unknown not in str(json_logs())


def test_denied_swipe_does_not_debit_or_claim_request_id(
    client: TestClient, make_card: Callable[[int], str]
) -> None:
    card = make_card(100)
    body = {
        "network_request_id": "same-id",
        "card_id": card,
        "amount_cents": 100,
        "currency": "USD",
        "merchant_name": "Cafe",
        "merchant_category_code": "5814",
    }
    assert (
        client.post("/authorizations", headers=bearer("reader"), json=body).status_code
        == 403
    )
    assert (
        client.get(f"/cards/{card}", headers=bearer("reader")).json()["available_cents"]
        == 100
    )
    body["amount_cents"] = 50
    accepted = client.post("/authorizations", headers=bearer("network"), json=body)
    assert accepted.status_code == 200
    assert accepted.json()["decision"] == "approved"
    assert (
        client.get(f"/cards/{card}", headers=bearer("reader")).json()["available_cents"]
        == 50
    )


def test_named_clients_overlap_and_revoke_on_restart(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    json_logs: Callable[[], list[dict[str, Any]]],
) -> None:
    path = tmp_path / "clients.json"
    monkeypatch.setenv("API_CLIENTS_FILE", str(path))
    old, new = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    entries = [
        {"id": "issuer-old", "role": "network", "key": old},
        {"id": "issuer-new", "role": "network", "key": new},
    ]
    path.write_text(json.dumps(entries))

    def check(
        key: str, route: str, status: int, access: str, identity: str | None
    ) -> None:
        response = client.post(
            route,
            headers={
                "Authorization": "Bearer " + key,
                "X-API-Client-ID": "admin",
                "X-API-Role": "admin",
            },
        )
        assert response.status_code == status
        [line] = [
            line
            for line in json_logs()
            if line["msg"] == "request completed"
            and line["request_id"] == response.headers["X-Request-ID"]
        ]
        assert line["api_access"] == access
        assert line.get("api_client_id") == identity
        assert line.get("api_role") == ("network" if identity else None)
        assert key not in response.text

    get_api_credentials.cache_clear()
    try:
        check(old, "/authorizations", 422, "granted", "issuer-old")
        check(new, "/cards", 403, "role_denied", "issuer-new")
        check(
            os.environ["API_NETWORK_KEY"], "/authorizations", 422, "granted", "network"
        )
        path.write_text(json.dumps(entries[1:]))
        check(old, "/authorizations", 422, "granted", "issuer-old")
        get_api_credentials.cache_clear()
        check(old, "/authorizations", 401, "invalid", None)
        check(new, "/authorizations", 422, "granted", "issuer-new")
        assert old not in str(json_logs()) and new not in str(json_logs())
    finally:
        get_api_credentials.cache_clear()
