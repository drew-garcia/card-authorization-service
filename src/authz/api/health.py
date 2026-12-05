"""Liveness and readiness probes, for Docker health checks and load balancers.

/healthz answers as long as the process serves requests and never touches
the database, so a database outage doesn't get every API container restarted
(restarting wouldn't fix the database). /readyz also checks the database:
it is what the compose health check and anything routing traffic should use.
"""

from fastapi import APIRouter, Response, status

from authz.api.deps import SessionClosingRoute, SessionDep
from authz.services import health

router = APIRouter(tags=["health"], route_class=SessionClosingRoute)


@router.get("/healthz")
def healthz() -> dict[str, str]:
    """The process is up."""
    return {"status": "ok"}


@router.get("/readyz")
def readyz(session: SessionDep, response: Response) -> dict[str, str]:
    """The process is up and can reach the database; 503 otherwise."""
    if health.database_ok(session):
        return {"status": "ok"}
    response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {"status": "database unavailable"}
