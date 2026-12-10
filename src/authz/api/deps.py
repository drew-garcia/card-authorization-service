"""Shared FastAPI dependencies, and the route class every router uses."""

import functools
import inspect
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import Depends
from fastapi.routing import APIRoute
from sqlmodel import Session

from authz.db import get_metrics_session, get_session

# Routes declare `session: SessionDep` to get one database session per request.
# Tests swap the session in through app.dependency_overrides[get_session].
SessionDep = Annotated[Session, Depends(get_session)]
# GET /metrics only: a session on its own small pool (db.get_metrics_engine).
MetricsSessionDep = Annotated[Session, Depends(get_metrics_session)]


class SessionClosingRoute(APIRoute):
    """An APIRoute whose sync endpoint closes its session before returning.

    Why: get_session's own cleanup (after its `yield`) only runs once FastAPI
    has built the response, and for a sync route FastAPI validates the return
    value in the threadpool (40 threads per worker). A session that still has
    a transaction open (any read, or a write that read a row back after its
    commit) holds a pooled connection (10 per worker) until then. Under a
    burst, every thread can be busy waiting for a connection while the
    requests holding the connections wait for a thread to build their
    response: nothing moves until the pool's 30 s timeout turns the waiters
    into 500s, and client retries keep it going. Closing the session in the
    endpoint's own thread hands the connection back before the request ever
    waits for another thread. design-notes/bugs.md, bug 1.

    Safe because every route returns a Pydantic model built inside the
    service, never a database row that would need the session to load.
    Closing twice is harmless: get_session's cleanup closes it again.

    Use it with APIRouter(route_class=SessionClosingRoute).
    """

    def __init__(self, path: str, endpoint: Callable[..., Any], **kwargs: Any) -> None:
        super().__init__(path, _close_sessions_on_return(endpoint), **kwargs)


def _close_sessions_on_return(endpoint: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a sync endpoint so every Session argument is closed when it returns.

    functools.wraps copies the name and docs and sets __wrapped__, which
    FastAPI follows to read the original signature (parameters, Depends,
    annotations), so the wrapper is invisible to request parsing and /docs.
    Async endpoints run on the event loop, not in the threadpool, so they are
    left as they are.
    """
    if inspect.iscoroutinefunction(endpoint):
        return endpoint

    @functools.wraps(endpoint)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return endpoint(*args, **kwargs)
        finally:
            # FastAPI passes every parameter by keyword.
            for value in kwargs.values():
                if isinstance(value, Session):
                    value.close()

    return wrapper
