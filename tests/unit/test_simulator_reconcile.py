"""The simulator's end-of-run reconcile: unanswered requests are sent again.

A fake server, in memory, plays the API: idempotent on network IDs, with
holds that can be captured or reversed once. It can apply a request and
then lose its answer, which is exactly what leaves a card uncertain.
"""

import asyncio
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
from simulator.checks import Tracker
from simulator.config import Config
from simulator.plan import CardPlan, Settlement, Swipe
from simulator.recorder import Recorder
from simulator.run import Outstanding, Simulation

BALANCE = 10_000


class FakeServer:
    """Just enough of the API for swipes, captures and reversals."""

    def __init__(self, cards: int, *, double_settle: bool = False) -> None:
        self.available = {f"card-{i}": BALANCE for i in range(cards)}
        # authorization id -> [card id, hold cents, status]
        self.holds: dict[str, list[Any]] = {}
        self.answers: dict[str, dict[str, Any]] = {}
        # Network ID -> how many more answers to lose after applying.
        self.lose: Counter[str] = Counter()
        # Network IDs that never reach the server at all, how many times.
        self.drop: Counter[str] = Counter()
        self.seen: Counter[str] = Counter()
        # A buggy server: a hold can be both captured and reversed.
        self.double_settle = double_settle

    async def request(
        self, method: str, url: str, *, json: Any = None
    ) -> httpx.Response:
        assert method == "POST"
        body: dict[str, Any] = json
        nid = str(
            body.get("network_request_id")
            or body.get("network_capture_id")
            or body.get("network_reversal_id")
        )
        self.seen[nid] += 1
        if self.drop[nid] > 0:
            self.drop[nid] -= 1
            raise httpx.ConnectError("refused")
        status, answer = self._apply(url, nid, body)
        if self.lose[nid] > 0:
            self.lose[nid] -= 1
            raise httpx.ReadError("answer lost")
        return httpx.Response(status, json=answer)

    def _apply(
        self, url: str, nid: str, body: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        if nid in self.answers:
            return 200, self.answers[nid]  # a repeat: the original answer
        if url == "/authorizations":
            card, amount = body["card_id"], body["amount_cents"]
            auth_id = f"auth-{nid}"
            approved = self.available[card] >= amount
            if approved:
                self.available[card] -= amount
                self.holds[auth_id] = [card, amount, "pending"]
            answer = {
                "authorization_id": auth_id,
                "amount_cents": amount,
                "decision": "approved" if approved else "declined",
                "decline_reason": None if approved else "insufficient_funds",
            }
        else:
            hold = self.holds[body["authorization_id"]]
            if hold[2] != "pending" and not self.double_settle:
                return 409, {"detail": "hold is not pending"}
            if url == "/captures":
                released = hold[1] - body["amount_cents"]
                hold[2] = "captured"
            else:
                released = hold[1]
                hold[2] = "reversed"
            self.available[hold[0]] += released
            answer = {
                "released_cents": released,
                "amount_cents": body.get("amount_cents"),
            }
        self.answers[nid] = answer
        return 200, answer


def _simulation(
    tmp_path: Path, server: FakeServer, cards: int = 2, **config: Any
) -> tuple[Simulation, Recorder]:
    recorder = Recorder(tmp_path / "run.jsonl")
    recorder.__enter__()
    settings: dict[str, Any] = {
        "cards": cards,
        # One attempt per request during the run, so a lost answer stays lost.
        "max_attempts": 1,
        "timeout": 1.0,
        "duplicate_rate": 0,
        **config,
    }
    sim = Simulation(Config(**settings), server, recorder, run_id="abcd1234", seed=1)
    sim.card_plans = [CardPlan(initial_balance_cents=BALANCE, hot=False)] * cards
    sim.card_ids = [f"card-{i}" for i in range(cards)]
    sim.tracker = Tracker(sim.card_plans)
    return sim, recorder


def _swipe(n: int, card: int, amount: int) -> Swipe:
    return Swipe(
        network_request_id=f"req-{n}",
        card_index=card,
        amount_cents=amount,
        merchant_name="Corner Coffee",
        merchant_category_code="5814",
        duplicate=None,
        settlement=Settlement(kind="none", delay=0),
    )


def _balances(sim: Simulation, server: FakeServer) -> dict[int, int]:
    return {i: server.available[c] for i, c in enumerate(sim.card_ids)}


def test_an_applied_swipe_whose_answer_was_lost_is_settled_by_resending(
    tmp_path: Path,
) -> None:
    server = FakeServer(2)
    server.lose["req-1"] = 1  # applied, but the network never hears back
    sim, recorder = _simulation(tmp_path, server)

    async def go() -> tuple[int, int]:
        await sim._swipe_flow(_swipe(1, 0, 2_500))
        await sim._swipe_flow(_swipe(2, 1, 1_000))
        assert sim.tracker.uncertain_cards() == {0}
        return await sim.reconcile()

    assert asyncio.run(go()) == (1, 1)
    # The resend got the original answer: approved once, not twice.
    assert server.available["card-0"] == BALANCE - 2_500
    assert sim.tracker.decisions["approved"] == 2
    assert sim.tracker.uncertain_cards() == set()
    assert sim.tracker.check_balances(_balances(sim, server)) == 2
    assert sim.tracker.violations == []
    assert [a.kind for a in recorder.attempts] == ["swipe", "swipe", "resend"]
    assert sim.outstanding.keys() == {"req-1"}  # answered ones were dropped


def test_a_swipe_that_never_arrived_is_decided_by_the_resend(tmp_path: Path) -> None:
    server = FakeServer(1)
    server.drop["req-1"] = 1  # the network's only attempt never got there
    sim, _ = _simulation(tmp_path, server, cards=1)

    async def go() -> tuple[int, int]:
        await sim._swipe_flow(_swipe(1, 0, 4_000))
        return await sim.reconcile()

    assert asyncio.run(go()) == (1, 1)
    assert server.seen["req-1"] == 2
    assert server.available["card-0"] == BALANCE - 4_000
    assert sim.tracker.check_balances(_balances(sim, server)) == 1
    assert sim.tracker.violations == []


def test_a_lost_capture_answer_is_resent_and_its_release_counted(
    tmp_path: Path,
) -> None:
    server = FakeServer(1)
    sim, _ = _simulation(tmp_path, server, cards=1)
    capture = Settlement(
        kind="capture", delay=0, network_capture_id="cap-1", capture_cents=600
    )

    async def go() -> tuple[int, int]:
        await sim._swipe_flow(_swipe(1, 0, 1_000))
        server.lose["cap-1"] = 1
        await sim._capture(capture, 0, "auth-req-1")
        assert sim.tracker.uncertain_cards() == {0}
        return await sim.reconcile()

    assert asyncio.run(go()) == (1, 1)
    # 1,000 held, 600 captured, 400 released back once.
    assert server.available["card-0"] == BALANCE - 600
    assert sim.tracker.check_balances(_balances(sim, server)) == 1
    assert sim.tracker.violations == []


def test_a_race_both_sides_accepted_after_resending_is_a_violation(
    tmp_path: Path,
) -> None:
    server = FakeServer(1, double_settle=True)
    sim, _ = _simulation(tmp_path, server, cards=1)
    race = Settlement(
        kind="race",
        delay=0,
        network_capture_id="cap-1",
        capture_cents=1_000,
        network_reversal_id="rev-1",
    )

    async def go() -> None:
        await sim._swipe_flow(_swipe(1, 0, 1_000))
        # Neither side's answer arrives during the run, so the race check
        # at the time sees nothing wrong.
        server.lose["cap-1"] = 1
        server.lose["rev-1"] = 1
        await sim._race(race, 0, "auth-req-1")
        assert sim.tracker.violations == []
        await sim.reconcile()

    asyncio.run(go())
    assert sim.tracker.violations == [
        (
            "race cap-1 / rev-1: both the capture and the reversal were accepted "
            "(seen after resending)"
        )
    ]


def test_a_correct_race_resolved_by_resending_passes(tmp_path: Path) -> None:
    server = FakeServer(1)
    sim, _ = _simulation(tmp_path, server, cards=1)
    race = Settlement(
        kind="race",
        delay=0,
        network_capture_id="cap-1",
        capture_cents=1_000,
        network_reversal_id="rev-1",
    )

    async def go() -> tuple[int, int]:
        await sim._swipe_flow(_swipe(1, 0, 1_000))
        server.lose["cap-1"] = 1
        server.lose["rev-1"] = 1
        await sim._race(race, 0, "auth-req-1")
        return await sim.reconcile()

    assert asyncio.run(go()) == (2, 2)  # one 200, one 409: both definite
    assert sim.tracker.violations == []
    assert sim.tracker.check_balances(_balances(sim, server)) == 1


def test_a_server_that_never_answers_leaves_the_card_uncertain(tmp_path: Path) -> None:
    server = FakeServer(1)
    server.drop["req-1"] = 100
    sim, recorder = _simulation(tmp_path, server, cards=1)

    async def go() -> tuple[int, int]:
        await sim._swipe_flow(_swipe(1, 0, 1_000))
        return await sim.reconcile()

    assert asyncio.run(go()) == (1, 0)
    assert server.seen["req-1"] == 1 + 3  # the run's attempt, then 3 resends
    assert sim.tracker.uncertain_cards() == {0}
    assert sim.tracker.violations == []
    assert sum(a.kind == "resend" for a in recorder.attempts) == 3


def test_reconcile_off_resends_nothing(tmp_path: Path) -> None:
    server = FakeServer(1)
    server.lose["req-1"] = 1
    sim, _ = _simulation(tmp_path, server, cards=1, reconcile=False)

    async def go() -> tuple[int, int]:
        await sim._swipe_flow(_swipe(1, 0, 1_000))
        return await sim.reconcile()

    assert asyncio.run(go()) == (0, 0)
    assert sim.outstanding == {}
    assert sim.tracker.uncertain_cards() == {0}


def test_stand_in_runs_never_resend_swipes(tmp_path: Path) -> None:
    """Advices settle an unanswered swipe; resending it too would decide it twice."""
    sim, _ = _simulation(tmp_path, FakeServer(1), cards=1, stand_in_limit_cents=5_000)
    sim._remember("req-1", Outstanding("/authorizations", {}, 0, 1_000))
    assert sim.outstanding == {}
