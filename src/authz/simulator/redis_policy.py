"""Did the Redis failure policy hold? The verdict of chaos/stop_redis.sh.

The policy (design-notes/redis-failure-policy.md): while Redis can't
answer, swipes are decided on the balance alone (fail open), every approval
made that way is flagged `velocity_unchecked`, and once Redis is back the
limits return within seconds, with the outage's approvals counted against
them (services/velocity_backfill.py).

The script stops (kills, flaps or flushes) Redis during a simulate run and
records, for each outage, four moments: the command that takes Redis away
began (`begin`) and finished (`down`), the command that brings it back
began (`back`), and Redis answered PING again (`ready`). It exports the
authorizations as CSV. This module lines those up and checks:

1. Nothing is flagged before the first fault began.
2. Every approval strictly inside an outage (`down` + 1 s to `back` - 1 s)
   is flagged, and there is at least one, or the run proves nothing.
3. Nothing is flagged later than `recovery_seconds` after the last `ready`:
   the breakers closed (each API process probes after 5 s). The recovery
   time, ready to the last flagged approval, is recorded.
4. No unflagged approval after recovery takes its card over either limit,
   counting every approval in the window, the outage's flagged ones
   included: they were backfilled into the windows. With `--flush-at`
   (Redis lost its data, scenario `flush`) the same count is reported, not
   judged: the backfill only restores flagged approvals, so that gap is a
   known finding (design-notes/bugs.md, "Failure test 3").
5. Clients saw nothing: no 5xx other than a shed 503 anywhere in the run,
   and the share of swipe attempts that timed out inside the outages isn't
   more than `timeout_tolerance` above the share before the fault (this
   box times out a few swipes on its own; design-notes/load-testing.md).
   Answered swipe latency (p50 / p99) is reported per phase.
6. The workers survived: each named container restarted no more often than
   before and ends healthy, and the hold expiry worker's backfill added
   the outage's approvals back after Redis returned.

The run's own exit code (the invariant checker, both passes, and the
delivery checks) is judged by the script.

    python -m authz.simulator.redis_policy verdict --authorizations a.csv \\
        --run-log run.jsonl --hold-expiry-log hold-expiry.log \\
        --outage BEGIN,DOWN,BACK,READY [--outage ...] \\
        --worker hold-expiry,0,0,healthy

Pure: no database or network, so it runs on the host and its tests need
no Docker. Exit codes as for the other verdicts: 0 pass, 1 a check failed,
2 couldn't run.
"""

import argparse
import csv
import io
import json
import math
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from authz.simulator.pg_recovery import Attempt, parse_time, read_attempts

UNCHECKED = "velocity_unchecked"
# A swipe that reserved just before Redis went (or just after it came
# back) is decided either way; "inside the outage" leaves this margin.
EDGE = timedelta(seconds=1)
# Breaker reset (5 s) plus a backfill pass (every 5 s), stack defaults.
DEFAULT_RECOVERY_SECONDS = 10.0
# The windows are checked this much shorter than the real ones, as the
# invariant checker does (VELOCITY_SLACK_SECONDS): clocks and commit order.
SLACK = timedelta(seconds=30)
DEFAULT_TIMEOUT_TOLERANCE = 0.02
SWIPE_KINDS = frozenset({"swipe", "duplicate_swipe"})


@dataclass(frozen=True)
class Authorization:
    created_at: datetime
    card_id: str
    network_request_id: str
    decision: str
    amount_cents: int
    review_reason: str | None

    @property
    def approved(self) -> bool:
        return self.decision == "approved"

    @property
    def flagged(self) -> bool:
        return self.review_reason == UNCHECKED


@dataclass(frozen=True)
class Outage:
    begin: datetime
    down: datetime
    back: datetime
    ready: datetime

    def inside(self, at: datetime) -> bool:
        return self.down + EDGE < at < self.back - EDGE


@dataclass(frozen=True)
class Worker:
    name: str
    restarts_before: int
    restarts_after: int
    health: str


@dataclass(frozen=True)
class Limits:
    max_authorizations: int = 5
    window: timedelta = timedelta(minutes=10)
    daily_limit_cents: int = 500_00
    daily_window: timedelta = timedelta(days=1)


@dataclass
class Verdict:
    lines: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def render(self) -> str:
        out = list(self.lines)
        out.append("")
        if self.ok:
            out.append("policy: holds")
        else:
            out.extend(f"policy: FAIL: {p}" for p in self.problems)
        return "\n".join(out)


def read_authorizations(text: str) -> list[Authorization]:
    """The CSV the script exports with COPY ... TO STDOUT WITH CSV HEADER."""
    rows: list[Authorization] = []
    for row in csv.DictReader(io.StringIO(text)):
        rows.append(
            Authorization(
                created_at=parse_time(row["created_at"]),
                card_id=row["card_id"],
                network_request_id=row["network_request_id"],
                decision=row["decision"],
                amount_cents=int(row["amount_cents"]),
                review_reason=row["review_reason"] or None,
            )
        )
    rows.sort(key=lambda a: a.created_at)
    return rows


def read_backfills(lines: list[str]) -> list[tuple[datetime, int]]:
    """(when, how many added) for each backfill pass the hold expiry worker logged."""
    passes: list[tuple[datetime, int]] = []
    for line in lines:
        if not line.startswith("{"):
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if "added" in record and str(record.get("msg", "")).startswith(
            "velocity backfill:"
        ):
            passes.append((parse_time(record["ts"]), int(record["added"])))
    return passes


def parse_outage(value: str) -> Outage:
    parts = value.split(",")
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("an outage is BEGIN,DOWN,BACK,READY")
    begin, down, back, ready = (parse_time(p) for p in parts)
    if not begin <= down <= back <= ready:
        raise argparse.ArgumentTypeError(
            "an outage needs BEGIN <= DOWN <= BACK <= READY"
        )
    return Outage(begin, down, back, ready)


def parse_worker(value: str) -> Worker:
    parts = value.split(",")
    if len(parts) != 4:
        raise argparse.ArgumentTypeError(
            "a worker is NAME,RESTARTS_BEFORE,RESTARTS_AFTER,HEALTH"
        )
    return Worker(parts[0], int(parts[1]), int(parts[2]), parts[3])


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(math.ceil(pct / 100 * len(ordered)) - 1, 0)
    return ordered[rank]


def _ms(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f}"


def over_limit(
    approvals: list[Authorization], after: datetime, limits: Limits
) -> list[tuple[Authorization, str]]:
    """Unflagged approvals made after `after` that take their card over a limit.

    Every approval in the window counts, flagged or not.
    """
    by_card: dict[str, list[Authorization]] = {}
    for a in approvals:
        by_card.setdefault(a.card_id, []).append(a)
    found: list[tuple[Authorization, str]] = []
    count_window = limits.window - SLACK
    day_window = limits.daily_window - SLACK
    for a in approvals:
        if a.flagged or a.created_at <= after:
            continue
        card = by_card[a.card_id]
        recent = [
            b
            for b in card
            if a.created_at - count_window < b.created_at <= a.created_at
        ]
        if len(recent) > limits.max_authorizations:
            found.append((a, f"{len(recent)} approvals in the count window"))
            continue
        spent = sum(
            b.amount_cents
            for b in card
            if a.created_at - day_window < b.created_at <= a.created_at
        )
        if spent > limits.daily_limit_cents:
            found.append((a, f"{spent} cents in the daily window"))
    return found


def _phase_stats(attempts: list[Attempt]) -> tuple[int, int, list[float]]:
    """(swipe attempts, timed out, latencies in ms of the answered ones)."""
    swipes = [a for a in attempts if a.kind in SWIPE_KINDS]
    timed_out = sum(1 for a in swipes if a.timed_out)
    answered = [
        (a.done - a.sent).total_seconds() * 1000
        for a in swipes
        if a.status is not None and a.status < 500
    ]
    return len(swipes), timed_out, answered


def judge(
    authorizations: list[Authorization],
    attempts: list[Attempt],
    backfills: list[tuple[datetime, int]],
    outages: list[Outage],
    workers: list[Worker],
    *,
    flush_at: datetime | None = None,
    limits: Limits | None = None,
    recovery_seconds: float = DEFAULT_RECOVERY_SECONDS,
    timeout_tolerance: float = DEFAULT_TIMEOUT_TOLERANCE,
) -> Verdict:
    limits = limits or Limits()
    v = Verdict()
    problems = v.problems
    approvals = [a for a in authorizations if a.approved]
    flagged = [a for a in authorizations if a.flagged]

    if not authorizations:
        problems.append("no authorizations: nothing was tested")
    if not outages and flush_at is None:
        problems.append("no fault was recorded")
    first_fault = min(
        [o.begin for o in outages] + ([flush_at] if flush_at is not None else []),
        default=None,
    )
    last_ready = max((o.ready for o in outages), default=None)

    v.lines.append(
        f"authorizations: {len(authorizations)}, approved {len(approvals)}, "
        f"flagged {len(flagged)}"
    )
    for i, o in enumerate(outages, 1):
        v.lines.append(
            f"outage {i}: begin {o.begin.isoformat()}  down {o.down.isoformat()}  "
            f"back {o.back.isoformat()}  ready {o.ready.isoformat()} "
            f"(Redis away {(o.ready - o.down).total_seconds():.1f}s)"
        )
    if flush_at is not None:
        v.lines.append(f"flushed (Redis lost every window) at {flush_at.isoformat()}")

    # Flagged but declined: the checker judges this too, but here it is
    # the policy's own rule.
    if bad := [a for a in flagged if not a.approved]:
        problems.append(f"{len(bad)} declines were flagged (only approvals may be)")

    # 1. Before the fault.
    if first_fault is not None:
        early = [a for a in flagged if a.created_at < first_fault]
        v.lines.append(f"flagged before the fault: {len(early)}")
        if early:
            problems.append(f"{len(early)} approvals flagged before the fault")

    # 2. Inside each outage.
    inside = [a for a in approvals if any(o.inside(a.created_at) for o in outages)]
    unflagged_inside = [a for a in inside if not a.flagged]
    if outages:
        v.lines.append(
            f"approvals inside the outages: {len(inside)}, "
            f"unflagged: {len(unflagged_inside)}"
        )
        if not inside:
            problems.append(
                "INCONCLUSIVE: no approval inside an outage, so the policy was "
                "never exercised (was the simulator still sending?)"
            )
        for a in unflagged_inside[:10]:
            v.lines.append(
                f"  unflagged inside: {a.created_at.isoformat()} {a.network_request_id}"
            )
        if unflagged_inside:
            problems.append(
                f"{len(unflagged_inside)} approvals inside an outage were not flagged"
            )

    # 3. Recovery.
    recovered_after: datetime | None = None
    if last_ready is not None:
        recovered_after = last_ready + timedelta(seconds=recovery_seconds)
        last_flag = max((a.created_at for a in flagged), default=None)
        first_unflagged = min(
            (
                a.created_at
                for a in approvals
                if not a.flagged and a.created_at > last_ready
            ),
            default=None,
        )
        recovery = (
            max((last_flag - last_ready).total_seconds(), 0.0)
            if last_flag is not None
            else None
        )
        v.lines.append(
            "recovery (Redis ready to the last flagged approval): "
            + ("-" if recovery is None else f"{recovery:.2f}s")
            + f" (at most {recovery_seconds:g}s); first unflagged approval after ready: "
            + (
                "-"
                if first_unflagged is None
                else f"+{(first_unflagged - last_ready).total_seconds():.2f}s"
            )
        )
        late = [a for a in flagged if a.created_at > recovered_after]
        if late:
            problems.append(
                f"{len(late)} approvals flagged more than {recovery_seconds:g}s "
                "after Redis was ready: the limits didn't come back"
            )
        if first_unflagged is None:
            problems.append("no unflagged approval after Redis came back")
    elif flush_at is not None:
        recovered_after = flush_at
        if flagged:
            problems.append(
                f"{len(flagged)} approvals flagged although Redis never went away"
            )

    # 4. Limits after recovery, the outage's approvals counted.
    if recovered_after is not None:
        over = over_limit(approvals, recovered_after, limits)
        label = "approvals after recovery over a limit, every approval counted"
        if flush_at is not None:
            label = "approvals after the flush over a limit (REPORTED, not judged)"
        v.lines.append(f"{label}: {len(over)}")
        for a, why in over[:10]:
            v.lines.append(
                f"  over: {a.created_at.isoformat()} card {a.card_id} "
                f"{a.network_request_id}: {why}"
            )
        if over and flush_at is None:
            problems.append(
                f"{len(over)} approvals after recovery took a card over its limits"
            )

    # 5. What clients saw.
    hard = [a for a in attempts if a.status is not None and a.failed]
    v.lines.append(f"5xx other than 503, all kinds, whole run: {len(hard)}")
    if hard:
        problems.append(
            f"{len(hard)} requests got a 5xx: failing open should hide Redis"
        )
    if first_fault is not None:
        before = [a for a in attempts if a.done < first_fault]
        during = [a for a in attempts if any(o.inside(a.sent) for o in outages)]
        after = (
            [a for a in attempts if a.sent > recovered_after]
            if recovered_after is not None
            else []
        )
        shares: dict[str, float] = {}
        for name, phase in (("before", before), ("outage", during), ("after", after)):
            n, timed_out, latencies = _phase_stats(phase)
            shares[name] = timed_out / n if n else 0.0
            v.lines.append(
                f"swipes {name}: {n} attempts, {timed_out} timed out, answered "
                f"p50 {_ms(percentile(latencies, 50))} ms / "
                f"p99 {_ms(percentile(latencies, 99))} ms"
            )
        if outages and shares["outage"] > shares["before"] + timeout_tolerance:
            problems.append(
                f"{shares['outage']:.1%} of swipe attempts timed out during the "
                f"outage, against {shares['before']:.1%} before"
            )

    # 6. Workers.
    for w in workers:
        v.lines.append(
            f"worker {w.name}: restarts {w.restarts_before} -> {w.restarts_after}, {w.health}"
        )
        if w.restarts_after > w.restarts_before:
            problems.append(f"{w.name} restarted during the run")
        if w.health != "healthy":
            problems.append(f"{w.name} ended {w.health}, not healthy")
    if outages and flagged and last_ready is not None:
        added = sum(n for at, n in backfills if at >= last_ready - EDGE)
        v.lines.append(
            f"backfilled after Redis was back: {added} of {len(flagged)} flagged"
        )
        if added == 0:
            problems.append(
                "the backfill added nothing after Redis came back: the outage's "
                "approvals don't count against the limits"
            )
    return v


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m authz.simulator.redis_policy")
    sub = p.add_subparsers(dest="command", required=True)
    v = sub.add_parser("verdict", help="judge the Redis failure policy after a run")
    v.add_argument("--authorizations", type=Path, required=True, help="CSV export")
    v.add_argument("--run-log", type=Path, required=True)
    v.add_argument("--hold-expiry-log", type=Path, required=True)
    v.add_argument("--outage", type=parse_outage, action="append", default=[])
    v.add_argument("--flush-at", type=parse_time, default=None)
    v.add_argument("--worker", type=parse_worker, action="append", default=[])
    v.add_argument("--recovery-seconds", type=float, default=DEFAULT_RECOVERY_SECONDS)
    v.add_argument("--timeout-tolerance", type=float, default=DEFAULT_TIMEOUT_TOLERANCE)
    v.add_argument("--max-authorizations", type=int, default=Limits.max_authorizations)
    v.add_argument("--window-seconds", type=int, default=600)
    v.add_argument("--daily-limit-cents", type=int, default=Limits.daily_limit_cents)
    v.add_argument("--daily-window-seconds", type=int, default=86_400)
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        authorizations = read_authorizations(args.authorizations.read_text())
        attempts = read_attempts(args.run_log.read_text().splitlines())
        backfills = read_backfills(args.hold_expiry_log.read_text().splitlines())
    except (OSError, ValueError, KeyError) as e:
        print(f"redis_policy: {e}", file=sys.stderr)
        sys.exit(2)
    verdict = judge(
        authorizations,
        attempts,
        backfills,
        args.outage,
        args.worker,
        flush_at=args.flush_at,
        limits=Limits(
            max_authorizations=args.max_authorizations,
            window=timedelta(seconds=args.window_seconds),
            daily_limit_cents=args.daily_limit_cents,
            daily_window=timedelta(seconds=args.daily_window_seconds),
        ),
        recovery_seconds=args.recovery_seconds,
        timeout_tolerance=args.timeout_tolerance,
    )
    print(verdict.render())
    sys.exit(0 if verdict.ok else 1)


if __name__ == "__main__":
    main()
