"""deliver_batch against real Postgres, with a fake `send` instead of HTTP.

Covers what one batch does: claim order and size, marking published, the
retry bookkeeping on a failure, per-authorization ordering, and that the
worker loop finishes a batch it has started when asked to stop.
"""

import os
import subprocess
import sys
import threading
from collections.abc import Callable
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import Engine, text
from sqlmodel import Session

from authz.services.delivery import (
    BatchResult,
    DeliveryError,
    OutboxMessage,
    deliver_batch,
)
from authz.settings import Settings
from authz.workers.delivery import run

SeedEvents = Callable[[int, int], list[UUID]]
MAX_BACKOFF = 3_600


class Recorder:
    """A fake `send`: records event ids, and fails on the ids in fail_on."""

    def __init__(
        self, fail_on: set[UUID] | None = None, error: Exception | None = None
    ):
        self.sent: list[UUID] = []
        self.fail_on = fail_on or set()
        self.error = error or DeliveryError("boom")

    def __call__(self, message: OutboxMessage) -> None:
        if message.id in self.fail_on:
            raise self.error
        self.sent.append(message.id)


def _deliver(engine: Engine, send: Recorder, limit: int = 50) -> BatchResult:
    with Session(engine) as s:
        return deliver_batch(s, send, limit=limit, max_backoff_seconds=MAX_BACKOFF)


def _row(engine: Engine, event_id: UUID) -> dict[str, Any]:
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT published_at, attempts, last_error,"
                " EXTRACT(EPOCH FROM next_attempt_at - now()) AS wait"
                " FROM outbox_events WHERE id = :id"
            ),
            {"id": event_id},
        ).one()
    return dict(row._mapping)  # pyright: ignore[reportPrivateUsage]


def _unpublished(engine: Engine) -> int:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT COUNT(*) FROM outbox_events WHERE published_at IS NULL")
        ).scalar_one()


def test_delivers_oldest_first_and_marks_published(
    engine: Engine, seed_events: SeedEvents
) -> None:
    ids = seed_events(5, 5)
    send = Recorder()

    assert _deliver(engine, send) == BatchResult(claimed=5, delivered=5, failed=0)
    assert send.sent == ids
    assert _unpublished(engine) == 0
    # Nothing left: a second batch claims nothing and sends nothing.
    assert _deliver(engine, send) == BatchResult(claimed=0, delivered=0, failed=0)
    assert len(send.sent) == 5


def test_claims_at_most_limit_per_batch(
    engine: Engine, seed_events: SeedEvents
) -> None:
    seed_events(120, 120)
    send = Recorder()
    sizes = [_deliver(engine, send).delivered for _ in range(4)]
    assert sizes == [50, 50, 20, 0]
    assert len(set(send.sent)) == 120


def test_message_carries_the_row(engine: Engine, seed_events: SeedEvents) -> None:
    [event_id] = seed_events(1, 1)
    got: list[OutboxMessage] = []
    with Session(engine) as s:
        deliver_batch(s, got.append, limit=50, max_backoff_seconds=MAX_BACKOFF)
    [m] = got
    assert m.id == event_id
    assert m.event_type == "authorization.approved"
    assert m.aggregate_type == "authorization"
    assert m.payload == {"seq": 0}
    assert m.attempts == 0


def test_failure_stops_the_batch_and_backs_off(
    engine: Engine, seed_events: SeedEvents
) -> None:
    ids = seed_events(5, 5)  # five authorizations, so no ordering between them
    send = Recorder(fail_on={ids[2]})

    assert _deliver(engine, send) == BatchResult(claimed=5, delivered=2, failed=1)
    assert send.sent == ids[:2]
    for event_id in ids[:2]:
        assert _row(engine, event_id)["published_at"] is not None

    failed = _row(engine, ids[2])
    assert failed["published_at"] is None
    assert failed["attempts"] == 1
    assert failed["last_error"] == "DeliveryError: boom"
    assert 0 < failed["wait"] <= 2  # first retry after 2 s

    # The ones after the failure were never tried: released, no attempt counted.
    for event_id in ids[3:]:
        row = _row(engine, event_id)
        assert (row["published_at"], row["attempts"], row["wait"]) == (None, 0, None)

    # Next batch: the backing-off event is skipped, the rest go out.
    send.fail_on.clear()
    assert _deliver(engine, send).delivered == 2
    assert send.sent == ids[:2] + ids[3:]

    # Once its backoff has passed it is retried, and the error is cleared.
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE outbox_events SET next_attempt_at = now() WHERE id = :id"),
            {"id": ids[2]},
        )
    assert _deliver(engine, send).delivered == 1
    retried = _row(engine, ids[2])
    assert retried["published_at"] is not None
    assert retried["attempts"] == 1
    assert retried["last_error"] is None


def test_backoff_doubles_and_is_capped(engine: Engine, seed_events: SeedEvents) -> None:
    [event_id] = seed_events(1, 1)
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE outbox_events SET attempts = 40 WHERE id = :id"),
            {"id": event_id},
        )
    with Session(engine) as s:
        deliver_batch(s, Recorder(fail_on={event_id}), limit=50, max_backoff_seconds=60)
    row = _row(engine, event_id)
    assert row["attempts"] == 41
    assert 59 < row["wait"] <= 60  # 2**41 seconds, capped at 60


def test_unexpected_send_error_keeps_earlier_deliveries(
    engine: Engine, seed_events: SeedEvents
) -> None:
    """A bug in `send` must not roll back events that were already sent:
    they'd all be delivered a second time."""
    ids = seed_events(3, 3)
    send = Recorder(fail_on={ids[1]}, error=RuntimeError("bug"))
    assert _deliver(engine, send) == BatchResult(claimed=3, delivered=1, failed=1)
    assert _row(engine, ids[0])["published_at"] is not None
    assert _row(engine, ids[1])["last_error"] == "RuntimeError: bug"


def test_long_error_is_truncated(engine: Engine, seed_events: SeedEvents) -> None:
    [event_id] = seed_events(1, 1)
    send = Recorder(fail_on={event_id}, error=DeliveryError("x" * 10_000))
    _deliver(engine, send)
    assert len(_row(engine, event_id)["last_error"]) == 500


def test_later_event_waits_for_earlier_one_of_same_authorization(
    engine: Engine, seed_events: SeedEvents
) -> None:
    # Two authorizations, two events each: a1, b1, a2, b2 in time order.
    a1, b1, a2, b2 = seed_events(4, 2)
    send = Recorder()
    # Only the first event of each authorization is claimable at first.
    assert _deliver(engine, send).claimed == 2
    assert send.sent == [a1, b1]
    assert _deliver(engine, send).claimed == 2
    assert send.sent == [a1, b1, a2, b2]


def test_backing_off_event_blocks_only_its_own_authorization(
    engine: Engine, seed_events: SeedEvents
) -> None:
    a1, b1, a2, b2 = seed_events(4, 2)
    send = Recorder(fail_on={a1})
    # a1 is first in the batch and fails, so the batch stops there.
    assert _deliver(engine, send) == BatchResult(claimed=2, delivered=0, failed=1)
    send.fail_on.clear()
    # a1 is backing off, so a2 must not overtake it; b's events are free to go.
    _deliver(engine, send)
    _deliver(engine, send)
    assert send.sent == [b1, b2]
    assert _row(engine, a2)["published_at"] is None


def test_event_locked_by_another_worker_is_skipped_and_blocks_its_successor(
    engine: Engine, seed_events: SeedEvents
) -> None:
    a1, b1, _a2, _b2 = seed_events(4, 2)
    with Session(engine) as other:
        # Another worker mid-batch, holding a1's row lock.
        other.execute(
            text("SELECT 1 FROM outbox_events WHERE id = :id FOR UPDATE"), {"id": a1}
        )
        send = Recorder()
        # SKIP LOCKED: no waiting for a1, and a2 stays behind it.
        assert _deliver(engine, send).claimed == 1
        assert send.sent == [b1]
        other.rollback()


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "database_url": "unused",
        "delivery_batch_size": 50,
        "delivery_poll_interval_seconds": 0.01,
        **overrides,
    }
    return Settings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]


def test_run_finishes_its_batch_when_asked_to_stop(
    engine: Engine, seed_events: SeedEvents
) -> None:
    """What SIGTERM does: the signal handler sets `stop`. Here it is set by
    the first send, mid-batch. The whole batch still goes out and is marked
    published, and no second batch starts."""
    seed_events(120, 120)
    stop = threading.Event()
    sent: list[UUID] = []

    def send(message: OutboxMessage) -> None:
        stop.set()
        sent.append(message.id)

    assert run(engine, _settings(), send, stop) == 50
    assert len(sent) == 50
    assert _unpublished(engine) == 70


def test_run_drains_a_backlog_without_sleeping(
    engine: Engine, seed_events: SeedEvents
) -> None:
    """Full batches go back to back; it sleeps once the backlog is cleared."""
    seed_events(120, 120)
    stop = threading.Event()
    sent: list[UUID] = []

    def send(message: OutboxMessage) -> None:
        sent.append(message.id)
        if len(sent) == 120:
            stop.set()

    # A one-hour poll interval: if it slept between full batches, this hangs.
    thread = threading.Thread(
        target=run,
        args=(engine, _settings(delivery_poll_interval_seconds=3_600), send, stop),
    )
    thread.start()
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert _unpublished(engine) == 0


@pytest.mark.parametrize("url", ["", None])
def test_worker_refuses_to_start_without_delivery_url(
    test_database_url: str, url: str | None
) -> None:
    env = {**os.environ, "DATABASE_URL": test_database_url}
    env.pop("DELIVERY_URL", None)
    if url is not None:
        env["DELIVERY_URL"] = url
    proc = subprocess.run(
        [sys.executable, "-m", "authz.workers.delivery"],
        env=env,
        check=False,  # the exit code is what's being tested
        capture_output=True,
        text=True,
        timeout=30,
        # An empty working directory, so a developer's .env can't supply a URL.
        cwd=os.path.dirname(sys.executable),
    )
    assert proc.returncode == 2
    assert "DELIVERY_URL is not set" in proc.stderr
