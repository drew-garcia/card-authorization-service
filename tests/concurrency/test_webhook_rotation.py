"""Only one operator may win each transition, even across API workers."""

import asyncio
from collections.abc import Callable

import httpx
from simulator.client import api_headers

from authz.schemas import WebhookEndpointCreated


def test_competing_rotation_requests(
    live_server: str, make_endpoint: Callable[[], WebhookEndpointCreated]
) -> None:
    path = f"/webhook-endpoints/{make_endpoint().id}"

    async def compete() -> None:
        async with httpx.AsyncClient(
            base_url=live_server, headers=api_headers(), timeout=15
        ) as client:
            starts = await asyncio.gather(
                *(client.post(f"{path}/rotations") for _ in range(8))
            )
            assert sorted(r.status_code for r in starts) == [201] + [409] * 7
            [winner] = [r for r in starts if r.status_code == 201]
            rotation = winner.json()["rotation_id"]
            assert (await client.get(path)).json()["pending_rotation_id"] == rotation
            assert all("secret" not in r.json() for r in starts if r.status_code == 409)

            end = f"{path}/rotations/{rotation}"
            complete, cancel = await asyncio.gather(
                client.post(end, json={"action": "complete"}),
                client.post(end, json={"action": "cancel"}),
            )
            assert sorted([complete.status_code, cancel.status_code]) == [204, 409]
            endpoint = (await client.get(path)).json()
            assert endpoint["pending_rotation_id"] is None
            assert endpoint["active_rotation_id"] == (
                rotation if complete.status_code == 204 else None
            )

    asyncio.run(compete())
