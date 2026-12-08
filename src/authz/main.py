"""FastAPI application entry point."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from authz.api import advices, authorizations, cards, health, holds, webhooks
from authz.api.load_shedding import LoadShedMiddleware
from authz.api.middleware import RequestIdMiddleware
from authz.logging import configure_logging
from authz.settings import get_settings


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Runs once per process at startup (each uvicorn worker is a process).

    Logging is set up here rather than at import, so importing the app (as
    the tests do) doesn't take over the process's logging; it also runs
    after uvicorn has installed its own handlers, which it replaces.
    """
    configure_logging(get_settings().log_level)
    yield


app = FastAPI(title="Card authorization service", lifespan=lifespan)
# The middleware added last is the outermost. Load shedding goes first, so it
# runs inside RequestIdMiddleware: a shed 503 still gets an X-Request-ID and
# a "request completed" log line.
app.add_middleware(LoadShedMiddleware)
app.add_middleware(RequestIdMiddleware)
app.include_router(cards.router)
app.include_router(authorizations.router)
app.include_router(holds.router)
app.include_router(advices.router)
app.include_router(webhooks.router)
app.include_router(health.router)
