"""What the simulator can verify from the outside, using only responses.

- Idempotency (hard rule 4): every 2xx answer for one network ID is
  identical, and since every repeat the simulator sends has the same body, a
  409 "already used with a different request body" is always a bug.
- A capture/reversal race has at most one winner.
- A capture or reversal of a fresh pending hold is accepted.
- Money: each card ends at initial - approved + released, counting each
  network ID once however many times it was sent.

A card is only balance-checked when every request touching it got a
definite answer. After a timeout with no successful retry we don't know
whether the server applied the change, so the card is reported as
uncertain rather than guessed at.
"""

import statistics
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from simulator.client import Outcome
from simulator.plan import CardPlan
from simulator.recorder import AttemptRecord

CONFLICT_MARKER = "already used with a different request body"

# Below this share of swipe attempts answered within the client timeout, the
# run is overloaded: retries multiplied the load, most cards can't be
# balance-checked, and the run fails even with no violations seen.
OVERLOAD_ANSWER_RATE = 0.5


@dataclass
class CardBook:
    initial_cents: int
    debited_cents: int = 0
    released_cents: int = 0

    @property
    def expected_cents(self) -> int:
        return self.initial_cents - self.debited_cents + self.released_cents


@dataclass
class Tracker:
    cards: list[CardPlan]
    books: list[CardBook] = field(init=False)
    # Correctness failures: the run exits 1.
    violations: list[str] = field(default_factory=list[str])
    # Things that stopped a check from running, such as an unreadable
    # balance. Reported, but not failures of the service's guarantees.
    warnings: list[str] = field(default_factory=list[str])
    decisions: Counter[str] = field(default_factory=Counter[str])
    # Network ID -> the card it touches, registered before the first send.
    _card_of: dict[str, int] = field(default_factory=dict[str, int])
    # Network ID -> its first 2xx body. Later 2xx bodies must equal it.
    _first_ok: dict[str, Any] = field(default_factory=dict[str, Any])
    # Network IDs that got a definite answer (2xx or 4xx).
    _resolved: set[str] = field(default_factory=set[str])

    def __post_init__(self) -> None:
        self.books = [CardBook(c.initial_balance_cents) for c in self.cards]

    def expect(self, network_id: str, card_index: int) -> None:
        """Note a request before it's sent, so an unanswered one is noticed."""
        self._card_of[network_id] = card_index

    def _observe(self, network_id: str, outcome: Outcome) -> bool:
        """Check one answer. True if it's the first 2xx for this network ID.

        Callers apply a request's effect only on its first 2xx, so a
        duplicate or a retry is never counted twice.
        """
        if not outcome.definite:
            return False
        self._resolved.add(network_id)
        if outcome.status == 409 and CONFLICT_MARKER in str(outcome.body):
            self.violations.append(
                f"{network_id}: an identical repeat was refused as a different body"
            )
            return False
        if outcome.status is None or not 200 <= outcome.status < 300:
            return False
        if network_id not in self._first_ok:
            self._first_ok[network_id] = outcome.body
            return True
        if self._first_ok[network_id] != outcome.body:
            self.violations.append(
                f"{network_id}: a repeat got a different answer "
                f"({self._first_ok[network_id]!r} then {outcome.body!r})"
            )
        return False

    def authorization(
        self, network_id: str, card_index: int, amount_cents: int, outcome: Outcome
    ) -> str | None:
        """Record a swipe's answer. Returns the authorization id the first
        time the swipe is seen approved, which is when to plan its settlement."""
        if not self._observe(network_id, outcome):
            return None
        body: dict[str, Any] = outcome.body
        self.decisions[body.get("decline_reason") or body["decision"]] += 1
        if body["decision"] != "approved":
            return None
        self.books[card_index].debited_cents += amount_cents
        return str(body["authorization_id"])

    def settlement(
        self, network_id: str, card_index: int, outcome: Outcome, *, contested: bool
    ) -> None:
        """Record a capture's or reversal's answer.

        contested: sent in a race against the other one, so a 409 is expected.
        Otherwise the hold is fresh and pending, and refusing it is a bug.
        """
        if self._observe(network_id, outcome):
            self.books[card_index].released_cents += outcome.body["released_cents"]
        elif outcome.definite and outcome.status != 200 and not contested:
            self.violations.append(
                f"{network_id}: settling a pending hold was refused "
                f"({outcome.status} {outcome.body!r})"
            )

    def race(self, capture: Outcome, reversal: Outcome, authorization_id: str) -> None:
        if capture.status == 200 and reversal.status == 200:
            self.violations.append(
                f"authorization {authorization_id}: both the capture and the "
                "reversal were accepted"
            )

    def uncertain_cards(self) -> set[int]:
        """Cards with a request that never got a definite answer."""
        return {
            card
            for network_id, card in self._card_of.items()
            if network_id not in self._resolved
        }

    def unresolved(self) -> int:
        return sum(1 for n in self._card_of if n not in self._resolved)

    def check_balances(self, actual: dict[int, int]) -> int:
        """Compare final balances. Returns how many cards were checked."""
        uncertain = self.uncertain_cards()
        checked = 0
        for index, available in actual.items():
            if index in uncertain:
                continue
            checked += 1
            expected = self.books[index].expected_cents
            if available != expected:
                self.violations.append(
                    f"card {index}: available {available}, expected {expected}"
                )
        return checked


def _percentile(values: list[float], pct: int) -> float | None:
    if not values:
        return None
    if len(values) == 1:
        return round(values[0], 1)
    # quantiles(n=100) gives the 99 cut points between percentiles 1..99.
    return round(statistics.quantiles(values, n=100, method="inclusive")[pct - 1], 1)


def summarize(
    attempts: list[AttemptRecord],
    tracker: Tracker,
    *,
    target_rate: float,
    swipes_sent: int,
    swipe_seconds: float,
    max_lag_ms: float,
    cards_checked: int,
    abandoned: int,
    interrupted: bool,
) -> dict[str, Any]:
    by_kind: dict[str, Counter[str]] = {}
    latencies: dict[str, list[float]] = {}
    for a in attempts:
        outcome = str(a.status) if a.status is not None else (a.error or "error")
        by_kind.setdefault(a.kind, Counter())[outcome] += 1
        if a.status is not None:
            latencies.setdefault(a.kind, []).append(a.latency_ms)
    swipe_attempts = [a for a in attempts if a.kind == "swipe"]
    answered = sum(1 for a in swipe_attempts if a.status is not None)
    answer_rate = round(answered / len(swipe_attempts), 3) if swipe_attempts else None
    return {
        "target_rate": target_rate,
        # New swipes only (bursts included), per second of the swipe phase.
        "achieved_rate": round(swipes_sent / swipe_seconds, 2) if swipe_seconds else 0,
        "swipes": swipes_sent,
        "requests": len(attempts),
        "retries": sum(1 for a in attempts if a.attempt > 1),
        "timeouts": sum(1 for a in attempts if a.error == "timeout"),
        "by_kind": {k: dict(v) for k, v in sorted(by_kind.items())},
        "latency_ms": {
            k: {"p50": _percentile(v, 50), "p99": _percentile(v, 99)}
            for k, v in sorted(latencies.items())
        },
        "decisions": dict(tracker.decisions),
        "unresolved": tracker.unresolved(),
        # Share of swipe attempts (retries included) that got any answer
        # before the timeout. Low means the server was overloaded.
        "swipe_answer_rate": answer_rate,
        "overloaded": answer_rate is not None and answer_rate < OVERLOAD_ANSWER_RATE,
        "cards": len(tracker.cards),
        "cards_checked": cards_checked,
        "cards_uncertain": len(tracker.uncertain_cards()),
        "max_schedule_lag_ms": round(max_lag_ms, 1),
        "abandoned_tasks": abandoned,
        "interrupted": interrupted,
        "violations": tracker.violations,
        "warnings": tracker.warnings,
    }
