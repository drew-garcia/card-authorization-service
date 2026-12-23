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

# Policies the checker also holds the data to: not hard rules, but they fail
# the check the same way. Numbered after the rules so CheckResult.rule stays
# one int; reported in their own section, by name.
VELOCITY_POLICY = 101
POLICIES: dict[int, str] = {
    VELOCITY_POLICY: (
        "Velocity limits hold on checked swipes, counting all approvals "
        "(including stand-ins and fail-open approvals)"
    ),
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


# Cards listed in full in the fallback section; the totals cover all of them.
MAX_CARDS_LISTED = 20


@dataclass(frozen=True)
class CardOverspend:
    card_id: str
    overspend_cents: int
    available_cents: int
    advice_ids: list[str]


@dataclass
class FallbackReport:
    """Stand-in (fallback) advices: money the network spent that we didn't have.

    Not a rule. The network's stand-in decision is binding, so an overspend
    is expected under issuer timeouts; it is reported, separately, so a
    human can review it, and never fails the check. Rule 3 still bounds
    every negative balance by these overspends.
    """

    advices: int = 0
    overspending_advices: int = 0
    overspend_cents: int = 0
    # Worst first, at most MAX_CARDS_LISTED of them.
    cards: list[CardOverspend] = field(default_factory=list[CardOverspend])
    cards_total: int = 0
    # Every advice flagged for review, by reason (overspends included).
    flagged: dict[str, int] = field(default_factory=dict[str, int])

    def render(self) -> list[str]:
        header = (
            f"fallback (stand-in) overspends: {self.overspending_advices} of "
            f"{self.advices} advice(s), {self.overspend_cents} cents on "
            f"{self.cards_total} card(s)  [reported, not a rule]"
        )
        lines = [header]
        for c in self.cards:
            ids = ", ".join(c.advice_ids)
            lines.append(
                f"    card {c.card_id}: overspent {c.overspend_cents}, "
                f"available now {c.available_cents} ({ids})"
            )
        hidden = self.cards_total - len(self.cards)
        if hidden > 0:
            lines.append(f"    ... and {hidden} more card(s)")
        if self.flagged:
            reasons = ", ".join(f"{r} {n}" for r, n in sorted(self.flagged.items()))
            lines.append(f"    flagged for review: {reasons}")
        return lines

    def to_json(self) -> dict[str, Any]:
        return {
            "advices": self.advices,
            "overspending_advices": self.overspending_advices,
            "overspend_cents": self.overspend_cents,
            "cards_total": self.cards_total,
            "cards": [
                {
                    "card_id": c.card_id,
                    "overspend_cents": c.overspend_cents,
                    "available_cents": c.available_cents,
                    "advice_ids": c.advice_ids,
                }
                for c in self.cards
            ],
            "flagged": self.flagged,
        }


@dataclass
class Findings:
    """Every check that ran, was skipped, or failed, in the order they ran."""

    checks: list[CheckResult] = field(default_factory=list[CheckResult])
    # Things worth saying that aren't violations, such as an unfinished log.
    notes: list[str] = field(default_factory=list[str])
    # Stand-in advices, reported on their own. None until the database is read.
    fallback: FallbackReport | None = None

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
            lines.append(f"rule {rule} {self.rule_status(rule):<4}  {title}")
            lines.extend(self._render_checks(rule))
        for policy, title in POLICIES.items():
            if any(c.rule == policy for c in self.checks):
                lines.append(f"policy {self.rule_status(policy):<4}  {title}")
                lines.extend(self._render_checks(policy))
        if self.fallback is not None:
            lines.extend(self.fallback.render())
        for note in self.notes:
            lines.append(f"note: {note}")
        failed = [r for r in RULES if self.rule_status(r) == Status.FAIL]
        failed_policies = [p for p in POLICIES if self.rule_status(p) == Status.FAIL]
        if failed:
            lines.append(f"FAILED: rule(s) {', '.join(map(str, failed))}")
        if failed_policies:
            names = "; ".join(POLICIES[p] for p in failed_policies)
            lines.append(f"FAILED: policy: {names}")
        if not failed and not failed_policies:
            lines.append("all rules hold")
        return "\n".join(lines)

    def _render_checks(self, rule: int) -> list[str]:
        lines: list[str] = []
        for c in self.checks:
            if c.rule != rule:
                continue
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
        return lines

    def to_json(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "rules": {
                str(rule): self._section_json(rule, title)
                for rule, title in RULES.items()
            },
            "policies": {
                str(policy): self._section_json(policy, title)
                for policy, title in POLICIES.items()
            },
            "fallback_overspends": (
                None if self.fallback is None else self.fallback.to_json()
            ),
            "notes": self.notes,
        }

    def _section_json(self, rule: int, title: str) -> dict[str, Any]:
        return {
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

    def write_json(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_json(), indent=2) + "\n")
