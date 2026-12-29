"""Tracing helpers: the sampler, trace context in and out of the outbox, URL redaction.

Most tests build their own TracerProvider and start spans from it directly:
a span made current with start_as_current_span is current whatever the
global provider is, so they don't depend on the session-wide `spans` fixture.
"""

from collections.abc import Iterator

import httpx
import pytest
from opentelemetry import baggage, context, trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import Decision
from opentelemetry.trace import SpanContext, SpanKind
from pydantic import ValidationError

from authz.settings import Settings
from authz.tracing import (
    MAX_TRACESTATE_LENGTH,
    configure_tracing,
    configure_tracing_from,
    extract_trace_context,
    inject_trace_context,
    instrument_httpx_client,
    make_sampler,
    redact_api_url,
    safe_url,
)

TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"


@pytest.fixture
def local() -> Iterator[tuple[TracerProvider, InMemorySpanExporter]]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=make_sampler(1.0))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    yield provider, exporter
    provider.shutdown()


# --- Sampler ----------------------------------------------------------------


def _ctx(span: ReadableSpan) -> SpanContext:
    """A finished span's context (Optional in the SDK's types, never None here)."""
    ctx = span.context
    assert ctx is not None
    return ctx


def _decide(kind: SpanKind, parent: context.Context | None = None) -> Decision:
    return (
        make_sampler(1.0)
        .should_sample(parent, trace_id=0xABC, name="x", kind=kind)
        .decision
    )


@pytest.mark.parametrize(
    "kind", [SpanKind.SERVER, SpanKind.INTERNAL, SpanKind.CONSUMER]
)
def test_roots_that_are_not_clients_are_sampled(kind: SpanKind) -> None:
    assert _decide(kind) == Decision.RECORD_AND_SAMPLE


def test_a_parentless_client_span_is_dropped() -> None:
    """A worker's poll query, or a health check's ping: no trace of its own."""
    assert _decide(SpanKind.CLIENT) == Decision.DROP


def test_a_client_span_inside_a_sampled_trace_is_kept() -> None:
    parent = extract_trace_context(TRACEPARENT, None)
    assert _decide(SpanKind.CLIENT, parent) == Decision.RECORD_AND_SAMPLE


def test_a_child_of_an_unsampled_parent_is_not_sampled() -> None:
    """A delivery follows its authorization's decision, even as a root kind."""
    parent = extract_trace_context(TRACEPARENT[:-2] + "00", None)
    assert _decide(SpanKind.CONSUMER, parent) == Decision.DROP


def test_ratio_zero_samples_no_new_traces() -> None:
    sampler = make_sampler(0.0)
    result = sampler.should_sample(None, 0xABC, "x", SpanKind.SERVER)
    assert result.decision == Decision.DROP


# --- Trace context on events --------------------------------------------------


def test_no_span_means_no_trace_context() -> None:
    assert inject_trace_context() == (None, None)


def test_inject_then_extract_round_trips_the_span(
    local: tuple[TracerProvider, InMemorySpanExporter],
) -> None:
    provider, exporter = local
    tracer = provider.get_tracer("test")
    with tracer.start_as_current_span("request") as span:
        traceparent, tracestate = inject_trace_context()
    assert traceparent is not None
    assert tracestate is None  # nobody set one

    # Later, in another thread or process: a child of the stored span.
    with tracer.start_as_current_span(
        "deliver", context=extract_trace_context(traceparent, tracestate)
    ) as child:
        pass
    [_request, deliver] = exporter.get_finished_spans()
    assert child.get_span_context().trace_id == span.get_span_context().trace_id
    assert deliver.parent is not None
    assert deliver.parent.span_id == span.get_span_context().span_id


def test_baggage_is_never_stored(
    local: tuple[TracerProvider, InMemorySpanExporter],
) -> None:
    """A caller's baggage header must not reach the database or the webhooks."""
    provider, _ = local
    token = context.attach(baggage.set_baggage("user", "alice@example.com"))
    try:
        with provider.get_tracer("test").start_as_current_span("request"):
            traceparent, tracestate = inject_trace_context()
    finally:
        context.detach(token)
    assert traceparent is not None
    assert "alice" not in traceparent
    assert tracestate is None


def test_an_oversized_tracestate_is_dropped_but_the_trace_kept(
    local: tuple[TracerProvider, InMemorySpanExporter],
) -> None:
    provider, _ = local
    # A caller's tracestate is carried on its span context.
    long_state = ",".join(f"k{i}=v{'x' * 20}" for i in range(30))
    parent = extract_trace_context(TRACEPARENT, long_state)
    with provider.get_tracer("test").start_as_current_span("request", context=parent):
        traceparent, tracestate = inject_trace_context()
    assert traceparent is not None
    assert len(long_state) > MAX_TRACESTATE_LENGTH
    assert tracestate is None


def test_the_stored_span_becomes_the_parent_not_the_threads_current_one(
    local: tuple[TracerProvider, InMemorySpanExporter],
) -> None:
    provider, _ = local
    tracer = provider.get_tracer("test")
    with tracer.start_as_current_span("unrelated batch") as unrelated:
        ctx = extract_trace_context(TRACEPARENT, None)
        with tracer.start_as_current_span("deliver", context=ctx) as child:
            pass
    assert child.get_span_context().trace_id == 0x0AF7651916CD43DD8448EB211C80319C
    assert child.get_span_context().trace_id != unrelated.get_span_context().trace_id


@pytest.mark.parametrize(
    "stored", [None, "", "garbage", "00-zz-yy-01", "ff-" + "0" * 50]
)
def test_a_missing_or_malformed_traceparent_gives_a_new_root(
    stored: str | None,
) -> None:
    ctx = extract_trace_context(stored, "a=b")
    assert not trace.get_current_span(ctx).get_span_context().is_valid


# --- URL redaction --------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://hooks.example.com/services/T0/B0/s3cr3t",
            "https://hooks.example.com",
        ),
        (
            "http://user:pw@customer.test:9000/events?token=abc",
            "http://customer.test:9000",
        ),
        ("http://[::1]:8080/x", "http://[::1]:8080"),
    ],
)
def test_safe_url_keeps_only_scheme_host_and_port(url: str, expected: str) -> None:
    assert safe_url(url) == expected


def test_the_http_client_span_never_records_the_webhook_path_or_query(
    local: tuple[TracerProvider, InMemorySpanExporter],
) -> None:
    provider, exporter = local
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        instrument_httpx_client(client, tracer_provider=provider)
        with provider.get_tracer("test").start_as_current_span("deliver"):
            client.post("http://customer.test/hook/s3cr3t?token=abc", content=b"{}")

    [http_span, _deliver] = exporter.get_finished_spans()
    attributes = dict(http_span.attributes or {})
    assert all(
        "s3cr3t" not in str(v) and "abc" not in str(v) for v in attributes.values()
    )
    # The URL attribute itself is exactly the redacted form. Old semantic
    # conventions call it http.url, new ones url.full
    # (OTEL_SEMCONV_STABILITY_OPT_IN); whichever was recorded must match.
    url_attributes = {
        k: v for k, v in attributes.items() if k in ("http.url", "url.full")
    }
    assert url_attributes
    assert set(url_attributes.values()) == {"http://customer.test"}
    # And the request carried the trace on to the customer.
    assert seen[0].headers["traceparent"].split("-")[1] == format(
        _ctx(http_span).trace_id, "032x"
    )


# --- Configuration --------------------------------------------------------------


def test_no_endpoint_means_tracing_is_off() -> None:
    assert configure_tracing(None, "authz-api") is False
    assert configure_tracing("", "authz-api") is False


def test_settings_default_to_tracing_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    settings = Settings(
        database_url="postgresql://x",
        redis_url="redis://x",
        _env_file=None,  # pyright: ignore[reportCallIssue]
    )
    assert settings.otel_exporter_otlp_endpoint is None
    assert settings.tracing_sample_ratio == 1.0
    assert configure_tracing_from(settings, "authz-api") is False


@pytest.mark.parametrize("ratio", ["-0.1", "1.5"])
def test_sample_ratio_must_be_between_0_and_1(
    monkeypatch: pytest.MonkeyPatch, ratio: str
) -> None:
    monkeypatch.setenv("TRACING_SAMPLE_RATIO", ratio)
    with pytest.raises(ValidationError):
        Settings(database_url="postgresql://x", redis_url="redis://x", _env_file=None)  # pyright: ignore[reportCallIssue]


def test_api_redaction_covers_both_http_conventions(
    local: tuple[TracerProvider, InMemorySpanExporter],
) -> None:
    provider, exporter = local
    fields = ("http.url", "http.target", "url.full", "url.path", "url.query")
    with provider.get_tracer("test").start_as_current_span(
        "GET /cards/{card_id}", kind=SpanKind.SERVER
    ) as span:
        for field in fields:
            span.set_attribute(field, "private")
        span.set_attribute("http.route", "/cards/{card_id}")
        redact_api_url(span, {})
    [finished] = exporter.get_finished_spans()
    assert finished.attributes is not None
    assert all(finished.attributes[key] == "[redacted]" for key in fields)
    assert finished.attributes["http.route"] == "/cards/{card_id}"
