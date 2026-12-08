"""How the invariant checker turns check results into a per-rule verdict."""

from authz.checker.report import (
    MAX_CARDS_LISTED,
    MAX_MESSAGES_PER_CHECK,
    RULES,
    CardOverspend,
    FallbackReport,
    Findings,
    Status,
)


def test_a_rule_fails_if_any_check_fails_and_passes_if_one_ran() -> None:
    findings = Findings()
    findings.ran(1, "a", [])
    findings.ran(2, "b", [])
    findings.ran(2, "c", ["broken"])
    findings.skipped(3, "d", "not built yet")
    findings.ran(4, "e", [])
    findings.skipped(4, "f", "no log")
    assert findings.rule_status(1) == Status.PASS
    assert findings.rule_status(2) == Status.FAIL
    # Nothing ran: SKIP, never a silent PASS.
    assert findings.rule_status(3) == Status.SKIP
    # Partly skipped still passes, but the skip is listed.
    assert findings.rule_status(4) == Status.PASS
    assert not findings.ok
    text = findings.render()
    assert "rule 2 FAIL" in text and "            broken" in text
    assert "SKIP  f: no log" in text
    assert text.endswith("FAILED: rule(s) 2")


def test_long_violation_lists_are_counted_but_truncated() -> None:
    findings = Findings()
    findings.ran(5, "ledger", (f"txn {i}" for i in range(100)))
    [check] = findings.checks
    assert check.violation_count == 100
    assert len(check.messages) == MAX_MESSAGES_PER_CHECK
    assert f"... and {100 - MAX_MESSAGES_PER_CHECK} more" in findings.render()


def test_json_report_covers_every_rule() -> None:
    findings = Findings()
    findings.ran(1, "a", [])
    report = findings.to_json()
    assert report["ok"] is True
    assert set(report["rules"]) == {str(r) for r in RULES}
    assert report["rules"]["1"]["checks"][0] == {
        "name": "a",
        "status": "PASS",
        "violation_count": 0,
        "messages": [],
        "skipped": None,
    }
    assert report["rules"]["7"]["status"] == "SKIP"


def _fallback(cards: int) -> FallbackReport:
    return FallbackReport(
        advices=10,
        overspending_advices=cards,
        overspend_cents=cards * 700,
        cards=[
            CardOverspend(f"card-{i}", 700, -700, [f"adv-{i}"])
            for i in range(min(cards, MAX_CARDS_LISTED))
        ],
        cards_total=cards,
        flagged={"stand_in_overspend": cards, "stand_in_override": 1},
    )


def test_fallback_overspends_get_their_own_section_and_never_fail() -> None:
    findings = Findings()
    findings.ran(3, "bounds", [])
    findings.fallback = _fallback(2)
    assert findings.ok
    text = findings.render()
    assert (
        "fallback (stand-in) overspends: 2 of 10 advice(s), 1400 cents on 2 card(s)"
        in text
    )
    assert "card card-0: overspent 700, available now -700 (adv-0)" in text
    assert "flagged for review: stand_in_override 1, stand_in_overspend 2" in text
    assert text.endswith("all rules hold")
    report = findings.to_json()
    assert report["fallback_overspends"]["cards_total"] == 2
    assert report["fallback_overspends"]["cards"][0]["advice_ids"] == ["adv-0"]


def test_many_overspent_cards_are_counted_but_truncated() -> None:
    findings = Findings()
    findings.fallback = _fallback(MAX_CARDS_LISTED + 3)
    assert "... and 3 more card(s)" in findings.render()


def test_no_fallback_section_until_the_database_is_read() -> None:
    findings = Findings()
    assert "fallback" not in findings.render()
    assert findings.to_json()["fallback_overspends"] is None
