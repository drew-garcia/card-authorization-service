"""GET /metrics adds up every uvicorn worker process, as in Compose.

Under `--workers N` each worker is a separate process with its own copy of
every metric, and a scrape reaches one of them at random. With
PROMETHEUS_MULTIPROC_DIR set, each process writes its values to files in
that directory and /metrics sums them, so every scrape shows the whole
server's totals. Without that, this test's totals would come out as roughly
1/N of the swipes, different on each scrape.
"""

import asyncio
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from prometheus_client.parser import text_string_to_metric_families
from simulator.client import api_headers

StartServer = Callable[..., AbstractContextManager[tuple[str, Path]]]

WORKERS = 3
SWIPES = 120
SCRAPES = 10


@pytest.fixture(scope="module")
def multiproc_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("prometheus_multiproc")


@pytest.fixture(scope="module")
def metrics_server(start_server: StartServer, multiproc_dir: Path) -> Iterator[str]:
    with start_server(
        workers=WORKERS, env={"PROMETHEUS_MULTIPROC_DIR": str(multiproc_dir)}
    ) as (base_url, _log):
        yield base_url


def _samples(text: str, name: str) -> list[tuple[dict[str, str], float]]:
    return [
        (s.labels, s.value)
        for family in text_string_to_metric_families(text)
        for s in family.samples
        if s.name == name
    ]


def _totals(text: str) -> tuple[float, float]:
    """(card_not_found decisions, timed decisions) in one scrape; 0 if absent."""
    decisions = sum(
        value
        for labels, value in _samples(text, "authz_decisions_total")
        if labels == {"decision": "declined", "decline_reason": "card_not_found"}
    )
    timed = sum(
        value for _, value in _samples(text, "authz_decision_duration_seconds_count")
    )
    return decisions, timed


async def _swipe_concurrently(base_url: str) -> None:
    # Unknown cards: a decline (card_not_found) with no card to set up, and
    # still a full trip through authorize() and the database.
    async with httpx.AsyncClient(
        headers=api_headers(), base_url=base_url, timeout=30
    ) as client:
        responses = await asyncio.gather(
            *(
                client.post(
                    "/authorizations",
                    json={
                        "network_request_id": f"net-metrics-{uuid4().hex[:12]}-{i}",
                        "card_id": str(uuid4()),
                        "amount_cents": 100,
                        "currency": "USD",
                        "merchant_name": "Corner Coffee",
                        "merchant_category_code": "5814",
                    },
                )
                for i in range(SWIPES)
            )
        )
    assert all(r.status_code == 200 for r in responses)


def test_every_scrape_shows_the_sum_over_all_workers(
    metrics_server: str, multiproc_dir: Path
) -> None:
    # The server and its metrics directory live for the whole module, and CI
    # repeats each concurrency test (--count 10), so the totals keep growing
    # from one repeat to the next. Compare with a scrape taken just before.
    with httpx.Client(base_url=metrics_server, timeout=10) as client:
        before = _totals(client.get("/metrics").text)

        asyncio.run(_swipe_concurrently(metrics_server))

        # Each worker that served a swipe wrote its own files.
        assert len(list(multiproc_dir.glob("counter_*.db"))) >= 2

        for _ in range(SCRAPES):
            text = client.get("/metrics").text
            decisions, timed = _totals(text)
            # Exactly SWIPES more on every scrape, whichever worker answers:
            # without multiprocess mode this would be about SWIPES / WORKERS,
            # different each time.
            assert decisions - before[0] == SWIPES
            assert timed - before[1] == SWIPES

            # One breaker gauge per worker that built its limiter, each
            # labelled with its pid ("liveall"), all closed (Redis is up).
            states = _samples(text, "authz_circuit_breaker_state")
            assert states, "no circuit breaker state reported"
            assert {labels["circuit"] for labels, _ in states} == {"redis"}
            assert all("pid" in labels for labels, _ in states)
            assert all(value == 0 for _, value in states)

            # The backlog from the database, once per scrape whichever
            # worker answers: it isn't per-process, so multiprocess mode must
            # not sum it across workers (design-notes/slos.md).
            oldest = _samples(text, "authz_webhook_oldest_waiting_age_seconds")
            assert len(oldest) == 1
            assert len(_samples(text, "authz_webhook_deliveries")) == 2


def test_a_worker_that_stops_cleanly_drops_its_breaker_gauge(
    start_server: StartServer, tmp_path: Path
) -> None:
    """The lifespan calls mark_process_dead, so a stopped worker doesn't
    linger on the dashboard as a breaker frozen in its last state. Its
    counters stay: what it counted still happened."""
    with start_server(workers=2, env={"PROMETHEUS_MULTIPROC_DIR": str(tmp_path)}) as (
        base_url,
        _log,
    ):
        asyncio.run(_swipe_concurrently(base_url))
        assert list(tmp_path.glob("gauge_liveall_*.db"))
    # The server has shut down (SIGTERM, graceful) when the `with` ends.
    assert list(tmp_path.glob("gauge_liveall_*.db")) == []
    assert list(tmp_path.glob("counter_*.db"))
