"""A small circuit breaker for calls to a dependency that may be down (Redis).

Without it, every swipe during a Redis outage pays the full timeout (or a
connection attempt) before failing open. With it, after `failure_threshold`
failures within `window_seconds` the breaker opens and callers skip the call
outright for `reset_seconds`. Then exactly one caller is let through as a
probe: if it succeeds the breaker closes, if it fails it opens again.

    CLOSED --(threshold failures in window)--> OPEN
    OPEN --(reset_seconds pass)--> HALF_OPEN (one probe allowed)
    HALF_OPEN --(probe succeeds)--> CLOSED
    HALF_OPEN --(probe fails)--> OPEN

One breaker per process (each uvicorn worker has its own); they don't share
state, so with 4 workers up to 4 * threshold calls fail before all are open.
That's fine: the point is to stop paying timeouts on every call, not to be
exact.

Each state change is also a metric (authz/metrics.py): the
authz_circuit_breaker_state gauge (0 closed, 1 half-open, 2 open) and a
transition counter. The open -> half-open change happens when the next caller
asks allow() after reset_seconds, not on a timer, so with no traffic the
gauge keeps showing open; nothing would be decided differently meanwhile.

Thread-safe: FastAPI runs sync routes in a thread pool, so many requests in
one process call allow() and record_*() at once. Every state change happens
under one lock, and none of them do I/O, so the lock is held for microseconds.
"""

import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Literal

from authz import metrics

logger = logging.getLogger(__name__)

State = Literal["closed", "open", "half_open"]


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 5,
        window_seconds: float = 10.0,
        reset_seconds: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # monotonic, not time.time(): it never jumps when the wall clock is
        # adjusted (NTP), so the windows can't stretch or shrink. Tests pass a
        # fake clock to move time without sleeping.
        self.name = name
        self.failure_threshold = failure_threshold
        self.window_seconds = window_seconds
        self.reset_seconds = reset_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._state: State = "closed"
        # When recent failures happened, oldest first. A deque pops from the
        # left in O(1), which is how old failures leave the window.
        self._failures: deque[float] = deque()
        self._opened_at = 0.0
        self._probe_in_flight = False
        self._probe_started_at = 0.0
        # Publish "closed" now, so the series exists before the first
        # failure (a gauge that only appears once it is open can't be told
        # apart from a process that isn't reporting).
        self._publish(self._state)

    @property
    def state(self) -> State:
        """The state as callers see it now (open turns half-open by time)."""
        with self._lock:
            if self._state == "open" and self._reset_elapsed():
                return "half_open"
            return self._state

    def allow(self) -> bool:
        """May the caller make the call? Each True must be followed by a record_*()."""
        with self._lock:
            if self._state == "closed":
                return True
            if self._state == "open":
                if not self._reset_elapsed():
                    return False
                self._set_state("half_open")
                self._probe_in_flight = False
            # half_open: one probe at a time; everyone else keeps skipping.
            # A probe whose caller never reported back (it died, or forgot)
            # would hold the breaker half-open forever, so after
            # reset_seconds another caller may probe.
            now = self._clock()
            if (
                self._probe_in_flight
                and now - self._probe_started_at < self.reset_seconds
            ):
                return False
            self._probe_in_flight = True
            self._probe_started_at = now
            return True

    def record_success(self) -> None:
        with self._lock:
            if self._state == "half_open":
                self._set_state("closed")
                self._probe_in_flight = False
                self._failures.clear()
                logger.info("circuit closed", extra={"circuit": self.name})
            # In closed, a success doesn't wipe recent failures: the rule is
            # "N failures in the window", so a flapping dependency that fails
            # every other call still opens the breaker.

    def record_failure(self) -> None:
        with self._lock:
            now = self._clock()
            if self._state == "half_open":
                self._open(now, "probe failed")
                return
            if self._state == "open":
                # A call that was allowed before the breaker opened, finishing
                # late. It's already open; don't restart the timer.
                return
            self._failures.append(now)
            while self._failures and self._failures[0] <= now - self.window_seconds:
                self._failures.popleft()
            if len(self._failures) >= self.failure_threshold:
                self._open(now, f"{len(self._failures)} failures")

    def _open(self, now: float, why: str) -> None:
        self._set_state("open")
        self._opened_at = now
        self._probe_in_flight = False
        self._failures.clear()
        logger.warning(
            "circuit opened",
            extra={
                "circuit": self.name,
                "reason": why,
                "retry_after_seconds": self.reset_seconds,
            },
        )

    def _set_state(self, state: State) -> None:
        """Change state (under the lock) and record the transition."""
        self._state = state
        metrics.BREAKER_TRANSITIONS.labels(circuit=self.name, state=state).inc()
        self._publish(state)

    def _publish(self, state: State) -> None:
        metrics.BREAKER_STATE.labels(circuit=self.name).set(
            metrics.BREAKER_STATE_VALUES[state]
        )

    def _reset_elapsed(self) -> bool:
        return self._clock() - self._opened_at >= self.reset_seconds
