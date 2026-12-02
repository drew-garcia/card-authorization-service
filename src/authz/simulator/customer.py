"""A fake customer webhook that counts deliveries per event id.

Run it with `uv run authz-fake-customer` (port 9000, or FAKE_CUSTOMER_PORT)
and point the delivery worker at it: DELIVERY_URL=http://127.0.0.1:9000/events.

It counts every delivery, duplicates included (a real consumer would dedupe
on X-Event-Id), so GET /stats shows whether each event arrived exactly once.
POST /config makes it slow or flaky, to test retries and shutdown.

Run it as ONE process. The counters live in memory, and every handler is
`async def`, so they all run on a single event-loop thread, one at a time
between awaits: plain dicts need no lock. A sync `def` handler would run in a
threadpool and would need one.
"""

import asyncio
import os
import random
from collections import Counter
from datetime import datetime
from uuid import UUID

import uvicorn
from fastapi import FastAPI, Header, Response
from pydantic import BaseModel, Field

app = FastAPI(title="Fake customer")


class CustomerConfig(BaseModel):
    # Share of deliveries answered with 500 (counted as failures, not deliveries).
    fail_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    # Delay before answering each delivery, in milliseconds.
    delay_ms: int = Field(default=0, ge=0)


class DeliveredEvent(BaseModel):
    """The fields of a delivery this app looks at; the rest are ignored."""

    id: UUID
    aggregate_id: UUID
    created_at: datetime


class Stats(BaseModel):
    total: int
    unique: int
    failures: int
    # Only event ids that arrived more than once.
    duplicates: dict[str, int]
    # Deliveries per worker, keyed by the User-Agent header.
    by_worker: dict[str, int]
    # Deliveries older than one already received for the same authorization.
    out_of_order: int


_config = CustomerConfig()
_counts: Counter[str] = Counter()
_by_worker: Counter[str] = Counter()
_failures = 0
# The newest created_at seen per authorization, to spot out-of-order arrivals.
_latest: dict[UUID, datetime] = {}
_out_of_order = 0


@app.post("/events", status_code=204)
async def receive_event(
    event: DeliveredEvent,
    x_event_id: str = Header(),
    user_agent: str = Header(default="unknown"),
) -> Response:
    """Accept one event. FastAPI fills x_event_id from the X-Event-Id header
    and `event` from the JSON body."""
    global _failures, _out_of_order
    if _config.delay_ms:
        await asyncio.sleep(_config.delay_ms / 1000)
    if random.random() < _config.fail_rate:
        _failures += 1
        return Response(status_code=500)
    _counts[x_event_id] += 1
    _by_worker[user_agent] += 1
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
        failures=_failures,
        duplicates={k: v for k, v in _counts.items() if v > 1},
        by_worker=dict(_by_worker),
        out_of_order=_out_of_order,
    )


@app.post("/config")
async def configure(config: CustomerConfig) -> CustomerConfig:
    global _config
    _config = config
    return _config


@app.post("/reset", status_code=204)
async def reset() -> Response:
    """Forget all counts and go back to the default (healthy, fast) config."""
    global _config, _failures, _out_of_order
    _counts.clear()
    _by_worker.clear()
    _latest.clear()
    _failures = 0
    _out_of_order = 0
    _config = CustomerConfig()
    return Response(status_code=204)


def main() -> None:
    """Entry point: serve on 127.0.0.1, one process (see the module docstring)."""
    uvicorn.run(
        app, host="127.0.0.1", port=int(os.environ.get("FAKE_CUSTOMER_PORT", "9000"))
    )


if __name__ == "__main__":
    main()
