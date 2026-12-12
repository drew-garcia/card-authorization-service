#!/usr/bin/env bash
# Failure test 4: add 300 ms to Postgres with Toxiproxy and confirm that
# timeouts, fallback approvals and load shedding behave
# (design-notes/bugs.md, "Failure test 4").
#
#   chaos/pg_latency.sh                     # the test: scenario latency-300
#   chaos/pg_latency.sh all                 # every scenario below
#   chaos/pg_latency.sh locked-cards        # any of them by name
#   chaos/pg_latency.sh --list
#
# Works from any directory.
#
# The stack runs with docker-compose.pg-faults.yml: the api reaches
# Postgres through Toxiproxy (service postgres-proxy); everything else,
# the simulator's reset and the invariant checker included, goes direct.
# Each scenario is one `docker compose run --no-deps simulate` with
# stand-in on (SIM_STAND_IN_LIMIT_CENTS: the network approves up to $50 by
# itself when we don't answer within 1 s, and sends an advice): a reset,
# swipes, both invariant checker passes, both delivery waits (every event
# delivered once); exit 0 = pass. FAULT_AT seconds into the swipes (after
# setup, whose POST /cards can't survive a timeout) the fault goes on, and
# FAULT_FOR seconds later it comes off.
#
# Then python -m authz.simulator.pg_latency judges the run log and the
# api's log against the fault's times:
#   - timeouts: the network times swipes out during the fault; the API's
#     own database timeouts (lock_timeout, statement_timeout) don't fire
#     outside it; no request fails unhandled or waits out the pool;
#   - fallback approvals: the network stands in, never over its limit, and
#     every stand-in's advice is recorded in the end;
#   - load shedding: the in-flight cap fills and sheds, quickly, and never
#     sheds a health probe;
#   - recovery: on-time answers again within MAX_LAG seconds of the fault
#     coming off.
# PASS needs that verdict and the run's own exit code (the checker), with
# one exception: the simulator's OVERLOADED flag on advice attempts alone,
# which this fault causes by design (overloaded_by_design, below).
#
# Settings (environment): SIM_SECONDS (60), SIM_RATE (8), SIM_CARDS (200),
# FAULT_AT (15), FAULT_FOR (20), LATENCY_MS (300), LOCK_FOR (8: how long
# locked-cards holds every card's row), MAX_LAG (10),
# OUT (simulator-runs/chaos-pg-latency). Last line: PASS or FAIL.

set -uo pipefail

SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
cd "$(dirname "$0")/.."

SIM_SECONDS="${SIM_SECONDS:-60}"
SIM_RATE="${SIM_RATE:-8}"
SIM_CARDS="${SIM_CARDS:-200}"
FAULT_AT="${FAULT_AT:-15}"
FAULT_FOR="${FAULT_FOR:-20}"
LATENCY_MS="${LATENCY_MS:-300}"
LOCK_FOR="${LOCK_FOR:-8}"
MAX_LAG="${MAX_LAG:-10}"
OUT="${OUT:-simulator-runs/chaos-pg-latency}"
STAND_IN_LIMIT_CENTS=5000
# The api's lock_timeout in Compose (docker-compose.yml, DB_LOCK_TIMEOUT_MS).
LOCK_TIMEOUT_MS="${DB_LOCK_TIMEOUT_MS:-2000}"

faults=(-f docker-compose.yml -f docker-compose.pg-faults.yml)
compose() { docker compose "${faults[@]}" "$@"; }
plain() { docker compose -f docker-compose.yml "$@"; }

# name | what it does
SCENARIOS=(
    "latency-300|LATENCY_MS on every answer from Postgres to the api (downstream)"
    "latency-300-up|LATENCY_MS on every query from the api to Postgres (upstream)"
    "locked-cards|no latency: one transaction holds every card's row lock for LOCK_FOR seconds"
)

now_utc() { date -u +%Y-%m-%dT%H:%M:%S.%3NZ; }

toxic_add() {  # toxic_add [cli args...]
    compose exec -T postgres-proxy /toxiproxy-cli toxic add -n fault -t latency "$@" postgres >/dev/null
}
toxic_remove() {
    compose exec -T postgres-proxy /toxiproxy-cli toxic remove -n fault postgres >/dev/null 2>&1 || true
}

LOCKER_PID=""
LOCKER_LOG=""
lock_cards() {  # holds every card's row for $1 seconds, in the background
    # FOR UPDATE can't go on an aggregate itself, hence the CTE: it locks
    # every row, and only the count comes back.
    plain exec -T postgres psql -U authz -d authz_stack -v ON_ERROR_STOP=1 -q -c \
        "BEGIN;
         WITH locked AS (SELECT id FROM cards FOR UPDATE) SELECT count(*) FROM locked;
         SELECT pg_sleep($1);
         COMMIT;" \
        >"$LOCKER_LOG" 2>&1 &
    LOCKER_PID=$!
}
unlock_cards() {  # fails if the locker itself failed
    local rc=0
    if [[ -n "$LOCKER_PID" ]]; then
        wait "$LOCKER_PID" 2>/dev/null || rc=$?
        LOCKER_PID=""
    fi
    # Belt and braces: end any locker still running (Ctrl-C mid-scenario).
    plain exec -T postgres psql -U authz -d authz_stack -q -c \
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity
         WHERE query LIKE '%WITH locked AS (SELECT id FROM cards FOR UPDATE)%'
           AND pid <> pg_backend_pid()" \
        >/dev/null 2>&1 || true
    return "$rc"
}

# True if the simulator's only complaint is the one this fault is meant to
# cause. At +300 ms the API serves about a tenth of its usual rate (32 slots,
# about 3.3 s a request), so most advice attempts are shed and sent again,
# and the simulator's rule for stand-in runs (at least half of advice
# attempts answered) calls the run overloaded. That rule is a proxy for "the
# run could still check things". Here the verdict checks that directly
# (every stand-in's advice recorded), so the overload alone is accepted:
# with no violation seen, both checker passes and both delivery checks at 0.
# A swipe-side OVERLOADED, any violation or any other failure still fails.
overloaded_by_design() {  # overloaded_by_design <simulate.log>
    grep -q '^OVERLOADED: only [0-9]*% of advice attempts' "$1" \
        && ! grep -q '^OVERLOADED: only [0-9]*% of swipe attempts' "$1" \
        && ! grep -q '^VIOLATIONS' "$1" \
        && grep -q '^== simulator exit 1, checker exits 0 and 0, delivery checks 0 and 0' "$1"
}

cleanup() {
    toxic_remove
    unlock_cards || true
}

run_scenario() {
    local name="$1" dir="$OUT/$1"
    rm -rf "$dir" simulator-runs/compose
    mkdir -p "$dir"
    local problems=()

    echo "== $name: bringing the stack up (api -> postgres-proxy -> postgres)"
    if ! compose up -d --wait --build >"$dir/up.log" 2>&1 \
        || ! compose build simulate >>"$dir/up.log" 2>&1; then
        echo "   the stack didn't come up (see $dir/up.log)" >&2
        return 2
    fi
    toxic_remove

    echo "   simulating ${SIM_SECONDS}s at ${SIM_RATE}/s on ${SIM_CARDS} cards, stand-in up to $STAND_IN_LIMIT_CENTS cents"
    local sim_started
    sim_started="$(now_utc)"
    SIM_SECONDS="$SIM_SECONDS" SIM_RATE="$SIM_RATE" SIM_CARDS="$SIM_CARDS" \
        SIM_STAND_IN_LIMIT_CENTS="$STAND_IN_LIMIT_CENTS" \
        compose run --rm --no-deps simulate >"$dir/simulate.log" 2>&1 &
    local sim=$!
    while [[ ! -s simulator-runs/compose/run.jsonl ]] && kill -0 "$sim" 2>/dev/null; do
        sleep 0.5
    done
    sleep "$FAULT_AT"

    local fault_on fault_off
    fault_on="$(now_utc)"
    LOCKER_LOG="$dir/locker.log"
    case "$name" in
        latency-300) toxic_add -a latency="$LATENCY_MS" ;;
        latency-300-up) toxic_add -a latency="$LATENCY_MS" -u ;;
        locked-cards) lock_cards "$LOCK_FOR" ;;
    esac
    case "$name" in
        locked-cards)
            # Returns when the locker's transaction ends.
            unlock_cards || problems+=("the locker failed (see $dir/locker.log)")
            fault_off="$(now_utc)" ;;
        *)
            sleep "$FAULT_FOR"
            fault_off="$(now_utc)"
            toxic_remove ;;
    esac
    echo "   fault on $fault_on, off $fault_off"

    wait "$sim"
    local status=$?
    [[ -d simulator-runs/compose ]] && cp -r simulator-runs/compose/. "$dir/"
    for svc in api postgres-proxy; do
        compose logs --no-log-prefix --since "$sim_started" "$svc" >"$dir/$svc.log" 2>&1
    done

    uv run --quiet python -m authz.simulator.pg_latency verdict \
        --run-log "$dir/run.jsonl" --api-log "$dir/api.log" \
        --fault-on "$fault_on" --fault-off "$fault_off" \
        --stand-in-limit-cents "$STAND_IN_LIMIT_CENTS" \
        --lock-timeout-ms "$LOCK_TIMEOUT_MS" --max-lag-seconds "$MAX_LAG" \
        $([[ "$name" == locked-cards ]] && echo --expect-db-timeouts) \
        >"$dir/verdict.txt" 2>&1
    local verdict=$?

    local checker
    checker="$(grep -E '^all rules hold|^(rule [0-9]+|policy) FAIL|^fallback|^== simulator exit|every event delivered' "$dir/simulate.log")"
    {
        echo "scenario: $name"
        echo "simulate_and_check exit: $status"
        echo "checker (from simulate.log):"
        echo "${checker:-  (no checker lines found)}" | sed 's/^/  /'
        echo
        echo "-- timeouts, fallback approvals, load shedding"
        cat "$dir/verdict.txt"
    } >"$dir/result.txt"
    if [[ "$status" -ne 0 ]] && overloaded_by_design "$dir/simulate.log"; then
        echo "note: the simulator flagged the run OVERLOADED on advice attempts" \
            "(most were shed and sent again), which is the fault this test" \
            "creates; accepted because nothing else failed and the verdict" \
            "found every stand-in's advice recorded" >>"$dir/result.txt"
    elif [[ "$status" -ne 0 ]]; then
        problems+=("simulate_and_check exited $status (see $dir/simulate.log)")
    fi
    [[ "$verdict" -eq 0 ]] || problems+=("the verdict failed (exit $verdict)")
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

case "${1:-latency-300}" in
    --list)
        for s in "${SCENARIOS[@]}"; do printf '%-16s %s\n' "${s%%|*}" "${s#*|}"; done
        exit 0 ;;
    -h|--help)
        sed -n '2,42p' "$SELF" | sed 's/^# \{0,1\}//'
        exit 0 ;;
esac
selected=("${@:-latency-300}")
[[ "${selected[0]}" == all ]] && selected=("${names[@]}")
for want in "${selected[@]}"; do
    [[ " ${names[*]} " == *" $want "* ]] || { echo "unknown scenario: $want (see --list)" >&2; exit 2; }
done
for tool in docker uv; do
    command -v "$tool" >/dev/null || { echo "needs $tool" >&2; exit 2; }
done

trap cleanup EXIT

mkdir -p "$OUT"
failed=()
for want in "${selected[@]}"; do
    run_scenario "$want"
    rc=$?
    [[ $rc -eq 2 ]] && { echo "FAIL: $want couldn't run"; exit 2; }
    [[ $rc -eq 0 ]] || failed+=("$want")
done

# Leave the stack as it was: the api talking to Postgres directly.
toxic_remove
plain up -d --wait >/dev/null 2>&1 || true
compose rm -sf postgres-proxy >/dev/null 2>&1 || true

echo
if [[ ${#failed[@]} -eq 0 ]]; then
    echo "PASS"
else
    echo "FAIL: ${failed[*]}"
    exit 1
fi
