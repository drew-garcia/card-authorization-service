"""Writes every request and response of a run to a JSONL file.

JSONL is one JSON object per line: easy to append to while the run goes, and
easy to read back a line at a time (`jq`, pandas, or a loop over the file).

Line types, told apart by "type":
- "run": the first line. Run id, seed, base URL and the whole config.
- "attempt": one HTTP request and its response, or the error instead.
- "summary": the last line, the same numbers the simulator prints.

Only the event loop thread writes, one whole line per call, so lines never
interleave and no lock is needed.
"""

import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self

# Request kinds, as they appear in the log.
# swipe/capture/reversal: the network's original request (and its retries).
# duplicate_*: the network sending the same request again on purpose.
# health, card, balance: the simulator's own setup and final checks.
Kind = Literal[
    "swipe",
    "duplicate_swipe",
    "capture",
    "duplicate_capture",
    "reversal",
    "duplicate_reversal",
    "health",
    "card",
    "balance",
]


@dataclass(frozen=True)
class AttemptRecord:
    """The parts of an attempt the summary needs, kept in memory."""

    kind: Kind
    attempt: int
    status: int | None
    error: str | None
    latency_ms: float


class Recorder:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        # newline="\n": the same line endings on every OS.
        self._file = path.open("w", encoding="utf-8", newline="\n")
        self._start = time.monotonic()
        self.attempts: list[AttemptRecord] = []

    def elapsed_ms(self) -> float:
        return (time.monotonic() - self._start) * 1000

    def _write(self, record: dict[str, Any]) -> None:
        # default=str covers UUIDs, Paths and the like, if one slips in.
        self._file.write(json.dumps(record, default=str) + "\n")

    def run_started(self, **fields: Any) -> None:
        self._write({"type": "run", **fields})

    def attempt(
        self,
        *,
        kind: Kind,
        network_id: str | None,
        attempt: int,
        method: str,
        path: str,
        request: Any,
        status: int | None,
        response: Any,
        error: str | None,
        latency_ms: float,
        queued_ms: float,
    ) -> None:
        self._write(
            {
                "type": "attempt",
                # Wall clock, for lining the log up with server logs.
                "ts": datetime.now(UTC).isoformat(),
                # Monotonic, for timing within the run.
                "elapsed_ms": round(self.elapsed_ms(), 1),
                "kind": kind,
                "network_id": network_id,
                "attempt": attempt,
                "method": method,
                "path": path,
                "request": request,
                "status": status,
                "response": response,
                "error": error,
                "latency_ms": round(latency_ms, 1),
                "queued_ms": round(queued_ms, 1),
            }
        )
        self.attempts.append(
            AttemptRecord(
                kind=kind,
                attempt=attempt,
                status=status,
                error=error,
                latency_ms=latency_ms,
            )
        )

    def summary(self, summary: dict[str, Any]) -> None:
        self._write({"type": "summary", **summary})

    def close(self) -> None:
        self._file.close()

    # __enter__/__exit__ make it a context manager: `with Recorder(p) as r:`
    # closes (and so flushes) the file however the block ends, Ctrl-C included.
    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
