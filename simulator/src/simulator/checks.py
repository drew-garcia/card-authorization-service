"""What the simulator can verify from the outside, using only responses.

- Idempotency (hard rule 4): every 2xx answer for one network ID is
  identical, and since every repeat the simulator sends has the same body, a
  409 "already used with a different request body" is always a bug.
- A capture/reversal race has at most one winner.
- A capture or reversal of a fresh pending hold is accepted.
- Money: each card ends at initial - approved + released, counting each
  network ID once however many times it was sent.
- Stand-in: when the network decided a swipe itself, its decision is final,
  whatever the server had decided: the card is debited only if the network
  approved, once its advice is answered. The server must accept every
  advice; refusing one is a violation.

A card is only balance-checked when every request touching it got a
definite answer. After a timeout with no successful retry we don't know
whether the server applied the change, so the card is reported as
uncertain rather than guessed at.
"""

import statistics
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from simulator.client import SHED_STATUS, Outcome
from simulator.plan import CardPlan
from simulator.recorder import AttemptRecord

CONFLICT_MARKER = "already used with a different request body"

# Below this share of swipe attempts answered within the client timeout, the
# run is overloaded: retries multiplied the load, most cards can't be
# balance-checked, and the run fails even with no violations seen.
OVERLOAD_ANSWER_RATE = 0.5

# Above this share of decisions declined velocity_exceeded, the run warns:
# most swipes stopped at the card's usage limit, so captures, reversals and
# the ledger saw little traffic, and a pass proves less than it looks. A
# warning, not a failure: a run that tests the limits on purpose is valid.
# Velocity limits arrived after the bug bash's sizing rule (20 cards per
# swipe/s), which gave 83% velocity_exceeded at 25/s for 10 minutes.
VELOCITY_WARNING_SHARE = 0.5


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
    # Stand-in decisions by decision, and how the server reconciled them.
    stand_ins: Counter[str] = field(default_factory=Counter[str])
    advice_outcomes: Counter[str] = field(default_factory=Counter[str])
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

    def answered(self, network_id: str) -> bool:
        """True once any copy of this request got a definite answer."""
        return network_id in self._resolved

    def accepted(self, network_id: str) -> bool:
        """True once any copy of this request got a 2xx answer."""
        return network_id in self._first_ok

    def stood_in(self, network_id: str, advice_id: str, card_index: int) -> None:
        """The network decided this swipe itself; its advice now settles it.

        The swipe's own answer no longer matters for the money (a late
        answer is still checked for idempotency, see late_swipe), so the
        card's certainty now rests on the advice getting an answer.
        """
        self._card_of.pop(network_id, None)
        self.expect(advice_id, card_index)

    def late_swipe(self, network_id: str, outcome: Outcome) -> None:
        """An answer to a swipe the network has already stood in for.

        Checked like any answer (a repeat must get the original response),
        but it moves no money in the books: the advice does.
        """
        self._observe(network_id, outcome)

    def advice(
        self,
        advice_id: str,
        card_index: int,
        amount_cents: int,
        decision: str,
        outcome: Outcome,
    ) -> str | None:
        """Record an advice's answer. Returns the authorization id the first
        time a stand-in approval is accepted, which is when to settle it."""
        first = self._observe(advice_id, outcome)
        if outcome.definite and outcome.status != 200:
            self.violations.append(
                f"{advice_id}: the server refused a stand-in advice "
                f"({outcome.status} {outcome.body!r})"
            )
            return None
        if not first:
            return None
        body: dict[str, Any] = outcome.body
        if body.get("decision") != decision:
            self.violations.append(
                f"{advice_id}: advised {decision}, recorded {body.get('decision')}"
            )
            return None
        self.advice_outcomes[body.get("outcome", "?")] += 1
        if decision != "approved":
            return None
        self.books[card_index].debited_cents += amount_cents
        return str(body["authorization_id"])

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


def _definite(a: AttemptRecord) -> bool:
    """The server answered, and the answer means something (not a 5xx)."""
    return a.status is not None and a.status < 500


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
    stand_in: bool = False,
    resent: int = 0,
    resent_answered: int = 0,
) -> dict[str, Any]:
    by_kind: dict[str, Counter[str]] = {}
    latencies: dict[str, list[float]] = {}
    shed_latencies: list[float] = []
    for a in attempts:
        outcome = str(a.status) if a.status is not None else (a.error or "error")
        by_kind.setdefault(a.kind, Counter())[outcome] += 1
        if _definite(a):
            latencies.setdefault(a.kind, []).append(a.latency_ms)
        elif a.status == SHED_STATUS:
            shed_latencies.append(a.latency_ms)
    swipe_attempts = [a for a in attempts if a.kind == "swipe"]
    answered = sum(1 for a in swipe_attempts if _definite(a))
    answer_rate = round(answered / len(swipe_attempts), 3) if swipe_attempts else None
    advice_attempts = [a for a in attempts if a.kind == "advice"]
    advice_answered = sum(1 for a in advice_attempts if _definite(a))
    advice_rate = (
        round(advice_answered / len(advice_attempts), 3) if advice_attempts else None
    )
    # With stand-in on, unanswered swipes are the point: the network decides
    # and the advices carry the decisions. The run is overloaded only if
    # too few of those got through. A swipe answered in time needs no
    # advice, so a run with no advices at all is fine.
    decisions = sum(tracker.decisions.values())
    velocity_share = (
        round(tracker.decisions["velocity_exceeded"] / decisions, 3)
        if decisions
        else None
    )
    # A new list, so the tracker's own warnings aren't changed by summarizing.
    warnings = list(tracker.warnings)
    if velocity_share is not None and velocity_share > VELOCITY_WARNING_SHARE:
        warnings.append(
            f"{velocity_share:.0%} of swipes were declined velocity_exceeded: "
            "captures, reversals and the ledger were barely exercised. Raise "
            "the VELOCITY_* limits or add cards "
            '(design-notes/velocity-limits.md, "Sizing a simulation")'
        )
    if stand_in:
        overloaded = advice_rate is not None and advice_rate < OVERLOAD_ANSWER_RATE
    else:
        overloaded = answer_rate is not None and answer_rate < OVERLOAD_ANSWER_RATE
    return {
        "target_rate": target_rate,
        # New swipes only (bursts included), per second of the swipe phase.
        "achieved_rate": round(swipes_sent / swipe_seconds, 2) if swipe_seconds else 0,
        "swipes": swipes_sent,
        "requests": len(attempts),
        "retries": sum(1 for a in attempts if a.attempt > 1),
        "timeouts": sum(1 for a in attempts if a.error == "timeout"),
        "by_kind": {k: dict(v) for k, v in sorted(by_kind.items())},
        # Definite answers only (below 500), so a fast 503 doesn't make the
        # server look quicker than it is; the 503s have their own entry.
        "latency_ms": {
            k: {"p50": _percentile(v, 50), "p99": _percentile(v, 99)}
            for k, v in sorted(latencies.items())
        },
        # Attempts the server shed (503: too busy, nothing done), all kinds.
        "shed": len(shed_latencies),
        "shed_latency_ms": {
            "p50": _percentile(shed_latencies, 50),
            "p99": _percentile(shed_latencies, 99),
        },
        "decisions": dict(tracker.decisions),
        "velocity_exceeded_share": velocity_share,
        "unresolved": tracker.unresolved(),
        # Requests still unanswered after the run, sent again (same ID, same
        # body) until answered, so their cards can be checked (see
        # Simulation.reconcile); and how many got an answer that way.
        "resent": resent,
        "resent_answered": resent_answered,
        # Share of swipe attempts (retries included) that got a definite
        # answer (below 500) before the timeout. A 503 from load shedding is
        # quick but isn't an answer: counting it would let a run that shed
        # most of its swipes look healthy. Low means the server was overloaded.
        "swipe_answer_rate": answer_rate,
        "stand_in": stand_in,
        "stand_ins": dict(tracker.stand_ins),
        "advice_outcomes": dict(tracker.advice_outcomes),
        "advice_answer_rate": advice_rate,
        "overloaded": overloaded,
        "cards": len(tracker.cards),
        "cards_checked": cards_checked,
        "cards_uncertain": len(tracker.uncertain_cards()),
        "max_schedule_lag_ms": round(max_lag_ms, 1),
        "abandoned_tasks": abandoned,
        "interrupted": interrupted,
        "violations": tracker.violations,
        "warnings": warnings,
    }
