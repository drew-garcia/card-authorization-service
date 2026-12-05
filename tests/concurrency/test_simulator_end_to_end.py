"""The network simulator against a real multi-worker server.

The simulator checks what it can see from outside (identical answers to
repeats, one winner per race, balances that add up). These tests then check
the database from inside with check_invariants(), the outbox counts and the
full invariant checker (every hard rule, plus the run log cross-checked
against the database), after
traffic full of duplicates, bursts, concurrent capture/reversal races and,
in the second test, client timeouts that force same-ID retries.

The shares are turned up from the defaults so a 2-second run is sure to
contain every kind of traffic.
"""

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from simulator.config import Config
from simulator.run import Report, run
from sqlalchemy import Engine, text
from sqlmodel import Session, SQLModel

from authz.checker.cli import run_checks
from authz.invariants import check_invariants

REPO_ROOT = Path(__file__).resolve().parents[2]

# The outbox_counts fixture in tests/conftest.py.
OutboxCounts = Callable[[], dict[str, tuple[int, int]]]

BUSY = {
    "cards": 5,
    "rate": 30.0,
    "seconds": 2.0,
    "seed": 20261203,
    "duplicate_rate": 0.2,
    "burst_chance": 0.15,
    "race_share": 0.2,
    "capture_share": 0.5,
    "reversal_share": 0.2,
    "settle_delay_min": 0.1,
    "settle_delay_max": 0.5,
    # Small balances, so bursts run some cards dry and get declined.
    "balance_min_cents": 5_000,
    "balance_max_cents": 20_000,
}


def _run(base_url: str, tmp_path: Path, **overrides: Any) -> Report:
    config = Config(
        base_url=base_url, out=tmp_path / "run.jsonl", **{**BUSY, **overrides}
    )
    # handle_signals=False: leave pytest's own Ctrl-C handling alone.
    return asyncio.run(run(config, handle_signals=False))


def _empty_tables(engine: Engine) -> None:
    """What the clean_tables fixture does before each test, mid-test."""
    tables = ", ".join(t.name for t in SQLModel.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


def _assert_database_consistent(
    session: Session, outbox_counts: OutboxCounts, engine: Engine, log: Path
) -> None:
    assert check_invariants(session) == []
    counts = outbox_counts()
    assert all(events == changes for events, changes in counts.values()), counts
    findings = run_checks(engine, repo_root=REPO_ROOT, log=log)
    assert findings.ok, findings.render()


def test_simulated_traffic_keeps_every_guarantee(
    live_server: str,
    tmp_path: Path,
    session: Session,
    outbox_counts: OutboxCounts,
    engine: Engine,
) -> None:
    report = _run(live_server, tmp_path)
    s = report.summary

    assert s["violations"] == [], s["violations"]
    assert s["warnings"] == [], s["warnings"]
    # Every card's final balance was checked against what the simulator saw.
    assert s["cards_checked"] == BUSY["cards"]
    # The run really contained what it's meant to exercise.
    kinds = s["by_kind"]
    for kind in ("swipe", "duplicate_swipe", "capture", "reversal"):
        assert kind in kinds, kinds
    assert s["decisions"].get("approved", 0) > 0
    assert s["decisions"].get("insufficient_funds", 0) > 0, s["decisions"]
    # Races: some capture or reversal lost with a 409.
    assert kinds["capture"].get("409", 0) + kinds["reversal"].get("409", 0) > 0

    # Every attempt is in the log, between the run line and the summary.
    lines = [json.loads(x) for x in report.path.read_text().splitlines()]
    assert lines[0]["type"] == "run" and lines[-1]["type"] == "summary"
    assert sum(x["type"] == "attempt" for x in lines) == s["requests"]

    _assert_database_consistent(session, outbox_counts, engine, report.path)


def test_timeouts_and_same_id_retries_never_double_charge(
    live_server: str,
    tmp_path: Path,
    session: Session,
    outbox_counts: OutboxCounts,
    engine: Engine,
) -> None:
    """A client timeout shorter than many responses: the server often commits
    after the client gave up, then gets the same request again.

    How many responses are slower than the timeout depends on the machine. At
    30 ms a busy dev box gets 36-180 timeouts per run (p99 right at 30 ms),
    but a CI runner once answered a whole run faster, and the run exercised
    nothing (PR #29). So a run without timeouts is thrown away and repeated
    on empty tables with half the timeout, up to 3 times. The assertions
    below are unchanged.
    """

    def attempt(n: int, timeout: float) -> Report:
        out = tmp_path / f"attempt-{n}"
        out.mkdir()
        return _run(live_server, out, timeout=timeout, max_attempts=6, rate=20.0)

    timeout = 0.03
    report = attempt(0, timeout)
    for n in (1, 2):
        if report.summary["timeouts"] > 0:
            break
        # The checker expects every row to come from the logged run.
        _empty_tables(engine)
        timeout /= 2
        report = attempt(n, timeout)
    s = report.summary

    assert s["timeouts"] > 0 and s["retries"] > 0, s
    assert s["violations"] == [], s["violations"]
    # The money adds up inside the database, whatever the client saw.
    _assert_database_consistent(session, outbox_counts, engine, report.path)
