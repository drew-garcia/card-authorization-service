"""The simulator's stand-in processing, Toxiproxy client and routing, without a server."""

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from simulator.checks import Tracker, summarize
from simulator.cli import config_from_args
from simulator.client import Outcome, RoutedClient
from simulator.config import Config
from simulator.plan import CardPlan
from simulator.recorder import AttemptRecord, Recorder
from simulator.toxiproxy import TOXIC_NAME, ToxiproxyError, latency

TIMED_OUT = Outcome(status=None, body=None, attempts=1)


def _ok(body: dict[str, Any], status: int = 200) -> Outcome:
    return Outcome(status=status, body=body, attempts=1)


def _advised(decision: str, outcome: str = "created") -> dict[str, Any]:
    return {
        "advice_id": "req-1-advice",
        "authorization_id": "a1",
        "network_request_id": "req-1",
        "decision": decision,
        "outcome": outcome,
        "overspend_cents": 0,
        "review_reason": None,
    }


def _tracker(*balances: int) -> Tracker:
    return Tracker([CardPlan(initial_balance_cents=b, hot=False) for b in balances])


# The tracker


def test_a_stand_in_approval_debits_once_its_advice_is_accepted() -> None:
    t = _tracker(10_000)
    t.expect("req-1", 0)
    t.stood_in("req-1", "req-1-advice", 0)
    assert t.uncertain_cards() == {0}  # until the advice is answered
    assert t.advice(
        "req-1-advice", 0, 4_000, "approved", _ok(_advised("approved"))
    ) == ("a1")
    # The duplicate advice: same answer, no second debit or settlement.
    assert (
        t.advice("req-1-advice", 0, 4_000, "approved", _ok(_advised("approved")))
        is None
    )
    assert t.books[0].expected_cents == 6_000
    assert t.uncertain_cards() == set()
    assert t.violations == []
    assert t.advice_outcomes == {"created": 1}


def test_a_stand_in_decline_moves_nothing_whatever_the_server_decided() -> None:
    t = _tracker(10_000)
    t.expect("req-1", 0)
    t.stood_in("req-1", "req-1-advice", 0)
    # The server approved the swipe late; the network's decline wins.
    t.late_swipe("req-1", _ok({"authorization_id": "a1", "decision": "approved"}))
    released = _advised("declined", "released_hold")
    assert t.advice("req-1-advice", 0, 9_000, "declined", _ok(released)) is None
    assert t.books[0].expected_cents == 10_000
    assert t.violations == []


def test_an_unanswered_advice_leaves_its_card_uncertain() -> None:
    t = _tracker(10_000, 10_000)
    t.expect("req-1", 1)
    t.stood_in("req-1", "req-1-advice", 1)
    t.advice("req-1-advice", 1, 100, "approved", TIMED_OUT)
    assert t.uncertain_cards() == {1}


@pytest.mark.parametrize("status", [404, 409, 422])
def test_a_refused_advice_is_a_violation(status: int) -> None:
    t = _tracker(10_000)
    t.stood_in("req-1", "req-1-advice", 0)
    t.advice("req-1-advice", 0, 100, "approved", _ok({"detail": "no"}, status))
    assert any("refused a stand-in advice" in v for v in t.violations)


def test_an_advice_recorded_with_another_decision_is_a_violation() -> None:
    t = _tracker(10_000)
    t.stood_in("req-1", "req-1-advice", 0)
    t.advice("req-1-advice", 0, 100, "approved", _ok(_advised("declined")))
    assert t.violations == ["req-1-advice: advised approved, recorded declined"]
    assert t.books[0].expected_cents == 10_000


def test_answered_is_true_once_any_copy_got_a_definite_answer() -> None:
    t = _tracker(10_000)
    t.expect("req-1", 0)
    assert not t.answered("req-1")
    t.authorization("req-1", 0, 100, TIMED_OUT)
    assert not t.answered("req-1")
    t.authorization(
        "req-1", 0, 100, _ok({"authorization_id": "a", "decision": "approved"})
    )
    assert t.answered("req-1")


def _attempt(kind: Any, status: int | None) -> AttemptRecord:
    return AttemptRecord(kind=kind, attempt=1, status=status, error=None, latency_ms=1)


def _summary(attempts: list[AttemptRecord], *, stand_in: bool) -> dict[str, Any]:
    return summarize(
        attempts,
        _tracker(1),
        target_rate=1,
        swipes_sent=len(attempts),
        swipe_seconds=1,
        max_lag_ms=0,
        cards_checked=1,
        abandoned=0,
        interrupted=False,
        stand_in=stand_in,
    )


def test_with_stand_in_unanswered_swipes_are_not_an_overload() -> None:
    attempts = [_attempt("swipe", None)] * 10 + [_attempt("advice", 200)] * 10
    assert _summary(attempts, stand_in=True)["overloaded"] is False
    # The same swipes without stand-in: overloaded.
    assert _summary(attempts, stand_in=False)["overloaded"] is True


def test_with_stand_in_unanswered_advices_are_an_overload() -> None:
    attempts = [_attempt("swipe", None)] * 10 + [_attempt("advice", None)] * 10
    summary = _summary(attempts, stand_in=True)
    assert summary["overloaded"] is True
    assert summary["advice_answer_rate"] == 0


# The log


def test_a_stand_in_is_logged_on_its_own_line(tmp_path: Path) -> None:
    with Recorder(tmp_path / "log.jsonl") as recorder:
        recorder.stand_in(
            network_id="req-1",
            advice_id="req-1-advice",
            card_index=3,
            decision="approved",
            amount_cents=4_000,
        )
    [line] = [json.loads(x) for x in (tmp_path / "log.jsonl").read_text().splitlines()]
    assert line["type"] == "stand_in"
    assert (line["advice_id"], line["decision"], line["amount_cents"]) == (
        "req-1-advice",
        "approved",
        4_000,
    )


# Config and flags


def test_stand_in_is_off_by_default() -> None:
    assert Config().stand_in_limit_cents is None
    assert config_from_args([]).stand_in_limit_cents is None


def test_stand_in_and_toxiproxy_flags_reach_the_config() -> None:
    config = config_from_args(
        [
            "--auth-url",
            "http://toxiproxy:8001",
            "--stand-in-limit-cents",
            "5000",
            "--advice-delay",
            "0.1",
            "0.3",
            "--toxiproxy-api",
            "http://toxiproxy:8474",
            "--toxic-latency-ms",
            "1500",
            "--toxic-stream",
            "upstream",
            "--balance",
            "1000",
            "5000",
        ]
    )
    assert config.auth_url == "http://toxiproxy:8001"
    assert config.stand_in_limit_cents == 5_000
    assert (config.advice_delay_min, config.advice_delay_max) == (0.1, 0.3)
    assert config.toxic_latency_ms == 1_500 and config.toxic_stream == "upstream"
    assert (config.balance_min_cents, config.balance_max_cents) == (1_000, 5_000)


@pytest.mark.parametrize(
    "overrides",
    [
        {"stand_in_limit_cents": -1},
        {"advice_delay_min": 2.0, "advice_delay_max": 1.0},
        {"advice_timeout": 0},
        {"advice_max_attempts": 0},
        {"toxic_latency_ms": -1},
        {"toxic_stream": "sideways"},
        {"toxic_latency_ms": 1500},  # without toxiproxy_api
    ],
)
def test_config_rejects_meaningless_stand_in_settings(
    overrides: dict[str, Any],
) -> None:
    with pytest.raises(ValueError):
        Config(**overrides)


# Routing


def test_a_routed_client_sends_only_the_routed_path_elsewhere() -> None:
    seen: list[str] = []

    def handler(name: str) -> httpx.MockTransport:
        async def answer(request: httpx.Request) -> httpx.Response:
            seen.append(f"{name} {request.url.path}")
            return httpx.Response(200, json={})

        return httpx.MockTransport(answer)

    async def go() -> None:
        async with (
            httpx.AsyncClient(transport=handler("direct"), base_url="http://a") as d,
            httpx.AsyncClient(transport=handler("proxy"), base_url="http://b") as p,
        ):
            client = RoutedClient(d, {"/authorizations": p})
            await client.request("POST", "/authorizations", json={})
            await client.request("POST", "/advices", json={})
            await client.request("POST", "/captures", json={})

    asyncio.run(go())
    assert seen == ["proxy /authorizations", "direct /advices", "direct /captures"]


# Toxiproxy


def _toxiproxy(
    calls: list[tuple[str, str, Any]], *, add_status: int = 200
) -> httpx.MockTransport:
    async def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.method == "POST":
            return httpx.Response(add_status, json={})
        return httpx.Response(204)

    return httpx.MockTransport(answer)


def test_the_latency_toxic_is_added_for_the_block_and_removed_after() -> None:
    calls: list[tuple[str, str, Any]] = []
    inside: list[int] = []

    async def go() -> None:
        async with latency(
            "http://toxiproxy:8474",
            "api",
            1_500,
            "downstream",
            transport=_toxiproxy(calls),
        ):
            inside.append(len(calls))

    asyncio.run(go())
    path = f"/proxies/api/toxics/{TOXIC_NAME}"
    # A stale toxic is cleared first, then added; removed at the end.
    assert [(m, p) for m, p, _ in calls] == [
        ("DELETE", path),
        ("POST", "/proxies/api/toxics"),
        ("DELETE", path),
    ]
    assert inside == [2]
    toxic = calls[1][2]
    assert toxic["type"] == "latency" and toxic["stream"] == "downstream"
    assert toxic["attributes"] == {"latency": 1_500, "jitter": 0}


def test_the_toxic_is_removed_even_when_the_block_fails() -> None:
    calls: list[tuple[str, str, Any]] = []

    async def go() -> None:
        async with latency(
            "http://t", "api", 1_500, "downstream", transport=_toxiproxy(calls)
        ):
            raise RuntimeError("the run broke")

    with pytest.raises(RuntimeError):
        asyncio.run(go())
    assert calls[-1][0] == "DELETE"


def test_a_refused_toxic_is_an_error() -> None:
    async def go() -> None:
        async with latency(
            "http://t",
            "nope",
            1,
            "downstream",
            transport=_toxiproxy([], add_status=404),
        ):
            pass

    with pytest.raises(ToxiproxyError, match="adding the latency toxic failed"):
        asyncio.run(go())


def test_an_unreachable_toxiproxy_is_an_error() -> None:
    async def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    async def go() -> None:
        async with latency(
            "http://t", "api", 1, "downstream", transport=httpx.MockTransport(refuse)
        ):
            pass

    with pytest.raises(ToxiproxyError, match="can't reach Toxiproxy"):
        asyncio.run(go())


def test_a_failed_removal_warns_instead_of_losing_the_run(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Toxiproxy gone by teardown: the run's report must still be written."""
    calls: list[tuple[str, str, Any]] = []
    deletes = 0

    async def answer(request: httpx.Request) -> httpx.Response:
        nonlocal deletes
        calls.append((request.method, request.url.path, None))
        if request.method == "POST":
            return httpx.Response(200, json={})
        deletes += 1
        if deletes == 1:  # clearing a stale toxic before adding
            return httpx.Response(404)
        raise httpx.ConnectError("refused", request=request)

    finished: list[bool] = []

    async def go() -> None:
        async with latency(
            "http://t", "api", 1, "downstream", transport=httpx.MockTransport(answer)
        ):
            pass
        finished.append(True)

    asyncio.run(go())
    assert finished == [True]
    err = capsys.readouterr().err
    assert "can't reach Toxiproxy" in err and "may still be on proxy 'api'" in err


def test_a_failed_removal_doesnt_hide_the_blocks_own_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    deletes = 0

    async def answer(request: httpx.Request) -> httpx.Response:
        nonlocal deletes
        if request.method == "POST":
            return httpx.Response(200, json={})
        deletes += 1
        # 404: no stale toxic before adding; then 500 when removing it.
        return httpx.Response(404 if deletes == 1 else 500, text="boom")

    async def go() -> None:
        async with latency(
            "http://t", "api", 1, "downstream", transport=httpx.MockTransport(answer)
        ):
            raise RuntimeError("the run broke")

    with pytest.raises(RuntimeError, match="the run broke"):
        asyncio.run(go())
    assert "removing the latency toxic failed: 500" in capsys.readouterr().err


def test_with_stand_in_shed_advices_are_an_overload() -> None:
    """A 503 to an advice settles nothing, so it doesn't count as answered."""
    attempts = [_attempt("swipe", 503)] * 10 + [_attempt("advice", 503)] * 10
    summary = _summary(attempts, stand_in=True)
    assert summary["overloaded"] is True
    assert summary["advice_answer_rate"] == 0
    assert summary["shed"] == 20
