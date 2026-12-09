"""LoadShedMiddleware: a cap on requests in flight, with a reserve for critical routes.

The middleware wraps a toy ASGI app whose requests wait on an asyncio.Event,
so a test can fill the slots, look at what happens to the next request, and
then let them all finish. No database, no server: httpx's ASGITransport
calls the app directly on this test's event loop.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from starlette.types import Receive, Scope, Send

from authz.api.load_shedding import (
    SHED_DETAIL,
    LoadShedMiddleware,
    Tier,
    classify,
    is_decision,
)

# A broken middleware tends to leave a request waiting forever; fail instead.
TEST_TIMEOUT_SECONDS = 5
MAX_IN_FLIGHT = 4
RESERVED = 1


class BlockingApp:
    """Answers 200 once `release` is set; /boom raises instead."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.calls = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.calls += 1
        await self.release.wait()
        if scope["path"] == "/boom":
            raise RuntimeError("boom")
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


def _run(
    test: Callable[
        [LoadShedMiddleware, BlockingApp, httpx.AsyncClient], Awaitable[Any]
    ],
    *,
    enabled: bool = True,
) -> None:
    async def main() -> None:
        app = BlockingApp()
        shed = LoadShedMiddleware(
            app,
            max_in_flight=MAX_IN_FLIGHT,
            reserved_slots=RESERVED,
            enabled=enabled,
        )
        # raise_app_exceptions=False: /boom comes back as a 500 instead of
        # raising out of the client.
        transport = httpx.ASGITransport(app=shed, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://t"
        ) as client:
            await test(shed, app, client)

    asyncio.run(asyncio.wait_for(main(), TEST_TIMEOUT_SECONDS))


async def _fill(
    shed: LoadShedMiddleware, client: httpx.AsyncClient, method: str, path: str, n: int
) -> list[asyncio.Task[httpx.Response]]:
    """Start n requests and wait until the middleware has admitted all of them."""
    target = shed.in_flight + n
    tasks = [asyncio.create_task(client.request(method, path)) for _ in range(n)]
    for _ in range(1000):
        if shed.in_flight >= target:
            return tasks
        await asyncio.sleep(0.001)
    raise AssertionError(f"only {shed.in_flight} of {target} requests got in")


def test_classify() -> None:
    assert classify("GET", "/healthz") is Tier.EXEMPT
    assert classify("GET", "/readyz") is Tier.EXEMPT
    assert classify("POST", "/advices") is Tier.CRITICAL
    assert classify("POST", "/captures") is Tier.CRITICAL
    assert classify("POST", "/reversals") is Tier.CRITICAL
    assert classify("POST", "/authorizations") is Tier.SHEDDABLE
    assert classify("GET", "/cards/abc") is Tier.SHEDDABLE
    # Only the POST is critical; a GET on the same path is ordinary.
    assert classify("GET", "/advices") is Tier.SHEDDABLE


def test_requests_under_the_cap_are_all_answered() -> None:
    async def test(
        shed: LoadShedMiddleware, app: BlockingApp, client: httpx.AsyncClient
    ) -> None:
        tasks = await _fill(
            shed, client, "POST", "/authorizations", MAX_IN_FLIGHT - RESERVED
        )
        app.release.set()
        responses = await asyncio.gather(*tasks)
        assert [r.status_code for r in responses] == [200] * len(tasks)
        assert shed.shed_count == 0
        assert shed.in_flight == 0

    _run(test)


def test_a_swipe_past_the_soft_cap_gets_a_quick_503() -> None:
    """The swipe never reaches the app, and the answer doesn't wait for the others."""

    async def test(
        shed: LoadShedMiddleware, app: BlockingApp, client: httpx.AsyncClient
    ) -> None:
        tasks = await _fill(
            shed, client, "POST", "/authorizations", MAX_IN_FLIGHT - RESERVED
        )
        calls_before = app.calls

        started = time.perf_counter()
        response = await client.post("/authorizations", json={"amount_cents": 100})
        elapsed = time.perf_counter() - started

        assert response.status_code == 503
        assert response.json() == {"detail": SHED_DETAIL}
        assert response.headers["retry-after"] == "1"
        assert elapsed < 0.1
        assert app.calls == calls_before  # the route never ran
        assert shed.shed_count == 1

        app.release.set()
        await asyncio.gather(*tasks)
        assert shed.in_flight == 0
        # With the slots free again, the same swipe is accepted.
        assert (await client.post("/authorizations")).status_code == 200

    _run(test)


def test_critical_requests_use_the_reserved_slots() -> None:
    async def test(
        shed: LoadShedMiddleware, app: BlockingApp, client: httpx.AsyncClient
    ) -> None:
        swipes = await _fill(
            shed, client, "POST", "/authorizations", MAX_IN_FLIGHT - RESERVED
        )
        # Swipes are full, but an advice still gets in, into the reserve.
        advice = await _fill(shed, client, "POST", "/advices", 1)
        assert shed.in_flight == MAX_IN_FLIGHT
        # Now the reserve is used up too: a capture is shed.
        capture = await client.post("/captures")
        assert capture.status_code == 503

        app.release.set()
        responses = await asyncio.gather(*swipes, *advice)
        assert [r.status_code for r in responses] == [200] * MAX_IN_FLIGHT
        assert shed.in_flight == 0

    _run(test)


def test_critical_requests_alone_can_fill_every_slot() -> None:
    async def test(
        shed: LoadShedMiddleware, app: BlockingApp, client: httpx.AsyncClient
    ) -> None:
        tasks = await _fill(shed, client, "POST", "/reversals", MAX_IN_FLIGHT)
        assert (await client.post("/reversals")).status_code == 503
        app.release.set()
        await asyncio.gather(*tasks)

    _run(test)


def test_health_probes_pass_when_the_process_is_full() -> None:
    """Probes are never shed and never take a slot."""

    async def test(
        shed: LoadShedMiddleware, app: BlockingApp, client: httpx.AsyncClient
    ) -> None:
        tasks = await _fill(shed, client, "POST", "/captures", MAX_IN_FLIGHT)
        probes = [asyncio.create_task(client.get(p)) for p in ("/healthz", "/readyz")]
        await asyncio.sleep(0.01)
        assert shed.in_flight == MAX_IN_FLIGHT  # the probes weren't counted
        app.release.set()
        responses = await asyncio.gather(*tasks, *probes)
        assert all(r.status_code == 200 for r in responses)
        assert shed.shed_count == 0

    _run(test)


def test_a_slot_is_freed_when_the_app_raises() -> None:
    async def test(
        shed: LoadShedMiddleware, app: BlockingApp, client: httpx.AsyncClient
    ) -> None:
        app.release.set()
        for _ in range(MAX_IN_FLIGHT + 2):
            assert (await client.post("/boom")).status_code == 500
        assert shed.in_flight == 0
        assert (await client.post("/authorizations")).status_code == 200

    _run(test)


def test_a_slot_is_freed_when_the_client_goes_away() -> None:
    """A cancelled request cancels the app's coroutine; the finally still runs."""

    async def test(
        shed: LoadShedMiddleware, app: BlockingApp, client: httpx.AsyncClient
    ) -> None:
        tasks = await _fill(
            shed, client, "POST", "/authorizations", MAX_IN_FLIGHT - RESERVED
        )
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert shed.in_flight == 0

    _run(test)


def test_a_shed_request_takes_no_slot() -> None:
    async def test(
        shed: LoadShedMiddleware, app: BlockingApp, client: httpx.AsyncClient
    ) -> None:
        tasks = await _fill(
            shed, client, "POST", "/authorizations", MAX_IN_FLIGHT - RESERVED
        )
        for _ in range(10):
            assert (await client.post("/authorizations")).status_code == 503
        assert shed.in_flight == MAX_IN_FLIGHT - RESERVED
        assert shed.shed_count == 10
        app.release.set()
        await asyncio.gather(*tasks)

    _run(test)


def test_disabled_means_nothing_is_shed() -> None:
    async def test(
        shed: LoadShedMiddleware, app: BlockingApp, client: httpx.AsyncClient
    ) -> None:
        n = MAX_IN_FLIGHT * 3
        tasks = [asyncio.create_task(client.post("/authorizations")) for _ in range(n)]
        for _ in range(1000):
            if app.calls == n:
                break
            await asyncio.sleep(0.001)
        app.release.set()
        responses = await asyncio.gather(*tasks)
        assert [r.status_code for r in responses] == [200] * n

    _run(test, enabled=False)


@pytest.mark.parametrize("scope_type", ["lifespan", "websocket"])
def test_non_http_scopes_pass_straight_through(scope_type: str) -> None:
    seen: list[str] = []

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope["type"])

    async def never(*_: Any) -> Any:
        raise AssertionError("not called")

    shed = LoadShedMiddleware(inner, max_in_flight=1, reserved_slots=0, enabled=True)
    asyncio.run(shed({"type": scope_type}, never, never))
    assert seen == [scope_type]


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("POST", "/authorizations", True),
        ("GET", "/authorizations", False),
        ("POST", "/captures", False),
        ("POST", "/cards", False),
    ],
)
def test_only_a_swipe_is_a_decision(method: str, path: str, expected: bool) -> None:
    """Only shed swipes count against the decision latency SLO."""
    assert is_decision(method, path) is expected
