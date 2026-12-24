"""One simulator run: set up cards, send swipes on schedule, settle, check.

Everything runs on one asyncio event loop. Each swipe is its own task, so
hundreds can wait on the network at once on one thread: `await` hands the
thread to another task until the response arrives. Because only one task
runs at a time between awaits, the shared Tracker and Recorder need no locks.
"""

import asyncio
import math
import random
import secrets
import signal
from collections.abc import Coroutine
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from simulator import toxiproxy
from simulator.checks import Tracker, summarize
from simulator.client import (
    Outcome,
    Requester,
    RetryPolicy,
    RoutedClient,
    Sender,
    ShardedClient,
    api_headers,
)
from simulator.config import Config
from simulator.plan import CardPlan, Duplicate, Planner, Settlement, Swipe
from simulator.recorder import Kind, Recorder

# Setup and final checks aren't part of the simulated traffic, so they get a
# generous timeout of their own instead of the network's 1 second.
SETUP_TIMEOUT_SECONDS = 10.0
SETUP_CONCURRENCY = 20
# Sends of a setup or final-check request the server sheds (503) before
# giving up: with capped backoff, about 20 s of waiting for room.
SETUP_SHED_ATTEMPTS = 25
# httpx clients the requests are spread over (see ShardedClient).
CLIENT_SHARDS = 8
# Sends of one unanswered request after the run (each one admitted past
# shedding, with the setup timeout) before its card is given up on.
RECONCILE_ATTEMPTS = 3


@dataclass(frozen=True)
class Outstanding:
    """A request that may still need an answer after the run: everything
    needed to send it again with the same network ID and body."""

    path: str
    body: dict[str, Any]
    card: int
    # Swipes only: the amount the card's book is debited if it's approved.
    amount_cents: int = 0
    # Capture/reversal races only: the other request's network ID.
    contested_with: str | None = None


class SetupError(Exception):
    """The run couldn't start: the API is down, creating cards failed, or
    Toxiproxy couldn't be set up."""


@dataclass(frozen=True)
class Report:
    path: Path
    summary: dict[str, Any]

    @property
    def ok(self) -> bool:
        """No violations, and not so overloaded that little could be checked."""
        return not self.summary["violations"] and not self.summary["overloaded"]


def default_out_path(run_id: str) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return Path("simulator-runs") / f"{stamp}-{run_id}.jsonl"


class Simulation:
    def __init__(
        self,
        config: Config,
        client: Requester,
        recorder: Recorder,
        *,
        run_id: str,
        seed: int,
    ) -> None:
        self.config = config
        self.recorder = recorder
        self.run_id = run_id
        self.planner = Planner(config, run_id, seed)
        self.sender = Sender(
            client,
            recorder,
            RetryPolicy(timeout=config.timeout, max_attempts=config.max_attempts),
            asyncio.Semaphore(config.max_in_flight),
        )
        self.card_plans: list[CardPlan] = []
        self.card_ids: list[str] = []
        self.tracker = Tracker([])
        # Set when no more swipes will be scheduled: settlements still
        # waiting out their delay are sent straight away.
        self.draining = asyncio.Event()
        # Set by Ctrl-C (SIGINT) or SIGTERM: stop scheduling new swipes.
        self.stopping = asyncio.Event()
        # Strong references to running tasks. The event loop only keeps weak
        # ones, so a task nobody holds can be garbage-collected mid-flight.
        self.tasks: set[asyncio.Task[None]] = set()
        self.swipes_sent = 0
        self.max_lag_ms = 0.0
        # Network request IDs the network has stood in for, so it does so at
        # most once per swipe even when a duplicate times out too.
        self.stood_in: set[str] = set()
        # Advice delays and duplicates. Whether a swipe times out isn't
        # reproducible anyway, so this needn't come from the plan's seed.
        self.rng = random.Random(seed)
        # Requests sent but not answered yet, by network ID (see reconcile).
        # An entry is dropped once its request is answered, so this stays
        # small however long the run is.
        self.outstanding: dict[str, Outstanding] = {}

    def spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task[None]) -> None:
        self.tasks.discard(task)
        # A bug in a flow shouldn't vanish silently in a background task.
        if not task.cancelled() and (exc := task.exception()) is not None:
            self.tracker.violations.append(f"simulator error: {exc!r}")

    async def _wait(self, seconds: float, until: asyncio.Event) -> None:
        """Sleep, but wake early if `until` is set."""
        if seconds <= 0 or until.is_set():
            return
        try:
            await asyncio.wait_for(until.wait(), timeout=seconds)
        except TimeoutError:
            pass

    # Setup

    async def setup(self) -> None:
        # Sender turns a refused connection or a timeout into status None.
        outcome = await self.sender.send_until_admitted(
            kind="health",
            network_id=None,
            method="GET",
            path="/openapi.json",
            shed_attempts=SETUP_SHED_ATTEMPTS,
            timeout=SETUP_TIMEOUT_SECONDS,
            log_response=False,
        )
        if outcome.status != 200:
            raise SetupError(
                f"the API at {self.config.base_url} isn't answering "
                f"(status {outcome.status}). Is `uv run fastapi dev` running?"
            )
        self.card_plans = self.planner.cards()
        self.tracker = Tracker(self.card_plans)
        gate = asyncio.Semaphore(SETUP_CONCURRENCY)

        async def create(plan: CardPlan) -> str:
            async with gate:
                # POST /cards has no idempotency key, so a retry after a
                # timeout could open a second card: never retry that. A shed
                # 503 is different: the server never read the request.
                outcome = await self.sender.send_until_admitted(
                    kind="card",
                    network_id=None,
                    method="POST",
                    path="/cards",
                    body={"initial_balance_cents": plan.initial_balance_cents},
                    shed_attempts=SETUP_SHED_ATTEMPTS,
                    timeout=SETUP_TIMEOUT_SECONDS,
                )
            if outcome.status != 201:
                raise SetupError(
                    f"creating a card failed: {outcome.status} {outcome.body!r}"
                )
            return str(outcome.body["id"])

        # gather keeps the results in the order of the plans.
        self.card_ids = list(
            await asyncio.gather(*(create(p) for p in self.card_plans))
        )

    # Swipes

    async def schedule(self) -> float:
        """Launch swipes at their due times. Returns how long it ran, in seconds.

        Open loop: each swipe starts on schedule whether or not earlier ones
        have been answered. A load generator that waits for each answer
        before sending the next slows down exactly when the server does, and
        hides the slowness it should be measuring ("coordinated omission").
        """
        loop = asyncio.get_running_loop()
        start = loop.time()
        for arrival in self.planner.arrivals(self.card_plans):
            await self._wait(start + arrival.due - loop.time(), self.stopping)
            if self.stopping.is_set():
                break
            # How late this arrival is: a sign the simulator itself is the
            # bottleneck, not the server.
            lag = (loop.time() - start - arrival.due) * 1000
            self.max_lag_ms = max(self.max_lag_ms, lag)
            for swipe in arrival.swipes:
                self.swipes_sent += 1
                self.spawn(self._swipe_flow(swipe))
        # Wait out the last gap so a run lasts `seconds`, not slightly less.
        await self._wait(start + self.config.seconds - loop.time(), self.stopping)
        return loop.time() - start

    def _swipe_body(self, swipe: Swipe) -> dict[str, Any]:
        return {
            "network_request_id": swipe.network_request_id,
            "card_id": self.card_ids[swipe.card_index],
            "amount_cents": swipe.amount_cents,
            "currency": "USD",
            "merchant_name": swipe.merchant_name,
            "merchant_category_code": swipe.merchant_category_code,
        }

    async def _with_duplicate(
        self,
        duplicate: Duplicate,
        send: Coroutine[Any, Any, None],
        resend: Coroutine[Any, Any, None],
    ) -> None:
        """Run `send`, and `resend` too if the plan says to send it twice."""
        if duplicate is None:
            resend.close()  # never awaited: close it to avoid a warning
            await send
        elif duplicate == "concurrent":
            await asyncio.gather(send, resend)
        else:
            delay = duplicate

            async def later() -> None:
                await asyncio.sleep(delay)
                await resend

            # A separate task, so the original's settlement isn't held up.
            self.spawn(later())
            await send

    def _remember(self, network_id: str, request: Outstanding) -> None:
        if self.config.reconcile and self.config.stand_in_limit_cents is None:
            self.outstanding[network_id] = request

    def _forget_if_answered(self, network_id: str) -> None:
        if self.tracker.answered(network_id):
            self.outstanding.pop(network_id, None)

    async def _swipe_flow(self, swipe: Swipe) -> None:
        body = self._swipe_body(swipe)
        self.tracker.expect(swipe.network_request_id, swipe.card_index)
        self._remember(
            swipe.network_request_id,
            Outstanding(
                path="/authorizations",
                body=body,
                card=swipe.card_index,
                amount_cents=swipe.amount_cents,
            ),
        )

        stand_in = self.config.stand_in_limit_cents is not None

        async def one(kind: Kind) -> None:
            outcome = await self.sender.send(
                kind=kind,
                network_id=swipe.network_request_id,
                method="POST",
                path="/authorizations",
                body=body,
                # A network that stands in doesn't retry: it decides.
                retry=not stand_in,
            )
            if swipe.network_request_id in self.stood_in:
                # Decided already; its advice settles the books.
                self.tracker.late_swipe(swipe.network_request_id, outcome)
                return
            if stand_in and not outcome.definite:
                # A duplicate of this swipe may have been answered already:
                # then the network has its answer and doesn't stand in.
                if not self.tracker.answered(swipe.network_request_id):
                    self._stand_in(swipe, body)
                return
            authorization_id = self.tracker.authorization(
                swipe.network_request_id, swipe.card_index, swipe.amount_cents, outcome
            )
            self._forget_if_answered(swipe.network_request_id)
            # Only the first approval of this network ID plans a settlement,
            # whether it came from the original or the duplicate.
            if authorization_id is not None:
                self.spawn(self._settle(swipe, authorization_id))

        await self._with_duplicate(
            swipe.duplicate, one("swipe"), one("duplicate_swipe")
        )

    # Stand-in processing

    def _stand_in(self, swipe: Swipe, body: dict[str, Any]) -> None:
        """No answer in time: decide the swipe ourselves, then advise the server.

        Approve up to the stand-in limit, decline the rest: the network
        can't see the balance, so it caps what it risks per swipe.
        """
        limit = self.config.stand_in_limit_cents
        assert limit is not None
        network_id = swipe.network_request_id
        if network_id in self.stood_in:
            return
        self.stood_in.add(network_id)
        decision = "approved" if swipe.amount_cents <= limit else "declined"
        advice_id = f"{network_id}-advice"
        self.tracker.stood_in(network_id, advice_id, swipe.card_index)
        self.tracker.stand_ins[decision] += 1
        self.recorder.stand_in(
            network_id=network_id,
            advice_id=advice_id,
            card_index=swipe.card_index,
            decision=decision,
            amount_cents=swipe.amount_cents,
        )
        advice = {
            "advice_id": advice_id,
            "decision": decision,
            "reason": "issuer_timeout",
            "authorization": body,
        }
        self.spawn(self._advise(swipe, advice_id, advice, decision))

    async def _advise(
        self, swipe: Swipe, advice_id: str, body: dict[str, Any], decision: str
    ) -> None:
        delay = self.rng.uniform(
            self.config.advice_delay_min, self.config.advice_delay_max
        )
        # Advices still go out while draining, just without waiting.
        await self._wait(delay, self.draining)
        duplicate: Duplicate = (
            "concurrent" if self.rng.random() < self.config.duplicate_rate else None
        )

        async def one(kind: Kind) -> None:
            outcome = await self.sender.send(
                kind=kind,
                network_id=advice_id,
                method="POST",
                path="/advices",
                body=body,
                timeout=self.config.advice_timeout,
                max_attempts=self.config.advice_max_attempts,
            )
            authorization_id = self.tracker.advice(
                advice_id, swipe.card_index, swipe.amount_cents, decision, outcome
            )
            # A stand-in approval is settled like any other approval.
            if authorization_id is not None:
                self.spawn(self._settle(swipe, authorization_id))

        await self._with_duplicate(duplicate, one("advice"), one("duplicate_advice"))

    # Settlements

    async def _settle(self, swipe: Swipe, authorization_id: str) -> None:
        plan = swipe.settlement
        if plan.kind == "none":
            return  # left pending, for the hold expiry worker
        await self._wait(plan.delay, self.draining)
        card = swipe.card_index
        if plan.kind == "capture":
            await self._capture(plan, card, authorization_id)
        elif plan.kind == "reversal":
            await self._reversal(plan, card, authorization_id)
        else:
            await self._race(plan, card, authorization_id)

    def _capture_body(self, plan: Settlement, authorization_id: str) -> dict[str, Any]:
        return {
            "network_capture_id": plan.network_capture_id,
            "authorization_id": authorization_id,
            "amount_cents": plan.capture_cents,
        }

    def _reversal_body(self, plan: Settlement, authorization_id: str) -> dict[str, Any]:
        return {
            "network_reversal_id": plan.network_reversal_id,
            "authorization_id": authorization_id,
        }

    async def _send_settlement(
        self,
        kind: Kind,
        network_id: str,
        path: str,
        body: dict[str, Any],
        card: int,
        *,
        contested: bool = False,
    ) -> Outcome:
        outcome = await self.sender.send(
            kind=kind, network_id=network_id, method="POST", path=path, body=body
        )
        self.tracker.settlement(network_id, card, outcome, contested=contested)
        self._forget_if_answered(network_id)
        return outcome

    async def _capture(
        self, plan: Settlement, card: int, authorization_id: str
    ) -> None:
        assert plan.network_capture_id is not None
        network_id = plan.network_capture_id
        body = self._capture_body(plan, authorization_id)
        self.tracker.expect(network_id, card)
        self._remember(network_id, Outstanding("/captures", body, card))

        async def one(kind: Kind) -> None:
            await self._send_settlement(kind, network_id, "/captures", body, card)

        await self._with_duplicate(
            plan.capture_duplicate, one("capture"), one("duplicate_capture")
        )

    async def _reversal(
        self, plan: Settlement, card: int, authorization_id: str
    ) -> None:
        assert plan.network_reversal_id is not None
        network_id = plan.network_reversal_id
        body = self._reversal_body(plan, authorization_id)
        self.tracker.expect(network_id, card)
        self._remember(network_id, Outstanding("/reversals", body, card))

        async def one(kind: Kind) -> None:
            await self._send_settlement(kind, network_id, "/reversals", body, card)

        await self._with_duplicate(
            plan.reversal_duplicate, one("reversal"), one("duplicate_reversal")
        )

    async def _race(self, plan: Settlement, card: int, authorization_id: str) -> None:
        """A capture and a reversal at the same moment. The hold row lock
        must let exactly one of them move the hold out of pending."""
        assert plan.network_capture_id is not None
        assert plan.network_reversal_id is not None
        capture_id, reversal_id = plan.network_capture_id, plan.network_reversal_id
        capture_body = self._capture_body(plan, authorization_id)
        reversal_body = self._reversal_body(plan, authorization_id)
        self.tracker.expect(capture_id, card)
        self.tracker.expect(reversal_id, card)
        self._remember(
            capture_id,
            Outstanding("/captures", capture_body, card, contested_with=reversal_id),
        )
        self._remember(
            reversal_id,
            Outstanding("/reversals", reversal_body, card, contested_with=capture_id),
        )
        capture, reversal = await asyncio.gather(
            self._send_settlement(
                "capture", capture_id, "/captures", capture_body, card, contested=True
            ),
            self._send_settlement(
                "reversal",
                reversal_id,
                "/reversals",
                reversal_body,
                card,
                contested=True,
            ),
        )
        self.tracker.race(capture, reversal, authorization_id)

    # End of run

    async def drain(self) -> int:
        """Send settlements now and wait for everything still running.

        Returns how many tasks were cancelled at the deadline. Their requests
        never got an answer, so their cards count as uncertain.
        """
        self.draining.set()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.config.drain_seconds
        # Tasks can start more tasks (an approval starts its settlement), so
        # keep waiting until none are left or time is up.
        while self.tasks and (remaining := deadline - loop.time()) > 0:
            await asyncio.wait(set(self.tasks), timeout=remaining)
        abandoned = len(self.tasks)
        for task in list(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.wait(set(self.tasks))
        return abandoned

    async def reconcile(self) -> tuple[int, int]:
        """Send every request that never got an answer again, until it does.

        A request whose every attempt timed out or was shed leaves its card
        uncertain: the server may or may not have applied it, so the card's
        expected balance is unknown and the final balance check skips it.
        In a short run that's a handful of cards; in a long one, one such
        request per card is enough to skip most of them.

        A real network resolves this the same way: it sends the request
        again with the same network ID. Idempotency makes that safe. If the
        server applied the first copy, it returns that original answer; if
        it never saw one, it decides now. Either way the answer says exactly
        what happened, so the card can be checked. A swipe approved here
        gets no settlement (its hold stays pending, for the expiry pass);
        a race whose two sides both end up accepted is still a violation.

        Each request gets up to RECONCILE_ATTEMPTS sends, each admitted past
        shedding and given the setup timeout, and all of them share
        Config.final_check_deadline. Returns (requests resent, answered).
        """
        todo = [
            (network_id, request)
            for network_id, request in self.outstanding.items()
            if not self.tracker.answered(network_id)
        ]
        if not todo:
            return 0, 0
        gate = asyncio.Semaphore(SETUP_CONCURRENCY)

        async def resend(network_id: str, request: Outstanding) -> None:
            async def send() -> Outcome:
                return await self.sender.send_until_admitted(
                    kind="resend",
                    network_id=network_id,
                    method="POST",
                    path=request.path,
                    body=request.body,
                    shed_attempts=SETUP_SHED_ATTEMPTS,
                    timeout=SETUP_TIMEOUT_SECONDS,
                )

            async with gate:
                outcome = await send()
                for _ in range(1, RECONCILE_ATTEMPTS):
                    if outcome.definite:
                        break
                    outcome = await send()
            if request.path == "/authorizations":
                # The returned authorization id would plan a settlement;
                # the run is over, so the hold is left pending instead.
                self.tracker.authorization(
                    network_id, request.card, request.amount_cents, outcome
                )
            else:
                self.tracker.settlement(
                    network_id,
                    request.card,
                    outcome,
                    contested=request.contested_with is not None,
                )

        try:
            async with asyncio.timeout(self.config.final_check_deadline):
                await asyncio.gather(*(resend(n, r) for n, r in todo))
        except TimeoutError:
            pass  # still unanswered: those cards stay uncertain
        resent_ids = {network_id for network_id, _ in todo}
        for network_id, request in todo:
            partner = request.contested_with
            # Each race once (by the capture's side when both were resent).
            if partner is None or (
                partner in resent_ids and request.path != "/captures"
            ):
                continue
            if self.tracker.accepted(network_id) and self.tracker.accepted(partner):
                self.tracker.violations.append(
                    f"race {network_id} / {partner}: both the capture and the "
                    "reversal were accepted (seen after resending)"
                )
        answered = sum(1 for n in resent_ids if self.tracker.answered(n))
        return len(todo), answered

    async def final_balances(self) -> dict[int, int]:
        """The available balance of every card that can be checked.

        Cards with an unanswered request are skipped: their expected balance
        is unknown, so reading it would prove nothing. Each read is one
        attempt, and all of them share one deadline, so an overloaded server
        delays the end of a run by at most Config.final_check_deadline rather than
        by a retried timeout per card.
        """
        uncertain = self.tracker.uncertain_cards()
        wanted = [
            (i, card_id)
            for i, card_id in enumerate(self.card_ids)
            if i not in uncertain
        ]
        gate = asyncio.Semaphore(SETUP_CONCURRENCY)
        balances: dict[int, int] = {}
        unreadable: list[int] = []

        async def fetch(index: int, card_id: str) -> None:
            async with gate:
                outcome = await self.sender.send_until_admitted(
                    kind="balance",
                    network_id=None,
                    method="GET",
                    path=f"/cards/{card_id}",
                    shed_attempts=SETUP_SHED_ATTEMPTS,
                    timeout=SETUP_TIMEOUT_SECONDS,
                )
            if outcome.status == 200:
                balances[index] = outcome.body["available_cents"]
            else:
                unreadable.append(index)

        try:
            async with asyncio.timeout(self.config.final_check_deadline):
                await asyncio.gather(*(fetch(i, c) for i, c in wanted))
        except TimeoutError:
            pass  # the cards not read yet are reported below
        missing = len(wanted) - len(balances)
        if missing:
            # An availability problem, not a wrong balance: report it, but
            # don't call it a violation.
            self.tracker.warnings.append(
                f"{missing} card balances couldn't be read "
                f"({len(unreadable)} errors, the rest past the "
                f"{self.config.final_check_deadline:.0f}s deadline)"
            )
        return balances


def _install_stop_handlers(stopping: asyncio.Event) -> None:
    """Ctrl-C or SIGTERM: stop sending new swipes, then finish as normal."""
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stopping.set)
        except (NotImplementedError, RuntimeError):
            pass  # Windows, or not the main thread: default handling


async def run(config: Config, *, handle_signals: bool = True) -> Report:
    # Random, not from the seed: two runs with the same seed must still use
    # different network IDs (see Planner).
    run_id = secrets.token_hex(4)
    # A seed is always used, and logged, so a run's plan can be repeated.
    seed = (
        config.seed
        if config.seed is not None
        else random.SystemRandom().getrandbits(32)
    )
    path = config.out or default_out_path(run_id)
    # The client's own timeout is off: Sender bounds each attempt itself.
    # Each shard's pool allows every in-flight request a connection (the
    # in-flight semaphore caps the total), so no request spends its 1 second
    # waiting for one; only idle keep-alive connections are split between
    # them. Sharding: see ShardedClient.
    limits = httpx.Limits(
        max_connections=config.max_in_flight + SETUP_CONCURRENCY,
        max_keepalive_connections=math.ceil(config.max_in_flight / CLIENT_SHARDS),
    )
    # AsyncExitStack closes every client it entered when the block ends.
    async with AsyncExitStack() as stack:

        async def sharded(base_url: str) -> ShardedClient:
            return ShardedClient(
                [
                    await stack.enter_async_context(
                        httpx.AsyncClient(
                            base_url=base_url,
                            headers=api_headers(),
                            timeout=None,
                            limits=limits,
                        )
                    )
                    for _ in range(CLIENT_SHARDS)
                ]
            )

        client: Requester = await sharded(config.base_url)
        if config.auth_url is not None and config.auth_url != config.base_url:
            # Only swipes take the other route (through Toxiproxy, say).
            client = RoutedClient(
                client, {"/authorizations": await sharded(config.auth_url)}
            )
        with Recorder(path) as recorder:
            sim = Simulation(config, client, recorder, run_id=run_id, seed=seed)
            recorder.run_started(
                run_id=run_id,
                seed=seed,
                started_at=datetime.now(UTC).isoformat(),
                # vars() turns the dataclass into a dict of its fields.
                config={
                    k: str(v) if isinstance(v, Path) else v
                    for k, v in vars(config).items()
                },
            )
            if handle_signals:
                _install_stop_handlers(sim.stopping)
            await sim.setup()
            async with AsyncExitStack() as faults:
                if config.toxiproxy_api is not None and config.toxic_latency_ms:
                    try:
                        await faults.enter_async_context(
                            toxiproxy.latency(
                                config.toxiproxy_api,
                                config.toxiproxy_proxy,
                                config.toxic_latency_ms,
                                config.toxic_stream,
                            )
                        )
                    except toxiproxy.ToxiproxyError as e:
                        raise SetupError(str(e)) from e
                # Through the drain too: removing the toxic while swipes are
                # still in flight would hand them their answers early.
                # Settlements and advices don't go through the proxy anyway.
                swipe_seconds = await sim.schedule()
                abandoned = await sim.drain()
            resent, resent_answered = await sim.reconcile()
            balances = await sim.final_balances()
            checked = sim.tracker.check_balances(balances)
            summary = {
                "run_id": run_id,
                "seed": seed,
                "timeout": config.timeout,
                **summarize(
                    recorder.attempts,
                    sim.tracker,
                    target_rate=config.rate,
                    swipes_sent=sim.swipes_sent,
                    swipe_seconds=swipe_seconds,
                    max_lag_ms=sim.max_lag_ms,
                    cards_checked=checked,
                    abandoned=abandoned,
                    interrupted=sim.stopping.is_set(),
                    stand_in=config.stand_in_limit_cents is not None,
                    resent=resent,
                    resent_answered=resent_answered,
                ),
            }
            recorder.summary(summary)
    return Report(path=path, summary=summary)
