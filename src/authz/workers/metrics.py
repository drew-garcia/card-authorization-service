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

from authz.backlog_metrics import backlog_families, families

logger = logging.getLogger(__name__)


class BacklogCollector(Collector):
    """Reads the backlog from the database on every scrape.

    A custom collector rather than Gauges set by a loop: the value is always
    as fresh as the scrape, and nothing runs when nobody is scraping. If the
    database can't answer, the error is logged and these series are left out
    of that scrape; the worker's own counters are still served, and the gap
    shows on the dashboard instead of a stale number.
    """

    def __init__(self, engine: Engine, *, hold_expiry_seconds: int) -> None:
        self._engine = engine
        self._hold_expiry_seconds = hold_expiry_seconds

    def describe(self) -> Iterable[GaugeMetricFamily]:
        # Without describe(), registering the collector would call collect()
        # (to learn its metric names), which queries the database at startup.
        return families()

    def collect(self) -> Iterable[GaugeMetricFamily]:
        return backlog_families(
            lambda: Session(self._engine),
            hold_expiry_seconds=self._hold_expiry_seconds,
        )


def serve_metrics(
    port: int,
    engine: Engine,
    *,
    hold_expiry_seconds: int,
    registry: CollectorRegistry = REGISTRY,
) -> None:
    """Add the backlog collector and serve /metrics on `port` (all interfaces)."""
    registry.register(BacklogCollector(engine, hold_expiry_seconds=hold_expiry_seconds))
    start_http_server(port, registry=registry)
    logger.info("serving metrics on port %d", port)


__all__ = ["BacklogCollector", "serve_metrics"]
