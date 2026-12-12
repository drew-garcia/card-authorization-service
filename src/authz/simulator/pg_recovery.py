"""How long the API took to recover from a Postgres restart (chaos/restart_postgres.sh).

The script restarts (or stops, kills, freezes) Postgres while the simulator
sends swipes, and writes down three moments: when the fault was applied,
when the Postgres container was back, and when Postgres first accepted
connections again (pg_isready). This module lines those up with the
simulator's run log and a /readyz poll and answers:

- How long were clients without an API (fault to recovered)?
- How long did the API lag behind Postgres (ready to recovered)? This is
  the recovery time the test records, and the one it bounds.
- Did any request fail after Postgres was ready? With pool pre-ping on, a
  pooled connection that the restart killed is replaced at checkout, so
  none should (design-notes/optimization-pass.md). A failure there is a
  stale connection reaching a request.

    python -m authz.simulator.pg_recovery verdict --run-log run.jsonl \\
        --readyz-log readyz.log --fault-at T --pg-back-at T --pg-ready-at T

Pure: no database or network, so it runs on the host. Exit codes as for the
other verdicts: 0 pass, 1 a check failed, 2 couldn't run.

Two timing details:

- The run log's `ts` is when an attempt *ended* (the recorder writes it
  after the response). An attempt was sent at ts - latency_ms; "sent after
  Postgres was ready" uses that.
- A 503 is load shedding (the server was too busy and did nothing), not a
  database failure; it is counted, not judged. A 500, any other 5xx, or no
  answer at all (timeout, connection error) is a failure. Outside the
  outage, a client timeout is this box running short of CPU, not the
  database: those are reported, and only 5xx and connection errors fail.
"""

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

SHED_STATUS = 503
# pg_isready is polled every 0.2 s, so "ready" is known only to within that;
# a request sent in the first half second after it may have raced the poll.
READY_GRACE = timedelta(seconds=0.5)
# The API must serve again within this long of Postgres being ready.
DEFAULT_MAX_LAG_SECONDS = 5.0


@dataclass(frozen=True)
class Attempt:
    """One HTTP attempt from the run log, reduced to what timing needs."""

    kind: str
    sent: datetime
    done: datetime
    status: int | None
    error: str | None

    @property
    def failed(self) -> bool:
        """No answer, or a 5xx other than load shedding."""
        if self.status is None:
            return True
        return self.status >= 500 and self.status != SHED_STATUS

    @property
    def timed_out(self) -> bool:
        """The client gave up waiting (the server may still have answered)."""
        return self.status is None and self.error == "timeout"

    @property
    def shed(self) -> bool:
        return self.status == SHED_STATUS

    @property
    def outcome(self) -> str:
        return str(self.status) if self.status is not None else (self.error or "error")


@dataclass(frozen=True)
class Timeline:
    fault_at: datetime
    pg_back_at: datetime
    pg_ready_at: datetime


@dataclass
class Recovery:
    """The numbers one run produced, and what failed."""

    timeline: Timeline
    attempts: int
    first_failure_at: datetime | None
    last_failure_sent: datetime | None
    recovered_at: datetime | None
    failures_before: dict[str, int]
    failures_during: dict[str, int]
    failures_after_ready: dict[str, int]
    shed: int
    readyz_down_at: datetime | None
    readyz_up_at: datetime | None
    readyz_final: int | None
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    @property
    def outage_seconds(self) -> float | None:
        """Fault applied to the API serving every request again."""
        if self.recovered_at is None:
            return None
        return _seconds(self.recovered_at - self.timeline.fault_at)

    @property
    def lag_seconds(self) -> float | None:
        """Postgres accepting connections to the API serving again.

        Zero if the API was already serving when pg_isready first answered
        (the poll is coarser than the API's own reconnect).
        """
        if self.recovered_at is None:
            return None
        return max(_seconds(self.recovered_at - self.timeline.pg_ready_at), 0.0)

    @property
    def readyz_lag_seconds(self) -> float | None:
        if self.readyz_up_at is None:
            return None
        return max(_seconds(self.readyz_up_at - self.timeline.pg_ready_at), 0.0)

    def render(self) -> str:
        t = self.timeline

        def at(moment: datetime | None) -> str:
            return f"+{_seconds(moment - t.fault_at):.2f}s" if moment else "-"

        def secs(value: float | None) -> str:
            return f"{value:.2f}s" if value is not None else "-"

        lines = [
            (
                f"timeline (from the fault): postgres back {at(t.pg_back_at)}, "
                f"postgres ready {at(t.pg_ready_at)}, first failure "
                f"{at(self.first_failure_at)}, last failure sent "
                f"{at(self.last_failure_sent)}, API recovered {at(self.recovered_at)}"
            ),
            (
                f"recovery time (postgres ready -> API serving): "
                f"{secs(self.lag_seconds)}; outage seen by clients: "
                f"{secs(self.outage_seconds)}; postgres down for "
                f"{_seconds(t.pg_ready_at - t.fault_at):.2f}s"
            ),
            (
                f"/readyz: down {at(self.readyz_down_at)}, up "
                f"{at(self.readyz_up_at)} ({secs(self.readyz_lag_seconds)} after "
                f"postgres ready), last {self.readyz_final}"
            ),
            (
                f"failed attempts ({self.attempts} in all, {self.shed} shed): "
                f"before the fault: {_list(self.failures_before)}; "
                f"fault to ready: {_list(self.failures_during)}; "
                f"after ready: {_list(self.failures_after_ready)}"
            ),
        ]
        lines += [f"FAIL {p}" for p in self.problems] or ["PASS"]
        return "\n".join(lines)


def _seconds(delta: timedelta) -> float:
    return delta.total_seconds()


def parse_time(value: str) -> datetime:
    """An ISO 8601 time; a trailing Z (date -u) parses since Python 3.11."""
    return datetime.fromisoformat(value)


def read_attempts(lines: list[str]) -> list[Attempt]:
    """The attempt records of a run log, in the order they ended."""
    attempts: list[Attempt] = []
    for line in lines:
        if not line.strip():
            continue
        record = json.loads(line)
        if record.get("type") != "attempt":
            continue
        done = parse_time(record["ts"])
        attempts.append(
            Attempt(
                kind=record["kind"],
                sent=done - timedelta(milliseconds=float(record["latency_ms"])),
                done=done,
                status=record["status"],
                error=record.get("error"),
            )
        )
    return attempts


def read_readyz(lines: list[str]) -> list[tuple[datetime, int]]:
    """`<iso time> <http status>` lines; a status of 000 (no answer) is 0."""
    polls: list[tuple[datetime, int]] = []
    for line in lines:
        parts = line.split()
        if len(parts) != 2:
            continue
        polls.append((parse_time(parts[0]), int(parts[1])))
    return polls


def _list(tally: dict[str, int]) -> str:
    return ", ".join(f"{k} x{n}" for k, n in sorted(tally.items())) or "none"


def _tally(attempts: list[Attempt]) -> dict[str, int]:
    tally: dict[str, int] = {}
    for a in attempts:
        tally[a.outcome] = tally.get(a.outcome, 0) + 1
    return tally


def measure(
    attempts: list[Attempt],
    readyz: list[tuple[datetime, int]],
    timeline: Timeline,
    *,
    max_lag_seconds: float = DEFAULT_MAX_LAG_SECONDS,
    allow_failures_after_ready: bool = False,
) -> Recovery:
    """Line the run up with the fault and judge the recovery.

    `allow_failures_after_ready`: the pre-ping-off control expects a few;
    they are reported, not failed.
    """
    problems: list[str] = []
    fault, ready = timeline.fault_at, timeline.pg_ready_at
    failed = [a for a in attempts if a.failed]
    # Failures are placed by when they ended relative to the fault (a
    # request in flight when Postgres went away was sent before it) and by
    # when they were sent relative to Postgres being ready again.
    before = [a for a in failed if a.done < fault]
    during = [a for a in failed if a.done >= fault and a.sent <= ready + READY_GRACE]
    after = [a for a in failed if a.done >= fault and a.sent > ready + READY_GRACE]

    first_failure_at = min((a.done for a in during), default=None)
    last_failure_sent = max((a.sent for a in during), default=None)
    recovered_at: datetime | None = None
    if last_failure_sent is not None:
        # The first answer to a request sent after the outage's last
        # failure: the API serving again.
        recovered_at = min(
            (
                a.done
                for a in attempts
                if a.sent > last_failure_sent and not a.failed and not a.shed
            ),
            default=None,
        )

    if not attempts:
        problems.append("the run log has no attempts: nothing was tested")
    elif not during:
        problems.append(
            "INCONCLUSIVE: no request failed while Postgres was away, so the "
            "fault never reached the API (was the simulator still sending?)"
        )
    elif recovered_at is None:
        problems.append(
            "the API never recovered: no request sent after the outage succeeded"
        )
    # A client timeout outside the outage is this box running out of CPU
    # (design-notes/load-testing.md), which the simulator's own overload
    # rule judges; a 500 or a dropped connection is the database.
    if hard_before := [a for a in before if not a.timed_out]:
        problems.append(
            f"{len(hard_before)} requests failed before the fault "
            f"({_list(_tally(hard_before))})"
        )
    hard_after = [a for a in after if not a.timed_out]
    if hard_after and not allow_failures_after_ready:
        problems.append(
            f"{len(hard_after)} requests sent after Postgres was ready failed "
            f"({_list(_tally(hard_after))}): a dropped connection reached a request"
        )
    lag = max(_seconds(recovered_at - ready), 0.0) if recovered_at is not None else None
    if lag is not None and lag > max_lag_seconds:
        problems.append(
            f"the API took {lag:.2f}s to serve again after Postgres was ready "
            f"(at most {max_lag_seconds:g}s)"
        )

    after_fault = [(t, s) for t, s in readyz if t >= fault]
    readyz_down_at = next((t for t, s in after_fault if s != 200), None)
    last_down = max((t for t, s in after_fault if s != 200), default=None)
    readyz_up_at = (
        next((t for t, s in after_fault if s == 200 and t > last_down), None)
        if last_down is not None
        else None
    )
    readyz_final = readyz[-1][1] if readyz else None
    if readyz_final != 200:
        problems.append(f"/readyz ended at {readyz_final}, not 200")

    return Recovery(
        timeline=timeline,
        attempts=len(attempts),
        first_failure_at=first_failure_at,
        last_failure_sent=last_failure_sent,
        recovered_at=recovered_at,
        failures_before=_tally(before),
        failures_during=_tally(during),
        failures_after_ready=_tally(after),
        shed=sum(1 for a in attempts if a.shed),
        readyz_down_at=readyz_down_at,
        readyz_up_at=readyz_up_at,
        readyz_final=readyz_final,
        problems=problems,
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m authz.simulator.pg_recovery")
    sub = p.add_subparsers(dest="command", required=True)
    v = sub.add_parser("verdict", help="time the API's recovery from a Postgres fault")
    v.add_argument("--run-log", type=Path, required=True)
    v.add_argument("--readyz-log", type=Path, required=True)
    v.add_argument("--fault-at", type=parse_time, required=True)
    v.add_argument("--pg-back-at", type=parse_time, required=True)
    v.add_argument("--pg-ready-at", type=parse_time, required=True)
    v.add_argument("--max-lag-seconds", type=float, default=DEFAULT_MAX_LAG_SECONDS)
    v.add_argument(
        "--allow-failures-after-ready",
        action="store_true",
        help="report, don't fail, requests that failed after Postgres was ready",
    )
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        attempts = read_attempts(args.run_log.read_text().splitlines())
        readyz = read_readyz(args.readyz_log.read_text().splitlines())
    except (OSError, ValueError, KeyError) as e:
        # json.JSONDecodeError is a ValueError.
        print(f"pg_recovery: {e}", file=sys.stderr)
        sys.exit(2)
    recovery = measure(
        attempts,
        readyz,
        Timeline(args.fault_at, args.pg_back_at, args.pg_ready_at),
        max_lag_seconds=args.max_lag_seconds,
        allow_failures_after_ready=args.allow_failures_after_ready,
    )
    print(recovery.render())
    sys.exit(0 if recovery.ok else 1)


if __name__ == "__main__":
    main()
