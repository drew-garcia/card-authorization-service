"""The verdict of failure test 4, +300 ms on Postgres (authz.simulator.pg_latency).

Pure: synthetic run-log records and API log lines on a timeline measured
from the fault (t=0); the toxic comes off at 20 s and the run must be
settled 10 s later.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from authz.simulator.pg_latency import (
    ApiLine,
    ApiLog,
    Attempt,
    StandIn,
    judge,
    main,
    read_api_log,
    read_run_log,
)

T0 = datetime(2026, 12, 12, 12, 0, 0, tzinfo=UTC)
FAULT_ON = T0
FAULT_OFF = T0 + timedelta(seconds=20)


def _at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def _attempt(
    sent: float,
    *,
    latency: float = 0.05,
    status: int | None = 200,
    error: str | None = None,
    kind: str = "swipe",
    nid: str | None = None,
) -> Attempt:
    return Attempt(
        kind=kind,
        network_id=nid or f"n-{sent}",
        sent=_at(sent),
        done=_at(sent + latency),
        status=status,
        error=error,
    )


def _request(
    t: float,
    status: int = 200,
    duration: float = 30.0,
    path: str = "/authorizations",
    rid: str | None = None,
) -> ApiLine:
    return ApiLine(_at(t), rid or f"r-{t}-{status}", "POST", path, status, duration)


def _run() -> tuple[list[Attempt], list[StandIn], ApiLog]:
    """What a good run looks like: fast before, timeouts, stand-ins and sheds
    during, fast again a few seconds after the toxic came off."""
    attempts: list[Attempt] = []
    stand_ins: list[StandIn] = []
    api = ApiLog()
    for i in range(-10, 40):
        t = i + 0.5
        if 0 <= t <= 22:
            nid = f"s-{i}"
            attempts.append(
                _attempt(t, latency=1.0, status=None, error="timeout", nid=nid)
            )
            stand_ins.append(
                StandIn(_at(t + 1), nid, f"{nid}-advice", "approved", 2_000)
            )
            attempts.append(
                _attempt(t + 2, kind="advice", nid=f"{nid}-advice", latency=3.0)
            )
            api.requests.append(_request(t + 0.1, status=503, duration=0.4))
        else:
            attempts.append(_attempt(t))
            api.requests.append(_request(t))
    return attempts, stand_ins, api


def _problems(
    attempts: list[Attempt], stand_ins: list[StandIn], api: ApiLog, **kwargs: bool
) -> list[str]:
    return judge(attempts, stand_ins, api, FAULT_ON, FAULT_OFF, **kwargs).problems


def test_a_run_that_behaved_passes() -> None:
    attempts, stand_ins, api = _run()
    verdict = judge(attempts, stand_ins, api, FAULT_ON, FAULT_OFF)
    assert verdict.ok, verdict.problems
    assert "behaved" in verdict.render()


def test_no_client_timeout_during_the_fault_means_the_toxic_never_bit() -> None:
    attempts, stand_ins, api = _run()
    attempts = [
        _attempt((a.sent - T0).total_seconds()) if a.error == "timeout" else a
        for a in attempts
    ]
    assert any("no swipe timed out" in p for p in _problems(attempts, stand_ins, api))


def test_a_database_timeout_outside_the_fault_fails() -> None:
    attempts, stand_ins, api = _run()
    api.db_timeouts.append((_at(-5), "r-x"))
    problems = _problems(attempts, stand_ins, api)
    assert problems == [
        "1 database timeouts outside the fault: the server-side timeouts fired on a healthy path"
    ]


def test_database_timeouts_during_the_fault_are_only_counted() -> None:
    attempts, stand_ins, api = _run()
    api.db_timeouts.append((_at(5), "r-x"))
    assert _problems(attempts, stand_ins, api) == []


def test_locked_cards_need_a_database_timeout() -> None:
    attempts, stand_ins, api = _run()
    problems = _problems(attempts, stand_ins, api, expect_db_timeouts=True)
    assert problems == ["no database timeout fired while the cards were locked"]


def test_a_database_timeout_answered_late_fails() -> None:
    attempts, stand_ins, api = _run()
    api.db_timeouts.append((_at(5), "slow"))
    api.requests.append(_request(5, status=503, duration=5_200, rid="slow"))
    problems = _problems(attempts, stand_ins, api, expect_db_timeouts=True)
    assert problems == [
        "a request waited 5200 ms for its database timeout (at most 5000 ms with lock_timeout 2000 ms)"
    ]


def test_database_timeout_503s_are_not_counted_as_sheds() -> None:
    attempts, stand_ins, api = _run()
    # Only database-timeout 503s during the fault: nothing was shed.
    api.requests = [r for r in api.requests if r.status != 503]
    api.requests.append(_request(5, status=503, duration=2_100, rid="t"))
    api.db_timeouts.append((_at(5), "t"))
    problems = _problems(attempts, stand_ins, api)
    assert problems == [
        "nothing was shed during the fault: the in-flight cap never filled"
    ]


def test_unhandled_errors_fail() -> None:
    attempts, stand_ins, api = _run()
    api.failed = 2
    api.requests.append(_request(3, status=500))
    attempts.append(_attempt(3, status=500))
    problems = _problems(attempts, stand_ins, api)
    assert problems == [
        "requests failed unhandled (2 'request failed', 1 server 5xx, 1 client 5xx)"
    ]


def test_a_pool_timeout_fails() -> None:
    attempts, stand_ins, api = _run()
    api.pool_timeouts = 1
    assert _problems(attempts, stand_ins, api) == [
        "1 requests waited out the connection pool"
    ]


def test_no_stand_in_during_the_fault_fails() -> None:
    attempts, _, api = _run()
    problems = _problems(attempts, [], api)
    assert "the network never stood in during the fault" in problems


def test_a_stand_in_over_the_limit_fails() -> None:
    attempts, stand_ins, api = _run()
    stand_ins.append(StandIn(_at(4), "big", "big-advice", "approved", 9_000))
    attempts.append(_attempt(6, kind="advice", nid="big-advice"))
    assert _problems(attempts, stand_ins, api) == [
        "1 stand-in approvals over the 5000 cent limit"
    ]


def test_a_stand_in_whose_advice_never_got_through_fails() -> None:
    attempts, stand_ins, api = _run()
    stand_ins.append(StandIn(_at(4), "lost", "lost-advice", "declined", 9_000))
    attempts += [
        _attempt(6, kind="advice", nid="lost-advice", status=503),
        _attempt(7, kind="advice", nid="lost-advice", status=None, error="timeout"),
    ]
    problems = _problems(attempts, stand_ins, api)
    assert problems == [
        "1 stand-ins never got their advice recorded (e.g. lost-advice)"
    ]


def test_nothing_shed_during_the_fault_fails() -> None:
    attempts, stand_ins, api = _run()
    api.requests = [r for r in api.requests if r.status != 503]
    assert _problems(attempts, stand_ins, api) == [
        "nothing was shed during the fault: the in-flight cap never filled"
    ]


def test_slow_sheds_fail() -> None:
    attempts, stand_ins, api = _run()
    api.requests = [
        ApiLine(r.at, r.request_id, r.method, r.path, r.status, 80.0)
        if r.status == 503
        else r
        for r in api.requests
    ]
    assert _problems(attempts, stand_ins, api) == [
        "shed 503s took 80 ms (p99), not a quick refusal"
    ]


def test_a_shed_probe_fails() -> None:
    attempts, stand_ins, api = _run()
    api.requests.append(_request(5, status=503, duration=0.2, path="/readyz"))
    assert _problems(attempts, stand_ins, api) == ["1 health probes were shed"]


def test_a_slow_recovery_fails() -> None:
    attempts, stand_ins, api = _run()
    # Still timing out 9 s after the toxic came off: within the settle
    # window, but recovered only at ~33 s.
    attempts.append(_attempt(29, latency=1.0, status=None, error="timeout"))
    attempts = [
        a for a in attempts if not (29 < a.sent.timestamp() - T0.timestamp() < 33)
    ]
    problems = _problems(attempts, stand_ins, api)
    assert len(problems) == 1
    assert problems[0].startswith("recovery took")


def test_late_answers_well_after_recovery_fail() -> None:
    attempts, stand_ins, api = _run()
    attempts += [_attempt(35 + i * 0.1, latency=1.2) for i in range(5)]
    problems = _problems(attempts, stand_ins, api)
    assert problems == ["5 of 15 swipe attempts after recovery were late or failed"]


def test_reading_the_logs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run_log = [
        json.dumps({"type": "run", "run_id": "x"}),
        json.dumps({"type": "attempt", "ts": _at(1.05).isoformat(), "kind": "swipe",
                    "network_id": "n1", "status": 200, "error": None, "latency_ms": 50.0}),
        json.dumps({"type": "stand_in", "ts": _at(2).isoformat(), "network_id": "n2",
                    "advice_id": "n2-advice", "decision": "declined", "amount_cents": 7000}),
    ]  # fmt: skip
    attempts, stand_ins = read_run_log(run_log)
    assert attempts[0].sent == _at(1.0)
    assert attempts[0].on_time
    assert stand_ins == [StandIn(_at(2), "n2", "n2-advice", "declined", 7000)]

    api_log = [
        "uvicorn noise",
        "sqlalchemy.exc.TimeoutError: QueuePool limit of size 10 overflow 0 reached",
        json.dumps({"ts": _at(3).isoformat(), "msg": "request completed", "request_id": "a",
                    "method": "POST", "path": "/authorizations", "status": 503, "duration_ms": 0.3}),
        json.dumps({"ts": _at(4).isoformat(), "msg": "database timeout", "request_id": "b"}),
        json.dumps({"ts": _at(5).isoformat(), "msg": "request failed", "request_id": "c"}),
    ]  # fmt: skip
    api = read_api_log(api_log)
    assert api.requests == [ApiLine(_at(3), "a", "POST", "/authorizations", 503, 0.3)]
    assert api.db_timeouts == [(_at(4), "b")]
    assert (api.failed, api.pool_timeouts) == (1, 1)


def test_main_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run_log = tmp_path / "run.jsonl"
    api_log = tmp_path / "api.log"
    run_log.write_text(
        json.dumps({"type": "attempt", "ts": _at(-1).isoformat(), "kind": "swipe",
                    "network_id": "n1", "status": 200, "error": None, "latency_ms": 50.0})
        + "\n"
    )  # fmt: skip
    api_log.write_text("")
    args = ["verdict", "--run-log", str(run_log), "--api-log", str(api_log),
            "--fault-on", FAULT_ON.isoformat(), "--fault-off", FAULT_OFF.isoformat()]  # fmt: skip
    with pytest.raises(SystemExit) as failed:
        main(args)
    assert failed.value.code == 1  # nothing stood in or was shed
    assert "FAIL: the network never stood in" in capsys.readouterr().out

    run_log.write_text("not json\n")
    with pytest.raises(SystemExit) as broken:
        main(args)
    assert broken.value.code == 2


def test_burst_sheds_after_recovery_are_reported_not_failed() -> None:
    attempts, stand_ins, api = _run()
    attempts += [_attempt(35 + i * 0.01, latency=0.001, status=503) for i in range(5)]
    verdict = judge(attempts, stand_ins, api, FAULT_ON, FAULT_OFF)
    assert verdict.ok, verdict.problems
    assert "after recovery 5 (bursts; reported)" in verdict.render()


def test_two_lock_waits_are_within_the_bound() -> None:
    """lock_timeout bounds each wait: a capture waiting on its hold and then
    its card may take two of them."""
    attempts, stand_ins, api = _run()
    api.db_timeouts.append((_at(5), "two"))
    api.requests.append(
        _request(5, status=503, duration=4_100, path="/captures", rid="two")
    )
    assert _problems(attempts, stand_ins, api, expect_db_timeouts=True) == []
