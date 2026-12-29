"""Request IDs through the API: echoed, logged on every line, stored on events.

These use the real JSON logging setup (the json_logs fixture) and real
Postgres, so they check what an operator would actually see: one request ID
links the request line, the decision line and the outbox event.
"""

from collections.abc import Callable, Iterator
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from simulator.client import api_headers
from sqlalchemy import Engine, text
from sqlmodel import Session

from authz.db import get_session
from authz.logging import MAX_REQUEST_ID_LENGTH
from authz.main import app

MakeCard = Callable[[int], str]
JsonLogs = Callable[[], list[dict[str, Any]]]

BALANCE_CENTS = 10_000
AMOUNT_CENTS = 2_500


def auth_body(card_id: str, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "network_request_id": "net-1",
        "card_id": card_id,
        "amount_cents": AMOUNT_CENTS,
        "currency": "USD",
        "merchant_name": "Corner Coffee",
        "merchant_category_code": "5814",
    }
    body.update(overrides)
    return body


def event_request_ids(engine: Engine) -> dict[str, list[str | None]]:
    """event_type -> request_ids of its outbox events, oldest first."""
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT event_type, request_id FROM outbox_events ORDER BY created_at")
        ).all()
    out: dict[str, list[str | None]] = {}
    for event_type, request_id in rows:
        out.setdefault(event_type, []).append(request_id)
    return out


def lines_for(logs: JsonLogs, request_id: str) -> list[dict[str, Any]]:
    return [line for line in logs() if line["request_id"] == request_id]


# --- The header ---------------------------------------------------------------


def test_a_supplied_request_id_is_echoed_logged_and_stored(
    client: TestClient, make_card: MakeCard, engine: Engine, json_logs: JsonLogs
) -> None:
    card_id = make_card(BALANCE_CENTS)
    response = client.post(
        "/authorizations",
        json=auth_body(card_id),
        headers={"X-Request-ID": "trace-1"},
    )
    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == "trace-1"
    authorization_id = response.json()["authorization_id"]

    # Following one ID through the logs: the decision, then the request.
    lines = lines_for(json_logs, "trace-1")
    assert [line["msg"] for line in lines] == [
        "authorization decided",
        "request completed",
    ]
    decided, completed = lines
    assert decided["authorization_id"] == authorization_id
    assert decided["network_request_id"] == "net-1"
    assert decided["card_id"] == card_id
    assert decided["amount_cents"] == AMOUNT_CENTS
    assert decided["decision"] == "approved"
    assert decided["decline_reason"] is None
    assert completed["method"] == "POST"
    assert completed["path"] == "/authorizations"
    assert completed["status"] == 200
    assert completed["duration_ms"] >= 0

    # ...and into the event.
    assert event_request_ids(engine) == {"authorization.approved": ["trace-1"]}


def test_without_a_header_a_fresh_id_is_made(
    client: TestClient, make_card: MakeCard, engine: Engine
) -> None:
    response = client.post("/authorizations", json=auth_body(make_card(BALANCE_CENTS)))
    request_id = response.headers["X-Request-ID"]
    assert UUID(hex=request_id).hex == request_id
    assert event_request_ids(engine) == {"authorization.approved": [request_id]}


@pytest.mark.parametrize(
    "unsafe",
    ["x" * (MAX_REQUEST_ID_LENGTH + 1), "has spaces", 'quote"d', "a;b"],
)
def test_an_unsafe_header_is_replaced_not_trusted(
    client: TestClient, make_card: MakeCard, engine: Engine, unsafe: str
) -> None:
    response = client.post(
        "/authorizations",
        json=auth_body(make_card(BALANCE_CENTS)),
        headers={"X-Request-ID": unsafe},
    )
    request_id = response.headers["X-Request-ID"]
    assert request_id != unsafe
    assert UUID(hex=request_id).hex == request_id
    assert event_request_ids(engine) == {"authorization.approved": [request_id]}


def test_every_request_gets_its_own_id(client: TestClient) -> None:
    a = client.get("/healthz").headers["X-Request-ID"]
    b = client.get("/healthz").headers["X-Request-ID"]
    assert a != b


def test_errors_carry_the_id_too(client: TestClient) -> None:
    """A 422 (FastAPI's validation error) still gets the header."""
    response = client.post(
        "/authorizations", json={}, headers={"X-Request-ID": "bad-body"}
    )
    assert response.status_code == 422
    assert response.headers["X-Request-ID"] == "bad-body"


# --- Decisions, replays and conflicts --------------------------------------


def test_a_decline_is_logged_with_its_reason(
    client: TestClient, make_card: MakeCard, engine: Engine, json_logs: JsonLogs
) -> None:
    card_id = make_card(100)
    client.post(
        "/authorizations",
        json=auth_body(card_id),
        headers={"X-Request-ID": "poor"},
    )
    [decided] = [
        line
        for line in lines_for(json_logs, "poor")
        if line["msg"] == "authorization decided"
    ]
    assert decided["decision"] == "declined"
    assert decided["decline_reason"] == "insufficient_funds"
    assert event_request_ids(engine) == {"authorization.declined": ["poor"]}


def test_a_replay_has_its_own_id_but_the_event_keeps_the_original(
    client: TestClient, make_card: MakeCard, engine: Engine, json_logs: JsonLogs
) -> None:
    """A network retry is a new request, linked by authorization_id.

    The retry writes no event (it is answered from the stored row), so the
    one event keeps the first request's ID.
    """
    card_id = make_card(BALANCE_CENTS)
    first = client.post(
        "/authorizations", json=auth_body(card_id), headers={"X-Request-ID": "try-1"}
    )
    retry = client.post(
        "/authorizations", json=auth_body(card_id), headers={"X-Request-ID": "try-2"}
    )
    assert retry.json() == first.json()

    decided = {
        line["request_id"]: line["authorization_id"]
        for line in json_logs()
        if line["msg"] == "authorization decided"
    }
    authorization_id = first.json()["authorization_id"]
    assert decided == {"try-1": authorization_id, "try-2": authorization_id}
    assert event_request_ids(engine) == {"authorization.approved": ["try-1"]}


def test_an_idempotency_conflict_is_a_warning(
    client: TestClient, make_card: MakeCard, json_logs: JsonLogs
) -> None:
    card_id = make_card(BALANCE_CENTS)
    client.post("/authorizations", json=auth_body(card_id))
    response = client.post(
        "/authorizations",
        json=auth_body(card_id, amount_cents=AMOUNT_CENTS + 1),
        headers={"X-Request-ID": "clash"},
    )
    assert response.status_code == 409

    lines = lines_for(json_logs, "clash")
    assert [(line["msg"], line["level"]) for line in lines] == [
        ("idempotency conflict", "WARNING"),
        ("request completed", "INFO"),
    ]
    assert lines[0]["network_request_id"] == "net-1"
    assert lines[1]["status"] == 409


# --- Captures and reversals -----------------------------------------------


def test_captures_and_reversals_stamp_their_events_and_log(
    client: TestClient, make_card: MakeCard, engine: Engine, json_logs: JsonLogs
) -> None:
    card_id = make_card(BALANCE_CENTS)
    captured_auth = client.post(
        "/authorizations", json=auth_body(card_id, network_request_id="n1")
    ).json()["authorization_id"]
    reversed_auth = client.post(
        "/authorizations", json=auth_body(card_id, network_request_id="n2")
    ).json()["authorization_id"]

    capture = client.post(
        "/captures",
        json={
            "network_capture_id": "cap-1",
            "authorization_id": captured_auth,
            "amount_cents": 1_000,
        },
        headers={"X-Request-ID": "cap-req"},
    )
    reversal = client.post(
        "/reversals",
        json={"network_reversal_id": "rev-1", "authorization_id": reversed_auth},
        headers={"X-Request-ID": "rev-req"},
    )
    assert capture.status_code == reversal.status_code == 200

    events = event_request_ids(engine)
    assert events["authorization.captured"] == ["cap-req"]
    assert events["authorization.reversed"] == ["rev-req"]

    [cap_line] = [
        ln for ln in lines_for(json_logs, "cap-req") if ln["msg"] == "capture recorded"
    ]
    assert cap_line["authorization_id"] == captured_auth
    assert cap_line["amount_cents"] == 1_000
    assert cap_line["released_cents"] == AMOUNT_CENTS - 1_000
    assert cap_line["hold_status"] == "partially_captured"
    [rev_line] = [
        ln for ln in lines_for(json_logs, "rev-req") if ln["msg"] == "reversal recorded"
    ]
    assert rev_line["authorization_id"] == reversed_auth
    assert rev_line["released_cents"] == AMOUNT_CENTS


def test_a_rejected_capture_is_a_warning_with_the_reason(
    client: TestClient, json_logs: JsonLogs
) -> None:
    unknown = "00000000-0000-0000-0000-000000000001"
    response = client.post(
        "/captures",
        json={
            "network_capture_id": "cap-x",
            "authorization_id": unknown,
            "amount_cents": 1,
        },
        headers={"X-Request-ID": "lost"},
    )
    assert response.status_code == 404
    [rejected] = [
        ln for ln in lines_for(json_logs, "lost") if ln["msg"] == "capture rejected"
    ]
    assert rejected["level"] == "WARNING"
    assert rejected["status"] == 404
    assert rejected["reason"] == "authorization not found"
    assert rejected["authorization_id"] == unknown


# --- Health checks and failures --------------------------------------------


def test_health_checks_log_at_debug_only(
    client: TestClient, json_logs: JsonLogs
) -> None:
    """Probes every few seconds shouldn't bury real traffic at INFO."""
    client.get("/healthz", headers={"X-Request-ID": "probe"})
    [line] = lines_for(json_logs, "probe")
    assert line["level"] == "DEBUG"


@pytest.fixture
def broken_client() -> Iterator[TestClient]:
    """A client whose database session can't be opened: every DB route is a 500."""

    def no_database() -> Iterator[Session]:
        raise RuntimeError("database is on fire")
        yield  # unreachable; makes this a generator, like get_session

    app.dependency_overrides[get_session] = no_database
    # raise_server_exceptions=False: get the 500 response, as a real client
    # would, instead of the exception re-raised into the test.
    yield TestClient(app, headers=api_headers(), raise_server_exceptions=False)
    app.dependency_overrides.clear()


def test_an_unhandled_error_is_logged_with_its_traceback_and_id(
    broken_client: TestClient, json_logs: JsonLogs
) -> None:
    response = broken_client.post(
        "/authorizations",
        json=auth_body("00000000-0000-0000-0000-000000000001"),
        headers={"X-Request-ID": "fire"},
    )
    assert response.status_code == 500

    [failed] = [
        ln for ln in lines_for(json_logs, "fire") if ln["msg"] == "request failed"
    ]
    assert failed["level"] == "ERROR"
    assert failed["status"] == 500
    assert failed["api_client_id"] == failed["api_role"] == "admin"
    assert failed["api_access"] == "granted"
    assert "RuntimeError: database is on fire" in failed["exc"]


def test_an_unhandled_error_still_echoes_the_id(broken_client: TestClient) -> None:
    """The 500 for an unhandled error carries X-Request-ID, like every other answer.

    Starlette's ServerErrorMiddleware, which sits outside ours, would send the
    500 itself, without the header; a caller then can't find the failure in
    our logs, which is when it needs the ID most.
    """
    response = broken_client.post(
        "/authorizations",
        json=auth_body("00000000-0000-0000-0000-000000000001"),
        headers={"X-Request-ID": "fire-header"},
    )
    assert response.status_code == 500
    assert response.headers["X-Request-ID"] == "fire-header"
    assert response.text == "Internal Server Error"
