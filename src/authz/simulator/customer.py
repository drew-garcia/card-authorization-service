"""A fake customer webhook that verifies, counts and applies deliveries.

Run it with `uv run authz-fake-customer` (127.0.0.1:9000, or
FAKE_CUSTOMER_HOST and FAKE_CUSTOMER_PORT),
register http://127.0.0.1:9000/events with POST /webhook-endpoints, and give
it the endpoint's secret: FAKE_CUSTOMER_SECRET=whsec_... in its environment,
or POST /config {"secret": "whsec_..."}.

With a secret it checks every delivery's Standard Webhooks signature and
answers 401 to a bad one, as a real receiver should. It then behaves like a
careful consumer: it applies each event once, deduping on webhook-id, and
still answers 2xx to a duplicate (so the sender stops retrying). GET /stats
shows both views: `total` counts every accepted delivery, duplicates
included, so it shows whether each event was *sent* exactly once; `applied`
counts events applied, which must equal the unique events however many
times they arrive. POST /config makes it slow or flaky, or fail each event's
first N attempts, to test retries and shutdown. FAKE_CUSTOMER_DELAY_MS sets
the delay's default, which, unlike POST /config, survives /reset (and so
the simulate run's registration): chaos/kill_delivery_worker.sh uses it to
keep batches long enough for a kill to land inside one. `in_flight` in
/stats shows, per worker, the requests being answered right now.

Run it as ONE process. The counters live in memory, and every handler is
`async def`, so they all run on a single event-loop thread, one at a time
between awaits: plain dicts need no lock. A sync `def` handler would run in a
threadpool and would need one.
"""

import asyncio
import os
import random
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from uuid import UUID

import uvicorn
from fastapi import FastAPI, Header, Request, Response
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from pydantic import BaseModel, Field, ValidationError

from authz.services.signing import InvalidSignature, verify
from authz.tracing import configure_tracing, shutdown_tracing


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Tracing, when OTEL_EXPORTER_OTLP_ENDPOINT is set; flushed at shutdown.

    Read straight from the environment, like the rest of this app's config:
    it doesn't get the service's DATABASE_URL, so it can't build Settings.
    In the lifespan rather than main(), so `uvicorn authz.simulator.customer:app`
    (as the tests run it) traces too.
    """
    configure_tracing(
        os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"),
        os.environ.get("OTEL_SERVICE_NAME") or "fake-customer",
    )
    try:
        yield
    finally:
        shutdown_tracing()


app = FastAPI(title="Fake customer", lifespan=lifespan)
# A server span per delivery, continuing the trace from the delivery's
# traceparent header: what a customer with its own tracing would see, and
# the proof that the context really crosses the wire.
FastAPIInstrumentor.instrument_app(
    app, excluded_urls="/stats,/config", exclude_spans=["receive", "send"]
)


def _env_secret() -> str | None:
    return os.environ.get("FAKE_CUSTOMER_SECRET") or None


def _env_delay_ms() -> int:
    # Unset or empty: no delay. Checked here: Pydantic doesn't validate what
    # a default_factory returns, so ge=0 below wouldn't catch a negative one.
    delay_ms = int(os.environ.get("FAKE_CUSTOMER_DELAY_MS") or "0")
    if delay_ms < 0:
        raise ValueError(f"FAKE_CUSTOMER_DELAY_MS must be >= 0, got {delay_ms}")
    return delay_ms


class CustomerConfig(BaseModel):
    # Share of deliveries answered with 500 (counted as failures, not deliveries).
    fail_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    # Delay before answering each delivery, in milliseconds.
    delay_ms: int = Field(default_factory=lambda: _env_delay_ms(), ge=0)
    # Answer 500 to the first N attempts of every event, then accept it.
    fail_first_n: int = Field(default=0, ge=0)
    # The endpoint's whsec_ secret. None: signatures aren't checked.
    secret: str | None = Field(default_factory=lambda: _env_secret())


class DeliveredEvent(BaseModel):
    """The fields of a delivery this app looks at; the rest are ignored."""

    id: UUID
    aggregate_id: UUID
    created_at: datetime


class Stats(BaseModel):
    total: int
    unique: int
    # Events applied: each at most once, however often it arrives.
    applied: int
    failures: int
    # Deliveries refused with 401 because the signature didn't verify.
    bad_signatures: int
    # How many requests (failed and accepted) each event took: {attempts: events}.
    attempts_per_event: dict[int, int]
    # Only event ids that arrived more than once.
    duplicates: dict[str, int]
    # Deliveries per worker, keyed by the User-Agent header.
    by_worker: dict[str, int]
    # Events applied after a newer one of the same authorization was applied.
    out_of_order: int
    # Requests being answered right now, per worker (User-Agent); only
    # workers with at least one. A chaos run kills a worker while it has one.
    in_flight: dict[str, int]


_config = CustomerConfig()
_counts: Counter[str] = Counter()
_by_worker: Counter[str] = Counter()
_failures = 0
_bad_signatures = 0
# Every request per event id that passed the signature check.
_attempts: Counter[str] = Counter()
# Event ids applied. A real consumer would keep this in its database, and
# record the id in the same transaction as the change the event causes.
_applied: set[str] = set()
# The newest created_at seen per authorization, to spot out-of-order arrivals.
_latest: dict[UUID, datetime] = {}
_out_of_order = 0
# Requests inside receive_event right now, per User-Agent.
_in_flight: Counter[str] = Counter()


@app.post("/events", status_code=204)
async def receive_event(
    request: Request,
    webhook_id: str = Header(),
    user_agent: str = Header(default="unknown"),
) -> Response:
    """Accept one event. FastAPI fills webhook_id from the webhook-id header.

    The body is read raw and verified before it is parsed: the signature
    covers the exact bytes, which re-serialised JSON might not match.
    """
    # try/finally: the count comes down however the request ends. If the
    # worker that sent it dies mid-request, uvicorn still runs this handler
    # to the end (nothing awaits the closed socket), so the event is counted
    # although the worker never sees the 2xx: that is the redelivery a crash
    # causes.
    _in_flight[user_agent] += 1
    try:
        return await _receive(request, webhook_id, user_agent)
    finally:
        _in_flight[user_agent] -= 1
        if _in_flight[user_agent] <= 0:
            del _in_flight[user_agent]


async def _receive(request: Request, webhook_id: str, user_agent: str) -> Response:
    global _failures, _out_of_order, _bad_signatures
    # The body first, then the delay: a slow customer that has the event and
    # is still working on it. The other way round, a sender that died during
    # the delay would leave nothing to read (uvicorn answers http.disconnect
    # once the client is gone) and the event would never count, which hides
    # exactly the crash-after-receipt case the chaos test is after.
    body = await request.body()
    if _config.delay_ms:
        await asyncio.sleep(_config.delay_ms / 1000)
    if _config.secret is not None:
        try:
            verify(_config.secret, request.headers, body)
        except InvalidSignature:
            _bad_signatures += 1
            return Response(status_code=401)
    try:
        event = DeliveredEvent.model_validate_json(body)
    except ValidationError:
        return Response(status_code=422)
    _attempts[webhook_id] += 1
    if (
        _attempts[webhook_id] <= _config.fail_first_n
        or random.random() < _config.fail_rate
    ):
        _failures += 1
        return Response(status_code=500)
    _counts[webhook_id] += 1
    _by_worker[user_agent] += 1
    if webhook_id in _applied:
        return Response(status_code=204)  # a duplicate: already applied
    _applied.add(webhook_id)
    latest = _latest.get(event.aggregate_id)
    if latest is not None and event.created_at < latest:
        _out_of_order += 1
    else:
        _latest[event.aggregate_id] = event.created_at
    return Response(status_code=204)


@app.get("/stats")
async def stats() -> Stats:
    return Stats(
        total=sum(_counts.values()),
        unique=len(_counts),
        applied=len(_applied),
        failures=_failures,
        bad_signatures=_bad_signatures,
        attempts_per_event=dict(Counter(_attempts.values())),
        duplicates={k: v for k, v in _counts.items() if v > 1},
        by_worker=dict(_by_worker),
        out_of_order=_out_of_order,
        in_flight=dict(_in_flight),
    )


@app.post("/config")
async def configure(config: CustomerConfig) -> CustomerConfig:
    global _config
    _config = config
    return _config


@app.post("/reset", status_code=204)
async def reset() -> Response:
    """Forget all counts and go back to the default (healthy, fast) config.

    The secret goes back to FAKE_CUSTOMER_SECRET, or to none."""
    global _config, _failures, _out_of_order, _bad_signatures
    _counts.clear()
    _attempts.clear()
    _applied.clear()
    _bad_signatures = 0
    _by_worker.clear()
    _latest.clear()
    _failures = 0
    _out_of_order = 0
    _config = CustomerConfig()
    return Response(status_code=204)


def bind_address() -> tuple[str, int]:
    """(host, port) to serve on: FAKE_CUSTOMER_HOST and FAKE_CUSTOMER_PORT.

    127.0.0.1 by default, so a local run isn't reachable from the network. In
    a container that would make it unreachable from the other containers too,
    so docker-compose.yml sets FAKE_CUSTOMER_HOST=0.0.0.0.
    """
    host = os.environ.get("FAKE_CUSTOMER_HOST") or "127.0.0.1"
    port = int(os.environ.get("FAKE_CUSTOMER_PORT") or "9000")
    return host, port


def main() -> None:
    """Entry point: one process (see the module docstring), on bind_address()."""
    host, port = bind_address()
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
