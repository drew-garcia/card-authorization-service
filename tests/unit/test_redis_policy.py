"""The verdict of failure test 3, stop Redis (authz.simulator.redis_policy).

Pure: synthetic authorizations, attempts and log lines on a timeline
measured from the fault (t=0). Redis is gone at 1 s, started again at
16 s and answering PING at 17 s.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from authz.simulator.pg_recovery import Attempt
from authz.simulator.redis_policy import (
    UNCHECKED,
    Authorization,
    Limits,
    Outage,
    Worker,
    judge,
    main,
    over_limit,
    read_authorizations,
    read_backfills,
)

T0 = datetime(2026, 12, 12, 12, 0, 0, tzinfo=UTC)


def _at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


OUTAGE = Outage(begin=_at(0), down=_at(1), back=_at(16), ready=_at(17))
HEALTHY = [Worker("hold-expiry-1", 0, 0, "healthy"), Worker("api-1", 0, 0, "healthy")]
BACKFILLED = [(_at(19), 10)]


def _auth(
    t: float,
    *,
    card: str = "c1",
    decision: str = "approved",
    flagged: bool = False,
    amount: int = 1_000,
    nid: str | None = None,
) -> Authorization:
    return Authorization(
        created_at=_at(t),
        card_id=card,
        network_request_id=nid or f"n-{t}-{card}",
        decision=decision,
        amount_cents=amount,
        review_reason=UNCHECKED if flagged else None,
    )


def _attempt(
    sent: float, status: int | None = 200, error: str | None = None
) -> Attempt:
    return Attempt(
        kind="swipe", sent=_at(sent), done=_at(sent + 0.03), status=status, error=error
    )


def _healthy_run() -> tuple[list[Authorization], list[Attempt]]:
    """One approval a second on its own card, flagged exactly while Redis is away."""
    auths: list[Authorization] = []
    attempts: list[Attempt] = []
    for t in range(-10, 40):
        flagged = 1 <= t <= 19  # through the breaker's reset after ready
        auths.append(_auth(t + 0.5, card=f"card-{t}", flagged=flagged))
        attempts.append(_attempt(t + 0.4))
    return auths, attempts


def _judge(
    auths: list[Authorization],
    attempts: list[Attempt],
    *,
    backfills: list[tuple[datetime, int]] = BACKFILLED,
    outages: list[Outage] | None = None,
    workers: list[Worker] = HEALTHY,
) -> list[str]:
    outages = [OUTAGE] if outages is None else outages
    return judge(auths, attempts, backfills, outages, workers).problems


def test_a_run_that_follows_the_policy_passes() -> None:
    auths, attempts = _healthy_run()
    verdict = judge(auths, attempts, BACKFILLED, [OUTAGE], HEALTHY)
    assert verdict.ok, verdict.problems
    text = verdict.render()
    assert "policy: holds" in text
    assert "recovery (Redis ready to the last flagged approval): 2.50s" in text


def test_a_flag_before_the_fault_fails() -> None:
    auths, attempts = _healthy_run()
    auths.append(_auth(-5.2, card="early", flagged=True))
    problems = _judge(auths, attempts)
    assert problems == ["1 approvals flagged before the fault"]


def test_an_unflagged_approval_inside_the_outage_fails() -> None:
    auths, attempts = _healthy_run()
    auths.append(_auth(8.0, card="sneaky"))
    problems = _judge(auths, attempts)
    assert problems == ["1 approvals inside an outage were not flagged"]


def test_approvals_at_the_edges_of_the_outage_may_go_either_way() -> None:
    """Within a second of Redis going or coming back, a swipe raced it."""
    auths, attempts = _healthy_run()
    auths += [_auth(1.5, card="edge-a"), _auth(15.5, card="edge-b")]
    assert _judge(auths, attempts) == []


def test_flags_long_after_redis_returned_fail() -> None:
    auths, attempts = _healthy_run()
    auths.append(_auth(30.0, card="late", flagged=True))
    problems = _judge(auths, attempts)
    assert problems == [
        "1 approvals flagged more than 10s after Redis was ready: the limits didn't come back"
    ]


def test_a_flagged_decline_fails() -> None:
    auths, attempts = _healthy_run()
    auths.append(_auth(5.0, card="d", decision="declined", flagged=True))
    problems = _judge(auths, attempts)
    assert problems == ["1 declines were flagged (only approvals may be)"]


def test_no_approval_inside_the_outage_is_inconclusive() -> None:
    auths = [_auth(-3), _auth(30, card="c2")]
    attempts = [_attempt(-3.1), _attempt(29.9)]
    problems = _judge(auths, attempts)
    assert any(p.startswith("INCONCLUSIVE") for p in problems)


def test_an_approval_over_the_limit_after_recovery_fails() -> None:
    """Five outage approvals were backfilled; a sixth unflagged one is too many."""
    auths, attempts = _healthy_run()
    auths += [_auth(5 + i * 0.1, card="hot", flagged=True) for i in range(5)]
    auths.append(_auth(32, card="hot"))
    problems = _judge(auths, attempts)
    assert problems == ["1 approvals after recovery took a card over its limits"]


def test_after_a_flush_over_limit_approvals_fail() -> None:
    auths = [_auth(-5 + i * 0.1, card="hot") for i in range(5)]
    auths.append(_auth(10, card="hot"))  # the flush gave it a fresh allowance
    attempts = [_attempt(-6), _attempt(9.9)]
    verdict = judge(auths, attempts, [], [], HEALTHY, flush_at=_at(0))
    assert verdict.problems == [
        "1 approvals after recovery took a card over its limits"
    ]
    assert "approvals after the flush over a limit: 1" in verdict.render()
    assert judge(auths[:-1], attempts, [], [], HEALTHY, flush_at=_at(0)).ok


def test_a_flag_after_a_flush_fails() -> None:
    """Redis never went away, so nothing may skip the check."""
    auths = [_auth(-5), _auth(10, flagged=True, card="c2")]
    verdict = judge(auths, [_attempt(-6)], [], [], HEALTHY, flush_at=_at(0))
    assert verdict.problems == ["1 approvals flagged although Redis never went away"]


def test_a_5xx_fails() -> None:
    auths, attempts = _healthy_run()
    attempts.append(_attempt(5, status=500))
    problems = _judge(auths, attempts)
    assert problems == ["1 requests got a 5xx: failing open should hide Redis"]


def test_a_shed_503_is_not_a_failure() -> None:
    auths, attempts = _healthy_run()
    attempts.append(_attempt(5, status=503))
    assert _judge(auths, attempts) == []


def test_timeouts_during_the_outage_beyond_the_usual_fail() -> None:
    auths, attempts = _healthy_run()
    attempts += [_attempt(5 + i * 0.2, status=None, error="timeout") for i in range(10)]
    problems = _judge(auths, attempts)
    assert len(problems) == 1
    assert "timed out during the outage" in problems[0]


def test_a_restarted_or_unhealthy_worker_fails() -> None:
    auths, attempts = _healthy_run()
    workers = [
        Worker("hold-expiry-1", 0, 1, "healthy"),
        Worker("api-1", 0, 0, "unhealthy"),
    ]
    problems = _judge(auths, attempts, workers=workers)
    assert problems == [
        "hold-expiry-1 restarted during the run",
        "api-1 ended unhealthy, not healthy",
    ]


def test_no_backfill_after_redis_returned_fails() -> None:
    auths, attempts = _healthy_run()
    # A pass before the outage ended doesn't count.
    problems = _judge(auths, attempts, backfills=[(_at(5), 3)])
    assert len(problems) == 1
    assert problems[0].startswith("the backfill added nothing after Redis came back")


def test_several_outages_each_need_their_flags() -> None:
    flap = [
        Outage(_at(0), _at(1), _at(5), _at(6)),
        Outage(_at(9), _at(10), _at(14), _at(15)),
    ]
    auths = [
        _auth(-3),
        _auth(3, flagged=True, card="a"),
        _auth(12, card="b"),  # inside the second outage, unflagged
        _auth(40, card="c"),
    ]
    attempts = [_attempt(-3.1), _attempt(39.9)]
    problems = _judge(auths, attempts, outages=flap, backfills=[(_at(16), 1)])
    assert problems == ["1 approvals inside an outage were not flagged"]


def test_over_limit_counts_the_daily_amount_too() -> None:
    limits = Limits(max_authorizations=5, daily_limit_cents=10_000)
    approvals = [
        _auth(1, amount=6_000, flagged=True, card="x"),
        _auth(20, amount=5_000, card="x"),
    ]
    found = over_limit(approvals, _at(10), limits)
    assert [why for _, why in found] == ["11000 cents in the daily window"]


def test_over_limit_ignores_approvals_outside_the_window() -> None:
    limits = Limits(max_authorizations=1, window=timedelta(minutes=1))
    approvals = [_auth(0, card="x"), _auth(100, card="x")]
    assert over_limit(approvals, _at(-1), limits) == []


def test_reading_the_exports() -> None:
    csv_text = (
        "created_at,card_id,network_request_id,decision,amount_cents,review_reason\n"
        "2026-12-12T12:00:02.000000Z,c1,n2,approved,500,velocity_unchecked\n"
        "2026-12-12T12:00:01.000000Z,c1,n1,declined,700,\n"
    )
    auths = read_authorizations(csv_text)
    assert [a.network_request_id for a in auths] == ["n1", "n2"]  # oldest first
    assert auths[1].flagged and auths[1].amount_cents == 500
    assert auths[0].review_reason is None
    lines = [
        "not json",
        json.dumps(
            {
                "ts": "2026-12-12T12:00:20.000+00:00",
                "msg": "velocity backfill: 4 flagged approvals added to the windows",
                "added": 4,
            }
        ),
        json.dumps(
            {
                "ts": "2026-12-12T12:00:21.000+00:00",
                "msg": "velocity backfill skipped: redis unavailable",
            }
        ),
    ]
    assert read_backfills(lines) == [(_at(20), 4)]


def test_main_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    auths, attempts = _healthy_run()
    csv_path = tmp_path / "a.csv"
    csv_path.write_text(
        "created_at,card_id,network_request_id,decision,amount_cents,review_reason\n"
        + "".join(
            f"{a.created_at.isoformat()},{a.card_id},{a.network_request_id},"
            f"{a.decision},{a.amount_cents},{a.review_reason or ''}\n"
            for a in auths
        )
    )
    run_log = tmp_path / "run.jsonl"
    run_log.write_text(
        "".join(
            json.dumps(
                {
                    "type": "attempt",
                    "ts": a.done.isoformat(),
                    "kind": a.kind,
                    "status": a.status,
                    "error": a.error,
                    "latency_ms": (a.done - a.sent).total_seconds() * 1000,
                }
            )
            + "\n"
            for a in attempts
        )
    )
    he_log = tmp_path / "he.log"
    he_log.write_text(
        json.dumps(
            {
                "ts": _at(19).isoformat(),
                "msg": "velocity backfill: 19 added",
                "added": 19,
            }
        )
        + "\n"
    )
    o = OUTAGE
    base = [
        "verdict",
        "--authorizations", str(csv_path),
        "--run-log", str(run_log),
        "--hold-expiry-log", str(he_log),
        "--outage", ",".join(t.isoformat() for t in (o.begin, o.down, o.back, o.ready)),
        "--worker", "hold-expiry-1,0,0,healthy",
    ]  # fmt: skip
    with pytest.raises(SystemExit) as passed:
        main(base)
    assert passed.value.code == 0
    assert "policy: holds" in capsys.readouterr().out

    with pytest.raises(SystemExit) as failed:
        main([*base, "--worker", "delivery-1,0,2,healthy"])
    assert failed.value.code == 1

    with pytest.raises(SystemExit) as broken:
        main([*base[:2], str(tmp_path / "missing.csv"), *base[3:]])
    assert broken.value.code == 2


def test_an_outage_out_of_order_is_refused() -> None:
    with pytest.raises(SystemExit):
        main(["verdict", "--authorizations", "a", "--run-log", "r", "--hold-expiry-log", "h",
              "--outage", f"{_at(5).isoformat()},{_at(1).isoformat()},{_at(6).isoformat()},{_at(7).isoformat()}"])  # fmt: skip
