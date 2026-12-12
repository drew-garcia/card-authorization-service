"""Did timeouts, fallback approvals and load shedding behave? The verdict of chaos/pg_latency.sh.

The script puts Toxiproxy between the API and Postgres and, during a
simulate run with stand-in on, adds 300 ms to every packet one way (or
holds every card's row lock, scenario locked-cards) from `fault_on` to
`fault_off`. A swipe makes about ten round trips to the database, so at
+300 ms it needs about 3 s: past the network's 1 s timeout. What should
happen:

- **Timeouts.** The network gives up on swipes at 1 s (client timeouts in
  the run log). The API's own database timeouts (lock_timeout,
  statement_timeout; settings.py) count time inside Postgres, not on the
  wire, so +300 ms must not trip them: no `database timeout` line outside
  the fault. With `expect_db_timeouts` (locked-cards) they must fire, and
  each is answered within `MAX_LOCK_WAITS` lock_timeouts plus
  `DB_TIMEOUT_SLACK_MS` (lock_timeout bounds each wait, and a request
  waits on at most two locks in turn). Nowhere may
  a request fail unhandled (`request failed`, a 500) or wait out the pool
  (`QueuePool limit`).
- **Fallback approvals.** The network stands in for the swipes it gave up
  on: approves up to its limit, declines the rest, and sends an advice.
  At least one stand-in during the fault, none approved over the limit,
  and every stand-in's advice answered (below 500) in the end: the
  critical tier's reserved slots let advices through a full process.
- **Load shedding.** With requests taking 3 s, the 8 slots per process fill
  and new requests get a 503 at once: at least one shed during the fault
  (server side), the shed 503s answered in under `SHED_P99_MS`, and the
  probes (/readyz) never shed.
- **Recovery.** Once the toxic comes off, the swipes in flight drain and
  the API answers on time again within `max_lag_seconds`; after that, no
  more than `tolerance` of swipe attempts are late, time out or fail.
  Sheds after recovery are reported, not judged: the simulator's bursts
  shed a few on a healthy API too.

The run's own exit code (the invariant checker, both passes, and the
delivery checks: every event delivered once) is judged by the script.

    python -m authz.simulator.pg_latency verdict --run-log run.jsonl \\
        --api-log api.log --fault-on T --fault-off T [--expect-db-timeouts]

Pure: no database or network, so it runs on the host and its tests need
no Docker. Exit codes as for the other verdicts: 0 pass, 1 a check failed,
2 couldn't run.
"""

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from authz.simulator.pg_recovery import parse_time
from authz.simulator.redis_policy import percentile

SHED_STATUS = 503
NETWORK_TIMEOUT_MS = 1000.0
# A shed is decided before the body is read: well under a millisecond on
# a quiet box (design-notes/load-shedding.md). 50 ms leaves room for a
# busy event loop.
SHED_P99_MS = 50.0
# lock_timeout bounds each lock wait, not the request. The requests that
# lock wait at most twice in a row: a capture, reversal or advice locks its
# hold and then its card; a swipe waits on its card's row and then, if a
# duplicate of it is mid-insert, on that row's unique key. So a request
# answered by a lock timeout took at most two of them, plus slack for
# pre-ping and the reads before the locking statements (design-notes/bugs.md,
# "Failure test 4").
MAX_LOCK_WAITS = 2
DB_TIMEOUT_SLACK_MS = 1000.0
DEFAULT_MAX_LAG_SECONDS = 10.0
DEFAULT_TOLERANCE = 0.02
DEFAULT_STAND_IN_LIMIT_CENTS = 5000
SWIPE_KINDS = frozenset({"swipe", "duplicate_swipe"})
ADVICE_KINDS = frozenset({"advice", "duplicate_advice"})


@dataclass(frozen=True)
class Attempt:
    kind: str
    network_id: str | None
    sent: datetime
    done: datetime
    status: int | None
    error: str | None

    @property
    def latency_ms(self) -> float:
        return (self.done - self.sent).total_seconds() * 1000

    @property
    def answered(self) -> bool:
        """A definite answer (below 500); a shed 503 isn't one."""
        return self.status is not None and self.status < 500

    @property
    def on_time(self) -> bool:
        return self.answered and self.latency_ms <= NETWORK_TIMEOUT_MS


@dataclass(frozen=True)
class StandIn:
    at: datetime
    network_id: str
    advice_id: str
    decision: str
    amount_cents: int


@dataclass(frozen=True)
class ApiLine:
    """One `request completed` line of the API's log."""

    at: datetime
    request_id: str | None
    method: str
    path: str
    status: int
    duration_ms: float


@dataclass
class ApiLog:
    requests: list[ApiLine] = field(default_factory=list)
    # (when, request id) of each `database timeout` line.
    db_timeouts: list[tuple[datetime, str | None]] = field(default_factory=list)
    failed: int = 0
    pool_timeouts: int = 0


@dataclass
class Verdict:
    lines: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def render(self) -> str:
        out = [*self.lines, ""]
        if self.ok:
            out.append("timeouts, fallback approvals, load shedding: behaved")
        else:
            out.extend(f"FAIL: {p}" for p in self.problems)
        return "\n".join(out)


def read_run_log(lines: list[str]) -> tuple[list[Attempt], list[StandIn]]:
    attempts: list[Attempt] = []
    stand_ins: list[StandIn] = []
    for line in lines:
        if not line.strip():
            continue
        record = json.loads(line)
        kind = record.get("type")
        if kind == "attempt":
            done = parse_time(record["ts"])
            attempts.append(
                Attempt(
                    kind=record["kind"],
                    network_id=record.get("network_id"),
                    sent=done - timedelta(milliseconds=float(record["latency_ms"])),
                    done=done,
                    status=record["status"],
                    error=record.get("error"),
                )
            )
        elif kind == "stand_in":
            stand_ins.append(
                StandIn(
                    at=parse_time(record["ts"]),
                    network_id=record["network_id"],
                    advice_id=record["advice_id"],
                    decision=record["decision"],
                    amount_cents=int(record["amount_cents"]),
                )
            )
    return attempts, stand_ins


def read_api_log(lines: list[str]) -> ApiLog:
    log = ApiLog()
    for line in lines:
        if "QueuePool limit" in line:
            log.pool_timeouts += 1
        if not line.startswith("{"):
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        msg = record.get("msg")
        if msg == "request completed":
            log.requests.append(
                ApiLine(
                    at=parse_time(record["ts"]),
                    request_id=record.get("request_id"),
                    method=record.get("method", ""),
                    path=record.get("path", ""),
                    status=int(record["status"]),
                    duration_ms=float(record.get("duration_ms", 0.0)),
                )
            )
        elif msg == "database timeout":
            log.db_timeouts.append((parse_time(record["ts"]), record.get("request_id")))
        elif msg == "request failed":
            log.failed += 1
    return log


def _ms(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f}"


def judge(
    attempts: list[Attempt],
    stand_ins: list[StandIn],
    api: ApiLog,
    fault_on: datetime,
    fault_off: datetime,
    *,
    expect_db_timeouts: bool = False,
    lock_timeout_ms: float = 2000.0,
    stand_in_limit_cents: int = DEFAULT_STAND_IN_LIMIT_CENTS,
    max_lag_seconds: float = DEFAULT_MAX_LAG_SECONDS,
    tolerance: float = DEFAULT_TOLERANCE,
) -> Verdict:
    v = Verdict()
    problems = v.problems
    settled = fault_off + timedelta(seconds=max_lag_seconds)

    def during(at: datetime) -> bool:
        return fault_on <= at <= settled

    swipes = [a for a in attempts if a.kind in SWIPE_KINDS]
    v.lines.append(
        f"fault: {fault_on.isoformat()} .. {fault_off.isoformat()} "
        f"({(fault_off - fault_on).total_seconds():.1f}s); settled by {settled.isoformat()}"
    )
    if not swipes:
        problems.append("no swipes in the run log: nothing was tested")

    # -- Timeouts
    before = [a for a in swipes if a.sent < fault_on]
    inside = [a for a in swipes if fault_on <= a.sent <= fault_off]
    late_before = sum(1 for a in before if a.error == "timeout")
    late_inside = sum(1 for a in inside if a.error == "timeout")
    for name, phase, late in (
        ("before", before, late_before),
        ("fault", inside, late_inside),
    ):
        on_time = [a.latency_ms for a in phase if a.answered]
        v.lines.append(
            f"swipes sent {name}: {len(phase)}, client timeouts {late}, answered p50 "
            f"{_ms(percentile(on_time, 50))} ms / p99 {_ms(percentile(on_time, 99))} ms"
        )
    if inside and late_inside == 0:
        problems.append(
            "no swipe timed out at the network during the fault: the latency never "
            "reached the swipe path (was the toxic on?)"
        )
    if before and late_before / len(before) > tolerance:
        problems.append(
            f"{late_before} of {len(before)} swipes timed out before the fault"
        )

    outside_timeouts = [t for t, _ in api.db_timeouts if not during(t)]
    inside_timeouts = [t for t, _ in api.db_timeouts if during(t)]
    v.lines.append(
        f"database timeouts (lock/statement): {len(inside_timeouts)} during the fault, "
        f"{len(outside_timeouts)} outside it"
    )
    if outside_timeouts:
        problems.append(
            f"{len(outside_timeouts)} database timeouts outside the fault: "
            "the server-side timeouts fired on a healthy path"
        )
    if expect_db_timeouts:
        if not inside_timeouts:
            problems.append("no database timeout fired while the cards were locked")
        by_id = {r.request_id: r for r in api.requests if r.request_id}
        durations = [
            by_id[rid].duration_ms for _, rid in api.db_timeouts if rid in by_id
        ]
        worst = max(durations, default=None)
        bound = MAX_LOCK_WAITS * lock_timeout_ms + DB_TIMEOUT_SLACK_MS
        v.lines.append(
            f"requests answered by a database timeout: {len(durations)}, slowest "
            f"{_ms(worst)} ms (at most {MAX_LOCK_WAITS} x lock_timeout "
            f"{lock_timeout_ms:.0f} ms + {DB_TIMEOUT_SLACK_MS:.0f} ms = {bound:.0f} ms)"
        )
        if worst is not None and worst > bound:
            problems.append(
                f"a request waited {worst:.0f} ms for its database timeout "
                f"(at most {bound:.0f} ms with lock_timeout {lock_timeout_ms:.0f} ms)"
            )
    elif inside_timeouts:
        v.lines.append(
            "  (latency alone shouldn't trip them; these were lock waits behind "
            "slow transactions on the same card)"
        )

    server_500 = [
        r for r in api.requests if r.status >= 500 and r.status != SHED_STATUS
    ]
    client_5xx = [
        a
        for a in attempts
        if a.status is not None and a.status >= 500 and a.status != SHED_STATUS
    ]
    v.lines.append(
        f"unhandled errors: 'request failed' {api.failed}, server 5xx (not 503) "
        f"{len(server_500)}, client 5xx (not 503) {len(client_5xx)}, "
        f"pool timeouts {api.pool_timeouts}"
    )
    if api.failed or server_500 or client_5xx:
        problems.append(
            f"requests failed unhandled ({api.failed} 'request failed', "
            f"{len(server_500)} server 5xx, {len(client_5xx)} client 5xx)"
        )
    if api.pool_timeouts:
        problems.append(f"{api.pool_timeouts} requests waited out the connection pool")

    # -- Fallback approvals
    fault_stand_ins = [s for s in stand_ins if during(s.at)]
    approved = [s for s in stand_ins if s.decision == "approved"]
    over = [s for s in approved if s.amount_cents > stand_in_limit_cents]
    advice_ok = {
        a.network_id for a in attempts if a.kind in ADVICE_KINDS and a.answered
    }
    unanswered = [s for s in stand_ins if s.advice_id not in advice_ok]
    advices = [a for a in attempts if a.kind in ADVICE_KINDS]
    v.lines.append(
        f"stand-ins: {len(stand_ins)} ({len(approved)} approved, "
        f"{len(stand_ins) - len(approved)} declined), {len(fault_stand_ins)} during "
        f"the fault; advice attempts {len(advices)}, shed "
        f"{sum(1 for a in advices if a.status == SHED_STATUS)}; stand-ins whose "
        f"advice was never answered: {len(unanswered)}"
    )
    if not fault_stand_ins:
        problems.append("the network never stood in during the fault")
    if over:
        problems.append(
            f"{len(over)} stand-in approvals over the {stand_in_limit_cents} cent limit"
        )
    if unanswered:
        problems.append(
            f"{len(unanswered)} stand-ins never got their advice recorded "
            f"(e.g. {unanswered[0].advice_id})"
        )
    if outside := [s for s in stand_ins if not during(s.at)]:
        v.lines.append(f"  stand-ins outside the fault (reported): {len(outside)}")

    # -- Load shedding
    db_timeout_ids = {rid for _, rid in api.db_timeouts if rid}
    shed = [
        r
        for r in api.requests
        if r.status == SHED_STATUS and r.request_id not in db_timeout_ids
    ]
    shed_during = [r for r in shed if during(r.at)]
    shed_before = [r for r in shed if r.at < fault_on and r.path == "/authorizations"]
    shed_p99 = percentile([r.duration_ms for r in shed], 99)
    probes_shed = [r for r in shed if r.path in ("/healthz", "/readyz")]
    by_path: dict[str, int] = {}
    for r in shed_during:
        by_path[r.path] = by_path.get(r.path, 0) + 1
    v.lines.append(
        f"shed (server): {len(shed_during)} during the fault "
        f"({', '.join(f'{p} x{n}' for p, n in sorted(by_path.items())) or 'none'}), "
        f"swipes shed before it {len(shed_before)}; shed p99 {_ms(shed_p99)} ms "
        f"(under {SHED_P99_MS:.0f}); probes shed {len(probes_shed)}"
    )
    if not shed_during:
        problems.append(
            "nothing was shed during the fault: the in-flight cap never filled"
        )
    if shed_p99 is not None and shed_p99 >= SHED_P99_MS:
        problems.append(f"shed 503s took {shed_p99:.0f} ms (p99), not a quick refusal")
    if probes_shed:
        problems.append(f"{len(probes_shed)} health probes were shed")

    # -- Recovery
    # Late, timed out or failed. A shed 503 isn't counted here: the
    # simulator's planned bursts (5-15 simultaneous swipes on one card)
    # overflow one process's 6 slots on a healthy API too, before the
    # fault as after it. Sheds are reported per phase instead.
    def bad(a: Attempt) -> bool:
        return not a.on_time and a.status != SHED_STATUS

    fault_bad = [a for a in swipes if bad(a) and fault_on <= a.sent <= settled]
    last_bad_sent = max((a.sent for a in fault_bad), default=None)
    recovered_at = None
    if last_bad_sent is not None:
        recovered_at = min(
            (a.done for a in swipes if a.sent > last_bad_sent and a.on_time),
            default=None,
        )
    lag = (
        max((recovered_at - fault_off).total_seconds(), 0.0)
        if recovered_at is not None
        else None
    )
    after = [a for a in swipes if a.sent > settled]
    after_bad = [a for a in after if bad(a)]
    after_shed = sum(1 for a in after if a.status == SHED_STATUS)
    before_shed = sum(1 for a in before if a.status == SHED_STATUS)
    v.lines.append(
        "recovery (toxic off to swipes answered on time again): "
        + ("-" if lag is None else f"{lag:.2f}s")
        + f" (at most {max_lag_seconds:g}s); after that, {len(after_bad)} of "
        f"{len(after)} swipe attempts late or failed; swipe attempts shed before "
        f"the fault {before_shed}, after recovery {after_shed} (bursts; reported)"
    )
    if last_bad_sent is not None and recovered_at is None:
        problems.append("the API never answered a swipe on time after the fault")
    elif lag is not None and lag > max_lag_seconds:
        problems.append(f"recovery took {lag:.2f}s (at most {max_lag_seconds:g}s)")
    if after and len(after_bad) / len(after) > tolerance:
        problems.append(
            f"{len(after_bad)} of {len(after)} swipe attempts after recovery were "
            "late or failed"
        )
    return v


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m authz.simulator.pg_latency")
    sub = p.add_subparsers(dest="command", required=True)
    v = sub.add_parser("verdict", help="judge a Postgres latency run")
    v.add_argument("--run-log", type=Path, required=True)
    v.add_argument("--api-log", type=Path, required=True)
    v.add_argument("--fault-on", type=parse_time, required=True)
    v.add_argument("--fault-off", type=parse_time, required=True)
    v.add_argument("--expect-db-timeouts", action="store_true")
    v.add_argument("--lock-timeout-ms", type=float, default=2000.0)
    v.add_argument(
        "--stand-in-limit-cents", type=int, default=DEFAULT_STAND_IN_LIMIT_CENTS
    )
    v.add_argument("--max-lag-seconds", type=float, default=DEFAULT_MAX_LAG_SECONDS)
    v.add_argument("--tolerance", type=float, default=DEFAULT_TOLERANCE)
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        attempts, stand_ins = read_run_log(args.run_log.read_text().splitlines())
        api = read_api_log(args.api_log.read_text().splitlines())
    except (OSError, ValueError, KeyError) as e:
        print(f"pg_latency: {e}", file=sys.stderr)
        sys.exit(2)
    verdict = judge(
        attempts,
        stand_ins,
        api,
        args.fault_on,
        args.fault_off,
        expect_db_timeouts=args.expect_db_timeouts,
        lock_timeout_ms=args.lock_timeout_ms,
        stand_in_limit_cents=args.stand_in_limit_cents,
        max_lag_seconds=args.max_lag_seconds,
        tolerance=args.tolerance,
    )
    print(verdict.render())
    sys.exit(0 if verdict.ok else 1)


if __name__ == "__main__":
    main()
