"""FastAPI application entry point."""

import gc
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from sqlalchemy.exc import OperationalError

from authz import __version__, metrics
from authz.api import (
    advices,
    authorizations,
    cards,
    health,
    holds,
    investigation,
    reviews,
    webhooks,
)
from authz.api import metrics as metrics_route
from authz.api.access import ACCESS_ERRORS
from authz.api.errors import database_unavailable_handler
from authz.api.load_shedding import LoadShedMiddleware
from authz.api.middleware import RequestIdMiddleware
from authz.api.validation import ValidationResponse, validation_error_handler
from authz.logging import configure_logging
from authz.services.webhook_secrets import get_webhook_cipher
from authz.settings import get_api_credentials, get_settings
from authz.tracing import (
    EXCLUDED_URLS,
    configure_tracing_from,
    redact_api_url,
    shutdown_tracing,
)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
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

    Last, the objects built so far are frozen out of the garbage collector
    (freeze_startup_objects).
    """
    get_api_credentials()  # Fail startup before accepting traffic if keys are missing or invalid.
    get_webhook_cipher()  # Validate the storage key before accepting work.
    settings = get_settings()
    configure_logging(settings.log_level)
    configure_tracing_from(settings, "authz-api")
    if settings.gc_freeze_at_startup:
        freeze_startup_objects()
    try:
        yield
    finally:
        shutdown_tracing()
        metrics.mark_process_dead(os.getpid())


def freeze_startup_objects() -> None:
    """Move every object alive now into the GC's permanent generation.

    Python's cycle collector stops the whole process while it runs. A full
    (generation 2) collection walks every tracked object, and most of a
    worker's ~160,000 are startup objects that live as long as the process:
    modules, classes, functions, SQLAlchemy and Pydantic metadata. Under
    load each worker ran one about once a minute, and each paused the worker
    for 90-120 ms: every swipe it was serving waited that long, which is a
    p99 over 100 ms while the median stays near 20 ms.

    gc.freeze() takes those objects out of every later collection, so a full
    collection only walks what was allocated since. They were never going
    to be freed anyway. gc.collect() first, so garbage left over from
    startup is freed rather than frozen (frozen objects are never collected).
    Objects created later (the engine and its pool, caches, requests) are
    collected as usual. design-notes/optimization-pass.md, change 5.
    """
    gc.collect()
    gc.freeze()


# version= is what /docs and /openapi.json show (FastAPI's default is 0.1.0).
app = FastAPI(
    title="Card authorization service", version=__version__, lifespan=lifespan
)
# The middleware added last is the outermost. Load shedding goes first, so it
# runs inside RequestIdMiddleware: a shed 503 still gets an X-Request-ID and
# a "request completed" log line.
app.add_middleware(LoadShedMiddleware)
app.add_middleware(RequestIdMiddleware)
# A lost or refused database connection: a handled 500 with Retry-After,
# so uvicorn keeps the client's connection open (api/errors.py).
app.add_exception_handler(OperationalError, database_unavailable_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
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
    app,
    excluded_urls=EXCLUDED_URLS,
    server_request_hook=redact_api_url,
    exclude_spans=["receive", "send"],
)
BUSINESS_ERRORS = {
    **ACCESS_ERRORS,
    422: {"model": ValidationResponse, "description": "Request validation failed"},
}
app.include_router(cards.router, responses=BUSINESS_ERRORS)
app.include_router(authorizations.router, responses=BUSINESS_ERRORS)
app.include_router(holds.router, responses=BUSINESS_ERRORS)
app.include_router(advices.router, responses=BUSINESS_ERRORS)
app.include_router(reviews.router, responses=BUSINESS_ERRORS)
app.include_router(investigation.router, responses=BUSINESS_ERRORS)
app.include_router(webhooks.router, responses=BUSINESS_ERRORS)
app.include_router(health.router)
app.include_router(metrics_route.router)
