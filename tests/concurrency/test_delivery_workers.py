"""Delivery workers as real processes, against a real (fake) customer over HTTP.

The done criterion for the delivery worker: three workers deliver 10,000
events, each exactly once. "Exactly once" is checked at the customer, which
counts every request it accepts, duplicates included. The other tests cover
how shutdown and crashes change that:

- SIGTERM mid-batch: the batch is finished and committed, then the worker
  exits 0. Nothing is sent twice.
- SIGKILL mid-batch: nothing is lost, but the batch in flight is sent again
  by the next worker. That's the at-least-once edge, and why consumers dedupe
  on X-Event-Id.
- A flaky customer: failed sends are retried with backoff until every event
  is accepted once, still in order per authorization.

The seeded events point at no real authorization, so check_invariants() is
not run here (its outbox rule would flag them).
"""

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

from authz.services.delivery import OutboxMessage, deliver_batch

SeedEvents = Callable[[int, int], list[UUID]]
DRAIN_TIMEOUT_SECONDS = 120


@pytest.fixture
def customer(customer_url: str) -> Iterator[httpx.Client]:
    """A client for the customer's control endpoints, reset for each test."""
    with httpx.Client(base_url=customer_url, timeout=10) as client:
        client.post("/reset").raise_for_status()
        yield client


class Workers:
    """Starts delivery worker processes and stops them, one log file each."""

    def __init__(self, database_url: str, customer_url: str, log_dir: Path) -> None:
        self.env = {
            **os.environ,
            "DATABASE_URL": database_url,
            "DELIVERY_URL": f"{customer_url}/events",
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
    test_database_url: str, customer_url: str, tmp_path: Path
) -> Iterator[Workers]:
    w = Workers(test_database_url, customer_url, tmp_path)
    yield w
    w.kill_all()  # only matters if a test failed before stopping its workers


def _unpublished(engine: Engine) -> int:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT COUNT(*) FROM outbox_events WHERE published_at IS NULL")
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
    engine: Engine, seed_events: SeedEvents, customer: httpx.Client, workers: Workers
) -> None:
    # 2,000 authorizations with 5 events each, so the ordering rule is
    # exercised too: an authorization's next event waits for the previous one.
    seed_events(10_000, 2_000)
    procs = [workers.start() for _ in range(3)]

    _wait_for(
        lambda: _unpublished(engine) == 0,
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
    assert stats["out_of_order"] == 0
    assert stats["failures"] == 0
    # All three really took part (SKIP LOCKED let them work side by side).
    assert len(stats["by_worker"]) == 3
    assert all(n > 0 for n in stats["by_worker"].values()), stats["by_worker"]


def test_sigterm_mid_batch_finishes_the_batch_then_exits(
    engine: Engine, seed_events: SeedEvents, customer: httpx.Client, workers: Workers
) -> None:
    seed_events(120, 120)
    # 40 ms per delivery: one batch of 50 takes about 2 s, so SIGTERM lands mid-batch.
    customer.post("/config", json={"delay_ms": 40}).raise_for_status()
    proc = workers.start()
    _wait_for(lambda: _stats(customer)["total"] >= 1, 30, "the first delivery", workers)

    assert workers.stop(proc) == 0, workers.log(proc)

    stats = _stats(customer)
    # The whole batch went out, once each, and no second batch was started.
    assert stats["total"] == 50
    assert stats["duplicates"] == {}
    # Everything that was sent was also marked published (nothing to resend).
    assert 120 - _unpublished(engine) == 50
    assert "finishing the current batch" in workers.log(proc)


def test_sigkill_mid_batch_loses_nothing_but_resends_that_batch(
    engine: Engine, seed_events: SeedEvents, customer: httpx.Client, workers: Workers
) -> None:
    """A crash after the customer said 2xx but before COMMIT: the batch is
    still unpublished, so it goes out again. At-least-once, never lost."""
    seed_events(120, 120)
    customer.post("/config", json={"delay_ms": 40}).raise_for_status()
    crashed = workers.start()
    _wait_for(lambda: _stats(customer)["total"] >= 5, 30, "some deliveries", workers)
    workers.crash(crashed)
    # A request in flight when the worker died still finishes at the customer
    # (after its 40 ms delay), and is counted. The worker never saw its 2xx,
    # so it will be sent again too. Let it land before taking the count.
    time.sleep(0.5)
    sent_before_crash = _stats(customer)["total"]
    assert 5 <= sent_before_crash < 50
    # Postgres dropped the dead connection's transaction: nothing was published.
    assert _unpublished(engine) == 120

    customer.post("/config", json={"delay_ms": 0}).raise_for_status()
    survivor = workers.start()
    _wait_for(lambda: _unpublished(engine) == 0, 60, "the outbox to drain", workers)
    assert workers.stop(survivor) == 0

    stats = _stats(customer)
    assert stats["unique"] == 120  # nothing lost
    # Exactly the events sent before the crash arrived twice, and nothing else.
    assert len(stats["duplicates"]) == sent_before_crash
    assert set(stats["duplicates"].values()) == {2}


def test_flaky_customer_gets_every_event_once_in_order(
    engine: Engine, seed_events: SeedEvents, customer: httpx.Client, workers: Workers
) -> None:
    """20% of sends fail with a 500. Each failure backs off (capped at 1 s
    here) and is retried until accepted. The customer counts only accepted
    sends, so each event must be accepted exactly once, and an
    authorization's later event must never overtake a failed earlier one."""
    seed_events(500, 100)
    customer.post("/config", json={"fail_rate": 0.2}).raise_for_status()
    procs = [workers.start(DELIVERY_MAX_BACKOFF_SECONDS="1") for _ in range(3)]

    _wait_for(
        lambda: _unpublished(engine) == 0,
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
            text("SELECT COUNT(*) FROM outbox_events WHERE attempts > 0")
        ).scalar_one()
    assert retried > 0


def test_concurrent_batches_are_disjoint(
    engine: Engine, seed_events: SeedEvents
) -> None:
    """Four in-process workers (threads with their own connections) drain the
    outbox at once; a slow send keeps their batches overlapping in time.
    Every event is sent by exactly one of them."""
    seed_events(1_000, 1_000)
    start = threading.Barrier(4)
    sent: list[list[UUID]] = [[] for _ in range(4)]

    def drain(mine: list[UUID]) -> None:
        def send(message: OutboxMessage) -> None:
            time.sleep(0.0005)
            mine.append(message.id)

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
    assert _unpublished(engine) == 0
