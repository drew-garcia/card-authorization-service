"""Delivery workers as real processes, against a real (fake) customer over HTTP.

The customer verifies every signature (Standard Webhooks) with the
endpoint's secret and refuses bad ones, so every test here also shows that
signatures verify end to end.

The done criterion for signed webhooks: a receiver that fails each event 3
times and then succeeds applies each event once. For the delivery worker:
three workers deliver 10,000 events, each exactly once. "Exactly once" is
checked at the customer, which counts every request it accepts, duplicates
included. The other tests cover how shutdown and crashes change that:

- SIGTERM mid-batch: the batch is finished and committed, then the worker
  exits 0. Nothing is sent twice.
- SIGKILL mid-batch: nothing is lost, but the batch in flight is sent again
  by the next worker. That's the at-least-once edge, and why consumers dedupe
  on webhook-id.
- A flaky customer: failed sends are retried with backoff until every event
  is accepted once, still in order per authorization.

The seeded events point at no real authorization, so check_invariants() is
not run here (its outbox rule would flag them).
"""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import Engine, text
from sqlmodel import Session

from authz.schemas import WebhookEndpointCreated
from authz.services.delivery import Endpoint, OutboxMessage, deliver_batch, fan_out
from authz.services.signing import generate_secret
from authz.services.webhook_secrets import get_webhook_cipher

SeedEvents = Callable[[int, int], list[UUID]]
MakeEndpoint = Callable[..., WebhookEndpointCreated]
# Registers the fake customer as an endpoint: (max_in_flight, secret) -> it.
CustomerEndpoint = Callable[..., WebhookEndpointCreated]
DRAIN_TIMEOUT_SECONDS = 120


@pytest.fixture
def customer(customer_url: str) -> Iterator[httpx.Client]:
    """A client for the customer's control endpoints, reset for each test."""
    with httpx.Client(base_url=customer_url, timeout=10) as client:
        client.post("/reset").raise_for_status()
        yield client


@pytest.fixture
def customer_endpoint(
    engine: Engine, customer_url: str, customer_secret: str, make_endpoint: MakeEndpoint
) -> CustomerEndpoint:
    """Returns a function that registers the fake customer as an endpoint.

    The service generates a random secret; it is swapped for the one the
    customer was started with, so the customer can verify signatures.
    """

    def _register(
        max_in_flight: int = 8, secret: str | None = None
    ) -> WebhookEndpointCreated:
        endpoint = make_endpoint(f"{customer_url}/events", max_in_flight)
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE webhook_endpoints SET secret = :s WHERE id = :id"),
                {
                    "s": get_webhook_cipher().encrypt(
                        secret or customer_secret, endpoint.id, None
                    ),
                    "id": endpoint.id,
                },
            )
        return endpoint

    return _register


class Workers:
    """Starts delivery worker processes and stops them, one log file each."""

    def __init__(self, database_url: str, log_dir: Path) -> None:
        self.env = {
            **os.environ,
            "DATABASE_URL": database_url,
            "DELIVERY_POLL_INTERVAL_SECONDS": "0.05",
        }
        self.log_dir = log_dir
        self.procs: list[subprocess.Popen[bytes]] = []
        # Killed on purpose, so their exit isn't a failure.
        self.killed: set[int] = set()

    def start(self, **env: str) -> subprocess.Popen[bytes]:
        log = (self.log_dir / f"worker-{len(self.procs)}.log").open("w")
        proc = subprocess.Popen(
            [sys.executable, "-m", "authz.workers.delivery"],
            env={**self.env, **env},
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        log.close()  # the child has its own copy of the file descriptor
        self.procs.append(proc)
        return proc

    def log(self, proc: subprocess.Popen[bytes]) -> str:
        return (self.log_dir / f"worker-{self.procs.index(proc)}.log").read_text()

    def stop(self, proc: subprocess.Popen[bytes], timeout: float = 30) -> int:
        """SIGTERM, then wait for the clean exit; fail with its log if it hangs."""
        proc.send_signal(signal.SIGTERM)
        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            pytest.fail(f"worker ignored SIGTERM:\n{self.log(proc)}")

    def crash(self, proc: subprocess.Popen[bytes]) -> None:
        """SIGKILL: no signal handler runs, so the open transaction never commits."""
        self.killed.add(proc.pid)
        proc.kill()
        proc.wait()

    def kill_all(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


@pytest.fixture
def workers(
    test_database_url: str, tmp_path: Path, customer_url: str
) -> Iterator[Workers]:
    w = Workers(test_database_url, tmp_path)
    w.env["WEBHOOK_ALLOWED_URLS"] = json.dumps([f"{customer_url}/events"])
    yield w
    w.kill_all()  # only matters if a test failed before stopping its workers


def _undelivered(engine: Engine) -> int:
    """Events not yet delivered (these tests have one endpoint)."""
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT COUNT(*) FROM outbox_events o WHERE NOT EXISTS"
                " (SELECT 1 FROM webhook_deliveries d"
                "  WHERE d.event_id = o.id AND d.status = 'delivered')"
            )
        ).scalar_one()


def _wait_for(
    condition: Callable[[], bool], timeout: float, what: str, workers: Workers
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        for proc in workers.procs:
            if proc.pid not in workers.killed and proc.poll() is not None:
                pytest.fail(
                    f"a worker exited early ({proc.returncode}):\n{workers.log(proc)}"
                )
        time.sleep(0.05)
    pytest.fail(f"timed out waiting for {what}")


def _stats(customer: httpx.Client) -> dict[str, Any]:
    return customer.get("/stats").raise_for_status().json()


def test_three_workers_deliver_10000_events_each_exactly_once(
    engine: Engine,
    seed_events: SeedEvents,
    customer: httpx.Client,
    workers: Workers,
    customer_endpoint: CustomerEndpoint,
) -> None:
    # Room for all 3 x 8 worker threads to send to this endpoint at once.
    customer_endpoint(max_in_flight=24)
    # 2,000 authorizations with 5 events each, so the ordering rule is
    # exercised too: an authorization's next event waits for the previous one.
    seed_events(10_000, 2_000)
    procs = [workers.start() for _ in range(3)]

    _wait_for(
        lambda: _undelivered(engine) == 0,
        DRAIN_TIMEOUT_SECONDS,
        "the outbox to drain",
        workers,
    )
    for proc in procs:
        assert workers.stop(proc) == 0, workers.log(proc)

    stats = _stats(customer)
    assert stats["duplicates"] == {}
    assert stats["unique"] == 10_000
    assert stats["total"] == 10_000
    assert stats["applied"] == 10_000
    assert stats["bad_signatures"] == 0
    assert stats["out_of_order"] == 0
    assert stats["failures"] == 0
    # All three really took part (SKIP LOCKED let them work side by side).
    assert len(stats["by_worker"]) == 3
    assert all(n > 0 for n in stats["by_worker"].values()), stats["by_worker"]


def test_sigterm_mid_batch_finishes_the_batch_then_exits(
    engine: Engine,
    seed_events: SeedEvents,
    customer: httpx.Client,
    workers: Workers,
    customer_endpoint: CustomerEndpoint,
) -> None:
    customer_endpoint()
    seed_events(120, 120)
    # 40 ms per delivery: one batch of 50 takes about 2 s, so SIGTERM lands mid-batch.
    customer.post("/config", json={"delay_ms": 40}).raise_for_status()
    # One thread, so exactly one batch is in flight when the signal lands.
    proc = workers.start(DELIVERY_CONCURRENCY="1")
    _wait_for(lambda: _stats(customer)["total"] >= 1, 30, "the first delivery", workers)

    assert workers.stop(proc) == 0, workers.log(proc)

    stats = _stats(customer)
    # The whole batch went out, once each, and no second batch was started.
    assert stats["total"] == 50
    assert stats["duplicates"] == {}
    # Everything that was sent was also marked delivered (nothing to resend).
    assert 120 - _undelivered(engine) == 50
    assert "finishing the current batch" in workers.log(proc)


def test_sigkill_mid_batch_loses_nothing_but_resends_that_batch(
    engine: Engine,
    seed_events: SeedEvents,
    customer: httpx.Client,
    workers: Workers,
    customer_endpoint: CustomerEndpoint,
) -> None:
    """A crash after the customer said 2xx but before COMMIT: the batch is
    still pending, so it goes out again. At-least-once, never lost."""
    customer_endpoint()
    seed_events(120, 120)
    customer.post("/config", json={"delay_ms": 40}).raise_for_status()
    crashed = workers.start(DELIVERY_CONCURRENCY="1")
    _wait_for(lambda: _stats(customer)["total"] >= 5, 30, "some deliveries", workers)
    workers.crash(crashed)
    # A request in flight when the worker died still finishes at the customer
    # (after its 40 ms delay), and is counted (the customer reads the body before its delay). The worker never saw its 2xx,
    # so it will be sent again too. Let it land before taking the count.
    time.sleep(0.5)
    sent_before_crash = _stats(customer)["total"]
    assert 5 <= sent_before_crash < 50
    # Postgres dropped the dead connection's transaction (and its slot):
    # nothing was marked delivered.
    assert _undelivered(engine) == 120

    customer.post("/config", json={"delay_ms": 0}).raise_for_status()
    survivor = workers.start(DELIVERY_CONCURRENCY="1")
    _wait_for(lambda: _undelivered(engine) == 0, 60, "the outbox to drain", workers)
    assert workers.stop(survivor) == 0

    stats = _stats(customer)
    assert stats["unique"] == 120  # nothing lost
    # Exactly the events sent before the crash arrived twice, and nothing else.
    assert len(stats["duplicates"]) == sent_before_crash
    assert set(stats["duplicates"].values()) == {2}
    # The receiver deduped on webhook-id: each event was applied once.
    assert stats["applied"] == 120


def test_flaky_customer_gets_every_event_once_in_order(
    engine: Engine,
    seed_events: SeedEvents,
    customer: httpx.Client,
    workers: Workers,
    customer_endpoint: CustomerEndpoint,
) -> None:
    """20% of sends fail with a 500. Each failure backs off (capped at 1 s
    here) and is retried until accepted. The customer counts only accepted
    sends, so each event must be accepted exactly once, and an
    authorization's later event must never overtake a failed earlier one.
    Max attempts is raised so no event dies by bad luck (0.2 ** 8 per event
    would flake about once in a few hundred runs); dying is tested below."""
    customer_endpoint()
    seed_events(500, 100)
    customer.post("/config", json={"fail_rate": 0.2}).raise_for_status()
    procs = [
        workers.start(DELIVERY_MAX_BACKOFF_SECONDS="1", DELIVERY_MAX_ATTEMPTS="50")
        for _ in range(3)
    ]

    _wait_for(
        lambda: _undelivered(engine) == 0,
        DRAIN_TIMEOUT_SECONDS,
        "the outbox to drain",
        workers,
    )
    for proc in procs:
        assert workers.stop(proc) == 0, workers.log(proc)

    stats = _stats(customer)
    assert stats["failures"] > 0
    assert stats["unique"] == stats["total"] == 500
    assert stats["out_of_order"] == 0
    with engine.connect() as conn:
        retried = conn.execute(
            text("SELECT COUNT(*) FROM webhook_deliveries WHERE attempts > 0")
        ).scalar_one()
    assert retried > 0


def test_concurrent_batches_are_disjoint(
    engine: Engine, seed_events: SeedEvents, make_endpoint: MakeEndpoint
) -> None:
    """Four in-process workers (threads with their own connections) drain at
    once; a slow send keeps their batches overlapping in time. Every event is
    sent by exactly one of them. Fan-out happens first: it is serialised, so
    it isn't what this test is about (test_only_one_fan_out_runs_at_a_time)."""
    make_endpoint(max_in_flight=4)
    seed_events(1_000, 1_000)
    with Session(engine) as s:
        assert fan_out(s, limit=1_000) == 1_000
    start = threading.Barrier(4)
    sent: list[list[UUID]] = [[] for _ in range(4)]

    def drain(mine: list[UUID]) -> None:
        def send(_endpoint: Endpoint, message: OutboxMessage) -> int:
            time.sleep(0.0005)
            mine.append(message.id)
            return 204

        start.wait()
        while True:
            with Session(engine) as s:
                if (
                    deliver_batch(s, send, limit=50, max_backoff_seconds=60).claimed
                    == 0
                ):
                    return

    threads = [threading.Thread(target=drain, args=(sent[i],)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "a worker hung"

    everything = [event_id for mine in sent for event_id in mine]
    assert len(everything) == len(set(everything)) == 1_000
    assert sum(1 for mine in sent if mine) > 1  # they really shared the work
    assert _undelivered(engine) == 0


def test_receiver_failing_three_times_then_succeeding_applies_each_event_once(
    engine: Engine,
    seed_events: SeedEvents,
    customer: httpx.Client,
    workers: Workers,
    customer_endpoint: CustomerEndpoint,
) -> None:
    """The done criterion. Every event is refused with a 500 three times,
    then accepted. Each must be retried (with backoff, capped at 1 s here),
    accepted exactly once, applied once, in order per authorization, with
    every signature verifying, and all four attempts recorded."""
    customer_endpoint()
    # Two events per authorization, so ordering under retries is checked too.
    seed_events(200, 100)
    customer.post("/config", json={"fail_first_n": 3}).raise_for_status()
    procs = [workers.start(DELIVERY_MAX_BACKOFF_SECONDS="1") for _ in range(2)]

    _wait_for(
        lambda: _undelivered(engine) == 0,
        DRAIN_TIMEOUT_SECONDS,
        "every event to be delivered",
        workers,
    )
    for proc in procs:
        assert workers.stop(proc) == 0, workers.log(proc)

    stats = _stats(customer)
    assert stats["applied"] == 200
    assert stats["total"] == stats["unique"] == 200  # accepted once each
    assert stats["duplicates"] == {}
    assert stats["failures"] == 600
    assert stats["attempts_per_event"] == {"4": 200}
    assert stats["bad_signatures"] == 0
    assert stats["out_of_order"] == 0

    with engine.connect() as conn:
        deliveries = conn.execute(
            text(
                "SELECT status, attempts, COUNT(*) FROM webhook_deliveries GROUP BY 1, 2"
            )
        ).all()
        attempts = conn.execute(
            text(
                "SELECT attempt_number, succeeded, status_code, COUNT(*)"
                " FROM webhook_delivery_attempts GROUP BY 1, 2, 3 ORDER BY 1"
            )
        ).all()
    assert [tuple(r) for r in deliveries] == [("delivered", 3, 200)]
    assert [tuple(r) for r in attempts] == [
        (1, False, 500, 200),
        (2, False, 500, 200),
        (3, False, 500, 200),
        (4, True, 204, 200),
    ]


def test_wrong_secret_is_refused_by_the_receiver_and_dies(
    engine: Engine,
    seed_events: SeedEvents,
    customer: httpx.Client,
    workers: Workers,
    customer_endpoint: CustomerEndpoint,
) -> None:
    """The negative case: signed with a key the receiver doesn't have, every
    delivery gets a 401, nothing is applied, and after max attempts each is
    marked dead instead of being retried forever."""
    customer_endpoint(secret=generate_secret())
    seed_events(20, 20)
    proc = workers.start(DELIVERY_MAX_BACKOFF_SECONDS="1", DELIVERY_MAX_ATTEMPTS="2")

    def all_dead() -> bool:
        with engine.connect() as conn:
            return (
                conn.execute(
                    text(
                        "SELECT COUNT(*) FROM webhook_deliveries WHERE status = 'dead'"
                    )
                ).scalar_one()
                == 20
            )

    _wait_for(all_dead, 60, "every delivery to die", workers)
    assert workers.stop(proc) == 0, workers.log(proc)

    stats = _stats(customer)
    assert stats["bad_signatures"] == 40  # 20 events x 2 attempts
    assert stats["applied"] == stats["total"] == 0
    with engine.connect() as conn:
        codes = (
            conn.execute(
                text("SELECT DISTINCT status_code FROM webhook_delivery_attempts")
            )
            .scalars()
            .all()
        )
    assert codes == [401]
    assert "is dead for endpoint" in workers.log(proc)
