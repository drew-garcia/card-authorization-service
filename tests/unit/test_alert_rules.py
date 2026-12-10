"""The SLO rules agree with the code and the docs they depend on.

promtool's own tests (docker/prometheus/rules/tests/, scripts/test_alert_rules.sh)
check what the rules compute. These check what promtool can't see: that the
SLO thresholds are real bucket edges of the histograms in authz/metrics.py
(otherwise the SLI would silently count a neighbouring bucket, or nothing),
and that every alert carries what an on-call person needs, with a runbook
section that exists.
"""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from authz import metrics

ROOT = Path(__file__).resolve().parents[2]
RULES = ROOT / "docker" / "prometheus" / "rules"
SLO_NOTE = ROOT / "design-notes" / "slos.md"

# The two objectives (design-notes/slos.md).
DECISION_THRESHOLD_SECONDS = 0.1
DECISION_BUDGET = 0.01  # 99% under 100 ms
DELIVERY_THRESHOLD_SECONDS = 60
DELIVERY_BUDGET = 0.001  # 99.9% within 60 s


def _rules(name: str) -> list[dict[str, Any]]:
    doc = yaml.safe_load((RULES / name).read_text())
    return [rule for group in doc["groups"] for rule in group["rules"]]


def _alerts() -> list[dict[str, Any]]:
    return [r for r in _rules("alerts.yml") if "alert" in r]


def _le_regexes(metric: str) -> set[str]:
    """Every le=~"..." matcher used on `metric`'s buckets in the recording rules."""
    pattern = re.compile(re.escape(metric) + r'_bucket\{le=~"([^"]+)"\}')
    return {
        m.replace("\\\\", "\\")  # PromQL string escaping: \\. is the regex \.
        for rule in _rules("slo.yml")
        for m in pattern.findall(rule["expr"])
    }


@pytest.mark.parametrize(
    ("metric", "buckets", "threshold"),
    [
        (
            "authz_decision_duration_seconds",
            metrics.DECISION_DURATION_BUCKETS,
            DECISION_THRESHOLD_SECONDS,
        ),
        (
            "authz_webhook_event_lag_seconds",
            metrics.WEBHOOK_EVENT_LAG_BUCKETS,
            DELIVERY_THRESHOLD_SECONDS,
        ),
    ],
)
def test_the_slo_threshold_is_a_bucket_edge_and_the_rules_select_it(
    metric: str, buckets: tuple[float, ...], threshold: float
) -> None:
    assert threshold in buckets
    regexes = _le_regexes(metric)
    assert regexes, f"no rule reads {metric}_bucket"
    for regex in regexes:
        # Matches the threshold however it is written (Prometheus 3 writes
        # le="60", prometheus_client "60.0") and no other bucket.
        assert re.fullmatch(regex, f"{threshold:g}")
        assert re.fullmatch(regex, f"{float(threshold)}")
        others = [b for b in buckets if b != threshold]
        assert not any(re.fullmatch(regex, f"{float(b)}") for b in others)
        assert not any(re.fullmatch(regex, f"{b:g}") for b in others)


@pytest.mark.parametrize(
    ("prefix", "budget"),
    [
        ("DecisionLatencyBudgetBurn", DECISION_BUDGET),
        ("WebhookDeliveryBudgetBurn", DELIVERY_BUDGET),
    ],
)
def test_burn_rate_alerts_use_their_slos_error_budget(
    prefix: str, budget: float
) -> None:
    burns = {a["alert"]: a["expr"] for a in _alerts() if a["alert"].startswith(prefix)}
    assert set(burns) == {f"{prefix}Fast", f"{prefix}Slow"}
    assert f"(14.4 * {budget})" in burns[f"{prefix}Fast"]
    assert f"(6 * {budget})" in burns[f"{prefix}Slow"]


def test_every_recording_rule_an_alert_reads_exists() -> None:
    recorded = {r["record"] for r in _rules("slo.yml")}
    used = {
        name
        for alert in _alerts()
        for name in re.findall(r"authz:[a-z0-9_:]+", alert["expr"])
    }
    assert used
    assert used <= recorded


def test_the_required_alerts_exist() -> None:
    names = {a["alert"] for a in _alerts()}
    assert {
        "DecisionLatencyBudgetBurnFast",
        "WebhookDeliveryBudgetBurnFast",
        "WebhookDeliveryStalled",
        "DeliveryWorkersDown",
        "WebhookDeliveriesDead",
        "HoldExpiryStalled",
        "VelocityChecksSkipped",
    } <= names


def _anchors(markdown: str) -> set[str]:
    """GitHub's heading anchors: lower case, punctuation dropped, spaces to -."""
    return {
        re.sub(r"[^a-z0-9 -]", "", heading.strip().lower()).replace(" ", "-")
        for heading in re.findall(r"^#{1,6} (.+)$", markdown, flags=re.MULTILINE)
    }


def test_every_alert_has_a_severity_annotations_and_a_runbook_that_exists() -> None:
    anchors = _anchors(SLO_NOTE.read_text())
    for alert in _alerts():
        name = alert["alert"]
        assert alert["labels"]["severity"] in {"page", "ticket"}, name
        annotations = alert["annotations"]
        assert annotations["summary"] and annotations["description"], name
        path, _, anchor = annotations["runbook"].partition("#")
        assert path == "design-notes/slos.md", name
        assert anchor in anchors, f"{name}: no heading for #{anchor} in slos.md"
