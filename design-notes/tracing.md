# Tracing: one trace from the swipe to its webhook

**What:** OpenTelemetry tracing for the API, the delivery worker, the hold expiry worker and the fake customer, exported over OTLP/HTTP to **Jaeger** in Compose. One trace in Jaeger holds:

- the API's `POST /authorizations` server span (tagged `authz.request_id`)
- its SQL statements (SQLAlchemy) and its velocity check (Redis)
- the delivery worker's `webhook.deliver authorization.approved` span, seconds later and in another process
- that span's HTTP POST (httpx)
- the fake customer's server span for the POST

**Where:**
- `src/authz/tracing.py`: setup, sampler, trace context helpers, URL redaction
- `outbox_events.traceparent` / `tracestate`: migration `25192fc67fe2`, written by `services/outbox.py`
- `workers/delivery.py: make_sender` (the delivery span) and `workers/hold_expiry.py` (`hold_expiry.batch`)
- settings `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_SERVICE_NAME`, `TRACING_SAMPLE_RATIO`
- `jaeger` in `docker-compose.yml`
- `tests/concurrency/test_trace_propagation.py`: the done criterion

```bash
docker compose up -d --wait            # Jaeger is part of the stack
open http://localhost:16686            # service authz-api, operation "POST /authorizations"
# Find one swipe's trace: Tags  authz.request_id=<X-Request-ID>
# Or from a log line, which carries trace_id while a span is active:
docker compose logs --no-log-prefix api | jq -r 'select(.msg=="authorization decided") | .trace_id' | head -1
```

## How the context crosses the outbox

The API and the delivery worker are separate processes with Postgres between them, and a delivery can happen minutes later, after retries. So the context can't travel in memory or in a header. It has to be stored with the event. It works the same way as `request_id`:

1. While the request's server span is current, `append_events` calls `inject_trace_context()`, which gives the W3C `traceparent` (and `tracestate`, if any). Both are written **in the same INSERT** as the event. They commit or roll back with it (hard rule 2), so an event never exists without its context.
2. `_claim` copies them into `OutboxMessage`.
3. `send` calls `extract_trace_context(...)`, which gives a fresh `Context` holding only the stored span, and starts `webhook.deliver` as its **child**: same trace, kind CONSUMER.
4. The httpx instrumentation makes the POST a child of that span and adds a `traceparent` header. The fake customer's FastAPI instrumentation continues the trace from it.

Two columns rather than a JSONB carrier: they're queryable, they have length CHECKs like `request_id`, and they hold exactly what W3C trace context needs. NULL means the event came from before this feature, or tracing was off, or there was no span. Such an event is delivered as a new root trace and never fails.

**Extracting into an empty `Context`**, not the thread's current one, matters: whatever happens to be current in a delivery thread must never become a delivery's parent. The 50-swipe concurrency test checks this. Each trace must hold exactly one request ID and one authorization ID.

## Choices and edge cases

| case | what happens | why |
|---|---|---|
| Tracing off (no endpoint) | no provider; every OTel call is a no-op; columns stay NULL | tests and native dev pay nothing |
| Jaeger down or slow | `BatchSpanProcessor` queues in the background and drops when full | a span is never worth a declined swipe |
| Worker poll queries, `/readyz` pings | dropped by `DropParentlessClientSpans` | 16 delivery threads poll every second; each SQL query would be its own one-span trace |
| Health checks | excluded from the FastAPI instrumentation | noise |
| Sampling below 1.0 | only roots are sampled (`ParentBased`); the stored traceparent carries the decision | a sampled swipe always has its webhook, an unsampled one never has half a trace |
| Retries | each attempt is its own `webhook.deliver` span in the same trace, with `authz.delivery_attempt` | a trace shows the whole delivery history, failures marked ERROR |
| Replay (`POST /events/{id}/replay`) | the re-delivery stays in the original authorization's trace | the event's stored context doesn't change; the replay request has its own trace |
| Hold expiry | one `hold_expiry.batch` root span per batch; its `authorization.expired` events (and their webhooks) join it | there's no request to belong to |
| Caller's `baggage` header | never stored, never forwarded | `inject_trace_context` uses `TraceContextTextMapPropagator`, not the global propagator, whose default includes baggage |
| Oversized `tracestate` from a caller (> 512 chars) | dropped, `traceparent` kept | the W3C limit; the DB CHECK is a second guard |
| API URLs on server spans | keep the route template and request ID, redact raw URL attributes | path parameters and query strings can contain private values even on rejected requests |
| Webhook URLs on spans | reduced to `scheme://host:port` | customers put secrets in hook URLs (`?token=`, Slack-style paths); the logs already record endpoint ids instead |
| SQL on spans | statements with placeholders, never values | SQLAlchemy's default |
| Incoming `traceparent` | continued, so a network that traces sees our spans inside its trace | trusted caller. An untrusted one could force sampling with the sampled flag; if the API were ever public, start a new root at the edge instead |
| `traceparent` sent to customers | yes (W3C standard). It reveals trace and span ids, nothing else | lets a customer with tracing join our trace; not covered by the signature, which only covers the body |

## Compose

- `jaegertracing/jaeger:2.23.0` (v2 receives OTLP natively), in-memory storage capped at `JAEGER_MAX_TRACES` (50,000). UI on `127.0.0.1:16686`, OTLP/HTTP on `127.0.0.1:4318` for native runs.
- The services get `OTEL_EXPORTER_OTLP_ENDPOINT` from `STACK_OTLP_ENDPOINT`, not from a variable of the same name. The host's `.env` may set `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318` for native dev, which points nowhere inside a container (the same trap as `DATABASE_URL`). `STACK_OTLP_ENDPOINT=` (empty) turns tracing off in the stack.
- Nothing waits for Jaeger to be healthy. Tracing must never keep the stack from starting.

## Cost

Tracing adds work to every request: a span per SQL statement and Redis call, and their export in a background thread. The load shedding cap (`MAX_IN_FLIGHT_REQUESTS=8`) was tuned without it, at 35-40 ms per in-flight slot. Measured numbers for this branch are in the PR. If tracing pushes the accepted p99 up, lower `TRACING_SAMPLE_RATIO` before touching the cap.

## Not done (yet)

- Metrics: the SQLAlchemy engine tracer is given a no-op meter. Prometheus comes later.
- The simulator (the "network") doesn't start traces itself. With it, a trace would begin at the network's swipe and also show the network's own timeout and stand-in.
- A span link from a replay request to the delivery it caused.
