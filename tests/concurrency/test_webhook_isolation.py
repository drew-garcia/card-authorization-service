"""Per-endpoint concurrency caps and replay, under real concurrency.

In-process worker threads (each with its own database connections, like
the worker's threads) and a fake `send`, so timing and concurrency can be
measured exactly:

- A slow endpoint never has more than max_in_flight sends in flight, across
  all threads, and a fast endpoint finishes long before it: one slow
  customer can't block the others.
- Replays racing the workers: every replay that reset a delivery causes
  exactly one more send. None is lost, none doubles.

The seeded events point at no real authorization, so check_invariants() is
not run here (its outbox rule would flag them).
"""

import random
import threading
import time
from collections import Counter
from collections.abc import Callable
from typing import Any
from uuid import UUID

from sqlalchemy import Engine, text
from sqlmodel import Session

from authz.schemas import WebhookEndpointCreated
from authz.services.delivery import Endpoint, OutboxMessage
from authz.services.webhooks import replay
from authz.settings import Settings
from authz.workers.delivery import run

SeedEvents = Callable[[int, int], list[UUID]]
MakeEndpoint = Callable[..., WebhookEndpointCreated]
THREADS = 8


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "database_url": "unused",
        "redis_url": "unused",
        "delivery_batch_size": 10,
        "delivery_poll_interval_seconds": 0.01,
        "delivery_max_backoff_seconds": 1,
        **overrides,
    }
    return Settings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]


def _start(
    engine: Engine,
    send: Callable[[Endpoint, OutboxMessage], int],
    stop: threading.Event,
    settings: Settings | None = None,
) -> list[threading.Thread]:
    threads = [
        threading.Thread(target=run, args=(engine, settings or _settings(), send, stop))
        for _ in range(THREADS)
    ]
    for t in threads:
        t.start()
    return threads


def _wait(condition: Callable[[], bool], timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def _delivered(engine: Engine, endpoint_id: UUID) -> int:
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT COUNT(*) FROM webhook_deliveries"
                " WHERE endpoint_id = :e AND status = 'delivered'"
            ),
            {"e": endpoint_id},
        ).scalar_one()


def test_slow_endpoint_is_capped_and_does_not_hold_up_a_fast_one(
    engine: Engine, seed_events: SeedEvents, make_endpoint: MakeEndpoint
) -> None:
    slow = make_endpoint(max_in_flight=2)
    fast = make_endpoint(max_in_flight=8)
    seed_events(200, 200)

    lock = threading.Lock()
    in_flight: Counter[UUID] = Counter()
    peak: Counter[UUID] = Counter()

    def send(endpoint: Endpoint, _message: OutboxMessage) -> int:
        with lock:
            in_flight[endpoint.id] += 1
            peak[endpoint.id] = max(peak[endpoint.id], in_flight[endpoint.id])
        try:
            if endpoint.id == slow.id:
                time.sleep(0.05)  # a slow customer: 50 ms per request
        finally:
            with lock:
                in_flight[endpoint.id] -= 1
        return 204

    stop = threading.Event()
    threads = _start(engine, send, stop)
    try:
        started = time.monotonic()
        _wait(lambda: _delivered(engine, fast.id) == 200, 30, "the fast endpoint")
        fast_done = time.monotonic() - started
        slow_when_fast_done = _delivered(engine, slow.id)
        # 200 x 50 ms over 2 slots is about 5 s.
        _wait(lambda: _delivered(engine, slow.id) == 200, 60, "the slow endpoint")
        slow_done = time.monotonic() - started
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=30)
    assert not any(t.is_alive() for t in threads), "a worker thread hung"

    # Never more than max_in_flight at once, across all 8 threads, and the
    # cap was actually reached (the slow endpoint had work for every slot).
    assert peak[slow.id] == 2, peak
    assert peak[fast.id] <= 8
    # The fast endpoint finished while the slow one was still far behind.
    assert slow_when_fast_done < 100, (slow_when_fast_done, fast_done, slow_done)
    assert fast_done < slow_done / 2, (fast_done, slow_done)


def test_replays_racing_workers_each_cause_exactly_one_send(
    engine: Engine, seed_events: SeedEvents, make_endpoint: MakeEndpoint
) -> None:
    """Every delivery starts dead. Four threads replay every event, in random
    order, while eight worker threads deliver. A replay that reset a
    delivery (listed it in `replayed`) must cause exactly one send; a replay
    of a delivery still pending is a no-op. So, per event, sends equal
    resets: none lost to a race, none sent twice."""
    endpoint = make_endpoint(max_in_flight=8)
    ids = seed_events(50, 50)
    with engine.begin() as conn:
        conn.execute(text("UPDATE outbox_events SET published_at = now()"))
        conn.execute(
            text(
                "INSERT INTO webhook_deliveries (id, event_id, endpoint_id,"
                " aggregate_id, event_created_at, event_sequence, status, attempts)"
                " SELECT gen_random_uuid(), id, :e, aggregate_id, created_at, event_sequence, 'dead', 8"
                " FROM outbox_events"
            ),
            {"e": endpoint.id},
        )

    lock = threading.Lock()
    sends: Counter[UUID] = Counter()
    resets: Counter[UUID] = Counter()

    def send(_endpoint: Endpoint, message: OutboxMessage) -> int:
        time.sleep(0.001)
        with lock:
            sends[message.id] += 1
        return 204

    def replayer(seed: int) -> None:
        order = ids[:]
        random.Random(seed).shuffle(order)
        for event_id in order:
            with Session(engine) as s:
                result = replay(s, event_id)
            if result.replayed:
                with lock:
                    resets[event_id] += len(result.replayed)

    stop = threading.Event()
    workers = _start(engine, send, stop)
    replayers = [threading.Thread(target=replayer, args=(i,)) for i in range(4)]
    try:
        for t in replayers:
            t.start()
        for t in replayers:
            t.join(timeout=60)
        assert not any(t.is_alive() for t in replayers), "a replayer hung"
        _wait(lambda: _delivered(engine, endpoint.id) == 50, 30, "every replay to land")
    finally:
        stop.set()
        for t in workers:
            t.join(timeout=30)
    assert not any(t.is_alive() for t in workers), "a worker thread hung"

    assert set(resets) == set(ids)  # every event was replayed at least once
    assert sends == resets
