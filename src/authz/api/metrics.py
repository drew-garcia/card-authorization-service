"""GET /metrics: the Prometheus scrape endpoint (design-notes/metrics.md).

Exempt from load shedding, excluded from tracing and quiet in the request
logs, like the health probes. A plain `def`, so FastAPI runs it in the
threadpool: in multiprocess mode it reads every worker's files, which is
file I/O that shouldn't block the event loop.
"""

from fastapi import APIRouter, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from authz import metrics

router = APIRouter(tags=["metrics"])


# include_in_schema=False: an operations endpoint, not part of the API
# contract in /docs.
@router.get("/metrics", include_in_schema=False)
def get_metrics() -> Response:
    """Every metric, in Prometheus's text format."""
    return Response(generate_latest(metrics.registry()), media_type=CONTENT_TYPE_LATEST)
