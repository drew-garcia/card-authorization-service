#!/usr/bin/env bash
# Find the highest swipe rate that meets the decision SLO, with k6.
#
#   scripts/load_test.sh                         # rates 10 15 20 25 30 40
#   scripts/load_test.sh --rates "20 22 24"      # your own steps
#   scripts/load_test.sh --rate 20 --name knee   # one step
#   STACK_OTLP_ENDPOINT= scripts/load_test.sh --rate 20 --name no-tracing
#   scripts/load_test.sh --rates "15 20" --repeat 3 --hold 120   # 15 15 15 20 20 20
#   scripts/load_test.sh --rate 20 --profile --name flame        # + a py-spy flame graph
#
# For each rate it empties authz_stack, runs loadtest/authorizations.js in the
# `loadtest` Compose service (ramping-arrival-rate: ramp, then hold), and
# samples CPU (docker stats, /proc/stat) and Postgres connections
# (pg_stat_activity) about every 3 seconds. A step passes when k6's
# thresholds hold over the steady phase: p99 < 100 ms, errors < 0.1%, no
# dropped iterations. It stops after two failed steps in a row (unless
# --keep-going; --repeat implies it, so every repeat runs).
#
# pg_stat_statements is reset when each step's steady phase starts, and its
# top statements are saved after the step (step-*/pg_stat_statements.csv).
# --profile also records a py-spy flame graph of every API worker over the
# steady phase (step-*/flame.svg). py-spy costs the API some CPU, so judge
# latency on unprofiled runs (design-notes/optimization-pass.md).
#
# Results: loadtest-runs/<name>/results.md (the baseline table) and
# results.csv, one step-* directory per rate with the raw samples. Method and
# baseline: design-notes/load-testing.md.
#
# It (re)starts the stack with the velocity limits raised, so every swipe
# takes the full approval path instead of stopping at velocity_exceeded
# (design-notes/velocity-limits.md, "Sizing a simulation"). Anything else
# docker-compose.yml reads (API_WORKERS, MAX_IN_FLIGHT_REQUESTS,
# STACK_OTLP_ENDPOINT, TRACING_SAMPLE_RATIO, ...) can be set the same way.
# It EMPTIES the stack's own database (authz_stack), never the dev one.
#
# Exit: 0 if the run finished (whatever the steps' verdicts), 1 if a step
# couldn't run or the invariant check failed, 2 on bad arguments.

set -euo pipefail
cd "$(dirname "$0")/.."

rates="10 15 20 25 30 40"
ramp=20
hold=60
cards=1000
name="$(date -u +%Y%m%dT%H%M%SZ)"
webhooks=1
check=1
up=1
keep_going=0
repeat=1
profile=0
interval=0.5

usage() { sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --rates) rates="$2"; shift 2 ;;
        --rate) rates="$2"; shift 2 ;;
        --ramp) ramp="$2"; shift 2 ;;
        --hold) hold="$2"; shift 2 ;;
        --cards) cards="$2"; shift 2 ;;
        --name) name="$2"; shift 2 ;;
        --no-webhooks) webhooks=0; shift ;;
        --no-check) check=0; shift ;;
        --no-up) up=0; shift ;;
        --keep-going) keep_going=1; shift ;;
        --repeat) repeat="$2"; shift 2 ;;
        --profile) profile=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
    esac
done
if [[ ! "$name" =~ ^[A-Za-z0-9._-]+$ ]]; then
    echo "--name: letters, digits, . _ - only" >&2
    exit 2
fi

if [[ ! "$repeat" =~ ^[1-9][0-9]*$ ]]; then
    echo "--repeat: a positive integer" >&2
    exit 2
fi
if [[ $repeat -gt 1 ]]; then
    # Each rate $repeat times in a row; the report's highest_passing_rate
    # then only counts a rate that passed every time.
    rates="$(for r in $rates; do for _ in $(seq "$repeat"); do printf '%s ' "$r"; done; done)"
    keep_going=1
fi

run_dir="loadtest-runs/$name"
mkdir -p "$run_dir"

# The raised limits; overridable, but the defaults (5 per 10 min) would turn
# most swipes into cheap velocity_exceeded declines, and the k6 sizing guard
# (authz_unexpected_declines) would fail every step.
# Exported, so the invariant checker at the end judges the fail-open policy
# against the same limits the api ran with.
export VELOCITY_MAX_AUTHORIZATIONS="${VELOCITY_MAX_AUTHORIZATIONS:-1000}"
export VELOCITY_DAILY_LIMIT_CENTS="${VELOCITY_DAILY_LIMIT_CENTS:-100000000}"
export HOST_UID="${HOST_UID:-$(id -u)}" HOST_GID="${HOST_GID:-$(id -g)}"

if [[ $up -eq 1 ]]; then
    echo "== starting the stack (velocity limits raised)"
    docker compose up -d --build --wait --quiet-pull >/dev/null
    # The k6 image too, so the first step doesn't spend its time pulling.
    docker compose --profile load pull -q loadtest
    if [[ $profile -eq 1 ]]; then
        docker compose --profile profile build -q profile >/dev/null
    fi
fi
project="$(docker compose config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])')"

{
    echo "name: $name"
    echo "started: $(date -u +%FT%TZ)"
    echo "commit: $(git rev-parse --short HEAD)$(git diff --quiet || echo ' (dirty)')"
    echo "host: $(nproc) CPUs, $(awk '/MemTotal/ {printf "%.1f GB", $2/1048576}' /proc/meminfo)"
    echo "steps: rates=[$rates] ramp=${ramp}s hold=${hold}s cards=$cards webhooks=$webhooks"
    echo "api env:"
    docker compose exec -T api env | grep -E '^(VELOCITY_|LOAD_SHED|MAX_IN_FLIGHT|OTEL_EXPORTER|TRACING_|DB_POOL|DB_MAX)' | sort | sed 's/^/  /'
    echo "api workers: ${API_WORKERS:-4}"
    echo "repeat: $repeat profile: $profile"
} >"$run_dir/config.txt"
cat "$run_dir/config.txt"

# Samples the stack until the k6 container's process ($1) exits.
sample() {
    local pid="$1" dir="$2" now
    while kill -0 "$pid" 2>/dev/null; do
        now="$(date +%s%3N)"
        # Who is who, appended each time (the report dedupes): the k6
        # container appears once the step starts and is gone by the last
        # sample, so overwriting would lose it.
        docker inspect -f '{{.Name}},{{index .Config.Labels "com.docker.compose.service"}},{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' \
            $(docker ps -q --filter "label=com.docker.compose.project=$project") 2>/dev/null \
            | sed 's|^/||' >>"$dir/containers.csv" || true
        awk -v t="$now" '/^cpu / {print t","$2","$3","$4","$5","$6","$7","$8","$9}' /proc/stat >>"$dir/procstat.csv"
        docker compose exec -T postgres psql -U authz -d authz -AtF, -c \
            "SELECT coalesce(host(client_addr), 'local'), coalesce(state, 'none'), count(*)
             FROM pg_stat_activity WHERE datname = 'authz_stack' GROUP BY 1, 2" 2>/dev/null \
            | sed "s/^/$now,/" >>"$dir/conns.csv" || true
        # docker stats --no-stream itself takes about 2 s (it measures over
        # an interval), so it sets the pace; stamp it with its start time.
        docker stats --no-stream --format '{{.Name}},{{.CPUPerc}}' \
            $(docker ps -q --filter "label=com.docker.compose.project=$project") 2>/dev/null \
            | sed "s/^/$now,/" >>"$dir/stats.csv" || true
        sleep "$interval"
    done
}

psql_stack() {
    docker compose exec -T postgres psql -U authz -d authz_stack -v ON_ERROR_STOP=1 "$@"
}
# The statements' server-side cost (pg_stat_statements): reset at each
# steady phase's start, read after the step. The extension lives in the
# `postgres` maintenance database, not authz_stack: its view covers every
# database (filtered by dbid below), and in authz_stack its float columns
# would fail the invariant checker's rule 1 (no fractional column types).
psql_admin() {
    docker compose exec -T postgres psql -U authz -d postgres -v ON_ERROR_STOP=1 "$@"
}
psql_admin -qc "CREATE EXTENSION IF NOT EXISTS pg_stat_statements" >/dev/null

# k6's ramp starts once its setup has inserted every card, which takes a
# few seconds; this waits for that (2 minutes at most).
wait_for_setup() {
    local waited=0
    until [[ "$(psql_stack -Atc "SELECT count(*) FROM cards" 2>/dev/null)" -ge "$cards" ]] \
        || [[ $waited -ge 120 ]]; do
        sleep 1
        waited=$((waited + 1))
    done
}

# Reset the statement counters once the ramp is over (in the background).
reset_statements_after() {
    wait_for_setup
    sleep "$1"
    psql_admin -qc "SELECT pg_stat_statements_reset()" >/dev/null 2>&1 || true
}

save_statements() {
    psql_admin --csv -c "
        SELECT calls, round(total_exec_time::numeric, 1) AS total_ms,
               round(mean_exec_time::numeric, 3) AS mean_ms,
               round(max_exec_time::numeric, 1) AS max_ms, rows,
               shared_blks_hit, shared_blks_read,
               regexp_replace(query, '\s+', ' ', 'g') AS query
        FROM pg_stat_statements
        WHERE dbid = (SELECT oid FROM pg_database WHERE datname = 'authz_stack')
        ORDER BY total_exec_time DESC LIMIT 50" >"$1/pg_stat_statements.csv" 2>/dev/null || true
}

# Steps already in the run directory are kept and numbered after, so
# several invocations can add runs to one directory (scripts/ab_load_test.sh).
step="$(find "$run_dir" -maxdepth 1 -type d -name 'step-*' | wc -l)"
failures_in_a_row=0
status=0
for rate in $rates; do
    step=$((step + 1))
    step_dir="$run_dir/$(printf 'step-%02d-r%s' "$step" "$rate")"
    mkdir -p "$step_dir"
    echo
    echo "== step $step: $rate swipes/s (ramp ${ramp}s, hold ${hold}s)"
    docker compose exec -T api python -m authz.loadtest.reset
    # Let the previous step's tail (deliveries, the hold expiry worker's
    # backfill) finish before measuring again.
    sleep 5

    set +e
    RATE="$rate" RAMP_S="$ramp" HOLD_S="$hold" CARDS="$cards" WEBHOOKS="$webhooks" \
        SUMMARY_NAME="$name/$(basename "$step_dir")/summary" \
        docker compose run --rm --no-deps loadtest >"$step_dir/k6.out" 2>&1 &
    k6_pid=$!
    sample "$k6_pid" "$step_dir" &
    sampler_pid=$!
    reset_statements_after "$ramp" &
    reset_pid=$!
    profile_pid=""
    if [[ $profile -eq 1 ]]; then
        # Over the steady phase, minus a margin at each end. The container
        # start is slow, so start it a little before the ramp ends.
        (wait_for_setup
         sleep "$((ramp > 3 ? ramp - 3 : 0))"
         PROFILE_SECONDS="$((hold > 10 ? hold - 5 : hold))" \
             PROFILE_NAME="$name/$(basename "$step_dir")/flame" \
             docker compose --profile profile run --rm --no-deps profile \
             >"$step_dir/profile.out" 2>&1) &
        profile_pid=$!
    fi
    wait "$k6_pid"
    k6_status=$?
    wait "$sampler_pid" "$reset_pid"
    [[ -n "$profile_pid" ]] && wait "$profile_pid"
    save_statements "$step_dir"
    set -e
    grep -v '^ Container ' "$step_dir/k6.out" | grep -v '^$' | tail -6 || true

    # k6: 0 every threshold held, 99 one didn't; anything else: it didn't run.
    if [[ $k6_status -eq 0 ]]; then
        failures_in_a_row=0
    elif [[ $k6_status -eq 99 ]]; then
        failures_in_a_row=$((failures_in_a_row + 1))
    else
        echo "k6 exited $k6_status; see $step_dir/k6.out" >&2
        status=1
        break
    fi
    if [[ $keep_going -eq 0 && $failures_in_a_row -ge 2 ]]; then
        echo "== two failed steps in a row; stopping"
        break
    fi
done

echo
uv run authz-loadtest-report "$run_dir" || status=1

if [[ $check -eq 1 ]]; then
    # Money must still be right after the load: the 7 hard rules, read-only,
    # on the last step's data.
    echo
    echo "== invariant check on authz_stack"
    REDIS_URL="redis://localhost:${REDIS_PORT:-6380}/0" uv run authz-check-invariants \
        --database-url "postgresql+psycopg://authz:${POSTGRES_PASSWORD:-authz}@localhost:${POSTGRES_PORT:-5433}/authz_stack" \
        --json "$run_dir/invariants.json" >"$run_dir/invariants.txt" 2>&1 \
        && echo "all rules hold" || { echo "invariant check FAILED: $run_dir/invariants.txt"; status=1; }
fi

echo
echo "results: $run_dir/results.md"
exit "$status"
