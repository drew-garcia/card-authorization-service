"""The API bounds JSON input before decoding, including chunked requests."""

import asyncio
import os
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from authz.main import app
from authz.settings import get_settings

LIMIT = 64
CARD = b'{"initial_balance_cents":10}'.ljust(LIMIT)
JSON_HEADERS = {"Content-Type": "application/json"}


@pytest.fixture(autouse=True)
def small_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "max_request_body_bytes", LIMIT)


def test_declared_size_rejected_before_read(
    client: TestClient, json_logs: Callable[[], list[dict[str, Any]]]
) -> None:
    consumed = False

    def body() -> Iterator[bytes]:
        nonlocal consumed
        consumed = True
        yield CARD + b" "

    headers = JSON_HEADERS | {"Content-Length": str(LIMIT + 1)}
    response = client.post("/cards", headers=headers, content=body())
    assert response.status_code == 413
    assert not consumed
    assert "Retry-After" not in response.headers
    [line] = [line for line in json_logs() if line["msg"] == "request completed"]
    assert line["status"] == 413
    assert line["request_id"] == response.headers["X-Request-ID"]
    assert line["api_access"] == "granted"
    assert line["api_role"] == "admin"


def test_access_errors_take_precedence(client: TestClient) -> None:
    del client.headers["Authorization"]
    for auth, expected in (
        ({}, 401),
        ({"Authorization": "Bearer invalid"}, 401),
        ({"Authorization": "Bearer " + os.environ["API_READER_KEY"]}, 403),
    ):
        response = client.post(
            "/cards", headers=JSON_HEADERS | auth, content=CARD + b" "
        )
        assert response.status_code == expected


@pytest.mark.parametrize("declared", [None, "1"])
def test_stream_stops_on_first_excess_byte(
    client: TestClient, engine: Engine, declared: str | None
) -> None:
    # ASGITransport delivers each yield separately, unlike TestClient.
    chunks = 0

    async def body() -> AsyncIterator[bytes]:
        nonlocal chunks
        for chunk in (CARD[:32], CARD[32:], b" ", b" "):
            chunks += 1
            yield chunk

    async def send() -> httpx.Response:
        headers = JSON_HEADERS | {"Authorization": client.headers["Authorization"]}
        if declared is not None:
            headers["Content-Length"] = declared
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as transport:
            return await transport.post("/cards", headers=headers, content=body())

    response = asyncio.run(send())
    assert response.status_code == 413
    assert chunks == 3
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM cards")) == 0
    assert client.post("/cards", headers=JSON_HEADERS, content=CARD).status_code == 201


@pytest.mark.parametrize(
    "length, expected", [("-1", 400), ("abc", 400), ("9" * 5000, 413), ("00064", 201)]
)
def test_content_length(client: TestClient, length: str, expected: int) -> None:
    headers = JSON_HEADERS | {"Content-Length": length}
    assert client.post("/cards", headers=headers, content=CARD).status_code == expected


def test_size_precedes_json_validation(client: TestClient) -> None:
    assert (
        client.post(
            "/cards", headers=JSON_HEADERS, content=b"{" * (LIMIT + 1)
        ).status_code
        == 413
    )
    assert client.post("/cards", headers=JSON_HEADERS, content=b"{").status_code == 422
