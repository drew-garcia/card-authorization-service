"""The webhook backlog as Prometheus gauges, for every process that serves /metrics.

Both the API (GET /metrics) and the delivery worker (its METRICS_PORT) serve
these. The API is the one that matters for alerting: when every delivery
worker is stopped, the worker's /metrics goes with it, and an alert built
only on series the worker serves would go quiet exactly when delivery has
stalled. The API keeps reporting the backlog from the database, so the
"delivery stalled" alert can fire (design-notes/slos.md).

Every process reports the same numbers (they come from the database), so
the rules and the dashboard take max() across them.
"""

import logging
from collections.abc import Callable, Iterable

from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from sqlmodel import Session

from authz.services.backlog import Backlog, read_backlog

logger = logging.getLogger(__name__)


def families() -> tuple[GaugeMetricFamily, GaugeMetricFamily, GaugeMetricFamily]:
    """The three backlog families, empty (describe() and collect() both use them)."""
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


def to_families(backlog: Backlog) -> list[GaugeMetricFamily]:
    deliveries, unpublished, oldest = families()
    deliveries.add_metric(["pending"], backlog.pending_deliveries)
    deliveries.add_metric(["dead"], backlog.dead_deliveries)
    unpublished.add_metric([], backlog.unpublished_events)
    oldest.add_metric([], backlog.oldest_waiting_seconds)
    return [deliveries, unpublished, oldest]


def backlog_families(open_session: Callable[[], Session]) -> list[GaugeMetricFamily]:
    """Read the backlog and return it as gauges; [] if the database can't answer.

    `open_session` returns a new session (the worker passes one built from its
    engine, the API one on its own scrape pool). On any error the series are left
    out of this scrape rather than served stale, and the rest of /metrics is
    still served: a scrape that fails outright would mark the whole target
    down and hide every other metric too.
    """
    try:
        with open_session() as session:
            backlog = read_backlog(session)
    except Exception:
        logger.exception("could not read the webhook backlog for /metrics")
        return []
    return to_families(backlog)


class FixedCollector(Collector):
    """A collector that serves families already built for this one scrape."""

    def __init__(self, collected: Iterable[GaugeMetricFamily]) -> None:
        self._collected = list(collected)

    def collect(self) -> Iterable[GaugeMetricFamily]:
        return self._collected


__all__ = ["FixedCollector", "backlog_families", "families", "to_families"]
