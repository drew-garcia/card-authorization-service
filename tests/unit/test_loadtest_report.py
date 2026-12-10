"""The load test report: k6 summary and samples -> one row of the baseline table."""

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from authz.loadtest.report import (
    Containers,
    StepResult,
    Usage,
    by_rate,
    connections,
    cpu_by_service,
    failed_thresholds,
    highest_passing_rate,
    host_cpu,
    main,
    rate_table,
    read_containers,
    summarise_step,
)

WINDOW = (1_000, 2_000)


def k6_summary(
    *,
    rate: int = 20,
    p99: float = 80.0,
    error_rate: float = 0.0,
    failed: tuple[str, ...] = (),
    steady_requests: int = 1_200,
) -> dict[str, Any]:
    """The parts of a k6 handleSummary JSON the report reads."""

    def threshold(name: str) -> dict[str, Any]:
        return {"thresholds": {"x": {"ok": name not in failed}}}

    return {
        "setup_data": {
            "rate": rate,
            "holdS": 60,
            "steadyFromMs": WINDOW[0],
            "steadyToMs": WINDOW[1],
        },
        "metrics": {
            "http_req_duration{phase:steady}": {
                **threshold("http_req_duration{phase:steady}"),
                "values": {"med": 30.0, "p(95)": 60.0, "p(99)": p99},
            },
            "http_req_duration{phase:steady,expected_response:true}": {
                "values": {"med": 31.0, "p(95)": 61.0, "p(99)": p99 + 1}
            },
            "http_req_failed{phase:steady}": {
                **threshold("http_req_failed{phase:steady}"),
                "values": {"rate": error_rate},
            },
            "http_reqs{phase:steady}": {"values": {"count": steady_requests}},
            # Whole-run counters include the ramp; only steady ones count.
            "authz_shed_503": {"values": {"count": 99}},
            "authz_shed_503{phase:steady}": {"values": {"count": 3}},
            "authz_timeouts{phase:steady}": {"values": {"count": 1}},
            "authz_conflict_409{phase:steady}": {"values": {"count": 0}},
            "authz_other_errors{phase:steady}": {"values": {"count": 2}},
            "dropped_iterations": {
                **threshold("dropped_iterations"),
                "values": {"count": 0},
            },
        },
    }


WHO = Containers(
    services={
        "proj-api-1": "api",
        "proj-delivery-1": "delivery",
        "proj-delivery-2": "delivery",
        "proj-loadtest-run-abc": "loadtest",
        "proj-jaeger-1": "jaeger",
    },
    by_ip={"172.18.0.5": "proj-api-1", "172.18.0.6": "proj-delivery-1"},
)


def test_read_containers_maps_names_and_every_address() -> None:
    who = read_containers([["proj-api-1", "api", "172.18.0.5 10.0.0.2 "], ["bad-row"]])
    assert who.service_of("proj-api-1") == "api"
    assert who.by_ip == {"172.18.0.5": "proj-api-1", "10.0.0.2": "proj-api-1"}
    # Unknown containers keep their own name.
    assert who.service_of("stranger") == "stranger"


def test_cpu_sums_replicas_and_ignores_samples_outside_the_window() -> None:
    rows = [
        ["1000", "proj-api-1", "100.0%"],
        ["1000", "proj-delivery-1", "20%"],
        ["1000", "proj-delivery-2", "30%"],
        ["1000", "proj-jaeger-1", "5%"],
        ["1500", "proj-api-1", "200%"],
        ["1500", "proj-delivery-1", "10%"],
        ["1500", "proj-delivery-2", "10%"],
        # Before the steady phase (the ramp): left out.
        ["500", "proj-api-1", "390%"],
        # Malformed lines are skipped, not fatal.
        ["1500", "proj-api-1", "n/a"],
        ["garbage"],
    ]
    cpu = cpu_by_service(rows, WHO, WINDOW)
    assert cpu["api"] == Usage(mean=150.0, peak=200.0)
    assert cpu["delivery"] == Usage(mean=35.0, peak=50.0)
    assert cpu["other"] == Usage(mean=5.0, peak=5.0)
    assert cpu["postgres"] is None


def test_host_cpu_is_the_busy_share_between_samples() -> None:
    # user nice system idle iowait irq softirq steal
    rows = [
        ["1000", "100", "0", "0", "100", "0", "0", "0", "0"],
        # +300 busy, +100 idle: 75%
        ["1500", "300", "0", "100", "200", "0", "0", "0", "0"],
        # +100 busy, +100 iowait (not busy): 50%
        ["2000", "350", "0", "150", "200", "100", "0", "0", "0"],
    ]
    assert host_cpu(rows, WINDOW) == Usage(mean=62.5, peak=75.0)


def test_host_cpu_needs_two_samples() -> None:
    assert host_cpu([["1000", "1", "0", "0", "1", "0", "0", "0", "0"]], WINDOW) is None


def test_connections_total_active_and_api_peak() -> None:
    rows = [
        ["1000", "172.18.0.5", "idle", "8"],
        ["1000", "172.18.0.5", "active", "2"],
        ["1000", "172.18.0.6", "idle", "5"],
        ["2000", "172.18.0.5", "idle", "12"],
        ["2000", "local", "active", "1"],
        ["9999", "172.18.0.5", "idle", "99"],  # outside the window
    ]
    total, active, api_peak = connections(rows, WHO, WINDOW)
    assert total == Usage(mean=14.0, peak=15.0)
    assert active == Usage(mean=1.5, peak=2.0)
    assert api_peak == 12


def test_connections_without_samples() -> None:
    assert connections([], WHO, WINDOW) == (None, None, None)


def test_failed_thresholds_lists_only_breaches() -> None:
    summary = k6_summary(failed=("http_req_duration{phase:steady}",))
    assert failed_thresholds(summary) == ["http_req_duration{phase:steady}"]
    assert failed_thresholds(k6_summary()) == []


def write_step(
    root: Path, name: str, summary: dict[str, Any] | None, **files: str
) -> Path:
    step = root / name
    step.mkdir(parents=True)
    if summary is not None:
        (step / "summary.json").write_text(json.dumps(summary))
    for file, text in files.items():
        (step / f"{file}.csv").write_text(text)
    return step


def test_summarise_step_reads_steady_figures(tmp_path: Path) -> None:
    step = write_step(
        tmp_path,
        "step-01-r20",
        k6_summary(),
        stats="1500,proj-api-1,120%\n",
        containers="proj-api-1,api,172.18.0.5\n",
        conns="1500,172.18.0.5,idle,9\n",
    )
    row = summarise_step(step)
    assert row.target_rate == 20
    assert row.achieved_rate == 20.0  # 1,200 requests over a 60 s hold
    assert (row.p50_ms, row.p95_ms, row.p99_ms, row.p99_ok_ms) == (30, 60, 80, 81)
    # Steady counters, not the whole run's 99.
    assert (row.shed_503, row.timeouts, row.other_errors) == (3, 1, 2)
    assert row.passed
    assert row.cpu_api == Usage(120.0, 120.0)
    assert row.api_connections_peak == 9
    assert row.host_cpu is None  # no procstat.csv


def test_a_breached_threshold_fails_the_step(tmp_path: Path) -> None:
    step = write_step(
        tmp_path,
        "step-01-r40",
        k6_summary(rate=40, p99=250.0, failed=("http_req_duration{phase:steady}",)),
    )
    row = summarise_step(step)
    assert not row.passed
    assert row.failed_thresholds == "http_req_duration{phase:steady}"


def test_a_step_with_no_steady_requests_never_passes(tmp_path: Path) -> None:
    step = write_step(tmp_path, "step-01-r5", k6_summary(steady_requests=0))
    assert not summarise_step(step).passed


def test_a_step_without_a_summary_is_an_error(tmp_path: Path) -> None:
    step = write_step(tmp_path, "step-01-r5", None)
    with pytest.raises(ValueError, match="no summary.json"):
        summarise_step(step)


def row(rate: int, passed: bool, step: str = "") -> StepResult:
    return StepResult(
        step=step or f"r{rate}",
        target_rate=rate,
        achieved_rate=rate,
        requests=rate * 60,
        p50_ms=0,
        p95_ms=0,
        p99_ms=0,
        p99_ok_ms=0,
        error_rate=0,
        shed_503=0,
        timeouts=0,
        other_errors=0,
        dropped=0,
        passed=passed,
        failed_thresholds="",
        cpu_api=None,
        cpu_postgres=None,
        cpu_redis=None,
        cpu_delivery=None,
        cpu_loadtest=None,
        cpu_other=None,
        host_cpu=None,
        db_connections=None,
        db_active=None,
        api_connections_peak=None,
    )


def test_highest_passing_rate_stops_at_the_first_failure() -> None:
    # 25 passing after 20 failed is noise near the knee, not capacity.
    results = [row(10, True), row(15, True), row(20, False), row(25, True)]
    assert highest_passing_rate(results) == 15


def test_highest_passing_rate_none_when_the_first_step_fails() -> None:
    assert highest_passing_rate([row(10, False), row(15, True)]) is None


def test_main_writes_the_table_and_csv(tmp_path: Path) -> None:
    write_step(tmp_path, "step-01-r10", k6_summary(rate=10))
    write_step(
        tmp_path,
        "step-02-r20",
        k6_summary(rate=20, failed=("http_req_failed{phase:steady}",)),
    )
    write_step(tmp_path, "step-03-r30", None)  # k6 crashed: skipped
    assert main([str(tmp_path)]) == 0
    table = (tmp_path / "results.md").read_text()
    assert "| step-01-r10 | 10 / 20 |" in table
    assert "| NO |" in table
    assert "Highest rate passing p99 < 100 ms and errors < 0.1%: 10/s" in table
    header, *lines = (tmp_path / "results.csv").read_text().splitlines()
    assert "cpu_api_mean" in header
    assert len(lines) == 2


def test_main_with_no_finished_steps_exits_2(tmp_path: Path) -> None:
    write_step(tmp_path, "step-01-r10", None)
    assert main([str(tmp_path)]) == 2


def test_read_containers_accepts_repeated_rows() -> None:
    # The driver appends a snapshot every sample, so rows repeat.
    row_ = ["proj-loadtest-run-abc", "loadtest", "172.18.0.9 "]
    who = read_containers([row_, row_, ["proj-api-1", "api", ""]])
    assert who.service_of("proj-loadtest-run-abc") == "loadtest"
    assert who.by_ip == {"172.18.0.9": "proj-loadtest-run-abc"}


def test_cpu_per_swipe_is_api_core_time_over_the_rate(tmp_path: Path) -> None:
    # 120% of a core at 20 swipes/s: 1.2 core-seconds / 20 = 60 ms each.
    step = write_step(
        tmp_path,
        "step-01-r20",
        k6_summary(),
        stats="1500,proj-api-1,120%\n",
        containers="proj-api-1,api,172.18.0.5\n",
    )
    assert summarise_step(step).api_cpu_ms_per_swipe == 60.0


def test_cpu_per_swipe_unknown_without_samples_or_requests() -> None:
    assert row(20, True).api_cpu_ms_per_swipe is None  # no CPU samples
    stalled = replace(row(20, True), cpu_api=Usage(50, 50), achieved_rate=0)
    assert stalled.api_cpu_ms_per_swipe is None  # no divide by zero


def test_by_rate_groups_repeats_and_counts_passes() -> None:
    results = [
        replace(row(15, True, "s1"), p99_ms=70.0, cpu_api=Usage(30, 40)),
        replace(row(15, False, "s2"), p99_ms=110.0, cpu_api=Usage(33, 40)),
        replace(row(15, True, "s3"), p99_ms=80.0),  # no CPU samples: left out
        replace(row(10, True, "s4"), p99_ms=60.0),
    ]
    ten, fifteen = by_rate(results)
    assert (ten.rate, ten.runs, ten.passed) == (10, 1, 1)
    assert ten.api_cpu_ms_per_swipe is None
    assert (fifteen.runs, fifteen.passed) == (3, 2)
    assert fifteen.p99_ms == [70.0, 110.0, 80.0]
    assert fifteen.median_p99_ms == 80.0
    # 20 and 22 ms per swipe (30% and 33% of a core at 15/s), averaged.
    assert fifteen.api_cpu_ms_per_swipe == 21.0
    assert "| 15 | 2 of 3 | 70.0, 110.0, 80.0 ms | 80.0 ms | 21.0 |" in rate_table(
        [fifteen]
    )
