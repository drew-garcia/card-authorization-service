"""Timing the API's recovery from a Postgres restart (authz.simulator.pg_recovery).

Pure: synthetic run-log lines and /readyz polls, laid out on a timeline
measured from the fault (t=0).
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from authz.simulator.pg_recovery import (
    Attempt,
    Timeline,
    main,
    measure,
    read_attempts,
    read_readyz,
)

T0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC)
# Postgres back 2 s after the fault, accepting connections at 3 s.
TIMELINE = Timeline(
    fault_at=T0,
    pg_back_at=T0 + timedelta(seconds=2),
    pg_ready_at=T0 + timedelta(seconds=3),
)


def _at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def _attempt(
    sent: float,
    status: int | None = 201,
    latency: float = 0.02,
    error: str | None = None,
) -> Attempt:
    return Attempt(
        kind="swipe",
        sent=_at(sent),
        done=_at(sent + latency),
        status=status,
        error=error,
    )


def _steady(start: float, end: float, status: int | None = 201) -> list[Attempt]:
    """One attempt every 0.1 s from start to end (exclusive)."""
    out: list[Attempt] = []
    t = start
    while t < end - 1e-9:
        out.append(_attempt(round(t, 3), status))
        t += 0.1
    return out


def _readyz(down: float = 0.2, up: float = 3.3) -> list[tuple[datetime, int]]:
    polls = [(_at(-1), 200)]
    polls += [(_at(t / 10), 503) for t in range(int(down * 10), int(up * 10))]
    polls += [(_at(up), 200), (_at(10), 200)]
    return polls


def _clean_run() -> list[Attempt]:
    """Served until the fault, 500s until Postgres is ready, served after."""
    return _steady(-5, 0) + _steady(0, 3, status=500) + _steady(3.05, 10)


def test_a_clean_recovery_passes_and_times_the_lag() -> None:
    r = measure(_clean_run(), _readyz(), TIMELINE)
    assert r.problems == []
    # Last failure sent at 2.9 s; the first request sent after it (3.05 s)
    # was answered at 3.07 s, 0.07 s after Postgres was ready.
    assert r.lag_seconds == pytest.approx(0.07, abs=0.001)
    assert r.outage_seconds == pytest.approx(3.07, abs=0.001)
    assert r.readyz_lag_seconds == pytest.approx(0.3, abs=0.001)
    assert r.failures_during == {"500": 30}
    assert r.failures_after_ready == {}
    out = r.render()
    assert "recovery time (postgres ready -> API serving): 0.07s" in out
    assert out.endswith("PASS")


def test_a_request_failing_after_postgres_was_ready_is_a_stale_connection() -> None:
    """With pre-ping on, nothing sent once Postgres is back may fail."""
    attempts = _clean_run() + [_attempt(5.0, 500)]
    r = measure(attempts, _readyz(), TIMELINE)
    assert r.failures_after_ready == {"500": 1}
    assert any("sent after Postgres was ready failed" in p for p in r.problems)


def test_the_pre_ping_off_control_reports_those_failures_without_failing() -> None:
    attempts = _clean_run() + [_attempt(3.6, 500)]
    r = measure(attempts, _readyz(), TIMELINE, allow_failures_after_ready=True)
    assert r.problems == []
    assert r.failures_after_ready == {"500": 1}


def test_a_failure_inside_the_ready_grace_counts_as_during_the_outage() -> None:
    """pg_isready is polled every 0.2 s: a request just after 'ready' may
    have reached Postgres before it really was."""
    attempts = _clean_run() + [_attempt(3.4, 500)]
    r = measure(attempts, _readyz(), TIMELINE)
    assert r.failures_after_ready == {}
    assert r.problems == []


def test_a_slow_recovery_fails_the_bound() -> None:
    attempts = _steady(-5, 0) + _steady(0, 9, status=500) + _steady(9.05, 12)
    r = measure(attempts, _readyz(), TIMELINE, allow_failures_after_ready=True)
    assert r.lag_seconds == pytest.approx(6.07, abs=0.001)
    assert any("took 6.07s to serve again" in p for p in r.problems)


def test_load_shed_503s_are_not_failures() -> None:
    attempts = _clean_run() + [_attempt(5.0, 503), _attempt(-2.0, 503)]
    r = measure(attempts, _readyz(), TIMELINE)
    assert r.problems == []
    assert r.shed == 2


def test_timeouts_and_connection_errors_are_failures() -> None:
    """A frozen Postgres (pause) shows up as client timeouts, not 500s."""
    attempts = (
        _steady(-5, 0)
        + [_attempt(0.5, None, latency=1.0, error="timeout")]
        + [_attempt(1.0, None, error="ReadError")]
        + _steady(3.05, 10)
    )
    r = measure(attempts, _readyz(), TIMELINE)
    assert r.failures_during == {"ReadError": 1, "timeout": 1}
    assert r.problems == []


def test_a_request_in_flight_at_the_fault_belongs_to_the_fault() -> None:
    """Sent before the fault, failed after it: caused by the restart."""
    attempts = (
        _steady(-5, -0.5) + [_attempt(-0.1, 500, latency=0.3)] + _steady(3.05, 10)
    )
    r = measure(attempts, _readyz(), TIMELINE)
    assert r.failures_before == {}
    assert r.failures_during == {"500": 1}
    assert r.problems == []


def test_a_failure_before_the_fault_fails_the_run() -> None:
    attempts = [_attempt(-3.0, 500)] + _clean_run()
    r = measure(attempts, _readyz(), TIMELINE)
    assert any("failed before the fault" in p for p in r.problems)


def test_no_failure_at_all_is_inconclusive() -> None:
    """The restart never reached the API, so the run proves nothing."""
    r = measure(_steady(-5, 10), _readyz(), TIMELINE)
    assert [p for p in r.problems if p.startswith("INCONCLUSIVE")]


def test_an_api_that_never_serves_again_fails() -> None:
    attempts = _steady(-5, 0) + _steady(0, 10, status=500)
    r = measure(attempts, _readyz(), TIMELINE, allow_failures_after_ready=True)
    assert r.recovered_at is None
    assert any("never recovered" in p for p in r.problems)


def test_readyz_must_end_ready() -> None:
    polls = [(_at(-1), 200), (_at(1), 503), (_at(10), 503)]
    r = measure(_clean_run(), polls, TIMELINE)
    assert r.readyz_up_at is None
    assert any("/readyz ended at 503" in p for p in r.problems)


def test_an_empty_run_fails() -> None:
    r = measure([], _readyz(), TIMELINE)
    assert any("no attempts" in p for p in r.problems)


def test_the_run_log_ts_is_when_the_attempt_ended() -> None:
    """The recorder writes ts after the response: sent = ts - latency."""
    lines = [
        json.dumps({"type": "run", "seed": 1}),
        json.dumps(
            {
                "type": "attempt",
                "ts": "2026-12-11T12:00:01.500000+00:00",
                "kind": "swipe",
                "status": None,
                "error": "timeout",
                "latency_ms": 1000.0,
            }
        ),
        "",
        json.dumps({"type": "summary", "requests": 1}),
    ]
    [a] = read_attempts(lines)
    assert a.done == _at(1.5)
    assert a.sent == _at(0.5)
    assert a.failed and a.outcome == "timeout"


def test_readyz_lines_parse_including_no_answer() -> None:
    polls = read_readyz(
        ["2026-12-11T12:00:00.100Z 200", "2026-12-11T12:00:00.200Z 000", "junk"]
    )
    assert polls == [(_at(0.1), 200), (_at(0.2), 0)]


def test_the_cli_reads_files_and_exits_by_verdict(tmp_path: Path) -> None:
    def record(a: Attempt) -> str:
        return json.dumps(
            {
                "type": "attempt",
                "ts": a.done.isoformat(),
                "kind": a.kind,
                "status": a.status,
                "error": a.error,
                "latency_ms": (a.done - a.sent).total_seconds() * 1000,
            }
        )

    run = tmp_path / "run.jsonl"
    run.write_text("\n".join(record(a) for a in _clean_run()) + "\n")
    readyz = tmp_path / "readyz.log"
    readyz.write_text(
        "\n".join(
            f"{t.isoformat().replace('+00:00', 'Z')} {s:03d}" for t, s in _readyz()
        )
    )
    args = [
        "verdict",
        "--run-log",
        str(run),
        "--readyz-log",
        str(readyz),
        "--fault-at",
        "2026-12-11T12:00:00.000Z",
        "--pg-back-at",
        "2026-12-11T12:00:02.000Z",
        "--pg-ready-at",
        "2026-12-11T12:00:03.000Z",
    ]
    with pytest.raises(SystemExit) as passed:
        main(args)
    assert passed.value.code == 0
    with pytest.raises(SystemExit) as strict:
        main([*args, "--max-lag-seconds", "0.01"])
    assert strict.value.code == 1
    with pytest.raises(SystemExit) as missing:
        main([*args[:2], str(tmp_path / "nope.jsonl"), *args[3:]])
    assert missing.value.code == 2


def test_client_timeouts_outside_the_outage_are_reported_not_failed() -> None:
    """A timeout away from the fault is the box out of CPU, not the database;
    a 500 there is the database and still fails."""
    timeouts = [
        _attempt(-3.0, None, latency=1.0, error="timeout"),
        _attempt(6.0, None, latency=1.0, error="timeout"),
    ]
    r = measure(_clean_run() + timeouts, _readyz(), TIMELINE)
    assert r.problems == []
    assert r.failures_before == {"timeout": 1}
    assert r.failures_after_ready == {"timeout": 1}
    r = measure(
        _clean_run() + [_attempt(6.0, None, error="ConnectError")], _readyz(), TIMELINE
    )
    assert any("ConnectError x1" in p for p in r.problems)


def test_recovery_is_timed_from_the_outage_not_later_noise() -> None:
    """A timeout long after recovery must not move the recovery time."""
    late = [_attempt(8.0, None, latency=1.0, error="timeout")]
    r = measure(_clean_run() + late, _readyz(), TIMELINE)
    assert r.lag_seconds == pytest.approx(0.07, abs=0.001)
