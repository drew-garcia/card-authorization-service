"""Load shedding wired into the real app: a shed swipe is a 503 with a request ID, and no write.

The unit tests (tests/unit/test_load_shedding.py) cover the middleware's
rules. These check how it sits in the real app: inside RequestIdMiddleware,
so a shed request is echoed and logged like any other, and in front of the
routes, so a shed swipe never reaches the database. The process is made
"full" by setting the middleware's in-flight count directly, rather than by
racing real requests.
"""

from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from authz.api.load_shedding import SHED_DETAIL, LoadShedMiddleware
from authz.main import app

MakeCard = Callable[[int], str]
JsonLogs = Callable[[], list[dict[str, Any]]]


def _swipe(card_id: str) -> dict[str, Any]:
    return {
        "network_request_id": "net-shed-1",
        "card_id": card_id,
        "amount_cents": 2_500,
        "currency": "USD",
        "merchant_name": "Corner Coffee",
        "merchant_category_code": "5814",
    }


def _load_shedder() -> LoadShedMiddleware:
    """The app's LoadShedMiddleware instance, from its built middleware stack.

    Starlette builds the stack on the first request, each middleware holding
    the next one as `.app`, so this walks down the chain.
    """
    layer: Any = app.middleware_stack
    while layer is not None:
        if isinstance(layer, LoadShedMiddleware):
            return layer
        layer = getattr(layer, "app", None)
    raise AssertionError("LoadShedMiddleware isn't in the app's middleware stack")


@pytest.fixture
def full_process(client: TestClient) -> Iterator[LoadShedMiddleware]:
    """The process with every slot taken, as if max_in_flight requests were running."""
    client.get("/healthz")  # builds the middleware stack and loads the limits
    shedder = _load_shedder()
    # _load_limits has run, so the cap is the configured one.
    cap = shedder._max_in_flight
    assert cap is not None
    saved = shedder.in_flight
    shedder.in_flight = cap
    try:
        yield shedder
    finally:
        shedder.in_flight = saved


def test_a_shed_swipe_is_a_503_with_a_request_id_and_writes_nothing(
    client: TestClient,
    full_process: LoadShedMiddleware,
    make_card: MakeCard,
    engine: Engine,
    json_logs: JsonLogs,
) -> None:
    card_id = make_card(10_000)
    shed_before = full_process.shed_count

    response = client.post(
        "/authorizations", json=_swipe(card_id), headers={"X-Request-ID": "shed-1"}
    )

    assert response.status_code == 503
    assert response.json() == {"detail": SHED_DETAIL}
    assert response.headers["Retry-After"] == "1"
    assert response.headers["X-Request-ID"] == "shed-1"
    assert full_process.shed_count == shed_before + 1
    # Logged once, by the request ID middleware; the route never ran, so
    # there is no "authorization decided" line.
    lines = [line for line in json_logs() if line["request_id"] == "shed-1"]
    assert lines[0]["path"] == "/authorizations"
    assert [(line["msg"], line["status"]) for line in lines] == [
        ("request completed", 503)
    ]
    with engine.connect() as conn:
        authorizations = conn.execute(text("SELECT count(*) FROM authorizations")).one()
        events = conn.execute(text("SELECT count(*) FROM outbox_events")).one()
        balance = conn.execute(
            text("SELECT available_cents FROM cards WHERE id = :id"), {"id": card_id}
        ).one()
    assert authorizations[0] == 0
    assert events[0] == 0
    assert balance[0] == 10_000


def test_probes_still_answer_when_the_process_is_full(
    client: TestClient, full_process: LoadShedMiddleware
) -> None:
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 200


def test_the_same_swipe_is_approved_once_there_is_room(
    client: TestClient, full_process: LoadShedMiddleware, make_card: MakeCard
) -> None:
    """A 503 is safe to retry with the same network_request_id."""
    card_id = make_card(10_000)
    assert client.post("/authorizations", json=_swipe(card_id)).status_code == 503

    full_process.in_flight = 0
    response = client.post("/authorizations", json=_swipe(card_id))

    assert response.status_code == 200
    assert response.json()["decision"] == "approved"


def test_shed_dynamic_path_keeps_submitted_value_private(
    client: TestClient, full_process: LoadShedMiddleware, json_logs: JsonLogs
) -> None:
    response = client.get("/cards/private-value", headers={"X-Request-ID": "shed-url"})
    assert response.status_code == 503
    [line] = [entry for entry in json_logs() if entry["request_id"] == "shed-url"]
    assert line["path"] == "<unmatched>"
    assert "private-value" not in str(line)
