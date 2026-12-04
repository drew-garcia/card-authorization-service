"""How the invariant checker turns check results into a per-rule verdict."""

from authz.checker.report import MAX_MESSAGES_PER_CHECK, RULES, Findings, Status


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
