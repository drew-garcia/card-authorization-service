"""Mixed chunked uploads against a real four-worker API."""

import asyncio
from collections.abc import AsyncIterator

import httpx
from simulator.client import api_headers
from sqlalchemy import Engine, text

from authz.settings import get_settings


def test_chunked_requests_have_independent_limits(
    live_server: str, engine: Engine
) -> None:
    limit = get_settings().max_request_body_bytes
    card = b'{"initial_balance_cents":10}'.ljust(limit)

    async def stream(extra: int) -> AsyncIterator[bytes]:
        yield card[: limit // 2]
        await asyncio.sleep(0)
        yield card[limit // 2 :] + b" " * extra

    async def send() -> list[httpx.Response]:
        async with httpx.AsyncClient(
            base_url=live_server,
            headers=api_headers() | {"Content-Type": "application/json"},
            timeout=30,
        ) as client:
            return await asyncio.gather(
                *(client.post("/cards", content=stream(i % 2)) for i in range(20))
            )

    responses = asyncio.run(send())
    assert [response.status_code for response in responses] == [201, 413] * 10
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM cards")) == 10
