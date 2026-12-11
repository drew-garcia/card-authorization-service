"""Summarise load test steps into the baseline table.

    uv run authz-loadtest-report loadtest-runs/<run>

scripts/load_test.sh writes one directory per step (step-01-r10, ...), each
holding:

- summary.json: k6's end-of-test summary (handleSummary in
  loadtest/authorizations.js), including setup_data with the steady phase's
  wall-clock window.
- stats.csv: `epoch_ms,container,cpu_percent` from `docker stats`, where 100
  means one full core.
- conns.csv: `epoch_ms,client_addr,state,count` from pg_stat_activity.
- containers.csv: `container,service,ip` from `docker ps` and its Compose
  labels, to name the containers in stats.csv and the clients in conns.csv.
- procstat.csv: `epoch_ms,user,nice,system,idle,iowait,irq,softirq,steal`,
  the host's /proc/stat "cpu" line, for whole-box CPU use.

Only samples inside the steady window count, like the thresholds.

The table goes to stdout and to results.md and results.csv in the run
directory. Exit code: 0 if it was written, 2 if the directory holds no steps.
"""

import argparse
import csv
import json
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, fields
from itertools import pairwise
from pathlib import Path
from statistics import fmean, median
from typing import Any

# Services reported on their own; the rest are summed into "other".
SERVICES = ("api", "postgres", "redis", "delivery", "loadtest")


@dataclass(frozen=True)
class Usage:
    """Mean and peak over the steady window's samples."""

    mean: float
    peak: float


@dataclass(frozen=True)
class StepResult:
    """One row of the baseline table."""

    step: str
    target_rate: int
    achieved_rate: float
    requests: int
    p50_ms: float
    p95_ms: float
    p99_ms: float
    # p99 of 200s only: shed 503s are answered in about a millisecond, so in
    # an overloaded step they pull the all-requests percentiles down.
    p99_ok_ms: float
    error_rate: float
    shed_503: int
    timeouts: int
    other_errors: int
    dropped: int
    passed: bool
    failed_thresholds: str
    # CPU in percent of one core (400 = all of a 4-core box).
    cpu_api: Usage | None
    cpu_postgres: Usage | None
    cpu_redis: Usage | None
    cpu_delivery: Usage | None
    cpu_loadtest: Usage | None
    cpu_other: Usage | None
    # Percent of the whole host, 0-100.
    host_cpu: Usage | None
    db_connections: Usage | None
    db_active: Usage | None
    api_connections_peak: int | None

    # A property, not a field: computed from two fields, so it can't
    # disagree with them. dataclasses.fields() skips it; _flat adds it.
    @property
    def api_cpu_ms_per_swipe(self) -> float | None:
        """API CPU time per steady-phase swipe, in milliseconds.

        cpu_api.mean is percent of one core, so mean / 100 core-seconds are
        spent each second, over achieved_rate swipes: mean * 10 / rate ms.
        Much steadier than a p99 over ~1,000 requests, so it shows whether
        a change made each swipe cheaper even when the tail is noisy.
        """
        if self.cpu_api is None or not self.achieved_rate:
            return None
        return round(self.cpu_api.mean * 10 / self.achieved_rate, 1)


@dataclass(frozen=True)
class Containers:
    """Who is who: container name -> Compose service, client IP -> container."""

    services: dict[str, str]
    by_ip: dict[str, str]

    def service_of(self, container: str) -> str:
        """The Compose service a container belongs to, or the name itself."""
        return self.services.get(container, container)


def read_containers(rows: list[list[str]]) -> Containers:
    services: dict[str, str] = {}
    by_ip: dict[str, str] = {}
    for row in rows:
        if len(row) != 3:
            continue
        name, service, ips = row
        services[name] = service
        # A container on several networks lists every address.
        for ip in ips.split():
            by_ip[ip] = name
    return Containers(services, by_ip)


def _metric(summary: dict[str, Any], name: str) -> dict[str, Any]:
    return summary.get("metrics", {}).get(name, {}).get("values", {})


def _count(summary: dict[str, Any], name: str) -> int:
    return int(_metric(summary, name).get("count", 0))


def _steady_count(summary: dict[str, Any], name: str) -> int:
    """A counter over the steady phase only, as the thresholds see it."""
    return _count(summary, f"{name}{{phase:steady}}")


def _window(summary: dict[str, Any]) -> tuple[int, int] | None:
    setup = summary.get("setup_data") or {}
    start, end = setup.get("steadyFromMs"), setup.get("steadyToMs")
    if isinstance(start, int) and isinstance(end, int):
        return start, end
    return None


def failed_thresholds(summary: dict[str, Any]) -> list[str]:
    """Names of metrics with a threshold that didn't hold, sorted."""
    return sorted(
        name
        for name, m in summary.get("metrics", {}).items()
        if any(not t.get("ok", True) for t in (m.get("thresholds") or {}).values())
    )


def _read_csv(path: Path) -> list[list[str]]:
    if not path.exists():
        return []
    with path.open(newline="") as f:
        return [row for row in csv.reader(f) if row]


def _in_window(epoch_ms: int, window: tuple[int, int] | None) -> bool:
    return window is None or window[0] <= epoch_ms <= window[1]


def _usage(values: list[float]) -> Usage | None:
    return Usage(round(fmean(values), 1), round(max(values), 1)) if values else None


def cpu_by_service(
    rows: list[list[str]], who: Containers, window: tuple[int, int] | None
) -> dict[str, Usage | None]:
    """docker stats samples -> mean and peak CPU per service.

    Replicas (two delivery workers) are summed within each sample first, so
    the figure is the service's total. A sample is one `docker stats` call:
    every container in it shares the same epoch_ms.
    """
    # epoch_ms -> service -> summed CPU
    samples: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for row in rows:
        if len(row) != 3:
            continue
        epoch, container, cpu = row
        try:
            at, percent = int(epoch), float(cpu.rstrip("%"))
        except ValueError:
            continue
        if not _in_window(at, window):
            continue
        service = who.service_of(container)
        samples[at][service if service in SERVICES else "other"] += percent
    result: dict[str, Usage | None] = {}
    for service in (*SERVICES, "other"):
        # A service missing from a sample used no CPU worth listing... or
        # wasn't running; only count samples that include it.
        values = [s[service] for s in samples.values() if service in s]
        result[service] = _usage(values)
    return result


def host_cpu(rows: list[list[str]], window: tuple[int, int] | None) -> Usage | None:
    """Busy share of the whole host between consecutive /proc/stat samples."""
    points: list[tuple[int, int, int]] = []  # (epoch_ms, busy, total)
    for row in rows:
        try:
            at, *ticks = (int(v) for v in row)
        except ValueError:
            continue
        if len(ticks) != 8 or not _in_window(at, window):
            continue
        user, nice, system, idle, iowait, irq, softirq, steal = ticks
        total = user + nice + system + idle + iowait + irq + softirq + steal
        points.append((at, total - idle - iowait, total))
    points.sort()
    shares = [
        100 * (b2 - b1) / (t2 - t1)
        for (_, b1, t1), (_, b2, t2) in pairwise(points)
        if t2 > t1
    ]
    return _usage(shares)


def connections(
    rows: list[list[str]], who: Containers, window: tuple[int, int] | None
) -> tuple[Usage | None, Usage | None, int | None]:
    """pg_stat_activity samples -> (total, active, peak held by the api)."""
    total: dict[int, int] = defaultdict(int)
    active: dict[int, int] = defaultdict(int)
    api: dict[int, int] = defaultdict(int)
    for row in rows:
        if len(row) != 4:
            continue
        epoch, addr, state, count = row
        try:
            at, n = int(epoch), int(count)
        except ValueError:
            continue
        if not _in_window(at, window):
            continue
        total[at] += n
        if state == "active":
            active[at] += n
        if who.service_of(who.by_ip.get(addr, "")) == "api":
            api[at] += n
    peak_api = max(api.values()) if api else None
    return (
        _usage([float(v) for v in total.values()]),
        _usage([float(active.get(at, 0)) for at in total]),
        peak_api,
    )


def summarise_step(step_dir: Path) -> StepResult:
    """Read one step's files into a row. Raises ValueError without summary.json."""
    summary_path = step_dir / "summary.json"
    if not summary_path.exists():
        raise ValueError(f"{step_dir}: no summary.json (did k6 finish?)")
    summary: dict[str, Any] = json.loads(summary_path.read_text())
    setup = summary.get("setup_data") or {}
    window = _window(summary)
    latency = _metric(summary, "http_req_duration{phase:steady}")
    ok_latency = _metric(
        summary, "http_req_duration{phase:steady,expected_response:true}"
    )
    requests = _count(summary, "http_reqs{phase:steady}")
    hold_s = setup.get("holdS")
    who = read_containers(_read_csv(step_dir / "containers.csv"))
    cpu = cpu_by_service(_read_csv(step_dir / "stats.csv"), who, window)
    conns, active, api_peak = connections(
        _read_csv(step_dir / "conns.csv"), who, window
    )
    failed = failed_thresholds(summary)
    return StepResult(
        step=step_dir.name,
        target_rate=int(setup.get("rate", 0)),
        achieved_rate=round(requests / hold_s, 1) if hold_s else 0.0,
        requests=requests,
        p50_ms=round(float(latency.get("med", 0.0)), 1),
        p95_ms=round(float(latency.get("p(95)", 0.0)), 1),
        p99_ms=round(float(latency.get("p(99)", 0.0)), 1),
        p99_ok_ms=round(float(ok_latency.get("p(99)", 0.0)), 1),
        error_rate=float(
            _metric(summary, "http_req_failed{phase:steady}").get("rate", 0.0)
        ),
        shed_503=_steady_count(summary, "authz_shed_503"),
        timeouts=_steady_count(summary, "authz_timeouts"),
        other_errors=_steady_count(summary, "authz_conflict_409")
        + _steady_count(summary, "authz_other_errors"),
        dropped=_count(summary, "dropped_iterations"),
        passed=not failed and requests > 0,
        failed_thresholds=" ".join(failed),
        cpu_api=cpu["api"],
        cpu_postgres=cpu["postgres"],
        cpu_redis=cpu["redis"],
        cpu_delivery=cpu["delivery"],
        cpu_loadtest=cpu["loadtest"],
        cpu_other=cpu["other"],
        host_cpu=host_cpu(_read_csv(step_dir / "procstat.csv"), window),
        db_connections=conns,
        db_active=active,
        api_connections_peak=api_peak,
    )


def _fmt_usage(u: Usage | None) -> str:
    return "-" if u is None else f"{u.mean:.0f} / {u.peak:.0f}"


def markdown_table(results: list[StepResult]) -> str:
    """The baseline table: latency and errors first, then where the CPU went."""
    head = (
        "| step | rate (target / achieved) | p50 | p95 | p99 | p99 (200s) | errors | 503 / timeout"
        " / other | dropped | pass | API CPU % | Postgres CPU % | delivery CPU % |"
        " k6 CPU % | host CPU % | DB conns total / active (peak) | API conns (peak) |"
        " API CPU ms / swipe |\n"
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|\n"
    )
    rows = [
        f"| {r.step} | {r.target_rate} / {r.achieved_rate:g} | {r.p50_ms:.1f} ms"
        f" | {r.p95_ms:.1f} ms | {r.p99_ms:.1f} ms | {r.p99_ok_ms:.1f} ms"
        f" | {r.error_rate * 100:.2f}%"
        f" | {r.shed_503} / {r.timeouts} / {r.other_errors} | {r.dropped}"
        f" | {'yes' if r.passed else 'NO'} | {_fmt_usage(r.cpu_api)}"
        f" | {_fmt_usage(r.cpu_postgres)} | {_fmt_usage(r.cpu_delivery)}"
        f" | {_fmt_usage(r.cpu_loadtest)} | {_fmt_usage(r.host_cpu)}"
        f" | {_peak(r.db_connections)} / {_peak(r.db_active)}"
        f" | {'-' if r.api_connections_peak is None else r.api_connections_peak}"
        f" | {_fmt_number(r.api_cpu_ms_per_swipe)} |"
        for r in results
    ]
    note = (
        "\nEvery column covers the steady phase only. Latency is over every"
        " request (a 503 or a 1 s timeout too) except p99 (200s). Errors: 503"
        " shed, timeout (1 s), other (409, 5xx). CPU: mean / peak; 100% = one"
        " core.\n"
    )
    return head + "\n".join(rows) + "\n" + note


def _fmt_number(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}"


@dataclass(frozen=True)
class RateSummary:
    """Every run of one target rate (scripts/load_test.sh --repeat)."""

    rate: int
    runs: int
    passed: int
    p99_ms: list[float]
    median_p99_ms: float
    api_cpu_ms_per_swipe: float | None


def by_rate(results: list[StepResult]) -> list[RateSummary]:
    """Group the steps by target rate, in rate order."""
    groups: dict[int, list[StepResult]] = defaultdict(list)
    for r in results:
        groups[r.target_rate].append(r)
    summaries: list[RateSummary] = []
    for rate in sorted(groups):
        runs = groups[rate]
        cpu = [r.api_cpu_ms_per_swipe for r in runs if r.api_cpu_ms_per_swipe]
        summaries.append(
            RateSummary(
                rate=rate,
                runs=len(runs),
                passed=sum(r.passed for r in runs),
                p99_ms=[r.p99_ms for r in runs],
                median_p99_ms=round(median(r.p99_ms for r in runs), 1),
                api_cpu_ms_per_swipe=round(fmean(cpu), 1) if cpu else None,
            )
        )
    return summaries


def rate_table(summaries: list[RateSummary]) -> str:
    """One row per rate: how often it passed, and its p99 in each run."""
    head = (
        "| rate | passed | p99 per run | median p99 | API CPU ms / swipe (mean) |\n"
        "|---|---|---|---|---|\n"
    )
    rows = [
        f"| {s.rate} | {s.passed} of {s.runs}"
        f" | {', '.join(f'{p:.1f}' for p in s.p99_ms)} ms | {s.median_p99_ms:.1f} ms"
        f" | {_fmt_number(s.api_cpu_ms_per_swipe)} |"
        for s in summaries
    ]
    return head + "\n".join(rows) + "\n"


def _peak(u: Usage | None) -> str:
    return "-" if u is None else f"{u.peak:.0f}"


def _flat(r: StepResult) -> dict[str, object]:
    out: dict[str, object] = {}
    for f in fields(r):
        value = getattr(r, f.name)
        if isinstance(value, Usage):
            out[f"{f.name}_mean"], out[f"{f.name}_peak"] = value.mean, value.peak
        elif value is None and f.name.startswith(("cpu_", "host_", "db_")):
            out[f"{f.name}_mean"] = out[f"{f.name}_peak"] = ""
        else:
            out[f.name] = "" if value is None else value
    cpu_per_swipe = r.api_cpu_ms_per_swipe
    out["api_cpu_ms_per_swipe"] = "" if cpu_per_swipe is None else cpu_per_swipe
    return out


def write_csv(results: list[StepResult], path: Path) -> None:
    rows = [_flat(r) for r in results]
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def highest_passing_rate(results: list[StepResult]) -> int | None:
    """The highest target rate that passed, with every lower rate passing too.

    A pass above a failure is noise near the knee, not capacity: the
    baseline is the last rate before the first failure.
    """
    best = None
    for r in sorted(results, key=lambda r: (r.target_rate, r.step)):
        if not r.passed:
            break
        best = r.target_rate
    return best


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="authz-loadtest-report", description="Summarise a load test run."
    )
    parser.add_argument("run_dir", type=Path, help="a loadtest-runs/<run> directory")
    parser.add_argument("--json", action="store_true", help="print rows as JSON too")
    args = parser.parse_args(argv)

    steps = sorted(p for p in args.run_dir.glob("step-*") if p.is_dir())
    results: list[StepResult] = []
    for step in steps:
        try:
            results.append(summarise_step(step))
        except (ValueError, json.JSONDecodeError) as e:
            print(f"skipping {step.name}: {e}", file=sys.stderr)
    if not results:
        print(f"{args.run_dir}: no finished steps", file=sys.stderr)
        return 2

    table = markdown_table(results) + "\n" + rate_table(by_rate(results))
    best = highest_passing_rate(results)
    verdict = (
        f"Highest rate passing p99 < 100 ms and errors < 0.1%: {best}/s\n"
        if best is not None
        else "No rate passed p99 < 100 ms and errors < 0.1%.\n"
    )
    (args.run_dir / "results.md").write_text(table + "\n" + verdict)
    write_csv(results, args.run_dir / "results.csv")
    print(table)
    print(verdict, end="")
    if args.json:
        print(json.dumps([asdict(r) for r in results], indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
