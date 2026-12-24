"""fan_out and deliver_batch against real Postgres, with a fake `send` instead of HTTP.

Covers what one batch does: fan-out to every endpoint, claim order and size,
marking delivered, the retry bookkeeping and attempt log on a failure, dead
deliveries, per-authorization ordering per endpoint, concurrency slots, and
that the worker loop finishes a batch it has started when asked to stop.
"""

import os
import subprocess
import sys
import threading
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from authz.logging import bind_request_id
from authz.schemas import AuthorizationExpired, WebhookEndpointCreated
from authz.services import outbox
from authz.services.delivery import (
    FAN_OUT_LOCK_KEY,
    BatchResult,
    DeliveryError,
    Endpoint,
    OutboxMessage,
    deliver_batch,
    fan_out,
)
from authz.services.webhook_secrets import UnreadableSecret
from authz.settings import Settings
from authz.workers.delivery import run

SeedEvents = Callable[[int, int], list[UUID]]
JsonLogs = Callable[[], list[dict[str, Any]]]
MakeEndpoint = Callable[..., WebhookEndpointCreated]
MAX_BACKOFF = 3_600


@pytest.fixture
def endpoint(make_endpoint: MakeEndpoint) -> WebhookEndpointCreated:
    """Most tests need exactly one endpoint."""
    return make_endpoint()


class Recorder:
    """A fake `send`: records event ids, and fails on the ids in fail_on.

    fail_for limits failures to one endpoint; by default they fail anywhere.
    """

    def __init__(
        self,
        fail_on: set[UUID] | None = None,
        error: Exception | None = None,
        fail_for: UUID | None = None,
    ):
        self.sent: list[UUID] = []
        self.by_endpoint: dict[UUID, list[UUID]] = {}
        self.fail_on = fail_on or set()
        self.error = error or DeliveryError("boom", status_code=503)
        self.fail_for = fail_for

    def __call__(self, endpoint: Endpoint, message: OutboxMessage) -> int:
        if message.id in self.fail_on and self.fail_for in (None, endpoint.id):
            raise self.error
        self.sent.append(message.id)
        self.by_endpoint.setdefault(endpoint.id, []).append(message.id)
        return 204


def _fan_out(engine: Engine) -> int:
    with Session(engine) as s:
        return fan_out(s, limit=10_000)


def _deliver(
    engine: Engine, send: Recorder, limit: int = 50, max_attempts: int = 8
) -> BatchResult:
    _fan_out(engine)
    with Session(engine) as s:
        return deliver_batch(
            s,
            send,
            limit=limit,
            max_backoff_seconds=MAX_BACKOFF,
            max_attempts=max_attempts,
        )


def _row(engine: Engine, event_id: UUID) -> dict[str, Any]:
    """The event's only delivery (the tests using this have one endpoint)."""
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT status, delivered_at, attempts, last_error,"
                " EXTRACT(EPOCH FROM next_attempt_at - now()) AS wait"
                " FROM webhook_deliveries WHERE event_id = :id"
            ),
            {"id": event_id},
        ).one()
    return dict(row._mapping)


def _attempts(engine: Engine, event_id: UUID) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT a.attempt_number, a.succeeded, a.status_code, a.error,"
                " a.duration_ms FROM webhook_delivery_attempts a"
                " JOIN webhook_deliveries d ON d.id = a.delivery_id"
                " WHERE d.event_id = :id ORDER BY a.attempted_at"
            ),
            {"id": event_id},
        ).all()
    return [dict(r._mapping) for r in rows]


def _undelivered(engine: Engine) -> int:
    """Deliveries not yet delivered, plus events not yet fanned out."""
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT (SELECT COUNT(*) FROM webhook_deliveries"
                "        WHERE status <> 'delivered')"
                " + (SELECT COUNT(*) FROM outbox_events WHERE published_at IS NULL)"
            )
        ).scalar_one()


def _make_due(engine: Engine, event_id: UUID) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE webhook_deliveries SET next_attempt_at = now()"
                " WHERE event_id = :id AND status = 'pending'"
            ),
            {"id": event_id},
        )


# --- fan-out ----------------------------------------------------------------


def test_events_wait_in_the_outbox_until_an_endpoint_exists(
    engine: Engine, seed_events: SeedEvents, make_endpoint: MakeEndpoint
) -> None:
    """Publishing to nobody would silently drop events."""
    ids = seed_events(3, 3)
    assert _fan_out(engine) == 0
    assert _undelivered(engine) == 3

    make_endpoint()
    send = Recorder()
    assert _deliver(engine, send).delivered == 3
    assert send.sent == ids


def test_every_endpoint_gets_every_event(
    engine: Engine, seed_events: SeedEvents, make_endpoint: MakeEndpoint
) -> None:
    a, b = make_endpoint(), make_endpoint()
    ids = seed_events(4, 4)
    send = Recorder()
    while _deliver(engine, send).claimed:
        pass
    assert send.by_endpoint == {a.id: ids, b.id: ids}
    assert _undelivered(engine) == 0


def test_fan_out_queues_each_event_once(
    engine: Engine, seed_events: SeedEvents, make_endpoint: MakeEndpoint
) -> None:
    make_endpoint()
    make_endpoint()
    seed_events(5, 5)
    assert _fan_out(engine) == 5
    assert _fan_out(engine) == 0  # already published
    with engine.connect() as conn:
        assert (
            conn.execute(text("SELECT COUNT(*) FROM webhook_deliveries")).scalar() == 10
        )


def test_fan_out_takes_at_most_limit_events(
    engine: Engine, seed_events: SeedEvents, endpoint: WebhookEndpointCreated
) -> None:
    seed_events(7, 7)
    with Session(engine) as s:
        assert fan_out(s, limit=5) == 5
    with Session(engine) as s:
        assert fan_out(s, limit=5) == 2


def test_new_endpoint_only_gets_events_fanned_out_after_it(
    engine: Engine, seed_events: SeedEvents, make_endpoint: MakeEndpoint
) -> None:
    first = make_endpoint()
    old = seed_events(2, 2)
    _fan_out(engine)
    second = make_endpoint()
    new = seed_events(2, 2)
    send = Recorder()
    while _deliver(engine, send).claimed:
        pass
    assert send.by_endpoint[first.id] == old + new
    assert send.by_endpoint[second.id] == new


def test_only_one_fan_out_runs_at_a_time(
    engine: Engine, seed_events: SeedEvents, endpoint: WebhookEndpointCreated
) -> None:
    """The per-authorization ordering rule relies on this: one fan-out at a
    time, oldest events first, so an earlier event's delivery always exists
    before a later one's. A second fan-out returns at once, not waiting."""
    seed_events(3, 1)
    with Session(engine) as other:
        other.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": FAN_OUT_LOCK_KEY})
        assert _fan_out(engine) == 0
        other.rollback()
    assert _fan_out(engine) == 3


def test_fan_out_takes_the_oldest_events_first(
    engine: Engine, seed_events: SeedEvents, endpoint: WebhookEndpointCreated
) -> None:
    ids = seed_events(5, 1)
    with Session(engine) as s:
        fan_out(s, limit=2)
    with engine.connect() as conn:
        queued = conn.execute(text("SELECT event_id FROM webhook_deliveries")).scalars()
        assert set(queued) == set(ids[:2])


# --- one batch ----------------------------------------------------------------


def test_delivers_oldest_first_and_marks_delivered(
    engine: Engine, seed_events: SeedEvents, endpoint: WebhookEndpointCreated
) -> None:
    ids = seed_events(5, 5)
    send = Recorder()

    assert _deliver(engine, send) == BatchResult(claimed=5, delivered=5, failed=0)
    assert send.sent == ids
    assert _undelivered(engine) == 0
    row = _row(engine, ids[0])
    assert row["status"] == "delivered"
    assert row["delivered_at"] is not None
    # Nothing left: a second batch claims nothing and sends nothing.
    assert _deliver(engine, send) == BatchResult(claimed=0, delivered=0, failed=0)
    assert len(send.sent) == 5


def test_claims_at_most_limit_per_batch(
    engine: Engine, seed_events: SeedEvents, endpoint: WebhookEndpointCreated
) -> None:
    seed_events(120, 120)
    send = Recorder()
    sizes = [_deliver(engine, send).delivered for _ in range(4)]
    assert sizes == [50, 50, 20, 0]
    assert len(set(send.sent)) == 120


def test_send_gets_the_endpoint_and_the_event(
    engine: Engine, seed_events: SeedEvents, endpoint: WebhookEndpointCreated
) -> None:
    [event_id] = seed_events(1, 1)
    got: list[tuple[Endpoint, OutboxMessage]] = []

    def send(e: Endpoint, m: OutboxMessage) -> int:
        got.append((e, m))
        return 200

    _fan_out(engine)
    with Session(engine) as s:
        deliver_batch(s, send, limit=50, max_backoff_seconds=MAX_BACKOFF)
    [(e, m)] = got
    assert e == Endpoint(id=endpoint.id, url=endpoint.url, secret=endpoint.secret)
    assert m.id == event_id
    assert m.event_type == "authorization.approved"
    assert m.aggregate_type == "authorization"
    assert m.payload == {"seq": 0}
    assert m.attempts == 0


def test_failure_stops_the_batch_and_backs_off(
    engine: Engine, seed_events: SeedEvents, endpoint: WebhookEndpointCreated
) -> None:
    ids = seed_events(5, 5)  # five authorizations, so no ordering between them
    send = Recorder(fail_on={ids[2]})

    assert _deliver(engine, send) == BatchResult(claimed=5, delivered=2, failed=1)
    assert send.sent == ids[:2]
    for event_id in ids[:2]:
        assert _row(engine, event_id)["status"] == "delivered"

    failed = _row(engine, ids[2])
    assert failed["status"] == "pending"
    assert failed["attempts"] == 1
    assert failed["last_error"] == "DeliveryError: boom"
    assert 0 < failed["wait"] <= 2  # first retry after 2 s

    # The ones after the failure were never tried: released, no attempt counted.
    for event_id in ids[3:]:
        row = _row(engine, event_id)
        assert (row["status"], row["attempts"], row["wait"]) == ("pending", 0, None)
        assert _attempts(engine, event_id) == []

    # Next batch: the backing-off delivery is skipped, the rest go out.
    send.fail_on.clear()
    assert _deliver(engine, send).delivered == 2
    assert send.sent == ids[:2] + ids[3:]

    # Once its backoff has passed it is retried, and the error is cleared.
    _make_due(engine, ids[2])
    assert _deliver(engine, send).delivered == 1
    retried = _row(engine, ids[2])
    assert retried["status"] == "delivered"
    assert retried["attempts"] == 1
    assert retried["last_error"] is None


def test_every_attempt_is_recorded(
    engine: Engine, seed_events: SeedEvents, endpoint: WebhookEndpointCreated
) -> None:
    [event_id] = seed_events(1, 1)
    send = Recorder(fail_on={event_id})
    _deliver(engine, send)
    _make_due(engine, event_id)
    _deliver(engine, send)
    send.fail_on.clear()
    _make_due(engine, event_id)
    _deliver(engine, send)

    attempts = _attempts(engine, event_id)
    assert [
        (a["attempt_number"], a["succeeded"], a["status_code"], a["error"])
        for a in attempts
    ] == [
        (1, False, 503, "DeliveryError: boom"),
        (2, False, 503, "DeliveryError: boom"),
        (3, True, 204, None),
    ]
    assert all(a["duration_ms"] >= 0 for a in attempts)


def test_failure_without_a_response_records_no_status(
    engine: Engine, seed_events: SeedEvents, endpoint: WebhookEndpointCreated
) -> None:
    [event_id] = seed_events(1, 1)
    _deliver(engine, Recorder(fail_on={event_id}, error=DeliveryError("refused")))
    [attempt] = _attempts(engine, event_id)
    assert attempt["status_code"] is None


def test_backoff_doubles_and_is_capped(
    engine: Engine, seed_events: SeedEvents, endpoint: WebhookEndpointCreated
) -> None:
    [event_id] = seed_events(1, 1)
    _fan_out(engine)
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE webhook_deliveries SET attempts = 40 WHERE event_id = :id"),
            {"id": event_id},
        )
    with Session(engine) as s:
        deliver_batch(
            s,
            Recorder(fail_on={event_id}),
            limit=50,
            max_backoff_seconds=60,
            max_attempts=100,
        )
    row = _row(engine, event_id)
    assert row["attempts"] == 41
    assert 59 < row["wait"] <= 60  # 2**41 seconds, capped at 60


def test_delivery_is_dead_after_max_attempts(
    engine: Engine,
    seed_events: SeedEvents,
    endpoint: WebhookEndpointCreated,
    caplog: pytest.LogCaptureFixture,
) -> None:
    [event_id] = seed_events(1, 1)
    send = Recorder(fail_on={event_id})
    results = []
    for _ in range(8):
        results.append(_deliver(engine, send, max_attempts=8))
        _make_due(engine, event_id)
    assert [r.dead for r in results] == [0] * 7 + [1]

    row = _row(engine, event_id)
    assert (row["status"], row["attempts"], row["wait"]) == ("dead", 8, None)
    assert row["last_error"] == "DeliveryError: boom"
    assert len(_attempts(engine, event_id)) == 8
    assert f"event {event_id} is dead" in caplog.text

    # Dead means dead: it is never claimed again, even once the endpoint works.
    send.fail_on.clear()
    assert _deliver(engine, send).claimed == 0
    assert send.sent == []


def test_dead_delivery_does_not_block_later_events(
    engine: Engine, seed_events: SeedEvents, endpoint: WebhookEndpointCreated
) -> None:
    """Otherwise one poison event would stall its authorization forever."""
    first, second = seed_events(2, 1)
    send = Recorder(fail_on={first})
    _deliver(engine, send, max_attempts=1)
    assert _row(engine, first)["status"] == "dead"
    assert _deliver(engine, send).delivered == 1
    assert send.sent == [second]


def test_unexpected_send_error_keeps_earlier_deliveries(
    engine: Engine, seed_events: SeedEvents, endpoint: WebhookEndpointCreated
) -> None:
    """A bug in `send` must not roll back events that were already sent:
    they'd all be delivered a second time."""
    ids = seed_events(3, 3)
    send = Recorder(fail_on={ids[1]}, error=RuntimeError("bug"))
    assert _deliver(engine, send) == BatchResult(claimed=3, delivered=1, failed=1)
    assert _row(engine, ids[0])["status"] == "delivered"
    assert _row(engine, ids[1])["last_error"] == "RuntimeError: bug"


def test_long_error_is_truncated(
    engine: Engine, seed_events: SeedEvents, endpoint: WebhookEndpointCreated
) -> None:
    [event_id] = seed_events(1, 1)
    send = Recorder(fail_on={event_id}, error=DeliveryError("x" * 10_000))
    _deliver(engine, send)
    assert len(_row(engine, event_id)["last_error"]) == 500
    assert len(_attempts(engine, event_id)[0]["error"]) == 500


# --- ordering -----------------------------------------------------------------


def test_later_event_waits_for_earlier_one_of_same_authorization(
    engine: Engine, seed_events: SeedEvents, endpoint: WebhookEndpointCreated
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
    engine: Engine, seed_events: SeedEvents, endpoint: WebhookEndpointCreated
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
    assert _row(engine, a2)["status"] == "pending"


def test_a_failing_endpoint_does_not_hold_up_another(
    engine: Engine, seed_events: SeedEvents, make_endpoint: MakeEndpoint
) -> None:
    """Ordering is per endpoint: a1 backing off for endpoint A doesn't stop
    endpoint B from getting a1 and then a2."""
    a, b = make_endpoint(), make_endpoint()
    a1, a2 = seed_events(2, 1)
    send = Recorder(fail_on={a1}, fail_for=a.id)
    for _ in range(4):
        _deliver(engine, send)
    assert send.by_endpoint.get(a.id) is None
    assert send.by_endpoint[b.id] == [a1, a2]


def test_delivery_locked_by_another_worker_is_skipped_and_blocks_its_successor(
    engine: Engine, seed_events: SeedEvents, endpoint: WebhookEndpointCreated
) -> None:
    a1, b1, _a2, _b2 = seed_events(4, 2)
    _fan_out(engine)
    with Session(engine) as other:
        # Another worker mid-batch, holding a1's row lock.
        other.execute(
            text("SELECT 1 FROM webhook_deliveries WHERE event_id = :id FOR UPDATE"),
            {"id": a1},
        )
        send = Recorder()
        # SKIP LOCKED: no waiting for a1, and a2 stays behind it.
        assert _deliver(engine, send).claimed == 1
        assert send.sent == [b1]
        other.rollback()


# --- concurrency slots ------------------------------------------------------


def _hold_slots(session: Session, endpoint_id: UUID, slots: range) -> None:
    """Take an endpoint's slots in `session`, as busy batches would."""
    for slot in slots:
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:e), :s)"),
            {"e": str(endpoint_id), "s": slot},
        )


def test_endpoint_with_every_slot_taken_is_skipped(
    engine: Engine, seed_events: SeedEvents, make_endpoint: MakeEndpoint
) -> None:
    """A slow endpoint at its max_in_flight is passed over, not waited for,
    and the other endpoints are still served."""
    slow, fast = make_endpoint(max_in_flight=2), make_endpoint(max_in_flight=2)
    ids = seed_events(3, 3)
    _fan_out(engine)
    with Session(engine) as other:
        _hold_slots(other, slow.id, range(2))
        send = Recorder()
        while _deliver(engine, send).claimed:
            pass
        assert send.by_endpoint == {fast.id: ids}
        other.rollback()  # the slow endpoint's batches finish
    while _deliver(engine, send).claimed:
        pass
    assert send.by_endpoint[slow.id] == ids


def test_a_free_slot_is_enough(
    engine: Engine, seed_events: SeedEvents, make_endpoint: MakeEndpoint
) -> None:
    endpoint = make_endpoint(max_in_flight=3)
    seed_events(2, 2)
    _fan_out(engine)
    with Session(engine) as other:
        _hold_slots(other, endpoint.id, range(2))  # slots 0 and 1 busy, 2 free
        assert _deliver(engine, Recorder()).delivered == 2
        other.rollback()


def test_the_slot_is_released_when_the_batch_commits(
    engine: Engine, seed_events: SeedEvents, make_endpoint: MakeEndpoint
) -> None:
    endpoint = make_endpoint(max_in_flight=1)
    seed_events(2, 2)
    _fan_out(engine)

    def send(e: Endpoint, m: OutboxMessage) -> int:
        # Mid-batch, the only slot is ours: another session can't take it.
        with engine.connect() as conn:
            taken = conn.execute(
                text("SELECT pg_try_advisory_xact_lock(hashtext(:e), 0)"),
                {"e": str(e.id)},
            ).scalar_one()
            conn.rollback()
        assert taken is False
        return 204

    with Session(engine) as s:
        assert deliver_batch(s, send, limit=1, max_backoff_seconds=60).delivered == 1
    with engine.connect() as conn:
        assert conn.execute(
            text("SELECT pg_try_advisory_xact_lock(hashtext(:e), 0)"),
            {"e": str(endpoint.id)},
        ).scalar_one()


# --- the worker loop ----------------------------------------------------------


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "database_url": "unused",
        "redis_url": "unused",
        "delivery_batch_size": 50,
        "delivery_poll_interval_seconds": 0.01,
        **overrides,
    }
    return Settings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]


def test_run_finishes_its_batch_when_asked_to_stop(
    engine: Engine, seed_events: SeedEvents, endpoint: WebhookEndpointCreated
) -> None:
    """What SIGTERM does: the signal handler sets `stop`. Here it is set by
    the first send, mid-batch. The whole batch still goes out and is marked
    delivered, and no second batch starts."""
    seed_events(120, 120)
    stop = threading.Event()
    sent: list[UUID] = []

    def send(_e: Endpoint, message: OutboxMessage) -> int:
        stop.set()
        sent.append(message.id)
        return 204

    assert run(engine, _settings(), send, stop) == 50
    assert len(sent) == 50
    assert _undelivered(engine) == 70


def test_run_drains_a_backlog_without_sleeping(
    engine: Engine, seed_events: SeedEvents, endpoint: WebhookEndpointCreated
) -> None:
    """Batches go back to back while there is work; it sleeps once it's done."""
    seed_events(120, 120)
    stop = threading.Event()
    sent: list[UUID] = []

    def send(_e: Endpoint, message: OutboxMessage) -> int:
        sent.append(message.id)
        if len(sent) == 120:
            stop.set()
        return 204

    # A one-hour poll interval: if it slept between batches, this hangs.
    thread = threading.Thread(
        target=run,
        args=(engine, _settings(delivery_poll_interval_seconds=3_600), send, stop),
    )
    thread.start()
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert _undelivered(engine) == 0


def test_run_does_not_sleep_between_small_batches_for_many_endpoints(
    engine: Engine, seed_events: SeedEvents, make_endpoint: MakeEndpoint
) -> None:
    """Ten endpoints with one event each: ten one-event batches, no sleeps."""
    for _ in range(10):
        make_endpoint()
    seed_events(1, 1)
    stop = threading.Event()
    sent: list[UUID] = []

    def send(_e: Endpoint, message: OutboxMessage) -> int:
        sent.append(message.id)
        if len(sent) == 10:
            stop.set()
        return 204

    thread = threading.Thread(
        target=run,
        args=(engine, _settings(delivery_poll_interval_seconds=3_600), send, stop),
    )
    thread.start()
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert _undelivered(engine) == 0


def test_worker_refuses_more_threads_than_connections(test_database_url: str) -> None:
    env = {
        **os.environ,
        "DATABASE_URL": test_database_url,
        "DB_POOL_SIZE": "4",
        "DB_MAX_OVERFLOW": "0",
        "DELIVERY_CONCURRENCY": "5",
    }
    proc = subprocess.run(
        [sys.executable, "-m", "authz.workers.delivery"],
        env=env,
        check=False,  # the exit code is what's being tested
        capture_output=True,
        text=True,
        timeout=30,
        # An empty working directory, so a developer's .env can't interfere.
        cwd=os.path.dirname(sys.executable),
    )
    assert proc.returncode == 2
    assert "larger than the connection pool" in proc.stderr


# --- Request IDs ----------------------------------------------------------


def _event_with_request_id(engine: Engine, request_id: str | None) -> UUID:
    """Append one event the way a service does, inside a bound request ID."""
    with bind_request_id(request_id), Session(engine) as s:
        authorization_id = uuid4()
        event_id = outbox.append_event(
            s,
            aggregate_type="authorization",
            aggregate_id=authorization_id,
            event_type="authorization.expired",
            payload=AuthorizationExpired(
                authorization_id=authorization_id,
                hold_id=uuid4(),
                card_id=uuid4(),
                released_cents=100,
            ),
        )
        s.commit()
    return event_id


def test_the_outbox_stores_the_bound_request_id(engine: Engine) -> None:
    with_id = _event_with_request_id(engine, "req-stored")
    without = _event_with_request_id(engine, None)
    with engine.connect() as conn:
        stored = dict(
            conn.execute(text("SELECT id, request_id FROM outbox_events")).all()
        )
    assert stored == {with_id: "req-stored", without: None}


def test_send_gets_the_events_request_id(
    engine: Engine, endpoint: WebhookEndpointCreated
) -> None:
    event_id = _event_with_request_id(engine, "req-claimed")
    got: list[OutboxMessage] = []

    def send(_e: Endpoint, m: OutboxMessage) -> int:
        got.append(m)
        return 200

    _fan_out(engine)
    with Session(engine) as s:
        deliver_batch(s, send, limit=50, max_backoff_seconds=MAX_BACKOFF)
    [m] = got
    assert (m.id, m.request_id) == (event_id, "req-claimed")


def test_a_dead_delivery_is_logged_with_the_events_request_id(
    engine: Engine, endpoint: WebhookEndpointCreated, json_logs: JsonLogs
) -> None:
    event_id = _event_with_request_id(engine, "req-dead")
    _deliver(engine, Recorder(fail_on={event_id}), max_attempts=1)

    [dead] = [line for line in json_logs() if line["level"] == "ERROR"]
    assert dead["request_id"] == "req-dead"
    assert dead["event_id"] == str(event_id)
    assert dead["endpoint_id"] == str(endpoint.id)
    assert dead["attempts"] == 1


def test_the_request_id_column_refuses_overlong_values(engine: Engine) -> None:
    """The database's own guard, behind the middleware's."""
    with pytest.raises(IntegrityError, match="ck_outbox_events_request_id_length"):
        _event_with_request_id(engine, "x" * 129)


@pytest.mark.parametrize("batch_size", [1, 2])
def test_stand_in_decision_precedes_advice_even_with_reversed_uuids(
    client: TestClient,
    engine: Engine,
    make_card: Callable[[int], str],
    endpoint: WebhookEndpointCreated,
    monkeypatch: pytest.MonkeyPatch,
    batch_size: int,
) -> None:
    decision, advised = UUID(int=2), UUID(int=1)
    ids = iter([decision, advised])
    monkeypatch.setattr(outbox, "uuid4", lambda: next(ids))
    response = client.post(
        "/advices",
        json={
            "advice_id": "stand-in",
            "decision": "approved",
            "reason": "issuer_timeout",
            "authorization": {
                "network_request_id": "swipe",
                "card_id": make_card(5000),
                "amount_cents": 1000,
                "currency": "USD",
                "merchant_name": "Coffee",
                "merchant_category_code": "5814",
            },
        },
    )
    assert response.status_code == 200
    with Session(engine) as session:
        assert fan_out(session, limit=batch_size) == batch_size
        if batch_size == 1:
            assert (
                session.execute(
                    text("SELECT event_id FROM webhook_deliveries")
                ).scalar_one()
                == decision
            )
    send = Recorder()
    assert _deliver(engine, send).delivered == 1
    assert send.sent == [decision]
    assert _deliver(engine, send).delivered == 1
    assert send.sent == [decision, advised]


def test_corrupt_secret_blocks_send_without_consuming_retry_budget(
    engine: Engine, endpoint: WebhookEndpointCreated, seed_events: SeedEvents
) -> None:
    [event] = seed_events(1, 1)
    with engine.begin() as conn:
        stored = conn.scalar(text("SELECT secret FROM webhook_endpoints"))
        assert endpoint.secret not in str(stored)
        conn.execute(text("UPDATE webhook_endpoints SET secret = 'enc:v1:corrupt'"))
    recorder = Recorder()
    with pytest.raises(UnreadableSecret):
        _deliver(engine, recorder)
    assert recorder.sent == []
    assert _row(engine, event)["attempts"] == 0
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE webhook_endpoints SET secret = :value"), {"value": stored}
        )
    _deliver(engine, recorder)
    assert recorder.sent == [event]


@pytest.mark.parametrize("column", ["secret", "pending_secret"])
def test_database_rejects_plaintext_secret_writes(
    engine: Engine, endpoint: WebhookEndpointCreated, column: str
) -> None:
    assign = (
        "secret = :key"
        if column == "secret"
        else "pending_secret = :key, pending_rotation_id = gen_random_uuid()"
    )
    with pytest.raises(IntegrityError) as error, engine.begin() as conn:
        conn.execute(
            text(f"UPDATE webhook_endpoints SET {assign}"), {"key": "plaintext"}
        )
    assert "ck_webhook_secrets_encrypted" in str(error.value)
