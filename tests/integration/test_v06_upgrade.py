"""Exercise a v0.5 delivery queue through the v0.6 upgrade and rollback."""

import os
from collections.abc import Callable
from uuid import UUID, uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from authz.rekey_webhooks import process_endpoints
from authz.services.delivery import deliver_batch, fan_out
from authz.services.signing import generate_secret, verify
from authz.services.webhook_secrets import get_webhook_cipher
from authz.settings import get_settings
from authz.workers.delivery import delivery_client, make_sender

V05 = "f37b5c21e604"


@pytest.mark.parametrize("approved", [True, False])
def test_queued_webhook_survives_upgrade(
    engine: Engine,
    alembic_config: Config,
    client: TestClient,
    seed_events: Callable[[int, int], list[UUID]],
    approved: bool,
) -> None:
    endpoint_id = uuid4()
    url = "https://example.com/hooks" if approved else "https://example.com/other"
    original = generate_secret()
    try:
        command.downgrade(alembic_config, V05)
        with engine.begin() as conn:
            conn.execute(
                text("""
                INSERT INTO webhook_endpoints (id, url, secret, max_in_flight)
                VALUES (:id, :url, :secret, 1)
            """),
                {"id": endpoint_id, "url": url, "secret": original},
            )
        [event_id] = seed_events(1, 1)
        with Session(engine) as session:
            assert fan_out(session, limit=1) == 1
        with engine.connect() as conn:
            delivery_id = conn.execute(
                text("SELECT id FROM webhook_deliveries WHERE status='pending'")
            ).scalar_one()

        command.upgrade(alembic_config, "head")
        assert process_endpoints(engine, get_webhook_cipher()) == 1
        path = f"/events/{event_id}/deliveries"
        del client.headers["Authorization"]
        assert client.get(path).status_code == 401
        client.headers["Authorization"] = "Bearer " + os.environ["API_READER_KEY"]
        [queued] = client.get(path).json()["deliveries"]
        assert queued["id"] == str(delivery_id)
        assert queued["status"] == "pending"

        requests: list[httpx.Request] = []

        def receiver(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(204)

        with (
            delivery_client(1, transport=httpx.MockTransport(receiver)) as http,
            Session(engine) as session,
        ):
            send = make_sender(
                http, "upgrade", allowed_urls=get_settings().webhook_allowed_urls
            )
            result = deliver_batch(session, send, limit=1, max_backoff_seconds=1)
        [after] = client.get(path).json()["deliveries"]
        assert after["id"] == queued["id"]
        [attempt] = after["attempt_history"]
        if approved:
            assert result.delivered == 1
            assert after["status"] == "delivered"
            assert attempt["status_code"] == 204
            [request] = requests
            assert str(request.url) == url
            assert verify(original, dict(request.headers), request.content) == str(
                event_id
            )
        else:
            assert not requests
            assert result.failed == 1
            assert after["status"] == "pending"
            assert attempt["error"] == "DeliveryError: Webhook destination not allowed"

        command.downgrade(alembic_config, V05)
        with engine.connect() as conn:
            assert (
                conn.execute(text("SELECT secret FROM webhook_endpoints")).scalar_one()
                == original
            )
            assert (
                conn.execute(text("SELECT id FROM webhook_deliveries")).scalar_one()
                == delivery_id
            )
    finally:
        command.upgrade(alembic_config, "head")
