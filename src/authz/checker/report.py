"""Collects check results and reports them per hard rule."""

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

# CLAUDE.md's hard rules, shortened for the report.
RULES: dict[int, str] = {
    1: "Money is integer cents (BIGINT, never float)",
    2: "Each change commits in one transaction with its outbox event",
    3: "Balances change only by row lock or conditional UPDATE",
    4: "Network IDs are idempotency keys",
    5: "Every ledger transaction sums to zero",
    6: "Applied migrations are never edited",
    7: "No secrets in code",
}

# Messages kept per check. A broken invariant usually breaks it for many rows
# at once; the first few say what's wrong, and the count says how much.
MAX_MESSAGES_PER_CHECK = 20


class Status(StrEnum):
    """StrEnum members are also strings, so they print and serialize as text."""

    PASS = "PASS"
    FAIL = "FAIL"
    SKIP = "SKIP"


@dataclass
class CheckResult:
    rule: int
    name: str
    # Every violation found, counted, but only the first few kept in full.
    violation_count: int = 0
    messages: list[str] = field(default_factory=list[str])
    # Set when the check couldn't run (and so proves nothing).
    skipped: str | None = None

    @property
    def status(self) -> Status:
        if self.skipped is not None:
            return Status.SKIP
        return Status.FAIL if self.violation_count else Status.PASS


@dataclass
class Findings:
    """Every check that ran, was skipped, or failed, in the order they ran."""

    checks: list[CheckResult] = field(default_factory=list[CheckResult])
    # Things worth saying that aren't violations, such as an unfinished log.
    notes: list[str] = field(default_factory=list[str])

    def ran(self, rule: int, name: str, violations: Iterable[str]) -> None:
        """Record a check that ran. An empty `violations` means it passed."""
        result = CheckResult(rule, name)
        for message in violations:
            result.violation_count += 1
            if len(result.messages) < MAX_MESSAGES_PER_CHECK:
                result.messages.append(message)
        self.checks.append(result)

    def skipped(self, rule: int, name: str, reason: str) -> None:
        self.checks.append(CheckResult(rule, name, skipped=reason))

    def rule_status(self, rule: int) -> Status:
        """FAIL if any check failed, PASS if at least one passed, else SKIP.

        A rule with some checks skipped can still PASS; the skipped checks
        are listed under it, so a partial check is never mistaken for a
        full one.
        """
        statuses = {c.status for c in self.checks if c.rule == rule}
        if Status.FAIL in statuses:
            return Status.FAIL
        return Status.PASS if Status.PASS in statuses else Status.SKIP

    @property
    def ok(self) -> bool:
        return all(c.status != Status.FAIL for c in self.checks)

    def render(self) -> str:
        lines: list[str] = []
        for rule, title in RULES.items():
            checks = [c for c in self.checks if c.rule == rule]
            lines.append(f"rule {rule} {self.rule_status(rule):<4}  {title}")
            for c in checks:
                detail = ""
                if c.skipped is not None:
                    detail = f": {c.skipped}"
                elif c.violation_count:
                    detail = f": {c.violation_count} violation(s)"
                lines.append(f"    {c.status:<4}  {c.name}{detail}")
                for m in c.messages:
                    lines.append(f"            {m}")
                hidden = c.violation_count - len(c.messages)
                if hidden > 0:
                    lines.append(f"            ... and {hidden} more")
        for note in self.notes:
            lines.append(f"note: {note}")
        failed = [r for r in RULES if self.rule_status(r) == Status.FAIL]
        if failed:
            lines.append(f"FAILED: rule(s) {', '.join(map(str, failed))}")
        else:
            lines.append("all rules hold")
        return "\n".join(lines)

    def to_json(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "rules": {
                str(rule): {
                    "title": title,
                    "status": self.rule_status(rule),
                    "checks": [
                        {
                            "name": c.name,
                            "status": c.status,
                            "violation_count": c.violation_count,
                            "messages": c.messages,
                            "skipped": c.skipped,
                        }
                        for c in self.checks
                        if c.rule == rule
                    ],
                }
                for rule, title in RULES.items()
            },
            "notes": self.notes,
        }

    def write_json(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_json(), indent=2) + "\n")
