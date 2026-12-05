"""Request ID middleware: one ID per request, on every log line and the response.

A pure ASGI middleware (a class that wraps the app's `__call__`) rather than
Starlette's BaseHTTPMiddleware: it is cheaper, and it runs the rest of the
app in the same context, so the ContextVar it sets is seen by the route, its
dependencies and the threadpool the sync routes run in.
"""

import logging
import time

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from authz.logging import bind_request_id, clean_request_id, new_request_id

REQUEST_ID_HEADER = "X-Request-ID"

logger = logging.getLogger(__name__)

# Container health checks call these every few seconds; logging each one at
# INFO would bury the real traffic. A failing probe still logs at INFO.
QUIET_PATHS = frozenset({"/healthz", "/readyz"})


class RequestIdMiddleware:
    """Bind a request ID for each HTTP request, echo it, and log the outcome.

    The ID is the caller's X-Request-ID when it is a safe value (see
    clean_request_id), so a network or the simulator can match its logs
    with ours; otherwise a new random one.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Lifespan and websocket messages pass straight through.
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = None
        for name, value in scope["headers"]:
            if name == b"x-request-id":
                incoming = value.decode("latin-1")
                break
        request_id = clean_request_id(incoming) or new_request_id()
        # A one-item list so the nested function can update it (assigning a
        # plain variable inside send_with_id would make a new local one).
        status_code = [500]
        started = time.perf_counter()

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                status_code[0] = message["status"]
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        with bind_request_id(request_id):
            try:
                await self.app(scope, receive, send_with_id)
            except Exception:
                # The 500 itself is sent by Starlette's ServerErrorMiddleware,
                # which sits outside this one; log it here, with the ID.
                logger.exception(
                    "request failed",
                    extra=_fields(scope, 500, started),
                )
                raise
            # Client errors (4xx) are a normal answer, logged at INFO; the
            # route logs a WARNING itself where one is worth a look.
            quiet = scope["path"] in QUIET_PATHS and status_code[0] < 400
            logger.log(
                logging.DEBUG if quiet else logging.INFO,
                "request completed",
                extra=_fields(scope, status_code[0], started),
            )


def _fields(scope: Scope, status: int, started: float) -> dict[str, object]:
    return {
        "method": scope["method"],
        "path": scope["path"],
        "status": status,
        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
    }
