"""The verdict of a delivery chaos run: lost, duplicated, or survived.

Pure: the database counts and the receiver's /stats are handed in.
"""

from typing import Any

import pytest

from authz.simulator.chaos import DatabaseCounts, Mode, judge

HOST = "3f2a1b9c0d11"
OTHER = "77aa00bb11cc"


def _db(events: int = 100, **overrides: int) -> DatabaseCounts:
    values = {
        "events": events,
        "unpublished": 0,
        "endpoints": 1,
        "pending": 0,
        "delivered": events,
        "dead": 0,
    }
    values.update(overrides)
    return DatabaseCounts(**values)


def _receiver(
    unique: int = 100,
    duplicates: dict[str, int] | None = None,
    applied: int | None = None,
    by_worker: dict[str, int] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    duplicates = {"e1": 2, "e2": 2} if duplicates is None else duplicates
    total = unique + sum(n - 1 for n in duplicates.values())
    return {
        "total": total,
        "unique": unique,
        "applied": unique if applied is None else applied,
        "duplicates": duplicates,
        "out_of_order": 0,
        "bad_signatures": 0,
        "by_worker": by_worker
        if by_worker is not None
        else {f"authz-delivery/{HOST}-7": 60, f"authz-delivery/{OTHER}-7": 46},
        **extra,
    }


def _judge(
    db: DatabaseCounts | None = None,
    receiver: dict[str, Any] | None = None,
    mode: Mode = "kill",
    **kwargs: Any,
) -> list[str]:
    options: dict[str, Any] = {"faults": 1, "max_resend": 400, **kwargs}
    return judge(db or _db(), receiver or _receiver(), mode=mode, **options).problems


def test_a_kill_that_resent_its_batch_and_lost_nothing_passes() -> None:
    verdict = judge(_db(), _receiver(), mode="kill", faults=1, max_resend=400)
    assert verdict.ok
    out = verdict.render()
    assert "total 102, unique 100, applied 100" in out
    assert "lost events: 0; duplicated effects: 0" in out
    assert out.endswith("PASS")


def test_a_lost_event_fails() -> None:
    problems = _judge(receiver=_receiver(unique=99))
    assert any("1 events lost" in p for p in problems)


def test_a_duplicated_effect_fails() -> None:
    """The receiver applied an event twice: the dedupe on webhook-id broke."""
    problems = _judge(receiver=_receiver(applied=101))
    assert any("applied for 100 distinct events" in p for p in problems)


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"pending": 3, "delivered": 97}, "3 deliveries pending"),
        ({"unpublished": 2}, "2 events not fanned out"),
        ({"dead": 1, "delivered": 99}, "1 deliveries are dead"),
        ({"endpoints": 2, "delivered": 200}, "exactly 1 webhook endpoint"),
    ],
)
def test_anything_left_undelivered_fails(
    overrides: dict[str, int], expected: str
) -> None:
    problems = _judge(db=_db(**overrides))
    assert any(expected in p for p in problems), problems


def test_a_kill_that_resent_nothing_is_inconclusive() -> None:
    """The kill landed between batches: nothing was tested, so no PASS."""
    problems = _judge(receiver=_receiver(duplicates={}))
    assert [p for p in problems if p.startswith("INCONCLUSIVE")]


def test_an_event_sent_more_often_than_there_were_kills_fails() -> None:
    problems = _judge(receiver=_receiver(duplicates={"e1": 3}))
    assert any("arrived 3 times with 1 kills" in p for p in problems)
    # Two kills can resend the same event twice.
    assert _judge(receiver=_receiver(duplicates={"e1": 3}), faults=2) == []


def test_more_redeliveries_than_could_be_in_flight_fails() -> None:
    dups = {f"e{i}": 2 for i in range(5)}
    problems = _judge(receiver=_receiver(duplicates=dups), max_resend=4)
    assert any("more than the killed workers" in p for p in problems)


def test_a_pause_must_not_resend_anything() -> None:
    assert _judge(receiver=_receiver(duplicates={}), mode="pause") == []
    problems = _judge(receiver=_receiver(), mode="pause")
    assert any("after a pause" in p for p in problems)


def test_out_of_order_and_bad_signatures_fail() -> None:
    problems = _judge(receiver=_receiver(out_of_order=1, bad_signatures=2))
    assert any("out of order" in p for p in problems)
    assert any("bad signatures" in p for p in problems)


def test_an_empty_run_fails() -> None:
    problems = _judge(db=_db(events=0), receiver=_receiver(unique=0, duplicates={}))
    assert any("no events" in p for p in problems)


def test_the_restarted_worker_must_deliver_again() -> None:
    at_restart = {"by_worker": {f"authz-delivery/{HOST}-7": 60}}
    # After the restart the pid may differ; any process of the container counts.
    moved_on = _receiver(
        by_worker={f"authz-delivery/{HOST}-7": 60, f"authz-delivery/{HOST}-8": 5}
    )
    assert _judge(receiver=moved_on, target_hosts=[HOST], at_restart=at_restart) == []
    stuck = _receiver(by_worker={f"authz-delivery/{HOST}-7": 60})
    problems = _judge(receiver=stuck, target_hosts=[HOST], at_restart=at_restart)
    assert problems == [f"worker {HOST} delivered nothing after it came back"]


def test_a_postgres_restart_may_resend_but_need_not() -> None:
    """restart mode: a COMMIT cut off by the restart resends its batch (allowed);
    a restart that landed between batches resends nothing (also fine, not
    INCONCLUSIVE: the fault was Postgres, not a worker)."""
    assert _judge(mode="restart") == []
    assert _judge(receiver=_receiver(duplicates={}), mode="restart") == []


def test_a_postgres_restart_keeps_the_resend_bounds() -> None:
    problems = _judge(receiver=_receiver(duplicates={"e1": 3}), mode="restart")
    assert any("arrived 3 times" in p for p in problems)
    dups = {f"e{i}": 2 for i in range(5)}
    problems = _judge(receiver=_receiver(duplicates=dups), mode="restart", max_resend=4)
    assert any("redeliveries, more than" in p for p in problems)


def test_a_postgres_restart_still_fails_on_loss_and_duplicated_effects() -> None:
    problems = _judge(receiver=_receiver(unique=99, applied=100), mode="restart")
    assert any("1 events lost" in p for p in problems)
    assert any("applied for 99 distinct events" in p for p in problems)
