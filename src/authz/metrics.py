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
from typing import Literal

from prometheus_client import (
    REGISTRY,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    multiprocess,
)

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
# so the dashboard can show the share of answers that arrived too late. 0.1
# is the latency SLO's threshold (docker/prometheus/rules/slo.yml): the SLI
# counts the answers in that bucket, so removing it would break the SLO
# (tests/unit/test_alert_rules.py checks it's there).
DECISION_DURATION_BUCKETS = (
    0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 0.75, 1.0, 1.5, 2.5, 5.0,
)  # fmt: skip
DECISION_DURATION = Histogram(
    "authz_decision_duration_seconds",
    "Time to decide a swipe: authorize() from the route, until it returns.",
    ["decision"],
    buckets=DECISION_DURATION_BUCKETS,
)

# Requests answered 503 by the load shedder (api/load_shedding.py), by tier.
LOAD_SHED = Counter(
    "authz_load_shed",
    "Requests answered 503 because the process was at its in-flight cap.",
    ["tier"],
)

# --- Velocity checks (API) ---------------------------------------------------

# Every call to the Redis velocity check, by result: admitted, exceeded, or
# skipped (Redis wasn't asked or didn't answer; the swipe was decided on the
# balance alone and an approval flagged velocity_unchecked). reason says why
# a check was skipped: error, timeout or circuit_open; empty otherwise. The
# VelocityChecksSkipped alert reads the skipped share: while it is high,
# fraud limits are off for every card (design-notes/redis-failure-policy.md).
VelocityResult = Literal["admitted", "exceeded", "skipped"]

VELOCITY_CHECKS = Counter(
    "authz_velocity_checks",
    "Velocity checks against Redis, by result (admitted, exceeded, skipped) "
    "and, for skipped ones, why (error, timeout, circuit_open).",
    ["result", "reason"],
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
# (DELIVERY_MAX_BACKOFF_SECONDS), so the buckets go that far. 60 is the
# delivery SLO's threshold, like 0.1 above.
WEBHOOK_EVENT_LAG_BUCKETS = (
    0.05,
    0.1,
    0.25,
    0.5,
    1,
    2.5,
    5,
    10,
    30,
    60,
    300,
    900,
    3600,
)
WEBHOOK_EVENT_LAG = Histogram(
    "authz_webhook_event_lag_seconds",
    "Time from an event being written to its successful delivery.",
    buckets=WEBHOOK_EVENT_LAG_BUCKETS,
)

WEBHOOK_DEAD = Counter(
    "authz_webhook_dead",
    "Deliveries marked dead after their last allowed attempt.",
)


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
        # prometheus-client leaves this function's parameters unannotated.
        multiprocess.mark_process_dead(pid)  # pyright: ignore[reportUnknownMemberType]


__all__ = [
    "BREAKER_STATE",
    "BREAKER_STATE_VALUES",
    "BREAKER_TRANSITIONS",
    "DECISIONS",
    "DECISION_DURATION",
    "DECISION_DURATION_BUCKETS",
    "LOAD_SHED",
    "MULTIPROC_DIR_ENV",
    "VELOCITY_CHECKS",
    "WEBHOOK_ATTEMPTS",
    "WEBHOOK_DEAD",
    "WEBHOOK_EVENT_LAG",
    "WEBHOOK_EVENT_LAG_BUCKETS",
    "mark_process_dead",
    "registry",
    "status_class",
]
