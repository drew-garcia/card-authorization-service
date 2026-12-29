"""The API should identify a route without exporting submitted URLs."""

import secrets
from collections.abc import Callable
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind


@pytest.mark.parametrize(
    "path, status, template",
    [
        ("/cards/{value}", 200, "/cards/{card_id}"),
        ("/cards/{value}", 422, "/cards/{card_id}"),
        ("/unknown/{value}", 404, "<unmatched>"),
        ("/webhook-endpoints/{value}", 401, "/webhook-endpoints/{endpoint_id}"),
        ("/cards/{value}", 404, "/cards/{card_id}"),
    ],
)
def test_request_url_privacy(
    client: TestClient,
    make_card: Callable[[int], str],
    spans: InMemorySpanExporter,
    json_logs: Callable[[], list[dict[str, Any]]],
    path: str,
    status: int,
    template: str,
) -> None:
    value = str(uuid4()) if status == 404 else secrets.token_urlsafe(32)
    if status == 200:
        value = make_card(100)
    query = secrets.token_urlsafe(32)
    if status == 401:
        del client.headers["Authorization"]
    response = client.get(path.format(value=value), params={"token": query})
    assert response.status_code == status
    [line] = [line for line in json_logs() if line["msg"] == "request completed"]
    [server] = [s for s in spans.get_finished_spans() if s.kind == SpanKind.SERVER]
    assert server.attributes is not None
    assert (
        line["request_id"]
        == server.attributes["authz.request_id"]
        == response.headers["X-Request-ID"]
    )
    assert line["path"] == template
    for submitted in (value, query):
        assert submitted not in str(line)
        assert submitted not in server.to_json()
    if status == 200:
        assert response.json()["id"] == value
    if template != "<unmatched>":
        assert server.attributes["http.route"] == template
