"""Every knob of a simulator run, in one immutable object."""

from dataclasses import dataclass
from pathlib import Path


# frozen=True: a Config can't be changed after it's built, so every part of a
# run sees the same settings. kw_only=True: fields must be passed by name,
# which keeps call sites readable when there are this many.
@dataclass(frozen=True, kw_only=True)
class Config:
    base_url: str = "http://127.0.0.1:8000"
    cards: int = 100
    # Average new swipes per second (duplicates, retries, captures and
    # reversals come on top of this).
    rate: float = 50.0
    # How long new swipes are sent for. Settlements still due are sent after.
    seconds: float = 60.0
    # Seeds every random decision in the plan. None picks one, and the run
    # log records it, so any run can be planned again.
    seed: int | None = None

    # Client timeout per attempt, in seconds; then a retry with the same ID.
    timeout: float = 1.0
    # Attempts per request, the first included.
    max_attempts: int = 3

    # Share of swipes, captures and reversals the network sends twice.
    duplicate_rate: float = 0.05
    # Share of cards that get bursts of simultaneous swipes.
    burst_card_fraction: float = 0.10
    # Chance that a scheduled swipe is a burst on a hot card instead.
    burst_chance: float = 0.02
    burst_min: int = 5
    burst_max: int = 15

    # Seconds between an approval and its capture or reversal.
    settle_delay_min: float = 2.0
    settle_delay_max: float = 10.0
    # What happens to each approved authorization. The rest stay pending,
    # for the hold expiry worker.
    capture_share: float = 0.65
    reversal_share: float = 0.20
    # A capture and a reversal sent at the same moment: exactly one may win.
    race_share: float = 0.02
    # Share of captures that keep only part of the hold.
    partial_capture_share: float = 1 / 3

    # Starting balance range of each card, in cents.
    balance_min_cents: int = 20_000
    balance_max_cents: int = 200_000

    # Requests in flight at once. Past this, new requests queue in the
    # simulator (the wait is recorded as queued_ms, outside the timeout).
    max_in_flight: int = 500
    # After the run, how long to wait for requests and settlements still going.
    drain_seconds: float = 15.0

    # Where the JSONL log goes. None: simulator-runs/<timestamp>-<run id>.jsonl.
    out: Path | None = None

    def __post_init__(self) -> None:
        """Reject settings that would make a run meaningless, before it starts."""
        problems: list[str] = []
        if self.cards < 1:
            problems.append("--cards must be at least 1")
        if self.rate <= 0:
            problems.append("--rate must be positive")
        if self.seconds <= 0:
            problems.append("--seconds must be positive")
        if self.timeout <= 0:
            problems.append("--timeout must be positive")
        if self.max_attempts < 1:
            problems.append("--max-attempts must be at least 1")
        if self.max_in_flight < 1:
            problems.append("--max-in-flight must be at least 1")
        if self.drain_seconds < 0:
            problems.append("--drain-seconds can't be negative")
        for name in (
            "duplicate_rate",
            "burst_card_fraction",
            "burst_chance",
            "partial_capture_share",
        ):
            if not 0 <= getattr(self, name) <= 1:
                problems.append(f"{name} must be between 0 and 1")
        if not 1 <= self.burst_min <= self.burst_max:
            problems.append("bursts need 1 <= burst_min <= burst_max")
        if not 0 <= self.settle_delay_min <= self.settle_delay_max:
            problems.append("settle delays need 0 <= min <= max")
        shares = (self.capture_share, self.reversal_share, self.race_share)
        if any(s < 0 for s in shares) or sum(shares) > 1:
            problems.append("capture, reversal and race shares must sum to <= 1")
        if not 1 <= self.balance_min_cents <= self.balance_max_cents:
            problems.append("balances need 1 <= min <= max")
        if problems:
            raise ValueError("; ".join(problems))
