"""Checks a network simulator run log against the database (rules 1, 4, 7).

The simulator logs every attempt: the request body it sent and the response
it got (see simulator/src/simulator/recorder.py). The simulator checks what
it can from responses alone; this module adds the server's side. For every
network ID the database row is the ground truth:

- A request whose body hashes to the row's request_hash is a repeat. Every
  2xx answer to it must be the same, must describe that row, and the server
  must never have answered it with a 4xx (that would mean it refused a
  request it had in fact committed). A 2xx with no row means the server
  answered before (or without) committing.
- A request whose body hashes differently must get 409, never 2xx.

When the simulator stands in for a slow server, it logs a "stand_in" line
with its decision, then sends POST /advices. Every stand-in decision must
end up recorded as an advice, with the same decision and amount: the
network has told the merchant, so a decision we never recorded is money (or
a release) we don't know about.
"""

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy import Engine, text

from authz.checker.db import snapshot_session
from authz.checker.leaks import LEAK_PATTERNS
from authz.checker.report import Findings
from authz.schemas import (
    AdviceRequest,
    AuthorizationRequest,
    CaptureRequest,
    ReversalRequest,
)
from authz.services.idempotency import request_hash

# Path -> (request model, network ID field, SQL loading row facts by ID).
# Each query returns (network_id, request_hash, response fields to compare).
OPERATIONS: dict[str, tuple[type[BaseModel], str, str]] = {
    "/authorizations": (
        AuthorizationRequest,
        "network_request_id",
        """
        SELECT network_request_id, request_hash,
               json_build_object(
                   'authorization_id', id, 'card_id', card_id,
                   'amount_cents', amount_cents, 'decision', decision,
                   'decline_reason', decline_reason)
        FROM authorizations
        """,
    ),
    "/captures": (
        CaptureRequest,
        "network_capture_id",
        """
        SELECT c.network_capture_id, c.request_hash,
               json_build_object(
                   'capture_id', c.id, 'authorization_id', c.authorization_id,
                   'amount_cents', c.amount_cents,
                   'released_cents', c.released_cents, 'hold_status', h.status)
        FROM captures c JOIN holds h ON h.id = c.hold_id
        """,
    ),
    "/reversals": (
        ReversalRequest,
        "network_reversal_id",
        """
        SELECT r.network_reversal_id, r.request_hash,
               json_build_object(
                   'reversal_id', r.id, 'authorization_id', r.authorization_id,
                   'released_cents', r.released_cents, 'hold_status', h.status)
        FROM reversals r JOIN holds h ON h.id = r.hold_id
        """,
    ),
    "/advices": (
        AdviceRequest,
        "advice_id",
        """
        SELECT advice_id, request_hash,
               json_build_object(
                   'authorization_id', authorization_id,
                   'network_request_id', network_request_id,
                   'decision', decision, 'outcome', outcome,
                   'overspend_cents', overspend_cents,
                   'review_reason', review_reason)
        FROM advices
        """,
    ),
}


class LogError(Exception):
    """The log can't be read: missing, empty, or not JSONL."""


@dataclass(frozen=True)
class Row:
    request_hash: str
    # What a 2xx response must say, as JSON-ish values (UUIDs as strings).
    expected: dict[str, Any]


@dataclass
class IdAttempts:
    """Every attempt sent for one network ID."""

    path: str
    # (body hash, HTTP status or None, response body).
    answers: list[tuple[str | None, int | None, Any]] = field(
        default_factory=list[tuple[str | None, int | None, Any]]
    )


def read_log(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as e:
        raise LogError(f"can't read {path}: {e}") from e
    records: list[dict[str, Any]] = []
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError as e:
            raise LogError(f"{path}:{number}: not JSON ({e})") from e
    if not records or records[0].get("type") != "run":
        raise LogError(f"{path} doesn't start with a simulator 'run' line")
    return records


def _cents_fields(value: Any, where: str) -> Iterator[str]:
    """Every *_cents field, at any depth, whose value isn't a plain int."""
    if isinstance(value, dict):
        for key, item in value.items():  # pyright: ignore[reportUnknownVariableType]
            if (
                isinstance(key, str)
                and key.endswith("_cents")
                # bool is a subclass of int in Python, so rule it out by name.
                and (not isinstance(item, int) or isinstance(item, bool))
            ):
                yield f"{where}: {key} = {item!r}"
            yield from _cents_fields(item, where)
    elif isinstance(value, list):
        for item in value:  # pyright: ignore[reportUnknownVariableType]
            yield from _cents_fields(item, where)


def _hash(model: type[BaseModel], body: Any) -> str | None:
    """request_hash of the body as the server would parse it; None if invalid."""
    try:
        return request_hash(model.model_validate(body))
    except ValidationError:
        return None


def _load_rows(engine: Engine) -> dict[str, dict[str, Row]]:
    rows: dict[str, dict[str, Row]] = {}
    with snapshot_session(engine) as session:
        for path, (_, _, sql) in OPERATIONS.items():
            rows[path] = {
                key: Row(row_hash, expected)
                for key, row_hash, expected in session.execute(text(sql)).all()
            }
    return rows


def _matches(response: Any, expected: dict[str, Any]) -> bool:
    if not isinstance(response, dict):
        return False
    return all(response.get(k) == v for k, v in expected.items())  # pyright: ignore[reportUnknownMemberType]


def check_run_log(path: Path, engine: Engine, findings: Findings) -> None:
    records = read_log(path)
    attempts = [r for r in records if r.get("type") == "attempt"]
    if records[-1].get("type") != "summary":
        findings.notes.append(
            f"{path} has no summary line: the run was cut short, so the log "
            "may be missing its last attempts"
        )

    findings.ran(
        1,
        "every *_cents field in the run log is an integer",
        (
            message
            for i, a in enumerate(attempts)
            for part in ("request", "response")
            for message in _cents_fields(a.get(part), f"attempt {i + 1} {part}")
        ),
    )
    findings.ran(
        7,
        "no secrets in the run log",
        (
            f"{path}:{number}: {name}"
            for number, line in enumerate(path.read_text().splitlines(), start=1)
            for name, pattern in LEAK_PATTERNS
            if pattern.search(line)
        ),
    )

    by_id: dict[tuple[str, str], IdAttempts] = {}
    for a in attempts:
        op = OPERATIONS.get(a.get("path") or "")
        if op is None or a.get("method") != "POST" or a.get("network_id") is None:
            continue
        model, _, _ = op
        entry = by_id.setdefault((a["path"], a["network_id"]), IdAttempts(a["path"]))
        entry.answers.append(
            (_hash(model, a.get("request")), a.get("status"), a.get("response"))
        )

    rows = _load_rows(engine)
    for path_key, (_, id_field, _) in OPERATIONS.items():
        ids = {nid: e for (p, nid), e in by_id.items() if p == path_key}
        name = f"{id_field}: repeats get the original answer (vs the database)"
        if not ids:
            findings.skipped(4, name, f"no {path_key} requests in the log")
            continue
        findings.ran(4, name, _idempotency_problems(ids, rows[path_key]))

    stand_ins = [r for r in records if r.get("type") == "stand_in"]
    name = "every stand-in decision in the log was recorded as an advice"
    if not stand_ins:
        findings.skipped(4, name, "the simulator never stood in")
    else:
        findings.ran(4, name, _stand_in_problems(stand_ins, _load_advices(engine)))


def _load_advices(engine: Engine) -> dict[str, tuple[str, str, int]]:
    """advice_id -> (network_request_id, decision, amount_cents)."""
    with snapshot_session(engine) as session:
        return {
            advice_id: (network_request_id, decision, amount)
            for advice_id, network_request_id, decision, amount in session.execute(
                text(
                    "SELECT advice_id, network_request_id, decision, amount_cents "
                    "FROM advices"
                )
            ).all()
        }


def _stand_in_problems(
    stand_ins: list[dict[str, Any]], advices: dict[str, tuple[str, str, int]]
) -> Iterator[str]:
    for s in stand_ins:
        advice_id = s.get("advice_id")
        logged = (s.get("network_id"), s.get("decision"), s.get("amount_cents"))
        recorded = advices.get(str(advice_id))
        if recorded is None:
            yield (
                f"{advice_id}: the network {s.get('decision')} "
                f"{s.get('network_id')} but no advice was recorded"
            )
        elif recorded != logged:
            yield f"{advice_id}: logged {logged}, recorded {recorded}"


def _idempotency_problems(
    ids: dict[str, IdAttempts], rows: dict[str, Row]
) -> Iterator[str]:
    for network_id, entry in ids.items():
        row = rows.get(network_id)
        first_ok: Any = None
        for body_hash, status, response in entry.answers:
            ok = status is not None and 200 <= status < 300
            if row is None:
                if ok:
                    yield f"{network_id}: answered {status} but has no row in the database"
                continue
            if body_hash != row.request_hash:
                if ok:
                    yield f"{network_id}: a different body got {status}, not 409"
                continue
            # Same body as the stored row: a repeat.
            if ok:
                if not _matches(response, row.expected):
                    yield f"{network_id}: answer {response} doesn't match the row {row.expected}"
                if first_ok is None:
                    first_ok = response
                elif response != first_ok:
                    yield f"{network_id}: two different 2xx answers to the same request"
            elif status is not None and 400 <= status < 500:
                yield f"{network_id}: committed, but one attempt was answered {status}: {response}"
