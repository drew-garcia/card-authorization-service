"""Sending one request the way a card network does: time out, retry, same ID.

A network that hears nothing back within its timeout can't tell whether the
request was lost, is still running, or already succeeded and only the answer
was lost. So it sends the very same request again, with the same network ID,
and relies on the issuer to answer a repeat with the original response
(hard rule 4). This module is that behaviour; the server's idempotency is
what keeps it from charging the card twice.
"""

import asyncio
import itertools
import os
import random
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from simulator.recorder import Kind, Recorder


def api_headers() -> dict[str, str]:
    """Keep credentials out of Config, which is written to the run log."""
    key = os.environ.get("API_KEY")
    return {"Authorization": f"Bearer {key}"} if key else {}


class Requester(Protocol):
    """What Sender needs from an HTTP client: httpx.AsyncClient, or ShardedClient."""

    async def request(
        self, method: str, url: str, *, json: Any = None
    ) -> httpx.Response: ...


class ShardedClient:
    """Spreads requests round-robin over several httpx.AsyncClients.

    Why: httpcore's connection pool scans every connection for every queued
    request each time a request starts or ends, so its cost grows with
    (connections x queued requests). One client with 500 connections spent
    29 s of a 40 s run at 50 swipes/s in that scan, the event loop fell
    seconds behind, and attempts the server answered in milliseconds were
    recorded as timeouts (design-notes/bugs.md, bug 6). Eight pools of a
    eighth the size do the same work with about 1/64 of the scanning.
    """

    def __init__(self, clients: Sequence[httpx.AsyncClient]) -> None:
        if not clients:
            raise ValueError("ShardedClient needs at least one client")
        # itertools.cycle repeats the list forever: a, b, c, a, b, c, ...
        self._next = itertools.cycle(clients)

    async def request(
        self, method: str, url: str, *, json: Any = None
    ) -> httpx.Response:
        return await next(self._next).request(method, url, json=json)


class RoutedClient:
    """Sends requests for some paths through another client.

    Used to put only the swipe path (POST /authorizations) behind Toxiproxy,
    while captures, reversals, advices and setup go straight to the API.
    """

    def __init__(self, default: Requester, routes: dict[str, Requester]) -> None:
        self._default = default
        self._routes = routes

    async def request(
        self, method: str, url: str, *, json: Any = None
    ) -> httpx.Response:
        client = self._routes.get(url, self._default)
        return await client.request(method, url, json=json)


@dataclass(frozen=True)
class Outcome:
    """How a request ended, after any retries."""

    # The last status code, or None if the last attempt got no response.
    status: int | None
    # The last response body: parsed JSON, or text if it wasn't JSON.
    body: Any
    attempts: int

    @property
    def definite(self) -> bool:
        """True if the server gave a real answer (2xx, 4xx).

        A timeout, a dropped connection or a 5xx after the last retry means
        we don't know whether the change happened.
        """
        return self.status is not None and self.status < 500


@dataclass(frozen=True)
class RetryPolicy:
    # Wall-clock limit for one attempt, in seconds.
    timeout: float
    max_attempts: int
    # Wait before retry n is base * 2**(n-1), with jitter.
    backoff_base: float = 0.1


def _parse(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:  # json.JSONDecodeError is a ValueError
        return response.text


# What the API answers when it sheds load (src/authz/api/load_shedding.py).
# It sends it before reading the request, so nothing was done: even a request
# that is unsafe to repeat, such as POST /cards, can be sent again.
SHED_STATUS = 503


class Sender:
    """Sends requests with one shared policy, recording every attempt."""

    def __init__(
        self,
        client: Requester,
        recorder: Recorder,
        policy: RetryPolicy,
        in_flight: asyncio.Semaphore,
        rng: random.Random | None = None,
    ) -> None:
        self._client = client
        self._recorder = recorder
        self._policy = policy
        self._in_flight = in_flight
        # Only for backoff jitter, which doesn't need to be reproducible.
        self._rng = rng or random.Random()

    async def send(
        self,
        *,
        kind: Kind,
        network_id: str | None,
        method: str,
        path: str,
        body: Any = None,
        retry: bool = True,
        timeout: float | None = None,
        max_attempts: int | None = None,
        log_response: bool = True,
    ) -> Outcome:
        """Send until a definite answer, or until the attempts run out.

        Retries reuse the exact same body, so the server sees a true repeat.
        A 4xx is never retried: the same request would get the same answer.
        retry=False is for requests that aren't safe to repeat, such as
        POST /cards, which has no idempotency key. log_response=False keeps
        a large body (the health check's OpenAPI document) out of the log.
        """
        policy = self._policy
        limit = timeout if timeout is not None else policy.timeout
        attempts = (max_attempts or policy.max_attempts) if retry else 1
        status: int | None = None
        payload: Any = None
        for attempt in range(1, attempts + 1):
            queued = time.perf_counter()
            # Waiting for a free slot happens before the timeout starts: a
            # request queued in the simulator hasn't reached the server yet.
            async with self._in_flight:
                start = time.perf_counter()
                status, payload, error = None, None, None
                try:
                    # asyncio.timeout bounds the whole attempt by the wall
                    # clock. httpx's own timeout applies to each phase
                    # (connect, write, each read) separately, so a slow
                    # trickle of bytes could outlast it.
                    async with asyncio.timeout(limit):
                        response = await self._client.request(method, path, json=body)
                    status, payload = response.status_code, _parse(response)
                except TimeoutError:
                    error = "timeout"
                except httpx.TransportError as e:
                    # ConnectError, ReadError, RemoteProtocolError, ...
                    error = type(e).__name__
                latency_ms = (time.perf_counter() - start) * 1000
            self._recorder.attempt(
                kind=kind,
                network_id=network_id,
                attempt=attempt,
                method=method,
                path=path,
                request=body,
                status=status,
                response=payload if log_response else None,
                error=error,
                latency_ms=latency_ms,
                queued_ms=(start - queued) * 1000,
            )
            if status is not None and status < 500:
                return Outcome(status=status, body=payload, attempts=attempt)
            if attempt < attempts:
                # Exponential backoff with jitter: the wait doubles each time,
                # and the random factor spreads out retries that failed
                # together, so they don't all come back at the same instant.
                backoff = policy.backoff_base * 2 ** (attempt - 1)
                await asyncio.sleep(backoff * (0.5 + self._rng.random()))
        return Outcome(status=status, body=payload, attempts=attempts)

    async def send_until_admitted(
        self,
        *,
        shed_attempts: int,
        backoff_base: float = 0.05,
        backoff_cap: float = 1.0,
        **kwargs: Any,
    ) -> Outcome:
        """send(retry=False), but sent again while the server sheds it (503).

        For requests that aren't safe to repeat after a timeout (POST /cards
        has no idempotency key) or that aren't part of the simulated traffic
        (setup, final balance reads): a timeout is still final, but a 503
        means the server never looked at the request, so trying again can't
        do anything twice. Up to shed_attempts sends in all, with capped
        exponential backoff and jitter in between.
        """
        outcome = await self.send(retry=False, **kwargs)
        for n in range(1, shed_attempts):
            if outcome.status != SHED_STATUS:
                break
            backoff = min(backoff_cap, backoff_base * 2 ** (n - 1))
            await asyncio.sleep(backoff * (0.5 + self._rng.random()))
            outcome = await self.send(retry=False, **kwargs)
        return outcome
