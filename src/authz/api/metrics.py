"""GET /metrics: the Prometheus scrape endpoint (design-notes/metrics.md).

Exempt from load shedding, excluded from tracing and quiet in the request
logs, like the health probes. A plain `def`, so FastAPI runs it in the
threadpool: in multiprocess mode it reads every worker's files, and the
backlog read is a database query, neither of which should block the event
loop.

It also serves the webhook backlog read from the database
(authz/backlog_metrics.py), so the delivery alerts keep working when every
delivery worker, and with it the worker's own /metrics, is gone
(design-notes/slos.md). That read uses its own small connection pool
(db.get_metrics_engine), not the request pool, so a scrape during an
overload doesn't queue behind swipes for a connection.
"""

from fastapi import APIRouter, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest

from authz import metrics
from authz.api.deps import MetricsSessionDep, SessionClosingRoute
from authz.backlog_metrics import FixedCollector, backlog_families
from authz.settings import get_settings

router = APIRouter(tags=["metrics"], route_class=SessionClosingRoute)


# include_in_schema=False: an operations endpoint, not part of the API
# contract in /docs.
@router.get("/metrics", include_in_schema=False)
def get_metrics(session: MetricsSessionDep) -> Response:
    """Every metric, in Prometheus's text format."""
    # The backlog goes in a registry of its own, built for this scrape: the
    # process metrics' registry may be the global default one, and adding a
    # collector to that on every request would pile them up. Two registries'
    # text output concatenated is still valid: each family appears once.
    backlog = CollectorRegistry(auto_describe=False)
    families = backlog_families(
        lambda: session, hold_expiry_seconds=get_settings().hold_expiry_seconds
    )
    backlog.register(FixedCollector(families))
    body = generate_latest(metrics.registry()) + generate_latest(backlog)
    return Response(body, media_type=CONTENT_TYPE_LATEST)
