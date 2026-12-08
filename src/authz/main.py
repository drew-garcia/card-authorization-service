"""FastAPI application entry point."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

from authz import metrics
from authz.api import advices, authorizations, cards, health, holds, webhooks
from authz.api import metrics as metrics_route
from authz.api.load_shedding import LoadShedMiddleware
from authz.api.middleware import RequestIdMiddleware
from authz.logging import configure_logging
from authz.settings import get_settings
from authz.tracing import EXCLUDED_URLS, configure_tracing_from, shutdown_tracing


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Runs once per process at startup (each uvicorn worker is a process).

    Logging is set up here rather than at import, so importing the app (as
    the tests do) doesn't take over the process's logging; it also runs
    after uvicorn has installed its own handlers, which it replaces.

    Tracing too: each worker process needs its own exporter thread, and
    with `--workers` the lifespan runs in each one. After `yield` (shutdown)
    the spans still queued are flushed before the process exits.

    Metrics: on a clean shutdown the process drops its live gauges (the
    circuit breaker state), so a stopped worker doesn't linger on the
    dashboard as a breaker stuck in its last state. Its counters stay in
    the totals (design-notes/metrics.md).
    """
    settings = get_settings()
    configure_logging(settings.log_level)
    configure_tracing_from(settings, "authz-api")
    try:
        yield
    finally:
        shutdown_tracing()
        metrics.mark_process_dead(os.getpid())


app = FastAPI(title="Card authorization service", lifespan=lifespan)
# The middleware added last is the outermost. Load shedding goes first, so it
# runs inside RequestIdMiddleware: a shed 503 still gets an X-Request-ID and
# a "request completed" log line.
app.add_middleware(LoadShedMiddleware)
app.add_middleware(RequestIdMiddleware)
# A server span per request, continuing the caller's trace when it sends a
# W3C traceparent. Added here, at import: middleware can't be added once the
# app has started. Until configure_tracing installs a provider (in the
# lifespan, or never when tracing is off), its tracer is a no-op proxy. The
# instrumentation wraps the whole middleware stack, so the span is open
# around RequestIdMiddleware (which tags it with the request ID) and a shed
# 503 is traced too.
# exclude_spans: no extra span per ASGI message ("http receive", two "http
# send"s per response). They add nothing the server span doesn't show and
# would more than double the spans a request exports.
FastAPIInstrumentor.instrument_app(
    app, excluded_urls=EXCLUDED_URLS, exclude_spans=["receive", "send"]
)
app.include_router(cards.router)
app.include_router(authorizations.router)
app.include_router(holds.router)
app.include_router(advices.router)
app.include_router(webhooks.router)
app.include_router(health.router)
app.include_router(metrics_route.router)
