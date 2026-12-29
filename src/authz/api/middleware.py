"""Request ID middleware: one ID per request, on every log line and the response.

A pure ASGI middleware (a class that wraps the app's `__call__`) rather than
Starlette's BaseHTTPMiddleware: it is cheaper, and it runs the rest of the
app in the same context, so the ContextVar it sets is seen by the route, its
dependencies and the threadpool the sync routes run in.
"""

import logging
import time

from opentelemetry import trace
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from authz.logging import bind_request_id, clean_request_id, new_request_id

REQUEST_ID_HEADER = "X-Request-ID"

logger = logging.getLogger(__name__)

# Container health checks and Prometheus call these every few seconds;
# logging each one at INFO would bury the real traffic. A failing one still
# logs at INFO.
QUIET_PATHS = frozenset({"/healthz", "/readyz", "/metrics"})


# Load shedding can respond before FastAPI selects a route. Preserve the
# fixed operation names used by the load and failure reports in that case.
_STATIC_PATHS = frozenset(
    {
        "/cards",
        "/authorizations",
        "/captures",
        "/reversals",
        "/advices",
        "/webhook-endpoints",
    }
)


def _log_path(scope: Scope) -> str:
    template = getattr(scope.get("route"), "path", None)
    if isinstance(template, str):
        return template
    path: str = scope["path"]
    return path if path in _STATIC_PATHS else "<unmatched>"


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
        # The FastAPI instrumentation's server span is open around this
        # middleware. Tagging it lets Jaeger find a trace by request ID
        # (search by tag authz.request_id=...). A no-op when tracing is off.
        trace.get_current_span().set_attribute("authz.request_id", request_id)
        # A one-item list so the nested function can update it (assigning a
        # plain variable inside send_with_id would make a new local one).
        # None until the response has started.
        status_code: list[int | None] = [None]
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
                logger.exception(
                    "request failed",
                    extra=_fields(scope, 500, started),
                )
                # Send the 500 here, through send_with_id, so it carries the
                # ID. Left to Starlette's ServerErrorMiddleware, which sits
                # outside this one, it would go out without the header.
                # That middleware sees the response has started, so it
                # doesn't send a second one; it only re-raises, for uvicorn
                # (and TestClient) to see the exception as before.
                if status_code[0] is None:
                    await _send_plain_500(send_with_id)
                raise
            # status_code is None only if the app returned without answering.
            final = status_code[0] if status_code[0] is not None else 500
            # Client errors (4xx) are a normal answer, logged at INFO; the
            # route logs a WARNING itself where one is worth a look.
            quiet = scope["path"] in QUIET_PATHS and final < 400
            logger.log(
                logging.DEBUG if quiet else logging.INFO,
                "request completed",
                extra=_fields(scope, final, started),
            )


async def _send_plain_500(send: Send) -> None:
    """The same bare 500 ServerErrorMiddleware sends outside debug mode."""
    body = b"Internal Server Error"
    await send(
        {
            "type": "http.response.start",
            "status": 500,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def _fields(scope: Scope, status: int, started: float) -> dict[str, object]:
    state = scope.get("state", {})
    return {
        **{
            k: state[k]
            for k in ("api_access", "api_client_id", "api_role")
            if k in state
        },
        "method": scope["method"],
        "path": _log_path(scope),
        "status": status,
        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
    }
