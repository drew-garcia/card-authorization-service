"""The SLO recording rules and alerts in docker/prometheus/rules (design-notes/slos.md).

Two kinds of test:
- promtool, Prometheus's own tool, checks the rules and the config, and runs
  the rule unit tests in docker/prometheus/rules/tests: made-up series in,
  alerts expected out (the delivery workers stopping fires
  WebhookDeliveryStalled, a dead delivery fires the dead alerts, ...).
  promtool comes from PATH if it's installed, else from the Prometheus
  image through Docker.
- Plain Python checks that every alert is labelled and documented, so a
  page always has a runbook to go with it.
"""

import functools
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
PROMETHEUS_DIR = ROOT / "docker" / "prometheus"
RULES_DIR = PROMETHEUS_DIR / "rules"
SLO_NOTE = ROOT / "design-notes" / "slos.md"
COMPOSE_FILE = ROOT / "docker-compose.yml"

SEVERITIES = {"page", "ticket"}
SLOS = {"decision-latency", "webhook-delivery"}
# Where the rules live inside the Prometheus container (prometheus.yml's
# rule_files point here).
CONTAINER_RULES_DIR = "/etc/prometheus/rules"


def _prometheus_image() -> str:
    """The image docker-compose.yml runs, so promtool matches the server."""
    match = re.search(r"image: (prom/prometheus:\S+)", COMPOSE_FILE.read_text())
    assert match, "no prom/prometheus image in docker-compose.yml"
    return match.group(1)


@functools.cache
def _docker_works() -> bool:
    """Asked once per test run: `docker info` takes a moment."""
    if shutil.which("docker") is None:
        return False
    return (
        subprocess.run(
            ["docker", "info"], capture_output=True, timeout=30, check=False
        ).returncode
        == 0
    )


def _promtool(*args: str) -> subprocess.CompletedProcess[str]:
    """Run promtool on the repository's files, at the paths Prometheus sees.

    In Docker the files are mounted read-only at the container's paths,
    exactly as Compose mounts them. A locally installed promtool gets the
    repository paths instead; it can check and test the rule files, but not
    prometheus.yml, whose rule_files name the container's paths (that test
    needs Docker).
    """
    if _docker_works():
        cmd = [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{PROMETHEUS_DIR / 'prometheus.yml'}:/etc/prometheus/prometheus.yml:ro",
            "-v",
            f"{RULES_DIR}:{CONTAINER_RULES_DIR}:ro",
            "--entrypoint",
            "promtool",
            _prometheus_image(),
            *args,
        ]
    elif (local := shutil.which("promtool")) is not None:
        cmd = [
            local,
            *(a.replace(CONTAINER_RULES_DIR, str(RULES_DIR)) for a in args),
        ]
    else:
        message = "neither Docker nor promtool is available to test the alert rules"
        # CI (GitHub sets CI=true) must run these: there, missing tools fail.
        if os.environ.get("CI"):
            pytest.fail(message)
        pytest.skip(message)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)


def _assert_ok(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 0, result.stdout + result.stderr


def _load(name: str) -> dict[str, Any]:
    return yaml.safe_load((RULES_DIR / name).read_text())


def _alerts() -> list[dict[str, Any]]:
    return [
        rule
        for group in _load("alerts.yml")["groups"]
        for rule in group["rules"]
        if "alert" in rule
    ]


def _github_anchor(heading: str) -> str:
    """The anchor GitHub gives a Markdown heading: lower case, punctuation
    dropped, each space a hyphen (so " / " becomes "--")."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


# --- promtool -----------------------------------------------------------------


@pytest.mark.parametrize("name", ["slo.yml", "alerts.yml"])
def test_rule_files_are_valid(name: str) -> None:
    _assert_ok(_promtool("check", "rules", f"{CONTAINER_RULES_DIR}/{name}"))


def test_rule_unit_tests_pass() -> None:
    """docker/prometheus/rules/tests: the alerts fire, and stay quiet, as designed."""
    result = _promtool("test", "rules", f"{CONTAINER_RULES_DIR}/tests/alerts.test.yml")
    _assert_ok(result)
    assert "SUCCESS" in result.stdout


def test_prometheus_config_loads_the_rules() -> None:
    """prometheus.yml points at the mounted rule files, and they parse."""
    if not _docker_works():
        pytest.skip("checking prometheus.yml needs the files at the container's paths")
    result = _promtool("check", "config", "/etc/prometheus/prometheus.yml")
    _assert_ok(result)
    assert "SUCCESS: 10 rules found" in result.stdout + result.stderr


# --- conventions --------------------------------------------------------------


def test_every_alert_has_a_severity_and_known_slo() -> None:
    alerts = _alerts()
    assert len(alerts) == 10
    for alert in alerts:
        labels = alert["labels"]
        assert labels["severity"] in SEVERITIES, alert["alert"]
        assert labels.get("slo", next(iter(SLOS))) in SLOS, alert["alert"]


def test_every_alert_has_a_summary_description_and_runbook_that_exists() -> None:
    anchors = {
        _github_anchor(line.lstrip("#"))
        for line in SLO_NOTE.read_text().splitlines()
        if line.startswith("#")
    }
    for alert in _alerts():
        annotations = alert["annotations"]
        assert annotations["summary"] and annotations["description"], alert["alert"]
        note, _, anchor = annotations["runbook"].partition("#")
        assert note == "design-notes/slos.md", alert["alert"]
        assert anchor in anchors, f"{alert['alert']}: no heading for #{anchor}"


def test_every_alert_is_tested() -> None:
    """Each alert appears in at least one promtool case that expects it to fire."""
    tests = yaml.safe_load((RULES_DIR / "tests" / "alerts.test.yml").read_text())
    fired = {
        case["alertname"]
        for test in tests["tests"]
        for case in test.get("alert_rule_test", [])
        if case["exp_alerts"]
    }
    assert {a["alert"] for a in _alerts()} == fired


def test_the_slos_use_buckets_the_histograms_have() -> None:
    """An SLO threshold must be a bucket boundary, or the count is a guess.
    100 ms and 60 s are buckets of the two histograms (authz/metrics.py)."""
    from authz import metrics

    decision_buckets = metrics.DECISION_DURATION._upper_bounds  # pyright: ignore[reportPrivateUsage]
    lag_buckets = metrics.WEBHOOK_EVENT_LAG._upper_bounds  # pyright: ignore[reportPrivateUsage]
    assert 0.1 in decision_buckets
    assert 60.0 in lag_buckets
    slo = (RULES_DIR / "slo.yml").read_text()
    assert 'authz_decision_duration_seconds_bucket{le="0.1"}' in slo
    assert 'authz_webhook_event_lag_seconds_bucket{le="60.0"}' in slo
