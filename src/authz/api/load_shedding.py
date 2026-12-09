"""Load shedding: cap the requests in flight per process, answer 503 when full.

A card network waits about 1 s for an answer, then retries or stands in.
Without a cap, a process accepts every request in a flood, and they all slow
down together: each one waits for the CPU, a threadpool thread and a pooled
database connection, until almost none is answered in time and the network's
retries multiply the load (design-notes/bugs.md, run r050). With a cap, the
requests it accepts stay fast, and the rest get a 503 in about a millisecond,
early enough for the network to retry elsewhere or stand in.

Three tiers (see classify):

- exempt: the health probes. Never shed and not counted, so a flood can't
  get the container restarted or pulled from the load balancer, which would
  only make the overload worse.
- critical: advices, captures and reversals settle money the network has
  already approved or moved. They may use every slot.
- sheddable: everything else, new swipes included. They may use all but
  load_shed_reserved_slots, which stay free for the critical ones.

The cap is per process: with `uvicorn --workers 4` the whole API accepts up
to 4 x max_in_flight_requests at once. design-notes/load-shedding.md has the
reasoning behind the numbers and why this isn't uvicorn's --limit-concurrency.
"""

import json
from enum import Enum

from starlette.types import ASGIApp, Receive, Scope, Send

from authz import metrics
from authz.settings import get_settings

# Never shed, never counted (see the module docstring).
# /metrics too: a scrape that got shed would blind the dashboard exactly
# while the API is overloaded, which is when it matters most.
EXEMPT_PATHS = frozenset({"/healthz", "/readyz", "/metrics"})
# (method, path) pairs that may use the reserved slots.
CRITICAL_ROUTES = frozenset(
    {("POST", "/advices"), ("POST", "/captures"), ("POST", "/reversals")}
)

SHED_DETAIL = "server overloaded, retry later"
# Pre-encoded once: building the 503 should cost as little as possible, since
# a process sheds exactly when it is short of CPU.
_SHED_BODY = json.dumps({"detail": SHED_DETAIL}).encode()
_SHED_HEADERS = [
    (b"content-type", b"application/json"),
    (b"content-length", str(len(_SHED_BODY)).encode()),
    # Seconds. Advisory: a network decides its own retry timing.
    (b"retry-after", b"1"),
]


class Tier(Enum):
    EXEMPT = "exempt"
    CRITICAL = "critical"
    SHEDDABLE = "sheddable"


def classify(method: str, path: str) -> Tier:
    """Which tier a request is in, from its method and path alone."""
    if path in EXEMPT_PATHS:
        return Tier.EXEMPT
    if (method, path) in CRITICAL_ROUTES:
        return Tier.CRITICAL
    return Tier.SHEDDABLE


def is_decision(method: str, path: str) -> bool:
    """A swipe: shedding it costs the decision SLO (design-notes/slos.md)."""
    return method == "POST" and path == "/authorizations"


class LoadShedMiddleware:
    """Answer 503 at once when this process already has too many requests in flight.

    A pure ASGI middleware, like RequestIdMiddleware: it decides before the
    request body is read and before any route, dependency or database
    session runs, so a shed request has no side effects and the network can
    safely retry it with the same ID. Add it before RequestIdMiddleware (the
    middleware added last is the outermost), so a 503 still carries
    X-Request-ID and is logged as "request completed".

    The limits come from the settings on the first request, not at import:
    importing the app must not need DATABASE_URL (see db.py). Tests pass
    them to the constructor instead.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_in_flight: int | None = None,
        reserved_slots: int | None = None,
        enabled: bool | None = None,
    ) -> None:
        self.app = app
        self._max_in_flight = max_in_flight
        self._reserved_slots = reserved_slots
        self._enabled = enabled
        # Requests in flight (exempt ones aren't counted). A plain int with no
        # lock: every ASGI call runs on this process's one event loop thread,
        # and nothing is awaited between reading it and increasing it, so no
        # other request can run in between. (The routes themselves run in a
        # threadpool, but this code never does.)
        self.in_flight = 0
        # Requests answered with 503 since the process started, for tests;
        # the authz_load_shed_total metric counts them too.
        self.shed_count = 0

    def _load_limits(self) -> None:
        if (
            self._max_in_flight is None
            or self._reserved_slots is None
            or self._enabled is None
        ):
            settings = get_settings()
            if self._max_in_flight is None:
                self._max_in_flight = settings.max_in_flight_requests
            if self._reserved_slots is None:
                self._reserved_slots = settings.load_shed_reserved_slots
            if self._enabled is None:
                self._enabled = settings.load_shedding_enabled

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        self._load_limits()
        assert self._max_in_flight is not None and self._reserved_slots is not None
        tier = classify(scope["method"], scope["path"])
        if not self._enabled or tier is Tier.EXEMPT:
            await self.app(scope, receive, send)
            return

        limit = self._max_in_flight
        if tier is Tier.SHEDDABLE:
            limit -= self._reserved_slots
        if self.in_flight >= limit:
            self.shed_count += 1
            metrics.LOAD_SHED.labels(tier=tier.value).inc()
            if is_decision(scope["method"], scope["path"]):
                metrics.DECISIONS_SHED.inc()
            await _send_503(send)
            return

        self.in_flight += 1
        try:
            await self.app(scope, receive, send)
        finally:
            # Also on an exception or a client that went away: the slot is
            # freed when the route has finished its work, not when the client
            # stops waiting, because until then the work still uses a thread
            # and a connection.
            self.in_flight -= 1


async def _send_503(send: Send) -> None:
    await send({"type": "http.response.start", "status": 503, "headers": _SHED_HEADERS})
    await send({"type": "http.response.body", "body": _SHED_BODY})
