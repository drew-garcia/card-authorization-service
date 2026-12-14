"""`uv run simulator`: command-line entry point.

Exit codes: 0 when every check passed, 1 when a check found a violation or
the run was overloaded (under half the swipe attempts answered in time, so
little could be checked), 2 when the run couldn't start (bad flags, API down).
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

from simulator.config import Config
from simulator.run import Report, SetupError, run


def build_parser() -> argparse.ArgumentParser:
    defaults = Config()
    p = argparse.ArgumentParser(
        prog="simulator",
        description=(
            "Drive the card authorization service like a card network: swipes "
            "at a set rate with duplicates and bursts, a client timeout with "
            "same-ID retries, then captures and reversals. Every request and "
            "response goes to a JSONL file."
        ),
        # Shows each flag's default in --help.
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--base-url", default=defaults.base_url)
    p.add_argument(
        "--auth-url",
        default=None,
        help="send swipes here instead of --base-url (e.g. through Toxiproxy)",
    )
    p.add_argument("--cards", type=int, default=defaults.cards)
    p.add_argument(
        "--rate", type=float, default=defaults.rate, help="new swipes per second"
    )
    p.add_argument(
        "--seconds",
        type=float,
        default=defaults.seconds,
        help="how long to send new swipes",
    )
    p.add_argument("--seed", type=int, default=None, help="repeat a run's plan")
    p.add_argument(
        "--timeout",
        type=float,
        default=defaults.timeout,
        help="client timeout per attempt, in seconds",
    )
    p.add_argument("--max-attempts", type=int, default=defaults.max_attempts)
    p.add_argument("--duplicate-rate", type=float, default=defaults.duplicate_rate)
    p.add_argument(
        "--burst-card-fraction", type=float, default=defaults.burst_card_fraction
    )
    p.add_argument(
        "--burst-chance",
        type=float,
        default=defaults.burst_chance,
        help="chance a scheduled swipe is a burst on a hot card",
    )
    p.add_argument(
        "--settle-delay",
        type=float,
        nargs=2,
        metavar=("MIN", "MAX"),
        default=(defaults.settle_delay_min, defaults.settle_delay_max),
        help="seconds from approval to capture or reversal",
    )
    p.add_argument(
        "--balance",
        type=int,
        nargs=2,
        metavar=("MIN", "MAX"),
        default=(defaults.balance_min_cents, defaults.balance_max_cents),
        help="starting balance range of each card, in cents",
    )
    stand_in = p.add_argument_group(
        "stand-in processing",
        "When a swipe gets no answer within --timeout, the network decides "
        "itself (approve up to the limit, decline the rest) and later sends "
        "POST /advices. Off unless --stand-in-limit-cents is set.",
    )
    stand_in.add_argument(
        "--stand-in-limit-cents", type=int, default=defaults.stand_in_limit_cents
    )
    stand_in.add_argument(
        "--advice-delay",
        type=float,
        nargs=2,
        metavar=("MIN", "MAX"),
        default=(defaults.advice_delay_min, defaults.advice_delay_max),
        help="seconds from standing in to sending the advice",
    )
    stand_in.add_argument(
        "--advice-timeout", type=float, default=defaults.advice_timeout
    )
    stand_in.add_argument(
        "--advice-max-attempts", type=int, default=defaults.advice_max_attempts
    )
    faults = p.add_argument_group(
        "Toxiproxy",
        "Add a latency toxic to a Toxiproxy proxy while swipes are sent.",
    )
    faults.add_argument(
        "--toxiproxy-api", default=None, help="e.g. http://toxiproxy:8474"
    )
    faults.add_argument("--toxiproxy-proxy", default=defaults.toxiproxy_proxy)
    faults.add_argument(
        "--toxic-latency-ms", type=int, default=defaults.toxic_latency_ms
    )
    faults.add_argument(
        "--toxic-stream",
        choices=("downstream", "upstream"),
        default=defaults.toxic_stream,
        help="downstream delays answers, upstream delays requests",
    )
    p.add_argument("--max-in-flight", type=int, default=defaults.max_in_flight)
    p.add_argument(
        "--drain-seconds",
        type=float,
        default=defaults.drain_seconds,
        help="time allowed for settlements and in-flight requests after the run",
    )
    p.add_argument(
        "--final-check-seconds",
        type=float,
        default=None,
        help="time allowed for all final balance reads "
        "(default: 20 s, or 1 s per 50 cards past 1,000)",
    )
    p.add_argument(
        "--no-reconcile",
        dest="reconcile",
        action="store_false",
        help="don't resend unanswered requests after the run; skip their cards",
    )
    p.add_argument(
        "--out",
        type=Path,
        default=None,
        help="JSONL log path (default: simulator-runs/<timestamp>-<run id>.jsonl)",
    )
    return p


def config_from_args(argv: list[str] | None = None) -> Config:
    args = build_parser().parse_args(argv)
    return Config(
        base_url=args.base_url,
        auth_url=args.auth_url,
        cards=args.cards,
        rate=args.rate,
        seconds=args.seconds,
        seed=args.seed,
        timeout=args.timeout,
        max_attempts=args.max_attempts,
        duplicate_rate=args.duplicate_rate,
        burst_card_fraction=args.burst_card_fraction,
        burst_chance=args.burst_chance,
        settle_delay_min=args.settle_delay[0],
        settle_delay_max=args.settle_delay[1],
        balance_min_cents=args.balance[0],
        balance_max_cents=args.balance[1],
        stand_in_limit_cents=args.stand_in_limit_cents,
        advice_delay_min=args.advice_delay[0],
        advice_delay_max=args.advice_delay[1],
        advice_timeout=args.advice_timeout,
        advice_max_attempts=args.advice_max_attempts,
        toxiproxy_api=args.toxiproxy_api,
        toxiproxy_proxy=args.toxiproxy_proxy,
        toxic_latency_ms=args.toxic_latency_ms,
        toxic_stream=args.toxic_stream,
        max_in_flight=args.max_in_flight,
        drain_seconds=args.drain_seconds,
        final_check_seconds=args.final_check_seconds,
        reconcile=args.reconcile,
        out=args.out,
    )


def print_report(report: Report) -> None:
    s = report.summary
    print(f"run {s['run_id']} (seed {s['seed']}), log: {report.path}")
    print(
        f"swipes {s['swipes']} at {s['achieved_rate']}/s (target {s['target_rate']}/s), "
        f"requests {s['requests']}, retries {s['retries']}, timeouts {s['timeouts']}"
    )
    print(f"decisions {json.dumps(s['decisions'])}")
    if s["stand_in"]:
        print(
            f"stand-in {json.dumps(s['stand_ins'])}, advices answered "
            f"{s['advice_answer_rate']}, server reconciled them as "
            f"{json.dumps(s['advice_outcomes'])}"
        )
    for kind, counts in s["by_kind"].items():
        latency = s["latency_ms"].get(kind, {})
        print(
            f"  {kind:<19} {json.dumps(counts)}  "
            f"p50 {latency.get('p50')} ms  p99 {latency.get('p99')} ms"
        )
    if s["shed"]:
        shed = s["shed_latency_ms"]
        print(
            f"  shed (503, any kind) {s['shed']}  "
            f"p50 {shed['p50']} ms  p99 {shed['p99']} ms"
        )
    if s.get("resent"):
        print(
            f"resent {s['resent']} unanswered requests after the run, "
            f"{s['resent_answered']} answered"
        )
    print(
        f"cards checked {s['cards_checked']}, uncertain {s['cards_uncertain']}, "
        f"unanswered requests {s['unresolved']}, "
        f"max schedule lag {s['max_schedule_lag_ms']} ms"
        + (", interrupted" if s["interrupted"] else "")
    )
    for w in s["warnings"][:20]:
        print(f"warning: {w}")
    answer_rate = s["swipe_answer_rate"]
    if s["overloaded"] and s["stand_in"]:
        print(
            f"OVERLOADED: only {s['advice_answer_rate']:.0%} of advice attempts "
            "were answered: the run fails"
        )
    elif s["overloaded"]:
        print(
            f"OVERLOADED: only {answer_rate:.0%} of swipe attempts got an answer "
            f"(not a 5xx) within {s['timeout']}s, so the retries multiplied the load and "
            "little could be checked: the run fails"
        )
    if s["violations"]:
        print(f"VIOLATIONS ({len(s['violations'])}):")
        for v in s["violations"][:20]:
            print(f"  {v}")
    elif s["cards_checked"] < s["cards"]:
        # No wrong answer was seen, but not everything could be checked.
        print(
            f"no violations seen, but only {s['cards_checked']} of {s['cards']} "
            "card balances could be checked"
        )
    else:
        print("all checks passed")


def main(argv: list[str] | None = None) -> None:
    try:
        config = config_from_args(argv)
    except ValueError as e:
        print(f"simulator: {e}", file=sys.stderr)
        sys.exit(2)
    try:
        report = asyncio.run(run(config))
    except SetupError as e:
        print(f"simulator: {e}", file=sys.stderr)
        sys.exit(2)
    print_report(report)
    sys.exit(0 if report.ok else 1)


if __name__ == "__main__":
    main()
