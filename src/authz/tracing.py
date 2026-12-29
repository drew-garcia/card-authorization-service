"""OpenTelemetry tracing: setup, sampling, and trace context on outbox events.

One trace per swipe: the API's server span, its SQL and Redis calls, and,
seconds or minutes later, the delivery worker's webhook POST and the
customer's handling of it. The API and the worker are different processes
with the database in between, so the context can't flow through memory. The
outbox stores it on each event instead (traceparent and tracestate columns,
written in the same INSERT as the event), and the worker resumes it before
it sends. It works the same way as request_id (authz/logging.py), with
spans instead of log lines. design-notes/tracing.md has the reasoning.

Tracing is off unless OTEL_EXPORTER_OTLP_ENDPOINT is set: with no
TracerProvider configured, every OpenTelemetry API call is a cheap no-op, so
the tests and native dev pay nothing for the instrumentation calls.
"""

import logging
import os
import socket
from collections.abc import Mapping, Sequence
from urllib.parse import urlsplit

import httpx
from opentelemetry import context as otel_context
from opentelemetry import metrics, trace
from opentelemetry.context import Context
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor, RequestInfo
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.sqlalchemy.engine import (  # pyright: ignore[reportMissingTypeStubs]
    EngineTracer,  # the package has no py.typed marker, so pyright has no types
)
from opentelemetry.sdk.resources import (
    SERVICE_INSTANCE_ID,
    SERVICE_NAME,
    SERVICE_VERSION,
    Resource,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import (
    Decision,
    ParentBased,
    Sampler,
    SamplingResult,
    TraceIdRatioBased,
)
from opentelemetry.trace import Link, SpanKind
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from opentelemetry.trace.span import Span, TraceState
from opentelemetry.util.types import Attributes
from sqlalchemy import Engine

from authz import __version__
from authz.settings import Settings

logger = logging.getLogger(__name__)

# The tracer our own spans come from (webhook.deliver, hold_expiry.batch).
# get_tracer before a provider is set returns a proxy that starts using the
# real provider once configure_tracing installs it, so a module-level
# tracer is fine.
tracer = trace.get_tracer("authz")

# Health checks and Prometheus scrapes every few seconds would each be a
# trace; nobody wants those. A comma-separated list of regexes, as the
# FastAPI instrumentation expects.
EXCLUDED_URLS = "/healthz,/readyz,/metrics"

# Database guards on outbox_events (see the migration). traceparent is 55
# characters in version 00 of the W3C format; later versions may append
# fields, so the column leaves room. tracestate is capped at 512 by the spec.
MAX_TRACEPARENT_LENGTH = 128
MAX_TRACESTATE_LENGTH = 512

# Only W3C trace context, never the global propagator. The global default
# also carries `baggage`: arbitrary key-value pairs a caller can send in a
# header. Injecting with it would copy whatever the network put there into
# the database and on to every customer's webhook.
_propagator = TraceContextTextMapPropagator()

_provider: TracerProvider | None = None


class DropParentlessClientSpans(Sampler):
    """Drop root spans of kind CLIENT; hand every other root to `delegate`.

    A CLIENT span (an SQL query, a Redis call, an outgoing HTTP request)
    with no parent is background noise: the delivery threads poll the
    database every second, and each of those queries would otherwise be a
    one-span trace burying the swipes. Inside a request or a delivery the
    same calls have a parent, and ParentBased (around this) follows the
    parent's decision, so they are kept.
    """

    def __init__(self, delegate: Sampler) -> None:
        self._delegate = delegate

    def should_sample(
        self,
        parent_context: Context | None,
        trace_id: int,
        name: str,
        kind: SpanKind | None = None,
        attributes: Attributes = None,
        links: Sequence[Link] | None = None,
        trace_state: TraceState | None = None,
    ) -> SamplingResult:
        if kind == SpanKind.CLIENT:
            return SamplingResult(Decision.DROP)
        return self._delegate.should_sample(
            parent_context, trace_id, name, kind, attributes, links, trace_state
        )

    def get_description(self) -> str:
        return f"DropParentlessClientSpans{{{self._delegate.get_description()}}}"


def make_sampler(ratio: float) -> Sampler:
    """Children follow their parent; roots: no CLIENT spans, then `ratio`.

    Following the parent is what keeps a trace whole: if the authorization
    was sampled, so are its webhook deliveries (their parent is the stored
    context), and if it wasn't, none of them are.
    """
    return ParentBased(root=DropParentlessClientSpans(TraceIdRatioBased(ratio)))


def make_resource(service_name: str) -> Resource:
    """What every span from this process says about where it came from."""
    return Resource.create(
        {
            SERVICE_NAME: service_name,
            # Which release made a span: Jaeger shows it, so a trace from
            # before and after a deploy can be told apart.
            SERVICE_VERSION: __version__,
            # Tells apart the four API worker processes, and the replicas.
            SERVICE_INSTANCE_ID: f"{socket.gethostname()}-{os.getpid()}",
        }
    )


def configure_tracing(
    endpoint: str | None, service_name: str, sample_ratio: float = 1.0
) -> bool:
    """Install the process's TracerProvider, exporting to OTLP over HTTP.

    Call once per process, after any fork (uvicorn runs the lifespan in each
    worker process). Returns False, and installs nothing, when `endpoint` is
    empty. Spans go out from a background thread in batches; when the
    collector is down or slow, the queue fills and spans are dropped, never
    the request that made them.
    """
    global _provider  # assigning a module-level name inside a function needs this
    if not endpoint:
        return False
    if _provider is not None:
        return True
    # Imported here so that a process without tracing never loads the
    # exporter (and its protobuf modules).
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    provider = TracerProvider(
        resource=make_resource(service_name), sampler=make_sampler(sample_ratio)
    )
    # The OTEL_EXPORTER_OTLP_ENDPOINT env var means the collector's base URL,
    # and the SDK appends /v1/traces to it; a URL passed to the constructor
    # is used as is. Appending it here keeps the variable's standard meaning.
    traces_url = f"{endpoint.rstrip('/')}/v1/traces"
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=traces_url))
    )
    trace.set_tracer_provider(provider)
    _provider = provider
    # Patches the redis client class, so every Redis call is a span.
    RedisInstrumentor().instrument(tracer_provider=provider)  # pyright: ignore[reportUnknownMemberType]  # untyped **kwargs
    logger.info(
        "tracing to %s as %s, sampling %g of new traces",
        traces_url,
        service_name,
        sample_ratio,
    )
    return True


def configure_tracing_from(settings: Settings, default_service_name: str) -> bool:
    """configure_tracing with the values from settings (OTEL_* variables)."""
    return configure_tracing(
        settings.otel_exporter_otlp_endpoint,
        settings.otel_service_name or default_service_name,
        settings.tracing_sample_ratio,
    )


def shutdown_tracing() -> None:
    """Flush the spans still queued, then stop exporting. Safe to call twice."""
    global _provider
    if _provider is not None:
        _provider.shutdown()
        _provider = None


def instrument_engine(engine: Engine) -> None:
    """A span for every SQL statement this engine runs.

    Attaches listeners to this one engine rather than calling
    SQLAlchemyInstrumentor().instrument(), which patches create_engine
    process-wide: sqlmodel imports create_engine before that patch could
    run, and the instrumentor only ever instruments once per process, while
    tests dispose of the engine and build new ones. The meter is the global
    no-op one: metrics come later. Statements are recorded with their
    placeholders, never their values.
    """
    meter = metrics.get_meter("authz.db")
    connections = meter.create_up_down_counter("db.client.connections.usage")
    EngineTracer(
        trace.get_tracer("opentelemetry.instrumentation.sqlalchemy"),
        engine,
        connections,
    )


def redact_api_url(span: Span, _scope: Mapping[str, object]) -> None:
    """Keep FastAPI's route template and drop raw URL values on server spans."""
    if not span.is_recording():
        return
    # OpenTelemetry can emit either convention or both during migration.
    recorded: Mapping[str, object] = getattr(span, "attributes", None) or {}
    for key in ("http.url", "http.target", "url.full", "url.path", "url.query"):
        if key in recorded:
            span.set_attribute(key, "[redacted]")


def safe_url(url: str) -> str:
    """Only scheme, host and port: what a span may say about a webhook URL.

    Customers choose their webhook URLs, and those often carry a secret,
    in the query string (?token=...) or in the path (Slack-style hook URLs).
    The delivery logs record the endpoint id instead, and so do the spans.
    """
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:  # an IPv6 address goes back in brackets
        host = f"[{host}]"
    port = f":{parts.port}" if parts.port is not None else ""
    return f"{parts.scheme}://{host}{port}"


def _redact_url_hook(span: Span, request: RequestInfo) -> None:
    """httpx request hook: replace the URL the instrumentation recorded.

    The instrumentation sets the full URL (minus any user:password) when it
    starts the span; this runs right after and overwrites it. Both
    attribute names: http.url is the old semantic convention, url.full the
    new one, and which is used depends on OTEL_SEMCONV_STABILITY_OPT_IN.
    """
    if not span.is_recording():
        return
    redacted = safe_url(str(request.url))
    recorded: Mapping[str, object] = getattr(span, "attributes", None) or {}
    for key in ("http.url", "url.full"):
        if key in recorded:
            span.set_attribute(key, redacted)


def instrument_httpx_client(
    client: httpx.Client, tracer_provider: trace.TracerProvider | None = None
) -> None:
    """Trace this client's requests and send W3C traceparent with each one.

    tracer_provider: the global one (configure_tracing's) unless a test
    passes its own.
    """
    HTTPXClientInstrumentor.instrument_client(
        client, tracer_provider=tracer_provider, request_hook=_redact_url_hook
    )


def inject_trace_context() -> tuple[str | None, str | None]:
    """The current span's (traceparent, tracestate), for an outbox event.

    (None, None) when there is no span, or tracing is off. An unsampled span
    is stored too: its traceparent says "not sampled", so the delivery is
    left unsampled as well instead of starting a trace of its own.
    """
    carrier: dict[str, str] = {}
    _propagator.inject(carrier)
    traceparent = carrier.get("traceparent")
    tracestate = carrier.get("tracestate")
    if traceparent is not None and len(traceparent) > MAX_TRACEPARENT_LENGTH:
        traceparent, tracestate = None, None
    if tracestate is not None and len(tracestate) > MAX_TRACESTATE_LENGTH:
        tracestate = None
    return traceparent, tracestate


def extract_trace_context(traceparent: str | None, tracestate: str | None) -> Context:
    """A Context whose current span is the stored one, to parent a new span on.

    A missing or malformed traceparent gives an empty context: the span
    started from it is a new root, never an error.
    """
    carrier: dict[str, str] = {}
    if traceparent:
        carrier["traceparent"] = traceparent
        if tracestate:
            carrier["tracestate"] = tracestate
    # An explicit empty Context, not the caller's current one: whatever span
    # happens to be active in the worker thread must not become the parent.
    return _propagator.extract(carrier, context=otel_context.Context())


__all__ = [
    "EXCLUDED_URLS",
    "MAX_TRACEPARENT_LENGTH",
    "MAX_TRACESTATE_LENGTH",
    "DropParentlessClientSpans",
    "configure_tracing",
    "configure_tracing_from",
    "extract_trace_context",
    "inject_trace_context",
    "instrument_engine",
    "instrument_httpx_client",
    "make_sampler",
    "redact_api_url",
    "safe_url",
    "shutdown_tracing",
    "tracer",
]
