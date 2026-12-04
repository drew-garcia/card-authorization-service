"""Every random decision of a run, made up front from one seeded generator.

Nothing here does I/O or reads the clock, so the same seed always gives the
same plan: the same cards, amounts, bursts, duplicates and settlements. The
decisions are made before any request is sent, not when responses arrive,
because responses arrive in a different order every run, and a generator
consulted in arrival order would hand out different numbers each time.

What a run can't reproduce is timing: which requests time out, and how
concurrent ones interleave on the server.
"""

import random
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal

from simulator.config import Config

# A few merchants, each with its real merchant category code. MCCs are
# strings: real ones can start with 0.
MERCHANTS: tuple[tuple[str, str], ...] = (
    ("Corner Coffee", "5814"),
    ("Fresh Market", "5411"),
    ("Metro Transit", "4111"),
    ("Shell Station", "5541"),
    ("Book Nook", "5942"),
    ("Pizza Palace", "5812"),
    ("City Pharmacy", "5912"),
    ("Cloud Storage Co", "5734"),
)

# How a repeat of a request is sent. "concurrent": at the same moment as the
# original, racing it on the server. A float: that many seconds later.
Duplicate = Literal["concurrent"] | float | None

SettlementKind = Literal["capture", "reversal", "race", "none"]


@dataclass(frozen=True)
class Settlement:
    """What the network does with an authorization, if it is approved."""

    kind: SettlementKind
    # Seconds after the approval.
    delay: float
    # Set for capture and race.
    network_capture_id: str | None = None
    capture_cents: int | None = None
    capture_duplicate: Duplicate = None
    # Set for reversal and race.
    network_reversal_id: str | None = None
    reversal_duplicate: Duplicate = None


@dataclass(frozen=True)
class Swipe:
    network_request_id: str
    card_index: int
    amount_cents: int
    merchant_name: str
    merchant_category_code: str
    duplicate: Duplicate
    # Decided now, used only if the swipe is approved.
    settlement: Settlement


@dataclass(frozen=True)
class Arrival:
    """One or more swipes due at the same moment (more than one: a burst)."""

    # Seconds after the start of the run.
    due: float
    swipes: tuple[Swipe, ...]


@dataclass(frozen=True)
class CardPlan:
    initial_balance_cents: int
    # Hot cards get bursts.
    hot: bool


class Planner:
    def __init__(self, config: Config, run_id: str, seed: int) -> None:
        self._config = config
        # The run id goes into every network ID, so runs never reuse one
        # another's IDs, even with the same seed: the database isn't wiped
        # between runs, and a reused ID would be answered as a repeat.
        self._run_id = run_id
        # One generator for the whole plan. random.Random(seed) is an
        # independent generator; the module-level random functions share one.
        self._rng = random.Random(seed)
        self._counters: dict[str, int] = {}

    def _next_id(self, kind: str) -> str:
        """sim-<run id>-<kind>-<n>: unique, readable, and within 64 characters."""
        n = self._counters.get(kind, 0) + 1
        self._counters[kind] = n
        return f"sim-{self._run_id}-{kind}-{n}"

    def cards(self) -> list[CardPlan]:
        """Starting balances, and which cards are hot."""
        c = self._config
        # At least one hot card whenever bursts are on at all, so a small
        # run (5 cards * 10% rounds to 0) still has bursts.
        hot_count = round(c.cards * c.burst_card_fraction)
        if c.burst_card_fraction > 0 and c.burst_chance > 0:
            hot_count = max(hot_count, 1)
        hot = set(self._rng.sample(range(c.cards), hot_count))
        return [
            CardPlan(
                initial_balance_cents=self._rng.randint(
                    c.balance_min_cents, c.balance_max_cents
                ),
                hot=i in hot,
            )
            for i in range(c.cards)
        ]

    def arrivals(self, cards: list[CardPlan]) -> Iterator[Arrival]:
        """Swipes and their due times, at an average of `rate` per second.

        Each arrival moves the clock on by (swipes in it) / rate. So a burst
        of 10 swipes is sent all at once but then uses up 10 swipes' worth of
        time, and the average rate stays what was asked for. A generator
        (yield) hands them out one at a time, so a long run never holds the
        whole plan in memory.
        """
        c = self._config
        hot = [i for i, card in enumerate(cards) if card.hot]
        t = 0.0
        while t < c.seconds:
            if hot and self._rng.random() < c.burst_chance:
                card = self._rng.choice(hot)
                size = self._rng.randint(c.burst_min, c.burst_max)
                swipes = tuple(self._swipe(card) for _ in range(size))
            else:
                swipes = (self._swipe(self._rng.randrange(len(cards))),)
            yield Arrival(due=t, swipes=swipes)
            t += len(swipes) / c.rate

    def _swipe(self, card_index: int) -> Swipe:
        merchant_name, mcc = self._rng.choice(MERCHANTS)
        amount_cents = self._amount_cents()
        return Swipe(
            network_request_id=self._next_id("req"),
            card_index=card_index,
            amount_cents=amount_cents,
            merchant_name=merchant_name,
            merchant_category_code=mcc,
            duplicate=self._duplicate(),
            settlement=self._settlement(amount_cents),
        )

    def _amount_cents(self) -> int:
        """Mostly small, sometimes large: $1 to $150, skewed towards $1.

        Integer cents throughout (hard rule 1): the float is only the skew,
        and round() turns it into a whole number of cents once.
        """
        skew = self._rng.random() ** 2  # squaring pulls values towards 0
        return 100 + round(skew * 14_900)

    def _duplicate(self) -> Duplicate:
        if self._rng.random() >= self._config.duplicate_rate:
            return None
        if self._rng.random() < 0.5:
            return "concurrent"
        return self._rng.uniform(0.05, 0.5)

    def _settlement(self, amount_cents: int) -> Settlement:
        c = self._config
        delay = self._rng.uniform(c.settle_delay_min, c.settle_delay_max)
        roll = self._rng.random()
        if roll < c.race_share:
            return Settlement(
                kind="race",
                delay=delay,
                network_capture_id=self._next_id("cap"),
                capture_cents=amount_cents,
                network_reversal_id=self._next_id("rev"),
            )
        if roll < c.race_share + c.capture_share:
            capture_cents = amount_cents
            # A partial capture needs at least 1 cent captured and 1 released.
            if amount_cents >= 2 and self._rng.random() < c.partial_capture_share:
                capture_cents = self._rng.randint(1, amount_cents - 1)
            return Settlement(
                kind="capture",
                delay=delay,
                network_capture_id=self._next_id("cap"),
                capture_cents=capture_cents,
                capture_duplicate=self._duplicate(),
            )
        if roll < c.race_share + c.capture_share + c.reversal_share:
            return Settlement(
                kind="reversal",
                delay=delay,
                network_reversal_id=self._next_id("rev"),
                reversal_duplicate=self._duplicate(),
            )
        return Settlement(kind="none", delay=delay)
