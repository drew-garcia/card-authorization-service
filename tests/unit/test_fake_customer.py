"""The fake customer counts every delivery, so duplicates and reordering show."""

from collections.abc import Iterator
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from authz.simulator.customer import app


@pytest.fixture
def customer() -> Iterator[TestClient]:
    """Its counters are module-level, so reset before each test."""
    client = TestClient(app)
    client.post("/reset")
    yield client
    client.post("/reset")


def _deliver(
    client: TestClient,
    event_id: str,
    aggregate_id: str,
    created_at: str,
    worker: str = "w1",
) -> int:
    body = {"id": event_id, "aggregate_id": aggregate_id, "created_at": created_at}
    headers = {"X-Event-Id": event_id, "User-Agent": worker}
    return client.post("/events", json=body, headers=headers).status_code


def test_counts_deliveries_and_duplicates(customer: TestClient) -> None:
    a, e1, e2 = str(uuid4()), str(uuid4()), str(uuid4())
    assert _deliver(customer, e1, a, "2026-12-02T12:00:00Z", "w1") == 204
    assert _deliver(customer, e2, a, "2026-12-02T12:00:01Z", "w2") == 204
    assert _deliver(customer, e2, a, "2026-12-02T12:00:01Z", "w2") == 204
    stats = customer.get("/stats").json()
    assert stats["total"] == 3
    assert stats["unique"] == 2
    assert stats["duplicates"] == {e2: 2}
    assert stats["by_worker"] == {"w1": 1, "w2": 2}
    assert stats["out_of_order"] == 0


def test_spots_an_older_event_after_a_newer_one(customer: TestClient) -> None:
    a = str(uuid4())
    _deliver(customer, str(uuid4()), a, "2026-12-02T12:00:05Z")
    _deliver(customer, str(uuid4()), a, "2026-12-02T12:00:01Z")
    # Another authorization's older event isn't out of order.
    _deliver(customer, str(uuid4()), str(uuid4()), "2026-12-02T11:00:00Z")
    assert customer.get("/stats").json()["out_of_order"] == 1


def test_failures_are_counted_apart_from_deliveries(customer: TestClient) -> None:
    customer.post("/config", json={"fail_rate": 1.0})
    assert _deliver(customer, str(uuid4()), str(uuid4()), "2026-12-02T12:00:00Z") == 500
    stats = customer.get("/stats").json()
    assert (stats["total"], stats["failures"]) == (0, 1)


def test_missing_event_id_header_is_rejected(customer: TestClient) -> None:
    body = {
        "id": str(uuid4()),
        "aggregate_id": str(uuid4()),
        "created_at": "2026-12-02T12:00:00Z",
    }
    assert customer.post("/events", json=body).status_code == 422


def test_config_is_validated(customer: TestClient) -> None:
    assert customer.post("/config", json={"fail_rate": 1.5}).status_code == 422
    assert customer.post("/config", json={"delay_ms": -1}).status_code == 422
