#!/usr/bin/env bash
# Failure test 3: stop Redis mid-run and confirm the failure policy holds
# (design-notes/bugs.md, "Failure test 3"; the policy is
# design-notes/redis-failure-policy.md: fail open, flag, limits back within
# seconds, the outage's approvals counted once Redis returns).
#
#   chaos/stop_redis.sh                # the test: scenario stop
#   chaos/stop_redis.sh all            # every scenario below
#   chaos/stop_redis.sh kill flap      # any of them by name
#   chaos/stop_redis.sh --list
#
# Works from any directory.
#
# Each scenario is one `docker compose run --no-deps simulate` against the
# plain stack, the api talking to Redis directly (a reset, swipes, both
# invariant checker passes, both delivery waits; exit 0 = pass). --no-deps
# matters: without it compose would start a stopped Redis again. FAULT_AT
# seconds into the swipes the script takes Redis away and writes down four
# moments per outage: the command began, Redis was gone, the command
# bringing it back began, and Redis answered PING (not LOADING) again.
#
# Then python -m authz.simulator.redis_policy judges the policy against the
# authorizations (exported as CSV), the run log, and the hold expiry
# worker's log: nothing flagged before, every approval inside the outage
# flagged, nothing flagged RECOVERY_SECONDS after Redis is back, no card
# over its limits afterwards with the outage's approvals counted, no 5xx
# and no extra client timeouts during the outage, and the workers (API,
# delivery, hold expiry) neither restarted nor ended unhealthy.
# PASS needs that verdict and the run's own exit code (the checker).
#
# Scenario flush is a control: Redis keeps running but loses every window
# (FLUSHALL, as a lost volume would). The backfill only restores flagged
# approvals, so cards get a fresh allowance. The verdict reports the
# over-limit approvals without failing on them, and the invariant checker
# must catch the gap itself: its velocity policy rule must be its only
# failure (a finding, in bugs.md).
#
# Settings (environment): SIM_SECONDS (60), SIM_RATE (15), SIM_CARDS (150:
# about 6 swipes per card per minute, so the 5-per-10-minutes limit bites),
# FAULT_AT (20), DOWN_FOR (15), FLAPS (3), FLAP_DOWN (3), FLAP_UP (3),
# RECOVERY_SECONDS (10), OUT (simulator-runs/chaos-redis). Last line: PASS
# or FAIL.

set -uo pipefail

SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
cd "$(dirname "$0")/.."

SIM_SECONDS="${SIM_SECONDS:-60}"
SIM_RATE="${SIM_RATE:-15}"
SIM_CARDS="${SIM_CARDS:-150}"
FAULT_AT="${FAULT_AT:-20}"
DOWN_FOR="${DOWN_FOR:-15}"
FLAPS="${FLAPS:-3}"
FLAP_DOWN="${FLAP_DOWN:-3}"
FLAP_UP="${FLAP_UP:-3}"
RECOVERY_SECONDS="${RECOVERY_SECONDS:-10}"
OUT="${OUT:-simulator-runs/chaos-redis}"

compose() { docker compose -f docker-compose.yml "$@"; }

# name | what it does
SCENARIOS=(
    "stop|docker compose stop redis, wait DOWN_FOR seconds, start it"
    "kill|SIGKILL redis (the append-only file may lose its last second), start it after DOWN_FOR"
    "flap|stop and start redis FLAPS times, FLAP_DOWN seconds down and FLAP_UP up"
    "flush|control: FLUSHALL mid-run (Redis up, every window lost); over-limit approvals reported"
)

now_utc() { date -u +%Y-%m-%dT%H:%M:%S.%3NZ; }

redis_ready() {
    [[ "$(compose exec -T redis redis-cli ping 2>/dev/null | tr -d '\r')" == PONG ]]
}

wait_redis_ready() {  # prints when Redis first answered PONG; fails after 60 s
    local end=$((SECONDS + 60))
    while ((SECONDS < end)); do
        redis_ready && { now_utc; return 0; }
        sleep 0.2
    done
    return 1
}

# Leaves Redis running and unpaused, whatever a scenario did to it.
redis_back() {
    compose unpause redis >/dev/null 2>&1 || true
    compose start redis >/dev/null 2>&1 || true
}

# "<service>,<restart count>,<health>" for every container of the services.
worker_states() {
    local id name
    for svc in api delivery hold-expiry; do
        for id in $(compose ps -q "$svc"); do
            name="$(docker inspect -f '{{.Name}}' "$id" | sed 's#^/##')"
            printf '%s,%s,%s\n' "$name" \
                "$(docker inspect -f '{{.RestartCount}}' "$id")" \
                "$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$id")"
        done
    done
}

psql_stack() {
    compose exec -T postgres psql -U authz -d authz_stack -At -v ON_ERROR_STOP=1 -c "$1"
}

# One outage: takes Redis away with $1 (stop|kill), keeps it away $2 seconds,
# starts it, waits for PONG. Appends BEGIN,DOWN,BACK,READY to $3.
outage() {
    local how="$1" down_for="$2" record="$3" begin down back ready
    begin="$(now_utc)"
    compose "$how" redis >/dev/null 2>&1
    down="$(now_utc)"
    sleep "$down_for"
    back="$(now_utc)"
    compose start redis >/dev/null 2>&1
    if ! ready="$(wait_redis_ready)"; then
        echo "   Redis didn't answer PING within 60 s of starting" >&2
        ready="$(now_utc)"
        echo "never-ready" >>"$record.problems"
    fi
    echo "$begin,$down,$back,$ready" >>"$record"
    echo "   $how: begin $begin, down $down, back $back, ready $ready"
}

run_scenario() {
    local name="$1" dir="$OUT/$1"
    rm -rf "$dir" simulator-runs/compose
    mkdir -p "$dir"
    local problems=()

    echo "== $name: bringing the stack up"
    redis_back
    if ! compose up -d --wait --build >"$dir/up.log" 2>&1 \
        || ! compose build simulate >>"$dir/up.log" 2>&1; then
        echo "   the stack didn't come up (see $dir/up.log)" >&2
        return 2
    fi
    worker_states >"$dir/workers-before.txt"

    echo "   simulating ${SIM_SECONDS}s at ${SIM_RATE}/s on ${SIM_CARDS} cards"
    local sim_started
    sim_started="$(now_utc)"
    SIM_SECONDS="$SIM_SECONDS" SIM_RATE="$SIM_RATE" SIM_CARDS="$SIM_CARDS" \
        compose run --rm --no-deps simulate >"$dir/simulate.log" 2>&1 &
    local sim=$!
    while [[ ! -s simulator-runs/compose/run.jsonl ]] && kill -0 "$sim" 2>/dev/null; do
        sleep 0.5
    done
    sleep "$FAULT_AT"

    local outages="$dir/outages.txt" flush_at=""
    : >"$outages"
    case "$name" in
        stop) outage stop "$DOWN_FOR" "$outages" ;;
        kill) outage kill "$DOWN_FOR" "$outages" ;;
        flap)
            for ((i = 1; i <= FLAPS; i++)); do
                outage stop "$FLAP_DOWN" "$outages"
                ((i < FLAPS)) && sleep "$FLAP_UP"
            done ;;
        flush)
            flush_at="$(now_utc)"
            compose exec -T redis redis-cli flushall >/dev/null
            echo "   flushed at $flush_at" ;;
    esac
    [[ -s "$outages.problems" ]] && problems+=("Redis didn't come back within 60 s")

    wait "$sim"
    local status=$?
    redis_back
    [[ -d simulator-runs/compose ]] && cp -r simulator-runs/compose/. "$dir/"
    for svc in api hold-expiry redis; do
        compose logs --no-log-prefix --since "$sim_started" "$svc" >"$dir/$svc.log" 2>&1
    done
    # Health checks run every few seconds; give them one round after the run.
    sleep 6
    worker_states >"$dir/workers-after.txt"
    psql_stack "COPY (SELECT to_char(created_at AT TIME ZONE 'UTC',
                                     'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"') AS created_at,
                             card_id, network_request_id, decision, amount_cents,
                             review_reason
                      FROM authorizations ORDER BY created_at)
                TO STDOUT WITH CSV HEADER" >"$dir/authorizations.csv"

    local args=(--authorizations "$dir/authorizations.csv" --run-log "$dir/run.jsonl"
                --hold-expiry-log "$dir/hold-expiry.log"
                --recovery-seconds "$RECOVERY_SECONDS")
    local line
    while read -r line; do args+=(--outage "$line"); done <"$outages"
    [[ -n "$flush_at" ]] && args+=(--flush-at "$flush_at")
    # name,restarts before,restarts after,health after
    while IFS=, read -r cname restarts _; do
        local after
        after="$(grep "^$cname," "$dir/workers-after.txt" || echo "$cname,missing,gone")"
        IFS=, read -r _ arestarts ahealth <<<"$after"
        [[ "$arestarts" == missing ]] && arestarts=999
        args+=(--worker "$cname,$restarts,$arestarts,$ahealth")
    done <"$dir/workers-before.txt"

    uv run --quiet python -m authz.simulator.redis_policy verdict "${args[@]}" \
        >"$dir/policy.txt" 2>&1
    local policy=$?

    # The checker's own summary lines, quoted so the result shows it ran.
    local checker
    checker="$(grep -E '^all rules hold|^(rule [0-9]+|policy) FAIL|^== simulator exit|every event delivered' "$dir/simulate.log")"
    local skipped breaker
    skipped="$(grep -c 'velocity check skipped' "$dir/api.log")"
    breaker="$(grep -cE '"circuit (opened|closed)"' "$dir/api.log")"
    {
        echo "scenario: $name"
        echo "simulate_and_check exit: $status"
        echo "api log: 'velocity check skipped' $skipped lines, breaker transitions $breaker"
        echo "checker (from simulate.log):"
        echo "${checker:-  (no checker lines found)}" | sed 's/^/  /'
        echo
        echo "-- policy"
        cat "$dir/policy.txt"
    } >"$dir/result.txt"
    if [[ "$name" == flush ]]; then
        # The control: the invariant checker must catch the gap on its own,
        # with the velocity policy rule as its only failure, and everything
        # else in the run (simulator, delivery) must still pass.
        local failed_rules
        failed_rules="$(grep '^FAILED: ' "$dir/simulate.log" | sort -u)"
        echo "control: the checker's failed rules: ${failed_rules:-none}" >>"$dir/result.txt"
        if [[ "$failed_rules" != "FAILED: policy: Velocity limits hold"* ]] \
            || [[ "$(wc -l <<<"$failed_rules")" -ne 1 ]]; then
            problems+=("the control expected exactly the checker's velocity policy rule to fail")
        fi
        grep -q '^== simulator exit 0, .*delivery checks 0 and 0' "$dir/simulate.log" \
            || problems+=("the simulator or the delivery checks failed (see $dir/simulate.log)")
    else
        [[ "$status" -eq 0 ]] || problems+=("simulate_and_check exited $status (see $dir/simulate.log)")
    fi
    [[ "$policy" -eq 0 ]] || problems+=("the policy verdict failed (exit $policy)")
    report "$dir" ${problems[@]+"${problems[@]}"}
}

report() {  # report <dir> [problems...]: appends the result, prints it
    local dir="$1"
    shift
    {
        echo
        if [[ $# -eq 0 ]]; then
            echo "RESULT: pass"
        else
            printf 'RESULT: FAIL: %s\n' "$@"
        fi
    } >>"$dir/result.txt"
    sed 's/^/   /' "$dir/result.txt"
    [[ $# -eq 0 ]]
}

names=()
for s in "${SCENARIOS[@]}"; do names+=("${s%%|*}"); done

case "${1:-stop}" in
    --list)
        for s in "${SCENARIOS[@]}"; do printf '%-8s %s\n' "${s%%|*}" "${s#*|}"; done
        exit 0 ;;
    -h|--help)
        sed -n '2,42p' "$SELF" | sed 's/^# \{0,1\}//'
        exit 0 ;;
esac
selected=("${@:-stop}")
[[ "${selected[0]}" == all ]] && selected=("${names[@]}")
for want in "${selected[@]}"; do
    [[ " ${names[*]} " == *" $want "* ]] || { echo "unknown scenario: $want (see --list)" >&2; exit 2; }
done
for tool in docker uv; do
    command -v "$tool" >/dev/null || { echo "needs $tool" >&2; exit 2; }
done

# Whatever happens (Ctrl-C included), leave Redis running.
trap redis_back EXIT

mkdir -p "$OUT"
failed=()
for want in "${selected[@]}"; do
    run_scenario "$want"
    rc=$?
    [[ $rc -eq 2 ]] && { echo "FAIL: $want couldn't run"; exit 2; }
    [[ $rc -eq 0 ]] || failed+=("$want")
done

echo
if [[ ${#failed[@]} -eq 0 ]]; then
    echo "PASS"
else
    echo "FAIL: ${failed[*]}"
    exit 1
fi
