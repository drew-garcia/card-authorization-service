"""simulator-report: a run folder in, a results table out."""

import json
import statistics
from pathlib import Path
from typing import Any

import pytest
from simulator.checks import CONFLICT_MARKER
from simulator.report import load, main, percentile, read_deliveries, render, verdict

RUN_ID = "abcd1234"
AUTH_1 = "00000000-0000-0000-0000-000000000001"
AUTH_2 = "00000000-0000-0000-0000-000000000002"
AUTH_3 = "00000000-0000-0000-0000-000000000003"

PATHS = {
    "swipe": "/authorizations",
    "capture": "/captures",
    "reversal": "/reversals",
}

DELIVERIES_OK = (
    "events 12 (unpublished 0), endpoints 1; deliveries: delivered 12, pending 0, dead 0\n"
    "receiver: applied 12, total 13, failures 0, bad signatures 0, out of order 0\n"
    "PASS every event delivered once\n"
)


def _attempt(
    kind: str,
    nid: str | None,
    *,
    status: int | None = 200,
    response: Any = None,
    request: dict[str, Any] | None = None,
    attempt: int = 1,
    error: str | None = None,
    latency_ms: float = 10.0,
    elapsed_ms: float = 1_000.0,
) -> dict[str, Any]:
    return {
        "type": "attempt",
        "ts": "2026-12-13T00:00:00+00:00",
        "elapsed_ms": elapsed_ms,
        "kind": kind,
        "network_id": nid,
        "attempt": attempt,
        "method": "POST",
        "path": PATHS.get(kind.removeprefix("duplicate_"), "/x"),
        "request": request or {},
        "status": status,
        "response": response,
        "error": error,
        "latency_ms": latency_ms,
        "queued_ms": 0.0,
    }


def _swipe_body(
    n: int, decision: str, amount: int, reason: str | None = None
) -> dict[str, Any]:
    return {
        "authorization_id": f"00000000-0000-0000-0000-00000000000{n}",
        "network_request_id": f"sim-{RUN_ID}-req-{n}",
        "amount_cents": amount,
        "decision": decision,
        "decline_reason": reason,
    }


def _check(ok: bool = True, failing_rule: str | None = None) -> dict[str, Any]:
    rules: dict[str, Any] = {}
    for n in range(1, 8):
        failing = str(n) == failing_rule
        rules[str(n)] = {
            "title": f"rule {n} title",
            "status": "FAIL" if failing else "PASS",
            "checks": [
                {
                    "name": "a",
                    "status": "FAIL" if failing else "PASS",
                    "violation_count": 3 if failing else 0,
                    "messages": [],
                    "skipped": None,
                },
                {
                    "name": "b",
                    "status": "PASS",
                    "violation_count": 0,
                    "messages": [],
                    "skipped": None,
                },
            ],
        }
    return {
        "ok": ok,
        "rules": rules,
        "policies": {
            "101": {"title": "velocity policy", "status": "PASS", "checks": []}
        },
        "fallback_overspends": {"advices": 0},
        "notes": [],
    }


def _lines() -> list[dict[str, Any]]:
    """A tiny but complete run: 3 swipes (2 approved, 1 declined), one swipe
    duplicated and one retried after a timeout, a partial capture, a race
    with one winner, a shed request, and a summary."""

    def req(n: int) -> str:
        return f"sim-{RUN_ID}-req-{n}"

    return [
        {
            "type": "run",
            "run_id": RUN_ID,
            "seed": 7,
            "started_at": "2026-12-13T00:00:00+00:00",
            "config": {
                "cards": 2,
                "rate": 3.0,
                "seconds": 1.0,
                "timeout": 1.0,
                "balance_min_cents": 20_000,
                "balance_max_cents": 200_000,
            },
        },
        _attempt("card", None, status=201, latency_ms=50.0),
        _attempt("card", None, status=503, latency_ms=2.0),
        # Swipe 1: approved, and its duplicate gets the identical answer.
        _attempt(
            "swipe", req(1), response=_swipe_body(1, "approved", 1_000), latency_ms=20.0
        ),
        _attempt(
            "duplicate_swipe",
            req(1),
            response=_swipe_body(1, "approved", 1_000),
            latency_ms=30.0,
        ),
        # Swipe 2: a timeout, then the retry is approved.
        _attempt("swipe", req(2), status=None, error="timeout", latency_ms=1_000.0),
        _attempt(
            "swipe",
            req(2),
            attempt=2,
            response=_swipe_body(2, "approved", 2_500),
            latency_ms=40.0,
        ),
        # Swipe 3: declined.
        _attempt(
            "swipe",
            req(3),
            response=_swipe_body(3, "declined", 9_000, "insufficient_funds"),
            latency_ms=60.0,
            elapsed_ms=70_000.0,
        ),
        # A partial capture of authorization 1.
        _attempt(
            "capture",
            f"sim-{RUN_ID}-cap-1",
            request={"authorization_id": AUTH_1, "amount_cents": 600},
            response={"amount_cents": 600, "released_cents": 400},
        ),
        # A race on authorization 2: the capture wins, the reversal gets 409.
        _attempt(
            "capture",
            f"sim-{RUN_ID}-cap-2",
            request={"authorization_id": AUTH_2, "amount_cents": 2_500},
            response={"amount_cents": 2_500, "released_cents": 0},
        ),
        _attempt(
            "reversal",
            f"sim-{RUN_ID}-rev-2",
            status=409,
            request={"authorization_id": AUTH_2},
            response={"detail": "hold is captured"},
        ),
        _attempt("balance", None, latency_ms=5.0),
        {
            "type": "summary",
            "run_id": RUN_ID,
            "seed": 7,
            "timeout": 1.0,
            "target_rate": 3.0,
            "achieved_rate": 3.0,
            "swipes": 3,
            "cards": 2,
            "cards_checked": 2,
            "cards_uncertain": 0,
            "swipe_answer_rate": 0.75,
            "overloaded": False,
            "violations": [],
            "warnings": [],
        },
    ]


def _folder(
    tmp_path: Path,
    lines: list[dict[str, Any]] | None = None,
    *,
    check2: dict[str, Any] | None = None,
    deliveries2: str = DELIVERIES_OK,
) -> Path:
    folder = tmp_path / "r100k"
    folder.mkdir()
    with (folder / "run.jsonl").open("w") as f:
        for line in lines if lines is not None else _lines():
            f.write(json.dumps(line) + "\n")
    (folder / "check-1.json").write_text(json.dumps(_check()))
    (folder / "check-2.json").write_text(json.dumps(check2 or _check()))
    (folder / "deliveries-1.txt").write_text(DELIVERIES_OK)
    (folder / "deliveries-2.txt").write_text(deliveries2)
    (folder / "expired.txt").write_text("expired 4 holds\n")
    (folder / "timings.txt").write_text("setup 3\nsimulate 65\ncheck-1 7\n")
    return folder


def test_counts_each_network_id_once(tmp_path: Path) -> None:
    log = load(_folder(tmp_path)).log
    assert log.decisions == {"approved": 2, "insufficient_funds": 1}
    assert log.approved_cents == 3_500  # 10.00 + 25.00, the duplicate not twice
    assert (log.captures_accepted, log.partial_captures, log.captured_cents) == (
        2,
        1,
        3_100,
    )
    assert log.capture_refused == 0 and log.reversal_refused == 1
    assert (log.duplicate_attempts, log.duplicate_answered) == (1, 1)
    assert (log.retry_attempts, len(log.retried_ids), log.retried_then_answered) == (
        1,
        1,
        1,
    )
    assert (log.timeouts, log.shed, log.swipes_unanswered) == (1, 1, 0)
    assert not log.mismatched_ids and not log.conflict_refusals
    races, winners = log.races()
    assert races == 1 and winners[1] == 1


def test_the_tables_hold_the_counted_numbers(tmp_path: Path) -> None:
    text = render(load(_folder(tmp_path)))
    assert text.startswith("# Results: r100k\n\n**Verdict: PASS.**")
    assert "| `approved` | 2 | 66.7% |" in text
    assert "| `insufficient_funds` | 1 | 33.3% |" in text
    assert "| Approved (holds placed) | 2 | $35.00 |" in text
    assert "| Captures accepted (partial) | 2 (1 partial) | $31.00 |" in text
    assert "one winner 1, two winners **0**, none 0" in text
    assert "| Holds expired after the run | 4 |  |" in text
    assert "| Network IDs whose 2xx answers differed | **0** |" in text
    assert "| Server errors (5xx other than 503) | **0** |" in text
    # 3 swipe attempts answered: 20, 40 and 60 ms (the timeout is left out).
    assert "| swipe | 4 | 3 | 40.0 ms | 58.0 ms | 59.6 ms | 60.0 ms | 60.0 ms |" in text
    # Rows per 10 minutes by default; swipe 3 arrived at 70 s, same window.
    assert "| 0–10 min | 4 | 75.00% | 66.7% | 33.3% |" in text
    assert "| after expiry | 12 | 12 | 0 | 0 | 12 | 1 | 0 | 0 | PASS |" in text
    assert "| 1 | rule 1 title | PASS (2 checks) | PASS (2 checks) |" in text
    assert "| policy 101 | velocity policy |" in text
    assert "| simulate | 1 min 05 s |" in text


def test_shorter_windows_split_the_run(tmp_path: Path) -> None:
    run = load(_folder(tmp_path), window_seconds=60)
    text = render(run)
    assert "| 0–1 min | 3 |" in text
    assert "| 1–2 min | 1 | 100.00% | 0.0% | 100.0% |" in text


def test_a_failing_rule_fails_the_verdict(tmp_path: Path) -> None:
    run = load(_folder(tmp_path, check2=_check(ok=False, failing_rule="3")))
    ok, problems = verdict(run)
    assert not ok
    assert problems == ["invariant checker pass 2 failed"]
    text = render(run)
    assert "**Verdict: FAIL.** invariant checker pass 2 failed." in text
    assert "| 3 | rule 3 title | PASS (2 checks) | **FAIL** (3 violations) |" in text


def test_a_different_answer_to_a_repeat_fails(tmp_path: Path) -> None:
    lines = _lines()
    # The duplicate of swipe 1 now says declined.
    lines[4]["response"] = _swipe_body(1, "declined", 1_000, "insufficient_funds")
    run = load(_folder(tmp_path, lines))
    assert run.log.mismatched_ids == {f"sim-{RUN_ID}-req-1"}
    # Counted once, by its first answer.
    assert run.log.decisions["approved"] == 2
    ok, problems = verdict(run)
    assert not ok and "1 network IDs got two different 2xx answers" in problems


def test_a_refused_identical_repeat_fails(tmp_path: Path) -> None:
    lines = _lines()
    lines[4].update(
        status=409, response={"detail": f"network_request_id {CONFLICT_MARKER}"}
    )
    run = load(_folder(tmp_path, lines))
    ok, problems = verdict(run)
    assert not ok and "1 identical repeats were refused 409" in problems


def test_a_race_with_two_winners_fails(tmp_path: Path) -> None:
    lines = _lines()
    lines[10].update(status=200, response={"released_cents": 2_500})
    run = load(_folder(tmp_path, lines))
    assert run.log.races()[1][2] == 1
    ok, problems = verdict(run)
    assert not ok and "1 capture/reversal races had two winners" in problems


def test_a_failed_delivery_check_fails(tmp_path: Path) -> None:
    failed = DELIVERIES_OK.replace(
        "PASS every event delivered once",
        "FAIL 2 deliveries are dead",
    ).replace("dead 0", "dead 2")
    run = load(_folder(tmp_path, deliveries2=failed))
    assert run.deliveries2 is not None and run.deliveries2.dead == 2
    ok, problems = verdict(run)
    assert not ok and problems == ["delivery check 2 failed: 2 deliveries are dead"]


def test_a_log_without_a_summary_fails(tmp_path: Path) -> None:
    """The simulator was killed: its numbers are partial."""
    run = load(_folder(tmp_path, _lines()[:-1]))
    ok, problems = verdict(run)
    assert not ok and "no summary line" in problems[0]


def test_percentiles_match_the_simulators_summary() -> None:
    values = [float(v) for v in range(1, 1_001)]
    for pct in (50, 95, 99):
        expected = round(
            statistics.quantiles(values, n=100, method="inclusive")[pct - 1], 1
        )
        assert percentile(values, pct) == expected
    assert percentile([], 50) is None
    assert percentile([7.0], 99.9) == 7.0


def test_the_receiver_line_from_an_old_receiver_reads_as_zero(tmp_path: Path) -> None:
    path = tmp_path / "d.txt"
    path.write_text(DELIVERIES_OK.replace("bad signatures 0", "bad signatures None"))
    d = read_deliveries(path)
    assert d is not None and d.bad_signatures == 0 and d.passed


def test_main_writes_results_md_next_to_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = _folder(tmp_path)
    main([str(folder)])
    assert (folder / "results.md").read_text().startswith("# Results: r100k")
    assert capsys.readouterr().out == f"PASS: {folder / 'results.md'}\n"


@pytest.mark.parametrize("missing", ["run.jsonl", "check-1.json", "check-2.json"])
def test_a_missing_input_exits_2_and_names_it(
    tmp_path: Path, missing: str, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = _folder(tmp_path)
    (folder / missing).unlink()
    with pytest.raises(SystemExit) as exc:
        main([str(folder)])
    assert exc.value.code == 2
    assert f"missing {missing}" in capsys.readouterr().err
    assert not (folder / "results.md").exists()


def test_a_broken_log_line_exits_2_with_its_line_number(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = _folder(tmp_path)
    with (folder / "run.jsonl").open("a") as f:
        f.write('{"type": "attempt", "kind": \n')  # cut off mid-write
    with pytest.raises(SystemExit) as exc:
        main([str(folder)])
    assert exc.value.code == 2
    assert "run.jsonl:14: not JSON" in capsys.readouterr().err


def test_a_resent_swipe_counts_by_its_path(tmp_path: Path) -> None:
    """After the run, a resend's kind is "resend" whatever it resends."""
    lines = _lines()
    resend = _attempt(
        "resend",
        f"sim-{RUN_ID}-req-4",
        response=_swipe_body(4, "approved", 700),
        latency_ms=12.0,
    )
    resend["path"] = "/authorizations"
    lines.insert(
        -1, _attempt("swipe", f"sim-{RUN_ID}-req-4", status=None, error="timeout")
    )
    lines.insert(-1, resend)
    run = load(_folder(tmp_path, lines))
    assert run.log.decisions["approved"] == 3
    assert run.log.approved_cents == 4_200
    assert (len(run.log.resent_ids), run.log.resent_then_answered) == (1, 1)
    assert run.log.swipes_unanswered == 0
    text = render(run)
    assert "with the same ID | 1, of which 1 answered |" in text
    assert "| resend | 1 | 1 |" in text
