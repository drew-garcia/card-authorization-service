"""Metrics in the real app and the real delivery code, against Postgres.

What each swipe records, GET /metrics itself (never shed), the dead
counter in the worker loop, and the backlog read from the database for the
delivery worker's /metrics. Values come from the default registry; counters
only go up and other tests touch them too, so each test compares before and
after.
"""

import socket
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY, CollectorRegistry
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy import Engine, text
from sqlmodel import Session, create_engine

from authz.api.load_shedding import LoadShedMiddleware
from authz.db import get_metrics_session, get_session
from authz.main import app
from authz.schemas import WebhookEndpointCreated
from authz.services.backlog import Backlog, read_backlog
from authz.services.delivery import DeliveryError, Endpoint, OutboxMessage, fan_out
from authz.services.holds import expire_holds
from authz.settings import Settings, get_settings
from authz.workers.delivery import run
from authz.workers.metrics import BacklogCollector, serve_metrics

MakeCard = Callable[[int], str]
MakeHold = Callable[[str, int, int], str]

# The expiry window the backlog tests read with: one hour, so a hold made
# 2 hours old is overdue and one made 10 minutes old isn't.
HOLD_EXPIRY_SECONDS = 3600
SeedEvents = Callable[[int, int], list[UUID]]
MakeEndpoint = Callable[..., WebhookEndpointCreated]


def sample(name: str, labels: dict[str, str] | None = None) -> float:
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0


def _decisions(decision: str, reason: str = "") -> float:
    return sample(
        "authz_decisions_total", {"decision": decision, "decline_reason": reason}
    )


def _durations(decision: str) -> float:
    return sample("authz_decision_duration_seconds_count", {"decision": decision})


def _swipe(
    card_id: str, amount_cents: int = 2_500, nrid: str | None = None
) -> dict[str, Any]:
    return {
        "network_request_id": nrid or f"net-{uuid4()}",
        "card_id": card_id,
        "amount_cents": amount_cents,
        "currency": "USD",
        "merchant_name": "Corner Coffee",
        "merchant_category_code": "5814",
    }


# --- POST /authorizations -----------------------------------------------------


def test_each_answer_counts_by_decision_and_reason_and_is_timed(
    client: TestClient, make_card: MakeCard
) -> None:
    card_id = make_card(5_000)
    before = {
        "approved": _decisions("approved"),
        "funds": _decisions("declined", "insufficient_funds"),
        "unknown": _decisions("declined", "card_not_found"),
        "t_approved": _durations("approved"),
        "t_declined": _durations("declined"),
    }

    assert (
        client.post("/authorizations", json=_swipe(card_id)).json()["decision"]
        == "approved"
    )
    declined = client.post("/authorizations", json=_swipe(card_id, 999_999)).json()
    assert declined["decline_reason"] == "insufficient_funds"
    unknown = client.post("/authorizations", json=_swipe(str(uuid4()))).json()
    assert unknown["decline_reason"] == "card_not_found"

    assert _decisions("approved") == before["approved"] + 1
    assert _decisions("declined", "insufficient_funds") == before["funds"] + 1
    assert _decisions("declined", "card_not_found") == before["unknown"] + 1
    assert _durations("approved") == before["t_approved"] + 1
    assert _durations("declined") == before["t_declined"] + 2


def test_a_retry_is_counted_again(client: TestClient, make_card: MakeCard) -> None:
    """Answers, not unique swipes (design-notes/metrics.md): a replay counts."""
    card_id = make_card(5_000)
    body = _swipe(card_id)
    before = _decisions("approved")
    for _ in range(2):
        assert (
            client.post("/authorizations", json=body).json()["decision"] == "approved"
        )
    assert _decisions("approved") == before + 2


def test_a_409_is_not_a_decision(client: TestClient, make_card: MakeCard) -> None:
    card_id = make_card(5_000)
    body = _swipe(card_id)
    assert client.post("/authorizations", json=body).status_code == 200
    before = (_decisions("approved"), _durations("approved"))

    conflicting = {**body, "amount_cents": body["amount_cents"] + 1}
    assert client.post("/authorizations", json=conflicting).status_code == 409

    assert (_decisions("approved"), _durations("approved")) == before


# --- GET /metrics -------------------------------------------------------------


def test_metrics_endpoint_serves_the_text_format(
    client: TestClient, make_card: MakeCard
) -> None:
    client.post("/authorizations", json=_swipe(make_card(5_000)))

    response = client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain; version=")
    names = {f.name for f in text_string_to_metric_families(response.text)}
    assert {"authz_decisions", "authz_decision_duration_seconds"} <= names
    # An operations endpoint, not part of the API contract.
    assert "/metrics" not in client.get("/openapi.json").json()["paths"]


def _backlog_samples(body: str) -> dict[str, list[tuple[dict[str, str], float]]]:
    """Every sample of the three backlog families in one scrape, by name."""
    names = {
        "authz_webhook_deliveries",
        "authz_outbox_unpublished",
        "authz_webhook_oldest_waiting_age_seconds",
    }
    found: dict[str, list[tuple[dict[str, str], float]]] = {n: [] for n in names}
    for family in text_string_to_metric_families(body):
        for s in family.samples:
            if s.name in names:
                found[s.name].append((s.labels, s.value))
    return found


def test_metrics_endpoint_serves_the_backlog_without_any_delivery_worker(
    client: TestClient, engine: Engine, seed_events: SeedEvents
) -> None:
    """The delivery alerts read the backlog from the API, so they still fire
    when every delivery worker (and its own /metrics) is stopped. No worker
    runs in this test: the API alone reports two events waiting, 2 min old."""
    seed_events(2, 2)
    _age_events(engine, 120)

    backlog = _backlog_samples(client.get("/metrics").text)

    assert backlog["authz_outbox_unpublished"] == [({}, 2.0)]
    assert sorted(
        backlog["authz_webhook_deliveries"], key=lambda s: s[0]["status"]
    ) == [
        ({"status": "dead"}, 0.0),
        ({"status": "pending"}, 0.0),
    ]
    [(_, oldest)] = backlog["authz_webhook_oldest_waiting_age_seconds"]
    assert 119 <= oldest < 180


def test_each_scrape_serves_the_backlog_once(
    client: TestClient, seed_events: SeedEvents
) -> None:
    """Built per scrape, not added to the process registry each time (which
    would repeat the families, or fail as a duplicate registration)."""
    seed_events(1, 1)
    for _ in range(3):
        response = client.get("/metrics")
        assert response.status_code == 200
        assert len(_backlog_samples(response.text)["authz_outbox_unpublished"]) == 1


def test_metrics_endpoint_still_answers_when_the_database_is_down(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    """A database outage leaves the backlog out of the scrape; the process's
    own metrics are still served, so Prometheus doesn't mark the API down."""
    unreachable = create_engine(
        "postgresql+psycopg://nobody@127.0.0.1:1/none",
        connect_args={"connect_timeout": 1},
    )

    def broken_session() -> Iterator[Session]:
        with Session(unreachable) as s:
            yield s

    app.dependency_overrides[get_metrics_session] = broken_session
    response = client.get("/metrics")

    assert response.status_code == 200
    assert all(not v for v in _backlog_samples(response.text).values())
    names = {f.name for f in text_string_to_metric_families(response.text)}
    assert "authz_decisions" in names
    assert "could not read the webhook backlog" in caplog.text


def _one_connection_engine(test_database_url: str, *, timeout: float) -> Engine:
    """An engine whose whole pool is one connection, giving up after `timeout`."""
    return create_engine(
        test_database_url, pool_size=1, max_overflow=0, pool_timeout=timeout
    )


def test_a_scrape_does_not_wait_for_the_request_pool(
    client: TestClient, test_database_url: str, seed_events: SeedEvents
) -> None:
    """During an overload every request connection is taken. The scrape reads
    the backlog through its own pool, so it answers at once, backlog included,
    instead of queueing behind swipes past Prometheus's 4 s timeout (which
    made the whole API target look down and blinded the SLO alerts)."""
    seed_events(1, 1)
    request_pool = _one_connection_engine(test_database_url, timeout=10)

    def exhausted_request_session() -> Iterator[Session]:
        with Session(request_pool) as s:
            yield s

    app.dependency_overrides[get_session] = exhausted_request_session
    held = request_pool.connect()  # the request pool's only connection
    try:
        started = time.monotonic()
        response = client.get("/metrics")
        elapsed = time.monotonic() - started
    finally:
        held.close()
        request_pool.dispose()

    assert response.status_code == 200
    assert _backlog_samples(response.text)["authz_outbox_unpublished"] == [({}, 1.0)]
    assert elapsed < 2


def test_a_stuck_scrape_pool_drops_only_the_backlog_and_answers_in_time(
    client: TestClient, test_database_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    """If the scrape pool's own connection is stuck, the read gives up after its
    pool_timeout: that scrape leaves the backlog out, still answers 200 with
    every other metric, and does so well inside the 4 s scrape timeout."""
    scrape_pool = _one_connection_engine(test_database_url, timeout=1)

    def stuck_scrape_session() -> Iterator[Session]:
        with Session(scrape_pool) as s:
            yield s

    app.dependency_overrides[get_metrics_session] = stuck_scrape_session
    held = scrape_pool.connect()
    try:
        started = time.monotonic()
        response = client.get("/metrics")
        elapsed = time.monotonic() - started
    finally:
        held.close()
        scrape_pool.dispose()

    assert response.status_code == 200
    assert all(not v for v in _backlog_samples(response.text).values())
    names = {f.name for f in text_string_to_metric_families(response.text)}
    assert "authz_decisions" in names
    assert "could not read the webhook backlog" in caplog.text
    assert elapsed < 3


def _load_shedder() -> LoadShedMiddleware:
    layer: Any = app.middleware_stack
    while layer is not None:
        if isinstance(layer, LoadShedMiddleware):
            return layer
        layer = getattr(layer, "app", None)
    raise AssertionError("LoadShedMiddleware isn't in the app's middleware stack")


@pytest.fixture
def full_process(client: TestClient) -> Iterator[LoadShedMiddleware]:
    """Every slot taken, as in test_api_load_shedding.py."""
    client.get("/healthz")
    shedder = _load_shedder()
    cap = shedder._max_in_flight  # pyright: ignore[reportPrivateUsage]
    assert cap is not None
    saved = shedder.in_flight
    shedder.in_flight = cap
    try:
        yield shedder
    finally:
        shedder.in_flight = saved


def test_metrics_are_served_when_the_process_is_full_and_count_the_shed(
    client: TestClient, full_process: LoadShedMiddleware, make_card: MakeCard
) -> None:
    """A scrape must never be shed: the dashboard would go blank exactly
    during an overload."""
    before = sample("authz_load_shed_total", {"tier": "sheddable"})

    assert (
        client.post("/authorizations", json=_swipe(make_card(5_000))).status_code == 503
    )
    scrape = client.get("/metrics")

    assert scrape.status_code == 200
    assert sample("authz_load_shed_total", {"tier": "sheddable"}) == before + 1
    assert 'authz_load_shed_total{tier="sheddable"}' in scrape.text


# --- delivery: the dead counter ---------------------------------------------


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "database_url": "unused",
        "redis_url": "unused",
        "delivery_poll_interval_seconds": 0.01,
        **overrides,
    }
    return Settings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]


def test_run_counts_deliveries_that_go_dead(
    engine: Engine, seed_events: SeedEvents, make_endpoint: MakeEndpoint
) -> None:
    make_endpoint()
    seed_events(1, 1)
    stop = threading.Event()
    before = sample("authz_webhook_dead_total")

    def send(_e: Endpoint, _m: OutboxMessage) -> int:
        stop.set()  # one batch only
        raise DeliveryError("HTTP 500", status_code=500)

    run(engine, _settings(delivery_max_attempts=1), send, stop)

    assert sample("authz_webhook_dead_total") == before + 1


# --- delivery: the backlog from the database --------------------------------


def _age_events(engine: Engine, seconds: int) -> None:
    """Make every event (and its deliveries) `seconds` old, by the DB clock."""
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE outbox_events SET created_at = now() - make_interval(secs => :s)"
            ),
            {"s": seconds},
        )
        conn.execute(
            text(
                "UPDATE webhook_deliveries"
                " SET event_created_at = now() - make_interval(secs => :s)"
            ),
            {"s": seconds},
        )


def _read(engine: Engine) -> Backlog:
    with Session(engine) as session:
        return read_backlog(session, hold_expiry_seconds=HOLD_EXPIRY_SECONDS)


def test_backlog_is_empty_with_nothing_waiting(engine: Engine) -> None:
    backlog = _read(engine)
    assert (
        backlog.pending_deliveries,
        backlog.dead_deliveries,
        backlog.unpublished_events,
        backlog.oldest_waiting_seconds,
        backlog.overdue_holds,
        backlog.oldest_overdue_hold_seconds,
    ) == (0, 0, 0, 0.0, 0, 0.0)


def test_backlog_counts_unpublished_then_pending_then_dead(
    engine: Engine, seed_events: SeedEvents, make_endpoint: MakeEndpoint
) -> None:
    seed_events(3, 3)
    _age_events(engine, 120)

    # No endpoint yet: the events wait in the outbox, and their age counts.
    backlog = _read(engine)
    assert backlog.unpublished_events == 3
    assert backlog.pending_deliveries == 0
    assert 119 <= backlog.oldest_waiting_seconds < 180

    make_endpoint()
    make_endpoint()
    with Session(engine) as s:
        assert fan_out(s, limit=100) == 3
    _age_events(engine, 300)
    backlog = _read(engine)
    assert backlog.unpublished_events == 0
    assert backlog.pending_deliveries == 6  # 3 events x 2 endpoints
    assert 299 <= backlog.oldest_waiting_seconds < 360

    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE webhook_deliveries SET status = 'dead', next_attempt_at = NULL"
                " WHERE id IN (SELECT id FROM webhook_deliveries LIMIT 2)"
            )
        )
    backlog = _read(engine)
    assert (backlog.pending_deliveries, backlog.dead_deliveries) == (4, 2)

    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE webhook_deliveries SET status = 'delivered',"
                " delivered_at = now(), next_attempt_at = NULL WHERE status = 'pending'"
            )
        )
    backlog = _read(engine)
    # Dead rows aren't "waiting": only a replay sends them again, and the
    # dead count is their own series.
    assert (backlog.pending_deliveries, backlog.dead_deliveries) == (0, 2)
    assert backlog.oldest_waiting_seconds == 0.0


def test_backlog_leaves_the_connection_with_its_normal_timeout(engine: Engine) -> None:
    """SET LOCAL ends with the transaction: the pooled connection isn't left
    with the scrape's 2 s statement_timeout."""
    with Session(engine) as session:
        read_backlog(
            session,
            hold_expiry_seconds=HOLD_EXPIRY_SECONDS,
            statement_timeout_ms=1234,
        )
        timeout = session.execute(text("SHOW statement_timeout")).scalar_one()
    assert timeout != "1234ms"


def test_backlog_dead_count_uses_the_partial_index(engine: Engine) -> None:
    with engine.connect() as conn:
        conn.execute(text("SET enable_seqscan = off"))
        plan = "\n".join(
            conn.execute(
                text(
                    "EXPLAIN SELECT count(*) FROM webhook_deliveries"
                    " WHERE status = 'dead'"
                )
            ).scalars()
        )
    assert "ix_webhook_deliveries_dead" in plan


# --- the hold expiry backlog ------------------------------------------------


def test_backlog_counts_pending_holds_past_the_expiry_window(
    engine: Engine, make_card: MakeCard, make_hold: MakeHold
) -> None:
    """Only pending holds older than the window count: the expiry worker should
    have released them. A young hold isn't overdue yet."""
    card_id = make_card(100_000)
    make_hold(card_id, 1_000, 600)  # 10 min old: within the window
    make_hold(card_id, 1_000, 2 * 3600)  # 2 h old: 1 h overdue
    make_hold(card_id, 1_000, 3 * 3600)  # 3 h old: 2 h overdue

    backlog = _read(engine)

    assert backlog.overdue_holds == 2
    assert 2 * 3600 - 5 <= backlog.oldest_overdue_hold_seconds < 2 * 3600 + 60


def test_backlog_has_no_overdue_holds_when_none_are_pending(
    engine: Engine, make_card: MakeCard, make_hold: MakeHold
) -> None:
    card_id = make_card(100_000)
    make_hold(card_id, 1_000, 600)
    backlog = _read(engine)
    assert (backlog.overdue_holds, backlog.oldest_overdue_hold_seconds) == (0, 0.0)


def test_expiring_the_overdue_holds_clears_the_gauge(
    engine: Engine, make_card: MakeCard, make_hold: MakeHold
) -> None:
    """Settled holds aren't overdue, however old: once the worker catches up
    (or a capture lands), the alert's input drops back to 0."""
    card_id = make_card(100_000)
    make_hold(card_id, 1_000, 2 * 3600)
    assert _read(engine).overdue_holds == 1

    with Session(engine) as session:
        assert (
            expire_holds(session, older_than_seconds=HOLD_EXPIRY_SECONDS, limit=100)
            == 1
        )

    backlog = _read(engine)
    assert (backlog.overdue_holds, backlog.oldest_overdue_hold_seconds) == (0, 0.0)


def test_backlog_overdue_count_uses_the_partial_index(engine: Engine) -> None:
    """A scrape every 5 s must cost the same however many settled holds pile up."""
    with engine.connect() as conn:
        conn.execute(text("SET enable_seqscan = off"))
        plan = "\n".join(
            conn.execute(
                text(
                    "EXPLAIN SELECT count(*) FROM holds WHERE status = 'pending'"
                    " AND created_at < now() - make_interval(secs => 3600)"
                )
            ).scalars()
        )
    assert "ix_holds_pending_created_at" in plan


def test_metrics_endpoint_serves_overdue_holds_without_the_expiry_worker(
    client: TestClient, make_card: MakeCard, make_hold: MakeHold
) -> None:
    """The expiry worker serves no metrics, so the API reports what it has left
    undone; with the default 7-day window, an 8-day-old pending hold counts."""
    window = get_settings().hold_expiry_seconds
    make_hold(make_card(100_000), 1_000, window + 24 * 3600)

    families = {
        f.name: f for f in text_string_to_metric_families(client.get("/metrics").text)
    }

    assert families["authz_holds_overdue"].samples[0].value == 1
    overdue_age = families["authz_hold_oldest_overdue_seconds"].samples[0].value
    assert 24 * 3600 - 5 <= overdue_age < 24 * 3600 + 60


def test_collector_reports_the_backlog(engine: Engine, seed_events: SeedEvents) -> None:
    seed_events(2, 2)
    families = {
        f.name: f
        for f in BacklogCollector(
            engine, hold_expiry_seconds=HOLD_EXPIRY_SECONDS
        ).collect()
    }
    assert families["authz_outbox_unpublished"].samples[0].value == 2
    statuses = {
        s.labels["status"]: s.value
        for s in families["authz_webhook_deliveries"].samples
    }
    assert statuses == {"pending": 0, "dead": 0}
    assert families["authz_webhook_oldest_waiting_age_seconds"].samples[0].value > 0


def test_collector_yields_nothing_when_the_database_is_down(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The scrape still succeeds (the worker's counters are served); these
    series are just missing, rather than stale."""
    unreachable = create_engine(
        "postgresql+psycopg://nobody@127.0.0.1:1/none",
        connect_args={"connect_timeout": 1},
    )
    assert (
        list(
            BacklogCollector(
                unreachable, hold_expiry_seconds=HOLD_EXPIRY_SECONDS
            ).collect()
        )
        == []
    )
    assert "could not read the webhook backlog" in caplog.text


def test_serve_metrics_serves_counters_and_the_backlog(
    engine: Engine, seed_events: SeedEvents
) -> None:
    seed_events(1, 1)
    # A fresh registry: registering the collector on the default one would
    # leave it there for every later test in this process.
    registry = CollectorRegistry()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    serve_metrics(
        port, engine, hold_expiry_seconds=HOLD_EXPIRY_SECONDS, registry=registry
    )

    with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as r:
        body = r.read().decode()

    assert "authz_outbox_unpublished 1.0" in body
    assert 'authz_webhook_deliveries{status="pending"} 0.0' in body
