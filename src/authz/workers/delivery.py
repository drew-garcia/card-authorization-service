"""The delivery worker: sends outbox events to the customer's webhook.

Run it with `uv run authz-delivery` (or `python -m authz.workers.delivery`),
with DELIVERY_URL set. Run as many copies as you like: each batch is claimed
with FOR UPDATE SKIP LOCKED, so they never send the same event at once. The
claim, retry and ordering rules are in services/delivery.py.

This module only schedules and does HTTP. On SIGTERM or Ctrl-C it finishes
the batch in hand (sends the rest, marks them published, commits) and then
exits, so a deploy or scale-down doesn't cause a pile of redeliveries.
"""

import logging
import os
import signal
import socket
import sys
import threading
from types import FrameType

import httpx
from sqlalchemy import Engine
from sqlmodel import Session

from authz.db import get_engine
from authz.services.delivery import DeliveryError, OutboxMessage, Send, deliver_batch
from authz.settings import Settings, get_settings

logger = logging.getLogger(__name__)


def make_sender(client: httpx.Client, url: str, worker_id: str) -> Send:
    """Return a `send` function that POSTs one event as JSON to `url`.

    Anything but a 2xx is a failure, including a redirect (httpx doesn't
    follow redirects unless asked; a webhook that moved should be
    reconfigured, not chased). Transport errors and timeouts become
    DeliveryError too, so the service records them as a failed attempt.
    """
    user_agent = f"authz-delivery/{worker_id}"

    def send(message: OutboxMessage) -> None:
        body = {
            "id": str(message.id),
            "aggregate_type": message.aggregate_type,
            "aggregate_id": str(message.aggregate_id),
            "event_type": message.event_type,
            "created_at": message.created_at.isoformat(),
            "payload": message.payload,
        }
        headers = {
            # The dedupe key: delivery is at-least-once.
            "X-Event-Id": str(message.id),
            "X-Event-Type": message.event_type,
            "User-Agent": user_agent,
        }
        try:
            response = client.post(url, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise DeliveryError(f"{type(exc).__name__}: {exc}") from exc
        if not response.is_success:
            raise DeliveryError(f"HTTP {response.status_code}")

    return send


def run(engine: Engine, settings: Settings, send: Send, stop: threading.Event) -> int:
    """Deliver batches until `stop` is set; return how many events were sent.

    `stop` is only looked at between batches, never inside one, which is what
    makes shutdown finish the current batch. A full batch means there may be
    more waiting, so the next one starts straight away; otherwise it sleeps
    for the poll interval (stop.wait returns early when stop is set). A
    failed batch also sleeps, so a dead customer isn't hammered. A database
    error is logged and retried: its transaction was rolled back, and any
    events it had sent go out again (at-least-once).
    """
    total = 0
    while not stop.is_set():
        try:
            with Session(engine) as session:
                result = deliver_batch(
                    session,
                    send,
                    limit=settings.delivery_batch_size,
                    max_backoff_seconds=settings.delivery_max_backoff_seconds,
                )
        except Exception:
            logger.exception("delivery batch failed; retrying next interval")
            stop.wait(settings.delivery_poll_interval_seconds)
            continue
        total += result.delivered
        if result.delivered:
            logger.info("delivered %d events", result.delivered)
        if result.failed:
            logger.warning("a delivery failed; it will be retried with backoff")
        if result.failed or result.claimed < settings.delivery_batch_size:
            stop.wait(settings.delivery_poll_interval_seconds)
    return total


def main() -> None:
    """Entry point: run the worker until SIGTERM or SIGINT."""
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    # httpx logs every request at INFO; one line per event is too much.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = get_settings()
    if not settings.delivery_url:
        logger.error("DELIVERY_URL is not set; nowhere to deliver events")
        sys.exit(2)

    stop = threading.Event()

    def _request_stop(signum: int, _frame: FrameType | None) -> None:
        logger.info(
            "received %s, finishing the current batch", signal.Signals(signum).name
        )
        stop.set()

    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)

    worker_id = f"{socket.gethostname()}-{os.getpid()}"
    logger.info(
        "delivery worker %s started: %s, batches of %d",
        worker_id,
        settings.delivery_url,
        settings.delivery_batch_size,
    )
    # One client for the whole run, so connections are kept alive and reused
    # instead of a new TCP connection per event.
    with httpx.Client(timeout=settings.delivery_timeout_seconds) as client:
        send = make_sender(client, settings.delivery_url, worker_id)
        total = run(get_engine(), settings, send, stop)
    logger.info("delivery worker %s stopped after %d events", worker_id, total)


# `python -m authz.workers.delivery` runs the module as __main__.
if __name__ == "__main__":
    main()
