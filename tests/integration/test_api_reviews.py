"""Review queue, resolution and access rules on the real database."""

from collections.abc import Callable
from uuid import uuid4

from fastapi.testclient import TestClient

MakeCard = Callable[[int], str]


def test_flagged_advice_can_be_reviewed_once(
    client: TestClient, make_card: MakeCard
) -> None:
    card = make_card(100)
    advice = client.post(
        "/advices",
        json={
            "advice_id": "review-advice",
            "decision": "approved",
            "reason": "issuer_timeout",
            "authorization": {
                "network_request_id": "review-swipe",
                "card_id": card,
                "amount_cents": 200,
                "currency": "USD",
                "merchant_name": "Cafe",
                "merchant_category_code": "5814",
            },
        },
    )
    assert advice.status_code == 200
    queue = client.get("/reviews").json()
    assert len(queue) == 1
    item = queue[0]
    assert item["review_reason"] == "stand_in_overspend"
    path = f"/reviews/{item['source_type']}/{item['source_id']}"
    assert client.get(path).json() == item
    resolution = client.post(
        path + "/resolve",
        json={
            "outcome": "escalated",
            "note": "Investigate overspend",
        },
    )
    assert resolution.status_code == 201
    assert resolution.json()["reviewer_id"] == "admin"
    assert client.get("/reviews").json() == []
    assert len(client.get("/reviews?status=resolved").json()) == 1
    assert client.get(path + "/history").json() == [resolution.json()]
    assert (
        client.post(
            path + "/resolve",
            json={
                "outcome": "dismissed",
                "note": "Duplicate decision",
            },
        ).status_code
        == 409
    )
    assert client.get(path + "/history").json() == [resolution.json()]


def test_unknown_review_returns_404(client: TestClient) -> None:
    assert client.get(f"/reviews/advice/{uuid4()}").status_code == 404
    assert (
        client.get("/reviews", headers={"Authorization": "Bearer invalid"}).status_code
        == 401
    )


def test_authorization_and_card_investigation(
    client: TestClient, make_card: MakeCard
) -> None:
    card = make_card(1000)
    swipe = client.post(
        "/authorizations",
        json={
            "network_request_id": "investigate",
            "card_id": card,
            "amount_cents": 200,
            "currency": "USD",
            "merchant_name": "Cafe",
            "merchant_category_code": "5814",
        },
    )
    assert swipe.status_code == 200
    authorization_id = swipe.json()["authorization_id"]
    capture = client.post(
        "/captures",
        json={
            "network_capture_id": "investigate-capture",
            "authorization_id": authorization_id,
            "amount_cents": 150,
        },
    )
    assert capture.status_code == 200
    detail = client.get(f"/authorizations/{authorization_id}").json()
    assert detail["holds"][0]["status"] == "partially_captured"
    assert detail["captures"][0]["amount_cents"] == 150
    assert len(client.get(f"/authorizations/{authorization_id}/events").json()) == 2
    assert len(client.get(f"/cards/{card}/authorizations").json()) == 1
    assert len(client.get(f"/cards/{card}/holds").json()) == 1
    assert (
        client.get(f"/cards/{card}/transactions").json()[0]["card_spend_cents"] == -150
    )
    assert client.get(f"/cards/{card}/authorizations?limit=0").status_code == 422
    assert client.get(f"/cards/{uuid4()}/transactions").status_code == 404
