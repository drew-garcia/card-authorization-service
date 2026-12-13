#!/usr/bin/env bash
# One long simulate-and-check run against the Docker Compose stack, with
# everything needed to quote it afterwards: the box and the code it ran on,
# CPU and memory per container, Postgres counters, server-side metrics from
# Prometheus, and a results table (simulator-report).
#
#   scripts/long_run.sh --name r100k --rate 25 --seconds 4080 --cards 3500
#
# Output: simulator-runs/long/<name>/ (gitignored). It holds what
# simulate_and_check.sh writes (run.jsonl, check-*.json, deliveries-*.txt,
# simulate.out, expired.txt, timings.txt) plus:
#   config.txt       date, commit, host, image versions, the api's settings
#   run.out          everything the compose run printed
#   stats.csv        docker stats every --interval seconds (CPU, memory)
#   conns.csv        Postgres connections by state, same interval
#   resources.txt    per container: mean and peak CPU, peak memory
#   pgstat.json      deadlocks, rollbacks and commits during the run, final
#                    row counts and database size
#   prometheus.json  decisions, latency, SLO attainment and shedding over the
#                    run, as the API's own metrics saw them
#   results.md       the tables (uv run simulator-report <folder>)
#
# Sizing (design-notes/results-100k.md). The default --cards meets two
# limits, whichever needs more cards:
#   - funding: a card runs dry after about 30 approvals, so at least
#     rate x seconds / 30 cards;
#   - velocity: --velocity-max approvals per card per 10 minutes (default
#     10, raised from 5). An average card should see a third of that per
#     window, so at least rate x 600 x 3 / velocity-max cards; then only hot
#     cards with bursts trip it. A 10-minute run sized by funding alone
#     packs 30 swipes per card into one window: 63% velocity_exceeded.
# The limits are put on the compose run itself, which recreates the api
# with them (design-notes/velocity-limits.md); the api is recreated again
# with the defaults afterwards.
#
# Keep the box otherwise idle: pyright or pytest alongside a run show up as
# timeouts. Needs the stack: docker compose up -d --wait.
#
# Flags: --name NAME (required)  --rate N  --seconds N  --cards N
#        --velocity-max N  --velocity-daily-cents N  --delivery-timeout N
#        --interval N  --extra "SIMULATOR FLAGS"  --keep-limits
# Exit code: the compose run's (0 = the simulator and every check passed).

set -euo pipefail

name=""
rate=25
seconds=600
cards=""
velocity_max=10
velocity_daily=100000000
delivery_timeout=900
interval=5
extra=""
keep_limits=0

usage() { sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --name) name="$2"; shift 2 ;;
        --rate) rate="$2"; shift 2 ;;
        --seconds) seconds="$2"; shift 2 ;;
        --cards) cards="$2"; shift 2 ;;
        --velocity-max) velocity_max="$2"; shift 2 ;;
        --velocity-daily-cents) velocity_daily="$2"; shift 2 ;;
        --delivery-timeout) delivery_timeout="$2"; shift 2 ;;
        --interval) interval="$2"; shift 2 ;;
        --extra) extra="$2"; shift 2 ;;
        --keep-limits) keep_limits=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unknown flag: $1" >&2; usage >&2; exit 2 ;;
    esac
done

if [[ ! "$name" =~ ^[A-Za-z0-9._-]+$ ]]; then
    echo "--name is required: letters, digits, dot, dash and underscore only" >&2
    exit 2
fi
for pair in "rate:$rate" "seconds:$seconds" "velocity-max:$velocity_max" \
    "velocity-daily-cents:$velocity_daily" "delivery-timeout:$delivery_timeout" \
    "interval:$interval"; do
    if [[ ! "${pair#*:}" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
        echo "--${pair%%:*} must be a number, got '${pair#*:}'" >&2
        exit 2
    fi
done
if [[ -z "$cards" ]]; then
    # The larger of the funding and velocity sizes (see above), rounded up.
    cards=$(python3 -c "import math; print(max(100, math.ceil($rate * $seconds / 30), math.ceil($rate * 600 * 3 / $velocity_max)))")
fi

cd "$(dirname "$0")/.."
dir="simulator-runs/long/$name"
if [[ -e "$dir" ]]; then
    echo "$dir already exists; pick another --name (results are never overwritten)" >&2
    exit 2
fi
mkdir -p "$dir"

compose() { docker compose -f docker-compose.yml "$@"; }
psql_stack() {
    compose exec -T postgres psql -U authz -d authz_stack -v ON_ERROR_STOP=1 -At "$@"
}
now_s() { date +%s; }

if ! compose exec -T postgres pg_isready -q -U authz 2>/dev/null; then
    echo "the stack isn't up: docker compose up -d --wait" >&2
    exit 2
fi

pg_counters() {  # deadlocks,rollbacks,commits for authz_stack (cumulative)
    psql_stack -F, -c "SELECT deadlocks, xact_rollback, xact_commit
                       FROM pg_stat_database WHERE datname = 'authz_stack'"
}

# Samples the stack until the file $1 exists.
sample() {
    local stop="$1" now
    local project
    project="$(basename "$PWD")"
    while [[ ! -e "$stop" ]]; do
        now="$(date +%s)"
        docker stats --no-stream --format '{{.Name}},{{.CPUPerc}},{{.MemUsage}}' \
            $(docker ps -q --filter "label=com.docker.compose.project=$project") 2>/dev/null \
            | sed "s/^/$now,/" >>"$dir/stats.csv" || true
        psql_stack -F, -c "SELECT coalesce(state, 'none'), count(*) FROM pg_stat_activity
                           WHERE datname = 'authz_stack' GROUP BY 1" 2>/dev/null \
            | sed "s/^/$now,/" >>"$dir/conns.csv" || true
        sleep "$interval"
    done
}

before="$(pg_counters)"
echo "== long run $name: $rate swipes/s for ${seconds}s on $cards cards (output in $dir)"
stop_file="$dir/.sampling-done"
sample "$stop_file" &
sampler=$!
trap 'touch "$stop_file"; wait "$sampler" 2>/dev/null || true' EXIT

# The variables go on the run command itself, so compose recreates the api
# with these limits before the simulator starts. A function, so its
# PIPESTATUS (the compose run's exit code, not tee's) survives the ||.
run_simulation() {
    VELOCITY_MAX_AUTHORIZATIONS="$velocity_max" \
    VELOCITY_DAILY_LIMIT_CENTS="$velocity_daily" \
    SIM_RUN_NAME="long/$name" \
    SIM_SECONDS="$seconds" SIM_RATE="$rate" SIM_CARDS="$cards" \
    SIM_DELIVERY_TIMEOUT="$delivery_timeout" SIM_EXTRA_ARGS="$extra" \
    HOST_UID="$(id -u)" HOST_GID="$(id -g)" \
        compose run --rm --build simulate 2>&1 | tee "$dir/run.out"
    return "${PIPESTATUS[0]}"
}
started=$(now_s)
status=0
run_simulation || status=$?
ended=$(now_s)
touch "$stop_file"
wait "$sampler" 2>/dev/null || true
rm -f "$stop_file"
after="$(pg_counters)"

echo "== recording the configuration"
{
    set +e  # a missing version string shouldn't end the script
    echo "date: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "commit: $(git rev-parse --short HEAD)$(git diff --quiet HEAD -- src simulator docker-compose.yml scripts || echo ' (with uncommitted changes)')"
    echo "host: $(nproc) vCPU, $(free -g | awk '/^Mem:/ {print $2}') GB RAM, $(uname -sr)"
    echo "docker: $(docker version --format '{{.Server.Version}}' 2>/dev/null)"
    echo "postgres: $(psql_stack -c 'SHOW server_version')"
    echo "redis: $(compose exec -T redis redis-server --version | awk '{print $3}' | sed 's/v=//')"
    echo "python (api): $(compose exec -T api python --version 2>&1)"
    echo "run: rate $rate/s, seconds $seconds, cards $cards, delivery timeout ${delivery_timeout}s, extra '${extra}'"
    echo "api env (as the run left it):"
    compose exec -T api env | grep -E '^(VELOCITY_|LOAD_SHED|DB_|GC_|OTEL_TRACES|REDIS_TIMEOUT)' | sort | sed 's/^/  /'
} >"$dir/config.txt"
set -e

echo "== reading Postgres counters and row counts"
# Each readout below is best effort (|| echo): a failed one leaves a gap in
# the report, but never hides the run's own exit code.
uv run python - "$before" "$after" "$dir/pgstat.json" <<'PYEOF' || echo "warning: pgstat.json skipped" >&2
import json, subprocess, sys

before, after, out = sys.argv[1], sys.argv[2], sys.argv[3]
b = [int(x) for x in before.split(",")]
a = [int(x) for x in after.split(",")]
counts_sql = """
SELECT 'authorizations', count(*) FROM authorizations UNION ALL
SELECT 'holds', count(*) FROM holds UNION ALL
SELECT 'captures', count(*) FROM captures UNION ALL
SELECT 'reversals', count(*) FROM reversals UNION ALL
SELECT 'ledger entries', count(*) FROM ledger_entries UNION ALL
SELECT 'outbox events', count(*) FROM outbox_events UNION ALL
SELECT 'webhook deliveries', count(*) FROM webhook_deliveries UNION ALL
SELECT 'database size', pg_database_size('authz_stack')
"""
rows = subprocess.run(
    ["docker", "compose", "-f", "docker-compose.yml", "exec", "-T", "postgres",
     "psql", "-U", "authz", "-d", "authz_stack", "-At", "-F", ",", "-c", counts_sql],
    check=True, capture_output=True, text=True,
).stdout.splitlines()
result = {
    "deadlocks during the run": a[0] - b[0],
    "rolled-back transactions during the run": a[1] - b[1],
    "committed transactions during the run": a[2] - b[2],
}
for row in rows:
    label, value = row.rsplit(",", 1)
    if label == "database size":
        result["database size at the end"] = f"{int(value) / 1024**2:,.0f} MB"
    else:
        result[f"rows in {label} at the end"] = f"{int(value):,}"
with open(out, "w") as f:
    json.dump(result, f, indent=2)
PYEOF

echo "== reading the API's metrics from Prometheus"
uv run python - "$started" "$ended" "$dir/prometheus.json" <<'PYEOF' || echo "warning: prometheus.json skipped" >&2
import json, math, sys
import httpx

start, end, out = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
window = f"{end - start}s"
url = "http://localhost:9090/api/v1/query"


def query(expr: str) -> list[dict]:
    r = httpx.get(url, params={"query": expr, "time": end}, timeout=30)
    r.raise_for_status()
    return r.json()["data"]["result"]


def scalar(expr: str) -> float | None:
    """The query's single value; None when absent or NaN (0/0, no traffic)."""
    result = query(expr)
    if not result:
        return None
    value = float(result[0]["value"][1])
    return None if math.isnan(value) else value


def inc(metric: str, selector: str = "") -> str:
    return f"increase({metric}{selector}[{window}])"


# PromQL label matchers. Raw strings (r"..."), so each backslash reaches
# PromQL as written: "0\\.1(0*)" is the regex 0\.1(0*), the 0.1 s bucket
# however the client library prints it (0.1 or 0.10).
FAST = r'{le=~"0\\.1(0*)"}'
WITHIN_60S = r'{le=~"60(\\.0*)?"}'
SHEDDABLE = '{tier="sheddable"}'
OPENED = '{state="open"}'

decisions = inc("authz_decision_duration_seconds_count")
shed = f'(sum({inc("authz_load_shed_total", SHEDDABLE)}) or vector(0))'
result: dict[str, str] = {}
total = scalar(f"sum({decisions})")
if total is None:
    sys.exit("no decision metrics in the window")
result["decisions recorded (increase over the run)"] = f"{total:,.0f}"
for q in (50, 95, 99):
    v = scalar(
        f"histogram_quantile({q / 100}, sum by (le) "
        f"({inc('authz_decision_duration_seconds_bucket')}))"
    )
    result[f"decision latency p{q} (server, histogram estimate)"] = (
        "-" if v is None else f"{v * 1000:.1f} ms"
    )
fast = f'sum({inc("authz_decision_duration_seconds_bucket", FAST)})'
attained = scalar(f"{fast} / (sum({decisions}) + {shed})")
result["decision SLO: decided under 100 ms, shed counted as misses (target 99%)"] = (
    "-" if attained is None else f"{attained:.3%}"
)
shed_n = scalar(shed)
result["swipes shed (503)"] = "-" if shed_n is None else f"{shed_n:,.0f}"
lag_ok = scalar(
    f'sum({inc("authz_webhook_event_lag_seconds_bucket", WITHIN_60S)}) '
    f'/ sum({inc("authz_webhook_event_lag_seconds_count")})'
)
result["webhook SLO: delivered within 60 s (target 99.9%)"] = (
    "-" if lag_ok is None else f"{lag_ok:.3%}"
)
for row in query(
    f'sum by (outcome, status_class) ({inc("authz_webhook_attempts_total")})'
):
    m = row["metric"]
    label = f"webhook attempts {m.get('outcome')} {m.get('status_class', '')}"
    result[label.strip()] = f"{float(row['value'][1]):,.0f}"
opened = scalar(f'sum({inc("authz_circuit_breaker_transitions_total", OPENED)})')
result["circuit breaker openings"] = "0" if not opened else f"{opened:,.0f}"
for row in query(f'sum by (result) ({inc("authz_velocity_checks_total")})'):
    result[f"velocity checks {row['metric'].get('result')}"] = (
        f"{float(row['value'][1]):,.0f}"
    )
result["window"] = f"{window} ending {end} (epoch s), scrape every 5 s"
with open(out, "w") as f:
    json.dump(result, f, indent=2)
PYEOF

echo "== CPU and memory per container"
uv run python - "$dir/stats.csv" "$dir/resources.txt" <<'PYEOF' || echo "warning: resources.txt skipped" >&2
import re, sys
from collections import defaultdict

units = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "kB": 1e3, "MB": 1e6, "GB": 1e9}


def to_bytes(text: str) -> float:
    m = re.match(r"([\d.]+)\s*([A-Za-z]+)", text.strip())
    return float(m[1]) * units.get(m[2], 1) if m else 0.0


cpu: dict[str, list[float]] = defaultdict(list)
mem: dict[str, float] = defaultdict(float)
try:
    lines = open(sys.argv[1]).read().splitlines()
except FileNotFoundError:
    lines = []
for line in lines:
    parts = line.split(",")
    if len(parts) < 4:
        continue
    _, name, cpu_pct, usage = parts[0], parts[1], parts[2], parts[3]
    name = name.removeprefix("card-authorization-service-")
    cpu[name].append(float(cpu_pct.rstrip("%") or 0))
    mem[name] = max(mem[name], to_bytes(usage.split("/")[0]))
rows = [f"{'container':<16} {'mean CPU':>9} {'peak CPU':>9} {'peak memory':>12}"]
for name in sorted(cpu, key=lambda n: -sum(cpu[n]) / len(cpu[n])):
    values = cpu[name]
    rows.append(
        f"{name:<16} {sum(values) / len(values):>8.0f}% {max(values):>8.0f}% "
        f"{mem[name] / 1024**2:>9.0f} MiB"
    )
rows.append("(100% CPU is one core; samples every few seconds during the run)")
open(sys.argv[2], "w").write("\n".join(rows) + "\n")
PYEOF

if [[ $keep_limits -eq 0 ]]; then
    echo "== putting the api back on the default velocity limits"
    compose up -d --wait api >/dev/null 2>&1 || echo "warning: recreate the api yourself: docker compose up -d --wait api" >&2
fi

echo "== results table"
uv run simulator-report "$dir" || true
echo "== compose run exit $status, $((ended - started)) s; output in $dir"
exit "$status"
