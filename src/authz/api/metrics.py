"""GET /metrics: the Prometheus scrape endpoint (design-notes/metrics.md).

Exempt from load shedding, excluded from tracing and quiet in the request
logs, like the health probes. A plain `def`, so FastAPI runs it in the
threadpool: in multiprocess mode it reads every worker's files, which is
file I/O that shouldn't block the event loop.

It also serves the webhook backlog, read from the database, as the delivery
workers do. The alerts on late and dead deliveries are built on it, and
they have to keep firing while every delivery worker is stopped, when the
workers' own scrape targets are gone (design-notes/slos.md).
"""

import logging
from collections.abc import Iterable
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from sqlmodel import Session

from authz import metrics
from authz.db import get_metrics_session
from authz.services.backlog import Backlog, read_backlog

logger = logging.getLogger(__name__)

router = APIRouter(tags=["metrics"])

# Its own one-connection engine, not the request pool (see get_metrics_engine).
MetricsSessionDep = Annotated[Session, Depends(get_metrics_session)]


class _Reading(Collector):
    """Serves one backlog reading taken for this scrape."""

    def __init__(self, backlog: Backlog) -> None:
        self._backlog = backlog

    def collect(self) -> Iterable[GaugeMetricFamily]:
        return metrics.backlog_samples(self._backlog)


def _backlog_text(session: Session) -> bytes:
    """The backlog in the text format, or nothing if the database can't say.

    Like the worker's collector: on any error the series are left out of
    this scrape (a gap, not a stale number) and the rest is still served.
    """
    try:
        backlog = read_backlog(session)
    except Exception:
        logger.exception("could not read the webhook backlog for /metrics")
        return b""
    # A registry of its own, per scrape: registering on the default one
    # would make every later scrape (and test) query through it.
    reading = CollectorRegistry()
    reading.register(_Reading(backlog))
    return generate_latest(reading)


# include_in_schema=False: an operations endpoint, not part of the API
# contract in /docs.
@router.get("/metrics", include_in_schema=False)
def get_metrics(session: MetricsSessionDep) -> Response:
    """Every metric, in Prometheus's text format.

    Two registries' output, one after the other. That is valid text format
    because they share no metric names.
    """
    body = generate_latest(metrics.registry()) + _backlog_text(session)
    return Response(body, media_type=CONTENT_TYPE_LATEST)
