"""Structured (JSON) logging with a request ID on every line.

One JSON object per line, so `jq` or any log store can filter on fields:

    {"ts": "...", "level": "INFO", "logger": "authz.api.authorizations",
     "msg": "authorization decided", "request_id": "3f9c...", "thread": "...",
     "authorization_id": "...", "decision": "approved", ...}

The request ID lives in a ContextVar. A ContextVar is like a global variable,
but each thread and each asyncio task sees its own value, and Starlette
copies the current context into the threadpool that runs sync routes. So the
middleware sets it once per request, and every log line written while that
request is handled (route, service, SQLAlchemy) picks it up without passing
it around. The outbox stores it on each event, so the delivery worker can set
it again when it sends that event: one ID follows a swipe end to end.

While a trace span is active (authz/tracing.py), each line also gets its
trace_id and span_id, so a log line leads straight to its trace in Jaeger.

The module is named authz.logging; that doesn't shadow the standard library's
`logging` because every import in this project is absolute (`import logging`
always means the stdlib one).
"""

import json
import logging
import re
import sys
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, TextIO
from uuid import uuid4

from opentelemetry import trace

# None outside a request (a worker's own start-up lines, for example).
request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

# Matches the outbox_events.request_id CHECK constraint.
MAX_REQUEST_ID_LENGTH = 128
# Letters, digits and a few separators: enough for UUIDs, ULIDs and most
# tracing IDs, and nothing that could forge a log line or a header.
# (Doubled braces in an f-string are literal braces: this is {1,128}.)
_REQUEST_ID_RE = re.compile(rf"[A-Za-z0-9._:-]{{1,{MAX_REQUEST_ID_LENGTH}}}")

# Attributes every LogRecord has. Anything else on a record came from
# `extra={...}` and is emitted as its own JSON field. color_message is an
# extra uvicorn adds: the same message with terminal colour codes.
_STANDARD_ATTRS = frozenset(
    logging.LogRecord("", 0, "", 0, "", None, None).__dict__
) | {"message", "asctime", "request_id", "color_message"}


def new_request_id() -> str:
    """A fresh random ID: 32 hex characters."""
    return uuid4().hex


def clean_request_id(value: str | None) -> str | None:
    """Return `value` if it is safe to trust as a request ID, else None.

    Callers send their own X-Request-ID so they can match our logs with
    theirs, but it is untrusted input: an overlong value or one with
    newlines or quotes is refused rather than logged or stored.
    """
    if value is not None and _REQUEST_ID_RE.fullmatch(value):
        return value
    return None


@contextmanager
def bind_request_id(request_id: str | None) -> Generator[None]:
    """Set the request ID for the code inside the `with`, then restore it.

    set() returns a token, and reset(token) puts back whatever was there
    before, so nested or reused threads never leak an old ID.
    """
    token = request_id_var.set(request_id)
    try:
        yield
    finally:
        request_id_var.reset(token)


class JsonFormatter(logging.Formatter):
    """Format a record as one line of JSON."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            # getattr: a record built by hand (not through a logger) may not
            # have gone through the record factory below.
            "request_id": getattr(record, "request_id", request_id_var.get()),
            "thread": record.threadName,
        }
        # Only on lines written inside a span: absent rather than null, so
        # existing lines and queries stay as they were.
        trace_id = getattr(record, "trace_id", None)
        if trace_id is not None:
            entry["trace_id"] = trace_id
            entry["span_id"] = getattr(record, "span_id", None)
        for key, value in record.__dict__.items():
            if key not in _STANDARD_ATTRS and key not in entry:
                entry[key] = value
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        if record.stack_info:
            entry["stack"] = self.formatStack(record.stack_info)
        # default=str turns UUIDs, datetimes and anything else into strings
        # instead of failing: a log call should never raise.
        return json.dumps(entry, default=str)


_base_factory = logging.getLogRecordFactory()


def _record_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
    """Stamp every record with the current request ID when it is created.

    A record factory rather than a logging.Filter: a filter on the root
    logger only sees records logged on the root logger itself, not those
    from child loggers like authz.api.authorizations, while every record,
    from any logger, is built by this factory. It also captures the ID at
    the moment of the call, in the caller's context.
    """
    record = _base_factory(*args, **kwargs)
    record.request_id = request_id_var.get()
    # The current span lives in a ContextVar too, so the same reasoning
    # holds. Hex, the form Jaeger shows and searches by. A span that isn't
    # sampled has a valid context but won't be in Jaeger, so it's left out.
    span_context = trace.get_current_span().get_span_context()
    if span_context.is_valid and span_context.trace_flags.sampled:
        record.trace_id = format(span_context.trace_id, "032x")
        record.span_id = format(span_context.span_id, "016x")
    return record


def configure_logging(level: str | int = "INFO", stream: TextIO | None = None) -> None:
    """Send every log line, ours and our libraries', to `stream` as JSON.

    Safe to call more than once (each call replaces the handler), which is
    what tests rely on to capture output into a StringIO.
    """
    logging.setLogRecordFactory(_record_factory)
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    for old in root.handlers[:]:
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(level)
    # uvicorn installs its own plain-text handlers before it imports the
    # app. Remove them so its lines (startup, errors) go through root as
    # JSON too. Its access log is switched off: RequestIdMiddleware writes a
    # richer line for every request, with the request ID.
    for name in ("uvicorn", "uvicorn.error"):
        uv = logging.getLogger(name)
        uv.handlers.clear()
        uv.propagate = True
    access = logging.getLogger("uvicorn.access")
    access.handlers.clear()
    access.propagate = False
    access.disabled = True
    # httpx logs every request at INFO; the delivery worker logs each
    # attempt itself, with more context.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)  # Also logs full URLs.
    logging.getLogger("httpcore").setLevel(logging.WARNING)


__all__ = [
    "MAX_REQUEST_ID_LENGTH",
    "JsonFormatter",
    "bind_request_id",
    "clean_request_id",
    "configure_logging",
    "new_request_id",
    "request_id_var",
]
