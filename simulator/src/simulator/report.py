"""`simulator-report RUN_DIR`: turn one simulate-and-check folder into a results table.

The folder is what scripts/simulate_and_check.sh writes (run.jsonl,
check-1.json, check-2.json, and with a receiver deliveries-1.txt and
deliveries-2.txt, plus simulate.out, expired.txt and timings.txt), and
optionally what scripts/long_run.sh adds around it (config.txt,
prometheus.json, pgstat.json, resources.txt). The tables are generated, not
typed, so numbers quoted in the README can be traced back to a run.

The run log is read once, line by line: a 100,000-swipe run is a few hundred
MB of JSON, so it is never loaded whole. What has to be kept per network ID
(a 16-byte digest of its first 2xx answer, whether it was ever answered) is
small.

This module only reads files. It never imports authz: the checker's and
the delivery check's outputs are read as the JSON and text they print.

Exit codes: 0 when the report was written, 2 when a required input is
missing or unreadable. A failing run still gets a report (exit 0); its
verdict line says FAIL.
"""

import argparse
import hashlib
import json
import math
import re
import sys
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from simulator.checks import CONFLICT_MARKER

SHED_STATUS = 503
# The kinds that carry a network ID the server treats as an idempotency key.
DUPLICATE_KINDS = frozenset(
    {"duplicate_swipe", "duplicate_capture", "duplicate_reversal", "duplicate_advice"}
)
# What a request is, by its path: a resend (after the run) has kind
# "resend" whatever it resends, so the path is what tells them apart.
SWIPE, CAPTURE, REVERSAL = "/authorizations", "/captures", "/reversals"
# Kinds shown in the latency table, in this order (others follow by name).
KIND_ORDER = (
    "swipe",
    "duplicate_swipe",
    "capture",
    "duplicate_capture",
    "reversal",
    "duplicate_reversal",
    "advice",
    "duplicate_advice",
    "card",
    "balance",
    "health",
    "resend",
)
DEFAULT_WINDOW_SECONDS = 600

REQUIRED_FILES = ("run.jsonl", "check-1.json", "check-2.json")


class ReportError(Exception):
    """A required input is missing or can't be read."""


# ---------------------------------------------------------------------------
# Small helpers


def percentile(sorted_values: list[float], pct: float) -> float | None:
    """The pct-th percentile (0-100) of already sorted values.

    Linear interpolation between the two closest ranks: the same "inclusive"
    method the simulator's own summary uses (statistics.quantiles), so the
    p50 and p99 here match the ones it prints.
    """
    if not sorted_values:
        return None
    position = (len(sorted_values) - 1) * pct / 100
    low = math.floor(position)
    high = math.ceil(position)
    value = sorted_values[low] + (sorted_values[high] - sorted_values[low]) * (
        position - low
    )
    return round(value, 1)


def _digest(body: Any) -> bytes:
    """A short fingerprint of a JSON answer: equal bodies, equal digests.

    sort_keys: two dicts with the same items in another order are the same
    answer. 16 bytes of BLAKE2 make an accidental collision impossible in
    practice, at a fraction of the memory of keeping every body.
    """
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.blake2b(canonical.encode(), digest_size=16).digest()


def _n(value: int | None) -> str:
    """12345 -> '12,345'; None -> '-'."""
    return "-" if value is None else f"{value:,}"


def _pct(part: int, whole: int, digits: int = 1) -> str:
    if not whole:
        return "-"
    return f"{100 * part / whole:.{digits}f}%"


def _ms(value: float | None) -> str:
    return "-" if value is None else f"{value:,.1f} ms"


def _dollars(cents: int) -> str:
    # Cents stay integers until this one display step (hard rule 1).
    return f"${cents // 100:,}.{cents % 100:02d}"


def _duration(seconds: float) -> str:
    total = round(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} h {minutes:02d} min {secs:02d} s"
    return f"{minutes} min {secs:02d} s"


def _definite(status: int | None) -> bool:
    """Answered with something that means something: not a 5xx, not nothing."""
    return status is not None and status < 500


# ---------------------------------------------------------------------------
# The run log, streamed


@dataclass
class KindStats:
    attempts: int = 0
    outcomes: Counter[str] = field(default_factory=Counter[str])
    # Latency of definite answers only (a timeout's "latency" is the timeout).
    latencies: list[float] = field(default_factory=list[float])


@dataclass
class Window:
    """One slice of the run (DEFAULT_WINDOW_SECONDS long), by elapsed time."""

    swipe_attempts: int = 0
    swipe_answered: int = 0
    shed: int = 0
    timeouts: int = 0
    swipe_latencies: list[float] = field(default_factory=list[float])
    decisions: Counter[str] = field(default_factory=Counter[str])


@dataclass
class LogStats:
    window_seconds: int = DEFAULT_WINDOW_SECONDS
    run: dict[str, Any] = field(default_factory=dict[str, Any])
    summary: dict[str, Any] | None = None
    lines: int = 0
    attempts: int = 0
    kinds: dict[str, KindStats] = field(default_factory=dict[str, KindStats])
    windows: dict[int, Window] = field(default_factory=dict[int, Window])
    # Idempotency.
    duplicate_attempts: int = 0
    duplicate_answered: int = 0
    duplicate_ids: set[str] = field(default_factory=set[str])
    retry_attempts: int = 0
    retried_ids: set[str] = field(default_factory=set[str])
    # Requests still unanswered after the run, sent again (kind "resend").
    resent_ids: set[str] = field(default_factory=set[str])
    mismatched_ids: set[str] = field(default_factory=set[str])
    conflict_refusals: int = 0
    # Network IDs that got a definite answer, and every swipe's network ID.
    resolved: set[str] = field(default_factory=set[str])
    swipe_ids: set[str] = field(default_factory=set[str])
    # Errors.
    timeouts: int = 0
    shed: int = 0
    server_errors: Counter[str] = field(default_factory=Counter[str])
    transport_errors: Counter[str] = field(default_factory=Counter[str])
    # Money, each network ID counted once (its first 2xx).
    decisions: Counter[str] = field(default_factory=Counter[str])
    approved_cents: int = 0
    captures_accepted: int = 0
    partial_captures: int = 0
    captured_cents: int = 0
    reversals_accepted: int = 0
    reversed_cents: int = 0
    capture_refused: int = 0
    reversal_refused: int = 0
    # authorization id -> (capture network IDs, reversal network IDs), to
    # find the races (both sent for one authorization).
    settlements: dict[str, tuple[set[str], set[str]]] = field(
        default_factory=dict[str, tuple[set[str], set[str]]]
    )
    accepted_ids: set[str] = field(default_factory=set[str])
    first_elapsed_ms: float | None = None
    last_elapsed_ms: float | None = None
    _first_digest: dict[str, bytes] = field(default_factory=dict[str, bytes])

    # -- reading ----------------------------------------------------------

    def add(self, line: dict[str, Any]) -> None:
        self.lines += 1
        kind = line.get("type")
        if kind == "run":
            self.run = line
        elif kind == "summary":
            self.summary = line
        elif kind == "attempt":
            self._attempt(line)
        # Other line types (stand_in) are counted in the summary already.

    def _attempt(self, a: dict[str, Any]) -> None:
        self.attempts += 1
        kind: str = a["kind"]
        status: int | None = a.get("status")
        error: str | None = a.get("error")
        nid: str | None = a.get("network_id")
        latency = float(a.get("latency_ms") or 0.0)
        elapsed = float(a.get("elapsed_ms") or 0.0)
        if self.first_elapsed_ms is None or elapsed < self.first_elapsed_ms:
            self.first_elapsed_ms = elapsed
        if self.last_elapsed_ms is None or elapsed > self.last_elapsed_ms:
            self.last_elapsed_ms = elapsed

        stats = self.kinds.setdefault(kind, KindStats())
        stats.attempts += 1
        stats.outcomes[str(status) if status is not None else (error or "error")] += 1
        if _definite(status):
            stats.latencies.append(latency)

        if status == SHED_STATUS:
            self.shed += 1
        elif status is not None and status >= 500:
            self.server_errors[f"{kind} {status}"] += 1
        if error == "timeout":
            self.timeouts += 1
        elif error:
            self.transport_errors[error] += 1

        window = self.windows.setdefault(
            int(elapsed // 1000 // self.window_seconds), Window()
        )
        if status == SHED_STATUS:
            window.shed += 1
        if error == "timeout":
            window.timeouts += 1
        if kind == "swipe":
            window.swipe_attempts += 1
            if _definite(status):
                window.swipe_answered += 1
                window.swipe_latencies.append(latency)

        if nid is None:
            return  # setup, balance reads, health: no idempotency key
        path = a.get("path")
        if kind == "resend":
            self.resent_ids.add(nid)
        if path == SWIPE:
            self.swipe_ids.add(nid)
        if int(a.get("attempt") or 1) > 1:
            self.retry_attempts += 1
            self.retried_ids.add(nid)
        if kind in DUPLICATE_KINDS:
            self.duplicate_attempts += 1
            self.duplicate_ids.add(nid)
        if not _definite(status):
            return
        self.resolved.add(nid)
        response = a.get("response")
        if status == 409 and CONFLICT_MARKER in str(response):
            # The simulator only resends identical bodies, so this is wrong.
            self.conflict_refusals += 1
        request: dict[str, Any] = a.get("request") or {}
        authorization_id = request.get("authorization_id")
        if path in (CAPTURE, REVERSAL) and authorization_id:
            captures, reversals = self.settlements.setdefault(
                str(authorization_id), (set(), set())
            )
            (captures if path == CAPTURE else reversals).add(nid)
        assert status is not None
        if not 200 <= status < 300:
            if path == CAPTURE and status == 409:
                self.capture_refused += 1
            elif path == REVERSAL and status == 409:
                self.reversal_refused += 1
            return
        if kind in DUPLICATE_KINDS:
            self.duplicate_answered += 1
        self.accepted_ids.add(nid)
        digest = _digest(response)
        first = self._first_digest.get(nid)
        if first is not None:
            if first != digest:
                self.mismatched_ids.add(nid)
            return  # a repeat: its effect was counted on the first 2xx
        self._first_digest[nid] = digest
        body: dict[str, Any] = response if isinstance(response, dict) else {}
        if path == SWIPE:
            reason = body.get("decline_reason") or body.get("decision") or "?"
            self.decisions[str(reason)] += 1
            window.decisions[str(reason)] += 1
            if body.get("decision") == "approved":
                self.approved_cents += int(body.get("amount_cents") or 0)
        elif path == CAPTURE:
            self.captures_accepted += 1
            self.captured_cents += int(body.get("amount_cents") or 0)
            if int(body.get("released_cents") or 0) > 0:
                self.partial_captures += 1
        elif path == REVERSAL:
            self.reversals_accepted += 1
            self.reversed_cents += int(body.get("released_cents") or 0)

    # -- derived ----------------------------------------------------------

    @property
    def swipes_unanswered(self) -> int:
        return len(self.swipe_ids - self.resolved)

    @property
    def retried_then_answered(self) -> int:
        return len(self.retried_ids & self.resolved)

    @property
    def resent_then_answered(self) -> int:
        return len(self.resent_ids & self.resolved)

    def races(self) -> tuple[int, Counter[int]]:
        """(races, how many had 0, 1 or 2 winners).

        A race is an authorization the network sent both a capture and a
        reversal for at the same moment. Exactly one winner is correct; 0 is
        possible only when neither got an answer; 2 is a double settlement.
        """
        winners: Counter[int] = Counter()
        for captures, reversals in self.settlements.values():
            if not captures or not reversals:
                continue
            won = int(bool(captures & self.accepted_ids)) + int(
                bool(reversals & self.accepted_ids)
            )
            winners[won] += 1
        return sum(winners.values()), winners


def read_log(path: Path, window_seconds: int = DEFAULT_WINDOW_SECONDS) -> LogStats:
    stats = LogStats(window_seconds=window_seconds)
    for line in _json_lines(path):
        stats.add(line)
    if not stats.run:
        raise ReportError(f"{path}: no run line; is this a simulator log?")
    return stats


def _json_lines(path: Path) -> Iterator[dict[str, Any]]:
    try:
        with path.open(encoding="utf-8") as f:
            for number, raw in enumerate(f, start=1):
                if not raw.strip():
                    continue
                try:
                    yield json.loads(raw)
                except json.JSONDecodeError as e:
                    raise ReportError(f"{path}:{number}: not JSON ({e})") from e
    except OSError as e:
        raise ReportError(f"{path}: {e}") from e


# ---------------------------------------------------------------------------
# The other inputs


@dataclass(frozen=True)
class Deliveries:
    events: int
    unpublished: int
    delivered: int
    pending: int
    dead: int
    applied: int
    total: int
    bad_signatures: int
    out_of_order: int
    passed: bool
    problems: tuple[str, ...]


_DB_LINE = re.compile(
    r"events (\d+) \(unpublished (\d+)\), endpoints \d+; deliveries: "
    r"delivered (\d+), pending (\d+), dead (\d+)"
)
_RECEIVER_LINE = re.compile(
    r"receiver: applied (\d+|None), total (\d+|None), failures \S+, "
    r"bad signatures (\d+|None), out of order (\d+|None)"
)


def _int(text: str) -> int:
    return 0 if text == "None" else int(text)


def read_deliveries(path: Path) -> Deliveries | None:
    """deliveries-N.txt (python -m authz.simulator.stack wait), if it exists."""
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8")
    db = _DB_LINE.search(text)
    receiver = _RECEIVER_LINE.search(text)
    if db is None or receiver is None:
        raise ReportError(f"{path}: not a delivery check's output")
    problems = tuple(
        line.removeprefix("FAIL ").strip()
        for line in text.splitlines()
        if line.startswith("FAIL ")
    )
    return Deliveries(
        events=int(db[1]),
        unpublished=int(db[2]),
        delivered=int(db[3]),
        pending=int(db[4]),
        dead=int(db[5]),
        applied=_int(receiver[1]),
        total=_int(receiver[2]),
        bad_signatures=_int(receiver[3]),
        out_of_order=_int(receiver[4]),
        passed="PASS every event delivered once" in text and not problems,
        problems=problems,
    )


def read_json(path: Path, *, required: bool) -> dict[str, Any] | None:
    if not path.exists():
        if required:
            raise ReportError(f"{path}: missing")
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ReportError(f"{path}: {e}") from e
    if not isinstance(data, dict):
        raise ReportError(f"{path}: expected a JSON object")
    return data  # pyright: ignore[reportUnknownVariableType]


def read_expired(path: Path) -> int | None:
    if not path.exists():
        return None
    match = re.search(r"expired (\d+) holds", path.read_text(encoding="utf-8"))
    return int(match[1]) if match else None


def read_timings(path: Path) -> list[tuple[str, int]]:
    """timings.txt: one "step seconds" line per step."""
    if not path.exists():
        return []
    steps: list[tuple[str, int]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            steps.append((parts[0], int(parts[1])))
    return steps


def read_text(path: Path) -> str | None:
    return path.read_text(encoding="utf-8").strip() if path.exists() else None


@dataclass
class RunFolder:
    name: str
    log: LogStats
    check1: dict[str, Any]
    check2: dict[str, Any]
    deliveries1: Deliveries | None
    deliveries2: Deliveries | None
    expired: int | None
    timings: list[tuple[str, int]]
    config_txt: str | None
    prometheus: dict[str, Any] | None
    pgstat: dict[str, Any] | None
    resources: str | None


def load(folder: Path, window_seconds: int = DEFAULT_WINDOW_SECONDS) -> RunFolder:
    if not folder.is_dir():
        raise ReportError(f"{folder}: not a folder")
    missing = [name for name in REQUIRED_FILES if not (folder / name).exists()]
    if missing:
        raise ReportError(
            f"{folder}: missing {', '.join(missing)} "
            "(the output of scripts/simulate_and_check.sh)"
        )
    check1 = read_json(folder / "check-1.json", required=True)
    check2 = read_json(folder / "check-2.json", required=True)
    assert check1 is not None and check2 is not None
    return RunFolder(
        name=folder.name,
        log=read_log(folder / "run.jsonl", window_seconds),
        check1=check1,
        check2=check2,
        deliveries1=read_deliveries(folder / "deliveries-1.txt"),
        deliveries2=read_deliveries(folder / "deliveries-2.txt"),
        expired=read_expired(folder / "expired.txt"),
        timings=read_timings(folder / "timings.txt"),
        config_txt=read_text(folder / "config.txt"),
        prometheus=read_json(folder / "prometheus.json", required=False),
        pgstat=read_json(folder / "pgstat.json", required=False),
        resources=read_text(folder / "resources.txt"),
    )


# ---------------------------------------------------------------------------
# Rendering


def _table(header: Iterable[str], rows: Iterable[Iterable[str]]) -> list[str]:
    head = list(header)
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return lines


def _rule_rows(check1: dict[str, Any], check2: dict[str, Any]) -> list[list[str]]:
    def cell(rule: dict[str, Any] | None) -> str:
        if rule is None:
            return "-"
        status = str(rule.get("status", "?"))
        violations = sum(
            int(c.get("violation_count") or 0) for c in rule.get("checks", [])
        )
        checks = len(rule.get("checks", []))
        if status == "PASS":
            return f"PASS ({checks} checks)"
        if status == "FAIL":
            return f"**FAIL** ({violations:,} violations)"
        return status

    rows: list[list[str]] = []
    for section in ("rules", "policies"):
        first: dict[str, Any] = check1.get(section) or {}
        second: dict[str, Any] = check2.get(section) or {}
        for key in sorted(set(first) | set(second), key=lambda k: int(k)):
            rule = first.get(key) or second.get(key) or {}
            label = key if section == "rules" else f"policy {key}"
            rows.append(
                [
                    label,
                    str(rule.get("title", "")),
                    cell(first.get(key)),
                    cell(second.get(key)),
                ]
            )
    return rows


def _checker_ok(check: dict[str, Any]) -> bool:
    return bool(check.get("ok"))


def verdict(run: RunFolder) -> tuple[bool, list[str]]:
    """PASS only if every independent check passed; the reasons if not."""
    s = run.log.summary or {}
    problems: list[str] = []
    if run.log.summary is None:
        problems.append("the run log has no summary line (the simulator didn't finish)")
    if s.get("violations"):
        problems.append(f"the simulator saw {len(s['violations'])} violations")
    if s.get("overloaded"):
        problems.append("the simulator called the run overloaded")
    if not _checker_ok(run.check1):
        problems.append("invariant checker pass 1 failed")
    if not _checker_ok(run.check2):
        problems.append("invariant checker pass 2 failed")
    for n, d in ((1, run.deliveries1), (2, run.deliveries2)):
        if d is not None and not d.passed:
            problems.append(f"delivery check {n} failed: {'; '.join(d.problems)}")
    if run.log.mismatched_ids:
        problems.append(
            f"{len(run.log.mismatched_ids)} network IDs got two different 2xx answers"
        )
    if run.log.conflict_refusals:
        problems.append(
            f"{run.log.conflict_refusals} identical repeats were refused 409"
        )
    _, winners = run.log.races()
    if winners[2]:
        problems.append(f"{winners[2]} capture/reversal races had two winners")
    return not problems, problems


def render(run: RunFolder) -> str:
    log = run.log
    s = log.summary or {}
    cfg: dict[str, Any] = log.run.get("config") or {}
    ok, problems = verdict(run)
    out: list[str] = [f"# Results: {run.name}", ""]
    out.append(
        f"**Verdict: {'PASS' if ok else 'FAIL'}.** "
        + (
            "The simulator saw no wrong answer, both invariant checker passes held "
            "every rule, and every webhook was delivered once."
            if ok
            else "; ".join(problems) + "."
        )
    )
    out.append("")

    # -- the run ----------------------------------------------------------
    swipes = int(s.get("swipes") or len(log.swipe_ids))
    span_ms = (log.last_elapsed_ms or 0) - (log.first_elapsed_ms or 0)
    answer_rate = s.get("swipe_answer_rate")
    out += ["## The run", ""]
    rows = [
        ["Run id, seed", f"`{log.run.get('run_id')}`, {log.run.get('seed')}"],
        ["Started", str(log.run.get("started_at", "-"))],
        [
            "Swipes",
            (
                f"**{swipes:,}** at {s.get('achieved_rate', '-')}/s "
                f"(target {s.get('target_rate', cfg.get('rate', '-'))}/s, "
                f"{_duration(float(cfg.get('seconds') or 0))} of swipes)"
            ),
        ],
        [
            "Requests",
            (
                f"{log.attempts:,} in {_duration(span_ms / 1000)} "
                "(swipes, duplicates, retries, captures, reversals, setup, balance reads)"
            ),
        ],
        [
            "Cards",
            (
                f"{_n(s.get('cards') or cfg.get('cards'))}, balances "
                f"{_dollars(int(cfg.get('balance_min_cents') or 0))}–"
                f"{_dollars(int(cfg.get('balance_max_cents') or 0))}"
            ),
        ],
        [
            (
                "Swipe attempts answered (2xx or 4xx within the "
                f"{s.get('timeout', cfg.get('timeout', 1))} s timeout; not shed)"
            ),
            "-" if answer_rate is None else f"{100 * float(answer_rate):.2f}%",
        ],
        [
            "Requests unanswered at the end of the run, resent with the same ID",
            f"{len(log.resent_ids):,}, of which {log.resent_then_answered:,} answered",
        ],
        ["Swipes never answered, even resent", _n(log.swipes_unanswered)],
        [
            "Card balances checked by the simulator",
            (
                f"{_n(s.get('cards_checked'))} of {_n(s.get('cards'))} "
                f"({_n(s.get('cards_uncertain'))} skipped: a request went unanswered)"
            ),
        ],
    ]
    out += _table(["", ""], rows) + [""]

    # -- decisions --------------------------------------------------------
    decided = sum(log.decisions.values())
    out += ["## Decisions", ""]
    order = ["approved"] + sorted(k for k in log.decisions if k != "approved")
    out += _table(
        ["decision", "swipes", "share"],
        [
            [f"`{k}`", _n(log.decisions[k]), _pct(log.decisions[k], decided)]
            for k in order
        ]
        + [["**decided**", f"**{decided:,}**", _pct(decided, swipes) + " of swipes"]],
    )
    out += [""]

    # -- money paths ------------------------------------------------------
    race_count, winners = log.races()
    out += ["## Money paths", ""]
    out += _table(
        ["", "count", "amount"],
        [
            [
                "Approved (holds placed)",
                _n(log.decisions["approved"]),
                _dollars(log.approved_cents),
            ],
            [
                "Captures accepted (partial)",
                f"{log.captures_accepted:,} ({log.partial_captures:,} partial)",
                _dollars(log.captured_cents),
            ],
            [
                "Reversals accepted",
                _n(log.reversals_accepted),
                _dollars(log.reversed_cents) + " released",
            ],
            [
                "Capture/reversal races (sent at the same moment)",
                (
                    f"{race_count:,}: one winner {winners[1]:,}, "
                    f"two winners **{winners[2]:,}**, none {winners[0]:,}"
                ),
                "",
            ],
            ["Holds expired after the run", _n(run.expired), ""],
        ],
    )
    out += [""]

    # -- idempotency and retries -----------------------------------------
    out += ["## Idempotency and retries", ""]
    out += _table(
        ["", "count"],
        [
            [
                "Duplicates sent (same network ID, same body)",
                (
                    f"{log.duplicate_attempts:,} requests for {len(log.duplicate_ids):,} IDs; "
                    f"{log.duplicate_answered:,} answered 2xx"
                ),
            ],
            [
                "Network IDs whose 2xx answers differed",
                f"**{len(log.mismatched_ids):,}**",
            ],
            [
                "Identical repeats refused as a different body (409)",
                f"**{log.conflict_refusals:,}**",
            ],
            [
                "Retries (timeout, dropped connection or 5xx, same ID)",
                (
                    f"{log.retry_attempts:,} attempts for {len(log.retried_ids):,} IDs; "
                    f"{log.retried_then_answered:,} of those IDs answered in the end"
                ),
            ],
            ["Client timeouts", _n(log.timeouts)],
            ["Shed by load shedding (503, retried)", _n(log.shed)],
            [
                "Server errors (5xx other than 503)",
                "**0**"
                if not log.server_errors
                else ", ".join(f"{k} ×{v}" for k, v in log.server_errors.most_common()),
            ],
            [
                "Connection errors",
                "0"
                if not log.transport_errors
                else ", ".join(
                    f"{k} ×{v}" for k, v in log.transport_errors.most_common()
                ),
            ],
        ],
    )
    out += [""]

    # -- latency ----------------------------------------------------------
    out += [
        "## Latency, as the network saw it",
        "",
        (
            "Client side (simulator), answered requests only (2xx and 4xx), "
            "including the time a request waited for a connection."
        ),
        "",
    ]
    kinds = [k for k in KIND_ORDER if k in log.kinds] + sorted(
        k for k in log.kinds if k not in KIND_ORDER
    )
    lat_rows: list[list[str]] = []
    for k in kinds:
        values = sorted(log.kinds[k].latencies)
        lat_rows.append(
            [
                k,
                _n(log.kinds[k].attempts),
                _n(len(values)),
                _ms(percentile(values, 50)),
                _ms(percentile(values, 95)),
                _ms(percentile(values, 99)),
                _ms(percentile(values, 99.9)),
                _ms(values[-1] if values else None),
            ]
        )
    out += _table(
        ["kind", "attempts", "answered", "p50", "p95", "p99", "p99.9", "max"], lat_rows
    )
    out += [""]

    # -- over time --------------------------------------------------------
    minutes = log.window_seconds // 60
    out += [
        f"## Over time ({minutes}-minute windows)",
        "",
        (
            "By when each answer arrived, from the simulator's start. A slowdown "
            "as the tables grow would show here."
        ),
        "",
    ]
    time_rows: list[list[str]] = []
    for index in sorted(log.windows):
        w = log.windows[index]
        values = sorted(w.swipe_latencies)
        decided_w = sum(w.decisions.values())
        time_rows.append(
            [
                f"{index * minutes}–{(index + 1) * minutes} min",
                _n(w.swipe_attempts),
                _pct(w.swipe_answered, w.swipe_attempts, 2),
                _pct(w.decisions["approved"], decided_w),
                _pct(w.decisions["insufficient_funds"], decided_w),
                _ms(percentile(values, 50)),
                _ms(percentile(values, 99)),
                _n(w.timeouts),
                _n(w.shed),
            ]
        )
    out += _table(
        [
            "window",
            "swipe attempts",
            "answered in time",
            "approved",
            "insufficient funds",
            "swipe p50",
            "swipe p99",
            "timeouts",
            "shed",
        ],
        time_rows,
    )
    out += [""]

    # -- webhooks ---------------------------------------------------------
    if run.deliveries1 or run.deliveries2:
        out += ["## Webhooks", ""]
        hook_rows: list[list[str]] = []
        for label, d in (
            ("after the run", run.deliveries1),
            ("after expiry", run.deliveries2),
        ):
            if d is None:
                continue
            hook_rows.append(
                [
                    label,
                    _n(d.events),
                    _n(d.delivered),
                    _n(d.pending),
                    _n(d.dead),
                    _n(d.applied),
                    _n(d.total - d.applied),
                    _n(d.bad_signatures),
                    _n(d.out_of_order),
                    "PASS" if d.passed else "**FAIL**",
                ]
            )
        out += _table(
            [
                "checked",
                "events",
                "delivered",
                "pending",
                "dead",
                "applied by receiver",
                "redelivered (deduplicated)",
                "bad signatures",
                "out of order",
                "result",
            ],
            hook_rows,
        )
        out += [""]

    # -- invariant checker ------------------------------------------------
    out += [
        "## Invariant checker",
        "",
        "Pass 1 right after the run; pass 2 after every pending hold was expired.",
        "",
    ]
    out += _table(
        ["rule", "title", "after the run", "after expiry"],
        _rule_rows(run.check1, run.check2),
    )
    overspend: dict[str, Any] = run.check2.get("fallback_overspends") or {}
    if overspend.get("advices"):
        out += [
            "",
            (
                f"Fallback overspends (stand-in): {overspend.get('overspending_advices')} "
                f"advices over {overspend.get('cards_total')} cards, "
                f"{_dollars(int(overspend.get('overspend_cents') or 0))}."
            ),
        ]
    out += [""]

    # -- server side ------------------------------------------------------
    if run.prometheus:
        out += ["## Server side (Prometheus, over the run)", ""]
        out += _table(
            ["", "value"],
            [[str(k), str(v)] for k, v in run.prometheus.items()],
        )
        out += [""]
    if run.pgstat:
        out += ["## Postgres", ""]
        out += _table(["", "value"], [[str(k), str(v)] for k, v in run.pgstat.items()])
        out += [""]

    # -- how long each step took -----------------------------------------
    if run.timings or run.resources:
        out += ["## Steps", ""]
        out += _table(
            ["step", "wall clock"], [[n, _duration(t)] for n, t in run.timings]
        )
        if run.resources:
            out += [
                "",
                "CPU and memory by container, sampled during the simulation:",
                "",
                "```",
                run.resources,
                "```",
            ]
        out += [""]

    warnings: list[str] = list(s.get("warnings") or [])
    if warnings:
        out += ["## Simulator warnings", ""]
        out += [f"- {w}" for w in warnings[:20]]
        out += [""]

    if run.config_txt:
        out += ["## Configuration", "", "```", run.config_txt, "```", ""]
    return "\n".join(out)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="simulator-report",
        description="Write a markdown results table for one simulate-and-check folder.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("folder", type=Path, help="e.g. simulator-runs/compose")
    p.add_argument("--out", type=Path, default=None, help="default: FOLDER/results.md")
    p.add_argument(
        "--window-seconds",
        type=int,
        default=DEFAULT_WINDOW_SECONDS,
        help="length of each row of the over-time table",
    )
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if args.window_seconds < 60:
        print("simulator-report: --window-seconds must be at least 60", file=sys.stderr)
        sys.exit(2)
    try:
        run = load(args.folder, args.window_seconds)
    except ReportError as e:
        print(f"simulator-report: {e}", file=sys.stderr)
        sys.exit(2)
    out: Path = args.out or args.folder / "results.md"
    out.write_text(render(run) + "\n", encoding="utf-8")
    ok, _ = verdict(run)
    print(f"{'PASS' if ok else 'FAIL'}: {out}")


if __name__ == "__main__":
    main()
