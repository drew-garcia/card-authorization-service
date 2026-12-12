"""The verdict of a delivery chaos run (chaos/kill_delivery_worker.sh).

The script kills (or freezes) delivery workers during a simulate run, brings
them back, and then asks this module whether delivery survived:

    python -m authz.simulator.chaos verdict --receiver-url URL --mode kill \\
        --faults 1 --max-resend 400 --target-host 3f2a1b... \\
        --restart-stats stats-at-restart.json

It compares the database with the fake receiver's /stats, the same two
sides as `python -m authz.simulator.stack wait`, and adds what a crash may
and may not change:

- Lost: every outbox event reached the receiver (unique == events), every
  delivery is delivered (none pending, unpublished or dead).
- Duplicated effects: applied == unique. Redelivery is allowed (at-least-
  once: total > unique), applying an event twice is not.
- Ordering: no event applied after a newer one of its authorization.
- The fault really hit a batch. kill: some events must arrive twice (the
  batch in flight was sent but never committed), each at most once per
  fault, and no more than the killed workers could have had in flight
  (`--max-resend`). With no duplicate at all the kill missed, and the run
  proves nothing: that fails too. pause: a frozen worker resumes and
  commits what it sent, so nothing may arrive twice. restart (Postgres was
  restarted, chaos/restart_postgres.sh): a worker whose COMMIT was cut off
  resends its batch, so redelivery is allowed, within the same bounds as a
  kill, but not required: a restart between batches resends nothing.
- Each target worker delivered again after it came back.

Exit codes as for the stack check: 0 pass, 1 a check failed, 2 couldn't run.
"""

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx

Mode = Literal["kill", "pause", "restart"]


@dataclass(frozen=True)
class DatabaseCounts:
    """What the database says once the run's deliveries have drained."""

    events: int
    unpublished: int
    endpoints: int
    pending: int
    delivered: int
    dead: int


@dataclass
class ChaosVerdict:
    db: DatabaseCounts
    receiver: dict[str, Any]
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def render(self) -> str:
        r = self.receiver
        total, unique = r.get("total", 0), r.get("unique", 0)
        dups: dict[str, int] = r.get("duplicates") or {}
        lines = [
            (
                f"database: events {self.db.events}, delivered {self.db.delivered}, "
                f"pending {self.db.pending}, unpublished {self.db.unpublished}, "
                f"dead {self.db.dead}, endpoints {self.db.endpoints}"
            ),
            (
                f"receiver: total {total}, unique {unique}, applied {r.get('applied')}, "
                f"redelivered {total - unique} ({len(dups)} events, "
                f"most copies of one {max(dups.values(), default=1)}), "
                f"out of order {r.get('out_of_order')}, "
                f"bad signatures {r.get('bad_signatures')}"
            ),
            (
                f"lost events: {max(self.db.events - unique, 0)}; "
                f"duplicated effects: {max(int(r.get('applied') or 0) - unique, 0)}"
            ),
        ]
        lines += [f"FAIL {p}" for p in self.problems] or ["PASS"]
        return "\n".join(lines)


def _worker_deliveries(by_worker: dict[str, int], host: str) -> int:
    """Deliveries by every process of one container (User-Agent
    authz-delivery/<hostname>-<pid>; a restart may change the pid)."""
    prefix = f"authz-delivery/{host}-"
    return sum(n for agent, n in by_worker.items() if agent.startswith(prefix))


def judge(
    db: DatabaseCounts,
    receiver: dict[str, Any],
    *,
    mode: Mode,
    faults: int,
    max_resend: int,
    target_hosts: list[str] | None = None,
    at_restart: dict[str, Any] | None = None,
) -> ChaosVerdict:
    """Check one run. `faults` is how many workers were killed or frozen.

    `at_restart` is the receiver's /stats taken when the targets came back;
    each target must have delivered more since.
    """
    problems: list[str] = []
    total = int(receiver.get("total") or 0)
    unique = int(receiver.get("unique") or 0)
    applied = int(receiver.get("applied") or 0)
    dups: dict[str, int] = receiver.get("duplicates") or {}

    if db.events == 0:
        problems.append("the run created no events: nothing was tested")
    # Lost.
    if unique != db.events:
        problems.append(
            f"{db.events - unique} events lost: the outbox has {db.events}, "
            f"the receiver got {unique}"
            if unique < db.events
            else f"the receiver got {unique} distinct events, the outbox has {db.events}"
        )
    if db.endpoints != 1:
        problems.append(f"expected exactly 1 webhook endpoint, found {db.endpoints}")
    if db.unpublished or db.pending:
        problems.append(
            f"{db.unpublished} events not fanned out, {db.pending} deliveries pending"
        )
    if db.dead:
        problems.append(f"{db.dead} deliveries are dead")
    if db.delivered != db.events * db.endpoints:
        problems.append(
            f"{db.delivered} deliveries marked delivered, expected "
            f"{db.events * db.endpoints}"
        )
    # Duplicated effects.
    if applied != unique:
        problems.append(
            f"{applied} events applied for {unique} distinct events: "
            "an effect was duplicated or skipped"
        )
    if receiver.get("out_of_order"):
        problems.append(f"{receiver['out_of_order']} events applied out of order")
    if receiver.get("bad_signatures"):
        problems.append(f"{receiver['bad_signatures']} deliveries had bad signatures")
    # Did the fault hit a batch, and was the damage bounded?
    redelivered = total - unique
    if mode in ("kill", "restart"):
        if mode == "kill" and redelivered == 0:
            problems.append(
                "INCONCLUSIVE: nothing was redelivered, so no kill landed "
                "mid-batch (raise DELAY_MS, or rerun)"
            )
        most = max(dups.values(), default=1)
        if most > faults + 1:
            problems.append(
                f"an event arrived {most} times with {faults} kills "
                f"(at most {faults + 1})"
            )
        if redelivered > max_resend:
            problems.append(
                f"{redelivered} redeliveries, more than the killed workers "
                f"could have had in flight ({max_resend})"
            )
    elif redelivered:
        problems.append(
            f"{redelivered} redeliveries after a pause: a frozen worker should "
            "resume and commit what it sent"
        )
    # Back in service.
    if target_hosts and at_restart is not None:
        before = at_restart.get("by_worker") or {}
        after = receiver.get("by_worker") or {}
        for host in target_hosts:
            if _worker_deliveries(after, host) <= _worker_deliveries(before, host):
                problems.append(f"worker {host} delivered nothing after it came back")
    return ChaosVerdict(db=db, receiver=receiver, problems=problems)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m authz.simulator.chaos")
    sub = p.add_subparsers(dest="command", required=True)
    v = sub.add_parser("verdict", help="check a chaos run against the database")
    v.add_argument("--receiver-url", required=True)
    v.add_argument("--mode", choices=["kill", "pause", "restart"], required=True)
    v.add_argument("--faults", type=int, required=True)
    v.add_argument("--max-resend", type=int, required=True)
    v.add_argument("--target-host", action="append", default=[])
    v.add_argument("--restart-stats", type=Path)
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    # Imported here: they need DATABASE_URL, and --help shouldn't.
    from authz.db import get_engine
    from authz.simulator.stack import database_counts

    try:
        with httpx.Client(timeout=10) as client:
            response = client.get(f"{args.receiver_url.rstrip('/')}/stats")
            response.raise_for_status()
        receiver = response.json()
        db = DatabaseCounts(*database_counts(get_engine()))
        at_restart = (
            json.loads(args.restart_stats.read_text()) if args.restart_stats else None
        )
    except (httpx.HTTPError, OSError, json.JSONDecodeError) as e:
        print(f"chaos: {e}", file=sys.stderr)
        sys.exit(2)
    verdict = judge(
        db,
        receiver,
        mode=args.mode,
        faults=args.faults,
        max_resend=args.max_resend,
        target_hosts=args.target_host,
        at_restart=at_restart,
    )
    print(verdict.render())
    sys.exit(0 if verdict.ok else 1)


if __name__ == "__main__":
    main()
