"""authz.simulator.stack against a real server, fake customer and database.

register_receiver wires the customer in through the real API; the events are
then sent by the real delivery code (in process, one batch at a time), and
wait_for_deliveries must agree with what the customer saw. The failure cases:
a receiver holding the wrong secret, a delivery left pending, a dead one.
"""

import json
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from sqlalchemy import Engine, text
from sqlmodel import Session

from authz.services.delivery import deliver_batch, fan_out
from authz.simulator.stack import StackError, register_receiver, wait_for_deliveries
from authz.workers.delivery import make_sender

SeedEvents = Callable[[int, int], list[UUID]]  # the seed_events fixture


@pytest.fixture(scope="module")
def live_server(
    start_server: Callable[..., AbstractContextManager[tuple[str, Path]]],
    customer_url: str,
) -> Iterator[str]:
    env = {"WEBHOOK_ALLOWED_URLS": json.dumps([f"{customer_url}/events"])}
    with start_server(workers=4, env=env) as (url, _):
        yield url


@pytest.fixture
def client() -> Iterator[httpx.Client]:
    with httpx.Client(timeout=10) as c:
        yield c


def _deliver_everything(
    engine: Engine, client: httpx.Client, customer_url: str
) -> None:
    """Fan out and send until nothing is claimed, as one worker thread would."""
    send = make_sender(
        client, "test", allowed_urls=frozenset({f"{customer_url}/events"})
    )
    for _ in range(100):
        with Session(engine) as s:
            fanned = fan_out(s, limit=500)
        with Session(engine) as s:
            result = deliver_batch(
                s, send, limit=50, max_backoff_seconds=60, max_attempts=1
            )
        if fanned == 0 and result.claimed == 0:
            return
    pytest.fail("deliveries never drained")


def test_every_event_is_delivered_once_and_the_report_passes(
    engine: Engine,
    live_server: str,
    customer_url: str,
    client: httpx.Client,
    seed_events: SeedEvents,
) -> None:
    register_receiver(client, live_server, customer_url)
    seed_events(30, 10)
    _deliver_everything(engine, client, customer_url)

    report = wait_for_deliveries(engine, client, customer_url, timeout=5)

    assert report.ok, report.render()
    assert (report.events, report.delivered, report.endpoints) == (30, 30, 1)
    assert report.receiver["applied"] == 30
    assert report.receiver["bad_signatures"] == 0


def test_register_resets_the_receivers_counts(
    engine: Engine,
    live_server: str,
    customer_url: str,
    client: httpx.Client,
    seed_events: SeedEvents,
) -> None:
    """A second run against the same receiver starts from zero."""
    register_receiver(client, live_server, customer_url)
    seed_events(5, 5)
    _deliver_everything(engine, client, customer_url)
    with engine.begin() as conn:  # what the script's --reset does between runs
        conn.execute(text("TRUNCATE webhook_endpoints, outbox_events CASCADE"))

    register_receiver(client, live_server, customer_url)

    stats = client.get(f"{customer_url}/stats").json()
    assert stats["applied"] == stats["total"] == 0


def test_a_receiver_with_the_wrong_secret_fails_the_report(
    engine: Engine,
    live_server: str,
    customer_url: str,
    client: httpx.Client,
    seed_events: SeedEvents,
) -> None:
    register_receiver(client, live_server, customer_url)
    # As if the receiver restarted and came back with another secret.
    client.post(
        f"{customer_url}/config", json={"secret": "whsec_" + "A" * 43 + "="}
    ).raise_for_status()
    seed_events(3, 3)
    _deliver_everything(
        engine, client, customer_url
    )  # max_attempts=1: each fails once, dies

    report = wait_for_deliveries(engine, client, customer_url, timeout=5)

    assert not report.ok
    assert report.dead == 3
    assert report.receiver["bad_signatures"] == 3
    assert any("bad signatures" in p for p in report.problems)
    assert any("applied 0 events" in p for p in report.problems)


def test_pending_deliveries_time_out_and_fail(
    engine: Engine,
    live_server: str,
    customer_url: str,
    client: httpx.Client,
    seed_events: SeedEvents,
) -> None:
    """Nobody is delivering: the wait gives up and says what was left."""
    register_receiver(client, live_server, customer_url)
    seed_events(2, 2)

    report = wait_for_deliveries(
        engine, client, customer_url, timeout=0.5, poll_interval=0.1
    )

    assert report.timed_out
    assert not report.ok
    assert "timed out with 2 events not fanned out" in report.problems[0]


def test_an_unreachable_receiver_is_a_stack_error(
    live_server: str, client: httpx.Client
) -> None:
    with pytest.raises(StackError):
        register_receiver(client, live_server, "http://127.0.0.1:1")
