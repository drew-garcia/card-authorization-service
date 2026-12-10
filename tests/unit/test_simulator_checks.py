"""The simulator's outside-in checks: idempotency, races and money."""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from simulator.checks import CONFLICT_MARKER, Tracker, summarize
from simulator.client import Outcome
from simulator.plan import CardPlan
from simulator.recorder import Recorder
from simulator.run import Report

APPROVED: dict[str, Any] = {
    "authorization_id": "a1",
    "network_request_id": "req-1",
    "card_id": "c0",
    "amount_cents": 500,
    "decision": "approved",
    "decline_reason": None,
}


def _ok(body: dict[str, Any], status: int = 200) -> Outcome:
    return Outcome(status=status, body=body, attempts=1)


TIMED_OUT = Outcome(status=None, body=None, attempts=3)


def _tracker(*balances: int) -> Tracker:
    return Tracker([CardPlan(initial_balance_cents=b, hot=False) for b in balances])


def test_a_repeat_with_the_same_answer_counts_once() -> None:
    t = _tracker(10_000)
    t.expect("req-1", 0)
    assert t.authorization("req-1", 0, 500, _ok(APPROVED)) == "a1"
    # The duplicate: same answer, no second settlement, no second debit.
    assert t.authorization("req-1", 0, 500, _ok(APPROVED)) is None
    assert t.violations == []
    assert t.books[0].expected_cents == 9_500
    assert t.decisions == {"approved": 1}


def test_a_repeat_with_a_different_answer_is_a_violation() -> None:
    t = _tracker(10_000)
    t.authorization("req-1", 0, 500, _ok(APPROVED))
    t.authorization("req-1", 0, 500, _ok({**APPROVED, "authorization_id": "a2"}))
    assert len(t.violations) == 1 and "different answer" in t.violations[0]


def test_an_identical_repeat_refused_as_a_conflict_is_a_violation() -> None:
    t = _tracker(10_000)
    t.authorization(
        "req-1",
        0,
        500,
        _ok({"detail": f"network_request_id was {CONFLICT_MARKER}"}, 409),
    )
    assert len(t.violations) == 1


def test_a_decline_debits_nothing() -> None:
    t = _tracker(100)
    declined = {
        **APPROVED,
        "decision": "declined",
        "decline_reason": "insufficient_funds",
    }
    assert t.authorization("req-1", 0, 500, _ok(declined)) is None
    assert t.books[0].expected_cents == 100
    assert t.decisions == {"insufficient_funds": 1}


def test_a_release_counts_once_however_often_it_is_answered() -> None:
    t = _tracker(10_000)
    t.authorization("req-1", 0, 500, _ok(APPROVED))
    capture = _ok(
        {"capture_id": "x", "released_cents": 200, "hold_status": "partially_captured"}
    )
    t.settlement("cap-1", 0, capture, contested=False)
    t.settlement("cap-1", 0, capture, contested=False)
    assert t.books[0].expected_cents == 10_000 - 500 + 200
    assert t.violations == []


def test_refusing_an_uncontested_settlement_is_a_violation() -> None:
    t = _tracker(10_000)
    refused = _ok({"detail": "cannot capture a hold that is reversed"}, 409)
    t.settlement("cap-1", 0, refused, contested=False)
    assert len(t.violations) == 1


def test_losing_a_race_is_expected() -> None:
    t = _tracker(10_000)
    won = _ok({"reversal_id": "r", "released_cents": 500, "hold_status": "reversed"})
    lost = _ok({"detail": "cannot capture a hold that is reversed"}, 409)
    t.settlement("cap-1", 0, lost, contested=True)
    t.settlement("rev-1", 0, won, contested=True)
    t.race(lost, won, "a1")
    assert t.violations == []


def test_both_sides_of_a_race_winning_is_a_violation() -> None:
    t = _tracker(10_000)
    t.race(_ok({"released_cents": 0}), _ok({"released_cents": 500}), "a1")
    assert len(t.violations) == 1 and "both" in t.violations[0]


def test_a_card_with_an_unanswered_request_is_not_balance_checked() -> None:
    t = _tracker(10_000, 10_000)
    t.expect("req-1", 0)
    t.authorization("req-1", 0, 500, TIMED_OUT)
    t.expect("req-2", 1)
    t.authorization("req-2", 1, 500, _ok({**APPROVED, "network_request_id": "req-2"}))
    assert t.uncertain_cards() == {0}
    # Card 0's balance is whatever it is: it's not compared.
    assert t.check_balances({0: 1, 1: 9_500}) == 1
    assert t.violations == []


def test_a_later_answer_resolves_a_timed_out_request() -> None:
    """The original timed out but its duplicate got through."""
    t = _tracker(10_000)
    t.expect("req-1", 0)
    t.authorization("req-1", 0, 500, TIMED_OUT)
    t.authorization("req-1", 0, 500, _ok(APPROVED))
    assert t.uncertain_cards() == set()


def test_a_wrong_balance_is_a_violation() -> None:
    t = _tracker(10_000)
    t.authorization("req-1", 0, 500, _ok(APPROVED))
    assert t.check_balances({0: 9_000}) == 1
    assert t.violations == ["card 0: available 9000, expected 9500"]


def test_summary_counts_and_percentiles(tmp_path: Path) -> None:
    t = _tracker(10_000)
    with Recorder(tmp_path / "log.jsonl") as r:
        for attempt, status, error, ms in [
            (1, None, "timeout", 1000.0),
            (2, 200, None, 20.0),
        ]:
            r.attempt(
                kind="swipe",
                network_id="req-1",
                attempt=attempt,
                method="POST",
                path="/authorizations",
                request={},
                status=status,
                response=None,
                error=error,
                latency_ms=ms,
                queued_ms=0,
            )
        s = summarize(
            r.attempts,
            t,
            target_rate=50,
            swipes_sent=100,
            swipe_seconds=2.0,
            max_lag_ms=3,
            cards_checked=1,
            abandoned=0,
            interrupted=False,
        )
    assert s["achieved_rate"] == 50
    assert s["retries"] == 1 and s["timeouts"] == 1
    # One of the two swipe attempts got an answer before the timeout.
    assert s["swipe_answer_rate"] == 0.5
    assert s["cards"] == 1 and s["cards_checked"] == 1
    assert s["by_kind"] == {"swipe": {"timeout": 1, "200": 1}}
    # Only answered attempts count towards latency.
    assert s["latency_ms"]["swipe"] == {"p50": 20.0, "p99": 20.0}
    json.dumps(s)  # it goes into the JSONL file, so it must serialise


def _summary_with_answered(tmp_path: Path, answered: int, timed_out: int) -> Any:
    """A summary of one swipe tried answered + timed_out times."""
    t = _tracker(10_000)
    with Recorder(tmp_path / "log.jsonl") as r:
        for i in range(answered + timed_out):
            r.attempt(
                kind="swipe",
                network_id="req-1",
                attempt=i + 1,
                method="POST",
                path="/authorizations",
                request={},
                status=200 if i >= timed_out else None,
                response=None,
                error=None if i >= timed_out else "timeout",
                latency_ms=1000.0,
                queued_ms=0,
            )
        return summarize(
            r.attempts,
            t,
            target_rate=50,
            swipes_sent=1,
            swipe_seconds=1.0,
            max_lag_ms=0,
            cards_checked=0,
            abandoned=0,
            interrupted=False,
        )


def test_half_the_swipes_answered_is_not_overloaded(tmp_path: Path) -> None:
    s = _summary_with_answered(tmp_path, answered=1, timed_out=1)
    assert s["overloaded"] is False
    assert Report(path=tmp_path, summary=s).ok


def test_an_overloaded_run_fails_even_without_violations(tmp_path: Path) -> None:
    """Under half the swipe attempts answered: retries multiplied the load, and
    almost nothing could be checked, so the run can't count as a pass (the
    25 swipes/s bug bash run checked 0 of 500 cards and still exited 0)."""
    s = _summary_with_answered(tmp_path, answered=1, timed_out=2)
    assert s["overloaded"] is True
    assert s["violations"] == []
    assert not Report(path=tmp_path, summary=s).ok


def _summary_of(tmp_path: Path, outcomes: Sequence[tuple[int | None, float]]) -> Any:
    """A summary of swipe attempts with these (status, latency_ms); None is a timeout."""
    t = _tracker(10_000)
    with Recorder(tmp_path / "log.jsonl") as r:
        for i, (status, ms) in enumerate(outcomes):
            r.attempt(
                kind="swipe",
                network_id=f"req-{i}",
                attempt=1,
                method="POST",
                path="/authorizations",
                request={},
                status=status,
                response=None,
                error=None if status is not None else "timeout",
                latency_ms=ms,
                queued_ms=0,
            )
        return summarize(
            r.attempts,
            t,
            target_rate=50,
            swipes_sent=len(outcomes),
            swipe_seconds=1.0,
            max_lag_ms=0,
            cards_checked=0,
            abandoned=0,
            interrupted=False,
        )


def test_shed_swipes_are_not_answers(tmp_path: Path) -> None:
    """A run where the server sheds most swipes is overloaded, however fast the
    503s come back: a 503 decides nothing, so it can't count as answered."""
    s = _summary_of(tmp_path, [(200, 40.0)] + [(503, 2.0)] * 3)
    assert s["swipe_answer_rate"] == 0.25
    assert s["overloaded"] is True
    assert s["shed"] == 3


def test_shed_latency_is_reported_apart_from_answers(tmp_path: Path) -> None:
    """Fast 503s mixed in would make the accepted swipes look faster than they were."""
    s = _summary_of(tmp_path, [(200, 40.0), (200, 40.0), (503, 2.0), (500, 900.0)])
    assert s["latency_ms"]["swipe"] == {"p50": 40.0, "p99": 40.0}
    assert s["shed_latency_ms"] == {"p50": 2.0, "p99": 2.0}
    assert s["shed"] == 1  # a 500 is an error, not shedding
    assert s["by_kind"]["swipe"] == {"200": 2, "503": 1, "500": 1}
    assert s["swipe_answer_rate"] == 0.5


def test_a_run_with_no_shedding_reports_none(tmp_path: Path) -> None:
    s = _summary_of(tmp_path, [(200, 40.0)])
    assert s["shed"] == 0
    assert s["shed_latency_ms"] == {"p50": None, "p99": None}


def _summary_with_decisions(tmp_path: Path, decisions: dict[str, int]) -> Any:
    """A summary whose tracker saw these decisions (decline reason or decision)."""
    t = _tracker(10_000)
    t.decisions.update(decisions)
    with Recorder(tmp_path / "log.jsonl") as r:
        return summarize(
            r.attempts,
            t,
            target_rate=50,
            swipes_sent=sum(decisions.values()),
            swipe_seconds=1.0,
            max_lag_ms=0,
            cards_checked=0,
            abandoned=0,
            interrupted=False,
        )


def test_a_run_swamped_by_velocity_declines_warns(tmp_path: Path) -> None:
    """At the bug bash's sizing (500 cards at 25/s for 10 minutes), 83% of swipes
    stopped at the velocity limit and the money paths were barely exercised.
    The run still passes, since testing the limits can be the point, but says so."""
    s = _summary_with_decisions(tmp_path, {"approved": 17, "velocity_exceeded": 83})
    assert s["velocity_exceeded_share"] == 0.83
    assert any(
        "83% of swipes were declined velocity_exceeded" in w for w in s["warnings"]
    )
    assert Report(path=tmp_path, summary=s).ok


def test_a_run_with_few_velocity_declines_does_not_warn(tmp_path: Path) -> None:
    s = _summary_with_decisions(
        tmp_path,
        {"approved": 60, "insufficient_funds": 10, "velocity_exceeded": 30},
    )
    assert s["velocity_exceeded_share"] == 0.3
    assert not any("velocity_exceeded" in w for w in s["warnings"])


def test_exactly_half_velocity_declines_does_not_warn(tmp_path: Path) -> None:
    s = _summary_with_decisions(tmp_path, {"approved": 50, "velocity_exceeded": 50})
    assert s["warnings"] == []


def test_a_run_with_no_decisions_has_no_velocity_share(tmp_path: Path) -> None:
    s = _summary_with_decisions(tmp_path, {})
    assert s["velocity_exceeded_share"] is None
    assert s["warnings"] == []


def test_summarizing_leaves_the_trackers_warnings_alone(tmp_path: Path) -> None:
    t = _tracker(10_000)
    t.warnings.append("earlier warning")
    t.decisions.update({"velocity_exceeded": 9, "approved": 1})
    with Recorder(tmp_path / "log.jsonl") as r:
        s = summarize(
            r.attempts,
            t,
            target_rate=50,
            swipes_sent=10,
            swipe_seconds=1.0,
            max_lag_ms=0,
            cards_checked=0,
            abandoned=0,
            interrupted=False,
        )
    assert s["warnings"][0] == "earlier warning" and len(s["warnings"]) == 2
    assert t.warnings == ["earlier warning"]
