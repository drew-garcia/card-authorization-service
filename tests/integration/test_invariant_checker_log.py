"""The invariant checker's run-log checks: the simulator's view vs the database.

Each test makes real requests through the API, writes them to a log in the
simulator's JSONL format (simulator/src/simulator/recorder.py), then edits
one attempt the way a buggy server's answer would look.
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from authz.checker import runlog
from authz.checker.report import Findings, Status

MakeCard = Callable[[int], str]
Attempt = dict[str, Any]


def _attempt(
    path: str, network_id: str, request: Any, status: int | None, response: Any
) -> Attempt:
    return {
        "type": "attempt",
        "kind": "swipe",
        "network_id": network_id,
        "attempt": 1,
        "method": "POST",
        "path": path,
        "request": request,
        "status": status,
        "response": response,
        "error": None if status else "timeout",
    }


def _send(
    client: TestClient, path: str, network_id: str, body: dict[str, Any]
) -> Attempt:
    response = client.post(path, json=body)
    return _attempt(path, network_id, body, response.status_code, response.json())


def _swipe_body(card_id: str, request_id: str, cents: int = 1_000) -> dict[str, Any]:
    return {
        "network_request_id": request_id,
        "card_id": card_id,
        "amount_cents": cents,
        "currency": "USD",
        "merchant_name": "Corner Coffee",
        "merchant_category_code": "5814",
    }


@pytest.fixture
def run(client: TestClient, make_card: MakeCard) -> list[Attempt]:
    """A swipe answered twice (a retry), a capture and a reversal."""
    card = make_card(10_000)
    swipe = _swipe_body(card, "req-1")
    first = _send(client, "/authorizations", "req-1", swipe)
    retry = _send(client, "/authorizations", "req-1", swipe)
    auth_id = first["response"]["authorization_id"]
    other = _send(client, "/authorizations", "req-2", _swipe_body(card, "req-2"))
    capture = _send(
        client,
        "/captures",
        "cap-1",
        {
            "network_capture_id": "cap-1",
            "authorization_id": auth_id,
            "amount_cents": 400,
        },
    )
    reversal = _send(
        client,
        "/reversals",
        "rev-1",
        {
            "network_reversal_id": "rev-1",
            "authorization_id": other["response"]["authorization_id"],
        },
    )
    return [first, retry, other, capture, reversal]


def _check(
    tmp_path: Path, engine: Engine, attempts: list[Attempt], *, summary: bool = True
) -> Findings:
    path = tmp_path / "run.jsonl"
    lines = [{"type": "run", "run_id": "test"}, *attempts]
    if summary:
        lines.append({"type": "summary"})
    path.write_text("".join(json.dumps(x) + "\n" for x in lines))
    findings = Findings()
    runlog.check_run_log(path, engine, findings)
    return findings


def _failed(findings: Findings) -> dict[str, list[str]]:
    return {c.name: c.messages for c in findings.checks if c.status == Status.FAIL}


def test_a_faithful_log_passes(
    run: list[Attempt], tmp_path: Path, engine: Engine
) -> None:
    findings = _check(tmp_path, engine, run)
    assert findings.ok, findings.render()
    assert {c.status for c in findings.checks} == {Status.PASS}
    assert findings.notes == []


def test_an_answer_that_contradicts_the_row_is_caught(
    run: list[Attempt], tmp_path: Path, engine: Engine
) -> None:
    run[1]["response"] = {**run[1]["response"], "decision": "declined"}
    failed = _failed(_check(tmp_path, engine, run))
    messages = failed[
        "network_request_id: repeats get the original answer (vs the database)"
    ]
    assert any("doesn't match the row" in m for m in messages)
    assert any("two different 2xx answers" in m for m in messages)


def test_a_2xx_with_no_row_is_caught(
    run: list[Attempt], tmp_path: Path, engine: Engine
) -> None:
    """The server said "captured", but nothing was committed."""
    ghost = {**run[3], "network_id": "cap-ghost"}
    failed = _failed(_check(tmp_path, engine, [*run, ghost]))
    [message] = failed[
        "network_capture_id: repeats get the original answer (vs the database)"
    ]
    assert "cap-ghost: answered 200 but has no row" in message


def test_a_different_body_accepted_under_a_used_id_is_caught(
    run: list[Attempt], tmp_path: Path, engine: Engine
) -> None:
    reused = {**run[0], "request": {**run[0]["request"], "amount_cents": 999}}
    failed = _failed(_check(tmp_path, engine, [*run, reused]))
    [message] = failed[
        "network_request_id: repeats get the original answer (vs the database)"
    ]
    assert "a different body got 200, not 409" in message


def test_a_different_body_refused_with_409_is_fine(
    run: list[Attempt], tmp_path: Path, engine: Engine
) -> None:
    reused = {
        **run[0],
        "request": {**run[0]["request"], "amount_cents": 999},
        "status": 409,
        "response": {"detail": "already used with a different request body"},
    }
    assert _check(tmp_path, engine, [*run, reused]).ok


def test_refusing_a_committed_request_is_caught(
    run: list[Attempt], tmp_path: Path, engine: Engine
) -> None:
    """A retry of a reversal that did commit must replay it, not 409."""
    refused = {**run[4], "status": 409, "response": {"detail": "hold is reversed"}}
    failed = _failed(_check(tmp_path, engine, [*run, refused]))
    [message] = failed[
        "network_reversal_id: repeats get the original answer (vs the database)"
    ]
    assert "committed, but one attempt was answered 409" in message


def test_a_timeout_proves_nothing_either_way(
    run: list[Attempt], tmp_path: Path, engine: Engine
) -> None:
    timed_out = {**run[3], "status": None, "response": None}
    assert _check(tmp_path, engine, [timed_out, *run]).ok


def test_a_float_amount_in_the_log_breaks_rule_1(
    run: list[Attempt], tmp_path: Path, engine: Engine
) -> None:
    run[3]["response"] = {**run[3]["response"], "released_cents": 600.0}
    failed = _failed(_check(tmp_path, engine, run))
    [message] = failed["every *_cents field in the run log is an integer"]
    assert "released_cents = 600.0" in message


def test_a_secret_in_the_log_breaks_rule_7(
    run: list[Attempt], tmp_path: Path, engine: Engine
) -> None:
    run[0]["response"] = {**run[0]["response"], "note": "whsec_" + "Q" * 32}
    assert "no secrets in the run log" in _failed(_check(tmp_path, engine, run))


def test_an_unfinished_log_gets_a_note(
    run: list[Attempt], tmp_path: Path, engine: Engine
) -> None:
    findings = _check(tmp_path, engine, run, summary=False)
    assert findings.ok
    assert "no summary line" in findings.notes[0]


def test_a_file_that_is_not_a_run_log_is_refused(
    tmp_path: Path, engine: Engine
) -> None:
    path = tmp_path / "run.jsonl"
    path.write_text('{"type": "attempt"}\n')
    with pytest.raises(runlog.LogError, match="doesn't start with"):
        runlog.check_run_log(path, engine, Findings())
    path.write_text("not json\n")
    with pytest.raises(runlog.LogError, match="not JSON"):
        runlog.check_run_log(path, engine, Findings())
