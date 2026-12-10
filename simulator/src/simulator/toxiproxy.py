"""A tiny client for Toxiproxy's HTTP API: add and remove a latency toxic.

Toxiproxy is a TCP proxy that can misbehave on purpose. A "toxic" is one
kind of misbehaviour on one proxy; latency holds each chunk of data for a
while before passing it on. Toxiproxy sees bytes, not HTTP, so it slows a
whole connection: that's why only swipes are sent through it (auth_url).

API: POST /proxies/{proxy}/toxics adds a toxic, DELETE
/proxies/{proxy}/toxics/{name} removes it (github.com/Shopify/toxiproxy).
"""

import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx

TOXIC_NAME = "simulator-latency"


class ToxiproxyError(Exception):
    """Toxiproxy refused the change, or isn't reachable."""


class Toxiproxy:
    def __init__(self, client: httpx.AsyncClient, proxy: str) -> None:
        self._client = client
        self._proxy = proxy

    async def _call(
        self, method: str, path: str, json: object = None
    ) -> httpx.Response:
        try:
            return await self._client.request(method, path, json=json)
        except httpx.TransportError as e:
            raise ToxiproxyError(
                f"can't reach Toxiproxy at {self._client.base_url}: {e!r}"
            ) from e

    async def add_latency(self, latency_ms: int, stream: str) -> None:
        # A toxic left over from a run that was killed would make this one's
        # POST fail with 409: remove it first.
        await self.remove()
        response = await self._call(
            "POST",
            f"/proxies/{self._proxy}/toxics",
            {
                "name": TOXIC_NAME,
                "type": "latency",
                "stream": stream,
                "toxicity": 1.0,
                "attributes": {"latency": latency_ms, "jitter": 0},
            },
        )
        if response.status_code != 200:
            raise ToxiproxyError(
                f"adding the latency toxic failed: {response.status_code} "
                f"{response.text}"
            )

    async def remove(self) -> None:
        response = await self._call(
            "DELETE", f"/proxies/{self._proxy}/toxics/{TOXIC_NAME}"
        )
        if response.status_code not in (204, 404):
            raise ToxiproxyError(
                f"removing the latency toxic failed: {response.status_code} "
                f"{response.text}"
            )


@asynccontextmanager
async def latency(
    api_url: str,
    proxy: str,
    latency_ms: int,
    stream: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> AsyncIterator[None]:
    """Slow the proxy down for the duration of the block, whatever happens in it.

    transport: for tests (httpx.MockTransport); None uses the network.
    """
    async with httpx.AsyncClient(
        base_url=api_url, timeout=10, transport=transport
    ) as client:
        toxiproxy = Toxiproxy(client, proxy)
        await toxiproxy.add_latency(latency_ms, stream)
        try:
            yield
        finally:
            # Teardown never raises. The run is over by now: an exception
            # here would throw away its report (and, if the block itself
            # failed, hide that error behind this one). Say the toxic may
            # still be there instead (design-notes/bugs.md, bug 13).
            try:
                await toxiproxy.remove()
            except ToxiproxyError as e:
                print(
                    f"simulator: warning: {e}; the toxic may still be on "
                    f"proxy {proxy!r}",
                    file=sys.stderr,
                )
