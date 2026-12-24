"""Wire the fake customer into a simulation run, then prove every event reached it.

scripts/simulate_and_check.sh calls this when given --receiver-url, which is
how the Docker Compose stack runs it:

    python -m authz.simulator.stack register --api-url URL --receiver-url URL
    python -m authz.simulator.stack wait --receiver-url URL [--timeout S]

`register` resets the receiver's counters, registers its /events URL with
POST /webhook-endpoints and hands it the new endpoint's secret, so it checks
every signature. Run it on an empty database (after the script's --reset):
events created before an endpoint exists are never sent to it.

`wait` polls until the delivery workers have nothing left to send, then
compares the database with the receiver: one delivered row per event per
endpoint, no dead deliveries, no bad signatures, and exactly one applied
event per outbox event. The invariant checker reads only the database; this
is the end-to-end proof that the delivery workers actually work.

Exit codes, as for the simulator and checker: 0 pass, 1 a check failed (or
the wait timed out), 2 couldn't run (receiver or API unreachable).
"""

import argparse
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
from sqlalchemy import Engine, text

# Deliveries per endpoint that may be in flight at once. The stack runs two
# delivery workers with 8 threads each; 8 lets most of them work at once
# without the one receiver process becoming the bottleneck.
DEFAULT_MAX_IN_FLIGHT = 8


class StackError(Exception):
    """The API or the receiver couldn't be reached, or refused a setup call."""


def register_receiver(
    client: httpx.Client,
    api_url: str,
    receiver_url: str,
    max_in_flight: int = DEFAULT_MAX_IN_FLIGHT,
) -> str:
    """Reset the receiver, register it with the API, give it the secret.

    Returns the new endpoint's id. The order matters: reset first, because
    /reset puts the secret back to the receiver's default; configure last,
    because the secret only exists once the endpoint is created.
    """
    receiver = receiver_url.rstrip("/")
    try:
        client.post(f"{receiver}/reset").raise_for_status()
        key = os.environ.get("API_KEY")
        created = client.post(
            f"{api_url.rstrip('/')}/webhook-endpoints",
            headers={"Authorization": f"Bearer {key}"} if key else {},
            json={"url": f"{receiver}/events", "max_in_flight": max_in_flight},
        )
        created.raise_for_status()
        body = created.json()
        client.post(
            f"{receiver}/config", json={"secret": body["secret"]}
        ).raise_for_status()
    except httpx.HTTPError as e:
        raise StackError(f"registering the receiver failed: {e}") from e
    return str(body["id"])


@dataclass
class DeliveryReport:
    """What the database and the receiver say once the wait is over."""

    events: int
    unpublished: int
    endpoints: int
    pending: int
    delivered: int
    dead: int
    receiver: dict[str, Any]
    timed_out: bool
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def render(self) -> str:
        r = self.receiver
        database = (
            f"events {self.events} (unpublished {self.unpublished}), "
            f"endpoints {self.endpoints}; deliveries: delivered {self.delivered}, "
            f"pending {self.pending}, dead {self.dead}"
        )
        receiver = (
            f"receiver: applied {r.get('applied')}, total {r.get('total')}, "
            f"failures {r.get('failures')}, bad signatures {r.get('bad_signatures')}, "
            f"out of order {r.get('out_of_order')}"
        )
        lines = [database, receiver]
        lines += [f"FAIL {p}" for p in self.problems] or [
            "PASS every event delivered once"
        ]
        return "\n".join(lines)


_COUNTS_SQL = text(
    """
    SELECT
        (SELECT COUNT(*) FROM outbox_events),
        (SELECT COUNT(*) FROM outbox_events WHERE published_at IS NULL),
        (SELECT COUNT(*) FROM webhook_endpoints),
        (SELECT COUNT(*) FROM webhook_deliveries WHERE status = 'pending'),
        (SELECT COUNT(*) FROM webhook_deliveries WHERE status = 'delivered'),
        (SELECT COUNT(*) FROM webhook_deliveries WHERE status = 'dead')
    """
)


def database_counts(engine: Engine) -> tuple[int, int, int, int, int, int]:
    """(events, unpublished, endpoints, pending, delivered, dead), one snapshot.

    Public: the chaos verdict (authz.simulator.chaos) reads the same counts.
    """
    with engine.connect() as conn:
        row = conn.execute(_COUNTS_SQL).one()
    events, unpublished, endpoints, pending, delivered, dead = (int(v) for v in row)
    return events, unpublished, endpoints, pending, delivered, dead


def _problems(report: DeliveryReport) -> list[str]:
    r = report.receiver
    problems: list[str] = []
    if report.timed_out:
        problems.append(
            f"timed out with {report.unpublished} events not fanned out "
            f"and {report.pending} deliveries pending"
        )
    if report.endpoints != 1:
        problems.append(
            f"expected exactly 1 webhook endpoint, found {report.endpoints}"
        )
    if report.dead:
        problems.append(f"{report.dead} deliveries are dead")
    if r.get("bad_signatures"):
        problems.append(f"the receiver refused {r['bad_signatures']} bad signatures")
    if report.delivered != report.events * report.endpoints:
        problems.append(
            f"{report.delivered} deliveries delivered, expected "
            f"{report.events * report.endpoints} (events x endpoints)"
        )
    if r.get("applied") != report.events:
        problems.append(
            f"the receiver applied {r.get('applied')} events, the outbox has {report.events}"
        )
    return problems


def wait_for_deliveries(
    engine: Engine,
    client: httpx.Client,
    receiver_url: str,
    timeout: float = 120,
    poll_interval: float = 0.5,
) -> DeliveryReport:
    """Poll until nothing is left to send (or timeout), then compare both sides.

    "Nothing left" is: every event fanned out (published) and no delivery
    pending. Dead deliveries are final, so they end the wait too, and fail it.
    """
    deadline = time.monotonic() + timeout
    while True:
        counts = database_counts(engine)
        _, unpublished, _, pending, _, _ = counts
        timed_out = time.monotonic() >= deadline
        if (unpublished == 0 and pending == 0) or timed_out:
            break
        time.sleep(poll_interval)
    try:
        response = client.get(f"{receiver_url.rstrip('/')}/stats")
        response.raise_for_status()
    except httpx.HTTPError as e:
        raise StackError(f"reading the receiver's stats failed: {e}") from e
    events, unpublished, endpoints, pending, delivered, dead = counts
    report = DeliveryReport(
        events=events,
        unpublished=unpublished,
        endpoints=endpoints,
        pending=pending,
        delivered=delivered,
        dead=dead,
        receiver=response.json(),
        timed_out=timed_out and (unpublished > 0 or pending > 0),
    )
    report.problems = _problems(report)
    return report


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m authz.simulator.stack")
    sub = p.add_subparsers(dest="command", required=True)
    reg = sub.add_parser(
        "register", help="register the fake customer as the webhook endpoint"
    )
    reg.add_argument("--api-url", required=True)
    reg.add_argument("--receiver-url", required=True)
    reg.add_argument("--max-in-flight", type=int, default=DEFAULT_MAX_IN_FLIGHT)
    wait = sub.add_parser(
        "wait", help="wait for every event to be delivered, then compare"
    )
    wait.add_argument("--receiver-url", required=True)
    wait.add_argument("--timeout", type=float, default=120)
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    with httpx.Client(timeout=10) as client:
        try:
            if args.command == "register":
                endpoint_id = register_receiver(
                    client, args.api_url, args.receiver_url, args.max_in_flight
                )
                print(
                    f"registered {args.receiver_url}/events as endpoint {endpoint_id}"
                )
                return
            from authz.db import get_engine  # needs DATABASE_URL, so only here

            report = wait_for_deliveries(
                get_engine(), client, args.receiver_url, timeout=args.timeout
            )
        except StackError as e:
            print(f"stack: {e}", file=sys.stderr)
            sys.exit(2)
    print(report.render())
    sys.exit(0 if report.ok else 1)


if __name__ == "__main__":
    main()
