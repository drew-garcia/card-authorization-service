"""Every knob of a simulator run, in one immutable object."""

from dataclasses import dataclass
from pathlib import Path

# The floor of the final balance-read deadline (see Config.final_check_deadline).
MIN_FINAL_CHECK_SECONDS = 20.0


# frozen=True: a Config can't be changed after it's built, so every part of a
# run sees the same settings. kw_only=True: fields must be passed by name,
# which keeps call sites readable when there are this many.
@dataclass(frozen=True, kw_only=True)
class Config:
    base_url: str = "http://127.0.0.1:8000"
    # Where swipes (POST /authorizations) go, if not base_url: for example a
    # Toxiproxy in front of the API that slows only the live swipe path.
    # Captures, reversals, advices and setup always use base_url.
    auth_url: str | None = None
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

    # Stand-in processing. None: off, a swipe with no answer is retried as
    # above. Set: a swipe with no answer within `timeout` is never retried;
    # the network decides by itself, approving amounts up to this limit and
    # declining the rest, then tells the server with POST /advices.
    stand_in_limit_cents: int | None = None
    # Seconds from standing in to sending the advice.
    advice_delay_min: float = 0.5
    advice_delay_max: float = 2.0
    # An advice is binding, so the network keeps sending it until it gets an
    # answer: more attempts than a swipe, each with a longer timeout.
    advice_timeout: float = 5.0
    advice_max_attempts: int = 10

    # Toxiproxy (https://github.com/Shopify/toxiproxy): if toxiproxy_api is
    # set, a latency toxic is added to its `toxiproxy_proxy` proxy for the
    # swipe phase and removed afterwards. downstream delays the answers (the
    # server decides on time, the network hears late); upstream delays the
    # requests (an advice can reach the server before its swipe).
    toxiproxy_api: str | None = None
    toxiproxy_proxy: str = "api"
    toxic_latency_ms: int = 0
    toxic_stream: str = "downstream"

    # Requests in flight at once. Past this, new requests queue in the
    # simulator (the wait is recorded as queued_ms, outside the timeout).
    max_in_flight: int = 500
    # After the run, how long to wait for requests and settlements still going.
    drain_seconds: float = 15.0
    # How long all the final balance reads together may take. None: scale
    # with the cards (see final_check_deadline), so a run with thousands of
    # cards doesn't leave most of them unread behind a fixed deadline.
    final_check_seconds: float | None = None
    # After the run, send every request that never got an answer again (same
    # network ID, same body) until it does, so the card it touches can still
    # be balance-checked. Off: those cards are skipped, as before. Never
    # used with stand-in, where advices settle unanswered swipes.
    reconcile: bool = True

    # Where the JSONL log goes. None: simulator-runs/<timestamp>-<run id>.jsonl.
    out: Path | None = None

    @property
    def final_check_deadline(self) -> float:
        """Seconds allowed for all the final balance reads together.

        At least 20 s (what every run had before this was configurable),
        plus 1 s per 50 cards past 1,000: 20 reads at a time at about 60 ms
        each is about 300 cards a second, so this leaves room for shedding
        and a busy box without letting a hung API stall the end for long.
        """
        if self.final_check_seconds is not None:
            return self.final_check_seconds
        return max(MIN_FINAL_CHECK_SECONDS, self.cards / 50)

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
        if self.final_check_seconds is not None and self.final_check_seconds <= 0:
            problems.append("--final-check-seconds must be positive")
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
        if self.stand_in_limit_cents is not None and self.stand_in_limit_cents < 0:
            problems.append("--stand-in-limit-cents can't be negative")
        if not 0 <= self.advice_delay_min <= self.advice_delay_max:
            problems.append("advice delays need 0 <= min <= max")
        if self.advice_timeout <= 0:
            problems.append("--advice-timeout must be positive")
        if self.advice_max_attempts < 1:
            problems.append("--advice-max-attempts must be at least 1")
        if self.toxic_latency_ms < 0:
            problems.append("--toxic-latency-ms can't be negative")
        if self.toxic_stream not in ("downstream", "upstream"):
            problems.append("--toxic-stream must be downstream or upstream")
        if self.toxic_latency_ms and self.toxiproxy_api is None:
            problems.append("--toxic-latency-ms needs --toxiproxy-api")
        if problems:
            raise ValueError("; ".join(problems))
