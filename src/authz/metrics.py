"""Prometheus metrics: what the dashboard shows (design-notes/metrics.md).

Every metric is a module-level object, created once at import. Code that
records something imports the object and calls .inc(), .observe() or
.set() on it; nothing here knows about HTTP or the database.

Labels are only ever small, closed sets (a decision, a decline reason, an
outcome, a status class, a circuit name). Never a card id, an endpoint id or
a URL: each distinct label value is its own time series, so an unbounded
label would grow Prometheus's memory without limit (and a URL can hold a
token).

Multiprocess mode: the API runs several uvicorn worker processes, and each
has its own copy of these objects. When PROMETHEUS_MULTIPROC_DIR is set
(Compose sets it for the api service) prometheus_client keeps every value in
a memory-mapped file in that directory, one file per process, and /metrics
adds them up across processes (see registry()). The variable is read when
prometheus_client is first imported, so it has to be in the environment
before the process starts, not set from Python. Unset (tests, native dev,
the delivery worker), values live in ordinary memory and the default
registry serves them.
"""

import os
from typing import Literal, get_args

from prometheus_client import (
    REGISTRY,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    multiprocess,
)
from prometheus_client.core import GaugeMetricFamily

from authz.schemas import Decision
from authz.services.backlog import Backlog

MULTIPROC_DIR_ENV = "PROMETHEUS_MULTIPROC_DIR"

# --- Authorizations (API) ----------------------------------------------------

# Every answer to POST /authorizations, retries of the same network_request_id
# included: a replay is answered from the stored row, and the route can't
# tell it from a new decision. So this counts answers, and a retry storm
# shows up as extra volume (design-notes/metrics.md).
DECISIONS = Counter(
    "authz_decisions",
    "Answers to POST /authorizations, by decision and decline reason "
    "(retries of a network_request_id included).",
    ["decision", "decline_reason"],
)

# Buckets in seconds. 1.0 is there on purpose: it is the network's timeout,
# so the dashboard can show the share of answers that arrived too late.
DECISION_DURATION = Histogram(
    "authz_decision_duration_seconds",
    "Time to decide a swipe: authorize() from the route, until it returns.",
    ["decision"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 0.75, 1.0, 1.5, 2.5, 5.0),
)
# Create both series at 0 now, rather than on the first swipe of each kind.
# A series that appears already holding a count has no earlier sample to
# take a rate() against, so the swipes before its first scrape would be
# missing from the latency SLO (design-notes/slos.md). typing.get_args
# reads the values out of the Literal, so the two lists can't drift.
for _decision in get_args(Decision):
    DECISION_DURATION.labels(decision=_decision)

# Requests answered 503 by the load shedder (api/load_shedding.py), by tier.
LOAD_SHED = Counter(
    "authz_load_shed",
    "Requests answered 503 because the process was at its in-flight cap.",
    ["tier"],
)

# The subset of those that were swipes (POST /authorizations). The network
# stands in for each one, so the decision SLO counts it as a bad event
# (design-notes/slos.md). Its own metric rather than a route label on
# LOAD_SHED: no label means the series exists at 0 from the start, so the
# SLO rule needs no `or vector(0)` for a process that has never shed.
DECISIONS_SHED = Counter(
    "authz_decisions_shed",
    "Swipes (POST /authorizations) answered 503 by the load shedder.",
)

# --- Circuit breakers (API) --------------------------------------------------

BREAKER_STATE_VALUES: dict[str, int] = {"closed": 0, "half_open": 1, "open": 2}

# One series per process in multiprocess mode ("liveall"): each uvicorn
# worker has its own breaker, and they don't share state. The dashboard
# takes the max (the worst process) and counts the open ones. "live" drops
# a process's series when it exits cleanly (mark_process_dead).
BREAKER_STATE = Gauge(
    "authz_circuit_breaker_state",
    "Circuit breaker state per process: 0 closed, 1 half-open, 2 open.",
    ["circuit"],
    multiprocess_mode="liveall",
)
BREAKER_TRANSITIONS = Counter(
    "authz_circuit_breaker_transitions",
    "Circuit breaker state changes, by the state entered.",
    ["circuit", "state"],
)

# --- Webhook delivery (delivery worker) -------------------------------------

WebhookOutcome = Literal["delivered", "failed"]

WEBHOOK_ATTEMPTS = Counter(
    "authz_webhook_attempts",
    "Webhook delivery attempts, by outcome and HTTP status class "
    "(error: no response at all).",
    ["outcome", "status_class"],
)

# From the event's created_at (when the swipe committed) to the endpoint's
# 2xx, retries and backoff included. Backoff is capped at an hour
# (DELIVERY_MAX_BACKOFF_SECONDS), so the buckets go that far.
WEBHOOK_EVENT_LAG = Histogram(
    "authz_webhook_event_lag_seconds",
    "Time from an event being written to its successful delivery.",
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 300, 900, 3600),
)

WEBHOOK_DEAD = Counter(
    "authz_webhook_dead",
    "Deliveries marked dead after their last allowed attempt.",
)


# --- Webhook backlog (from the database, on each scrape) --------------------


def backlog_families() -> tuple[
    GaugeMetricFamily, GaugeMetricFamily, GaugeMetricFamily
]:
    """The backlog metrics, empty: their names, types and help text."""
    return (
        GaugeMetricFamily(
            "authz_webhook_deliveries",
            "Webhook deliveries not delivered yet, by status (from the database).",
            labels=["status"],
        ),
        GaugeMetricFamily(
            "authz_outbox_unpublished",
            "Outbox events not yet fanned out to endpoints (from the database).",
        ),
        GaugeMetricFamily(
            "authz_webhook_oldest_waiting_age_seconds",
            "Age of the oldest event not yet delivered to every endpoint "
            "(0 when none waits).",
        ),
    )


def backlog_samples(backlog: Backlog) -> list[GaugeMetricFamily]:
    """The backlog metrics holding one reading.

    Served by both the delivery workers (workers/metrics.py) and the API
    (api/metrics.py): the alerts on late and dead deliveries must keep
    working while every delivery worker is stopped (design-notes/slos.md).
    """
    deliveries, unpublished, oldest = backlog_families()
    deliveries.add_metric(["pending"], backlog.pending_deliveries)
    deliveries.add_metric(["dead"], backlog.dead_deliveries)
    unpublished.add_metric([], backlog.unpublished_events)
    oldest.add_metric([], backlog.oldest_waiting_seconds)
    return [deliveries, unpublished, oldest]


def status_class(status_code: int | None) -> str:
    """'2xx', '4xx', ... for an HTTP status; 'error' when there was no response."""
    if status_code is None or not 100 <= status_code <= 599:
        return "error"
    return f"{status_code // 100}xx"


def registry() -> CollectorRegistry:
    """The registry /metrics should serve.

    In multiprocess mode, a fresh registry with a MultiProcessCollector, which
    reads every process's files on each scrape and sums them (the docs say
    to build it per request, not once). Otherwise the default registry, which
    holds this process's metrics.
    """
    if os.environ.get(MULTIPROC_DIR_ENV):
        fresh = CollectorRegistry()
        multiprocess.MultiProcessCollector(fresh)
        return fresh
    return REGISTRY


def mark_process_dead(pid: int) -> None:
    """Drop a stopping process's "live" gauges (no-op outside multiprocess mode).

    Counters and histograms keep the process's totals, which is right: what
    it counted still happened. Only the per-process breaker state goes.
    """
    if os.environ.get(MULTIPROC_DIR_ENV):
        multiprocess.mark_process_dead(pid)


__all__ = [
    "BREAKER_STATE",
    "BREAKER_STATE_VALUES",
    "BREAKER_TRANSITIONS",
    "DECISIONS",
    "DECISIONS_SHED",
    "DECISION_DURATION",
    "LOAD_SHED",
    "MULTIPROC_DIR_ENV",
    "WEBHOOK_ATTEMPTS",
    "WEBHOOK_DEAD",
    "WEBHOOK_EVENT_LAG",
    "backlog_families",
    "backlog_samples",
    "mark_process_dead",
    "registry",
    "status_class",
]
