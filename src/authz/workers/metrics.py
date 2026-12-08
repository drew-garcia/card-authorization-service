"""Metrics for the worker processes: an HTTP endpoint and the backlog gauges.

The delivery worker is one process (with threads), so it needs no
multiprocess mode: start_http_server serves the default registry on its own
port from a daemon thread. Prometheus finds every replica through Docker's
DNS (docker/prometheus/prometheus.yml).
"""

import logging
from collections.abc import Iterable

from prometheus_client import REGISTRY, CollectorRegistry, start_http_server
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from sqlalchemy import Engine
from sqlmodel import Session

from authz.services.backlog import Backlog, read_backlog

logger = logging.getLogger(__name__)


def _families() -> tuple[GaugeMetricFamily, GaugeMetricFamily, GaugeMetricFamily]:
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


class BacklogCollector(Collector):
    """Reads the backlog from the database on every scrape.

    A custom collector rather than Gauges set by a loop: the value is always
    as fresh as the scrape, and nothing runs when nobody is scraping. If the
    database can't answer, the error is logged and these series are left out
    of that scrape; the worker's own counters are still served, and the gap
    shows on the dashboard instead of a stale number.
    """

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def describe(self) -> Iterable[GaugeMetricFamily]:
        # Without describe(), registering the collector would call collect()
        # (to learn its metric names), which queries the database at startup.
        return _families()

    def collect(self) -> Iterable[GaugeMetricFamily]:
        try:
            with Session(self._engine) as session:
                backlog = read_backlog(session)
        except Exception:
            logger.exception("could not read the webhook backlog for /metrics")
            return []
        return _to_families(backlog)


def _to_families(backlog: Backlog) -> Iterable[GaugeMetricFamily]:
    deliveries, unpublished, oldest = _families()
    deliveries.add_metric(["pending"], backlog.pending_deliveries)
    deliveries.add_metric(["dead"], backlog.dead_deliveries)
    unpublished.add_metric([], backlog.unpublished_events)
    oldest.add_metric([], backlog.oldest_waiting_seconds)
    return [deliveries, unpublished, oldest]


def serve_metrics(
    port: int, engine: Engine, registry: CollectorRegistry = REGISTRY
) -> None:
    """Add the backlog collector and serve /metrics on `port` (all interfaces)."""
    registry.register(BacklogCollector(engine))
    start_http_server(port, registry=registry)
    logger.info("serving metrics on port %d", port)


__all__ = ["BacklogCollector", "serve_metrics"]
