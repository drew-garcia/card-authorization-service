#!/usr/bin/env bash
# Failure test 2: restart Postgres under load (design-notes/bugs.md,
# "Failure test 2").
#
#   chaos/restart_postgres.sh                # the test: scenario restart
#   chaos/restart_postgres.sh all            # every scenario below
#   chaos/restart_postgres.sh stop pause     # any of them by name
#   chaos/restart_postgres.sh --list
#
# Works from any directory (cd chaos && ./restart_postgres.sh too).
#
# Each scenario is one `docker compose run --no-deps simulate` against the
# stack (a reset, swipes, both invariant checker passes, both delivery
# waits; exit 0 = pass). FAULT_AT seconds in, the script takes Postgres
# away (restart, stop, kill or pause), brings it back, and writes down when
# it did: the fault, the container back, and Postgres accepting connections
# (pg_isready, polled every 0.2 s). A poll of the API's /readyz every 0.1 s
# runs alongside.
#
# Then two verdicts:
#   - python -m authz.simulator.pg_recovery lines the simulator's run log up
#     with those moments: the recovery time (Postgres ready to the API
#     serving every request again, at most MAX_LAG seconds), the outage
#     clients saw, and any request that failed after Postgres was ready (a
#     dropped pooled connection reaching a request: pool pre-ping should
#     stop that, so it fails the run; the restart-no-preping control only
#     reports it);
#   - python -m authz.simulator.chaos --mode restart: no webhook event lost,
#     no effect duplicated (a delivery whose COMMIT the restart cut off is
#     resent, within bounds).
# PASS needs both, and the run's own exit code (the invariant checker).
#
# Under steady load the outage itself clears every API process's pool (the
# first dead connection a process meets makes SQLAlchemy drop all of its
# pooled ones), so the restart-no-preping control passes too. Pre-ping
# matters to a process that served nothing while Postgres was away; the
# idle-restart pair tests exactly that, without the simulator: fill the
# pools with a burst, restart Postgres while the API is idle, then send
# BURST requests (GET /cards/<unknown id>: one query, a 404) and count the
# ones that failed. With pre-ping: none, or FAIL. Without: reported.
#
# Settings (environment): SIM_SECONDS (60), SIM_RATE (10: this measures
# recovery, not capacity; the 4-vCPU box sheds and times out on its own past
# about 12/s, design-notes/load-testing.md), SIM_CARDS (200),
# FAULT_AT (20), DOWN_FOR (10: how long stop and pause keep Postgres away),
# MAX_LAG (5), BURST (400), OUT (simulator-runs/chaos-postgres). Last line:
# PASS or FAIL.

set -uo pipefail

# The script's own path, absolute: --help reads it after the cd below.
SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
cd "$(dirname "$0")/.."

SIM_SECONDS="${SIM_SECONDS:-60}"
SIM_RATE="${SIM_RATE:-10}"
SIM_CARDS="${SIM_CARDS:-200}"
FAULT_AT="${FAULT_AT:-20}"
DOWN_FOR="${DOWN_FOR:-10}"
MAX_LAG="${MAX_LAG:-5}"
BURST="${BURST:-400}"
OUT="${OUT:-simulator-runs/chaos-postgres}"
API="http://127.0.0.1:${API_PORT:-8080}"
# What the delivery workers can have sent but not committed when Postgres
# went: replicas x threads x batch (settings.py's defaults).
MAX_RESEND=$((${DELIVERY_REPLICAS:-2} * 8 * 50))

compose() { docker compose -f docker-compose.yml "$@"; }

# name | what it does
SCENARIOS=(
    "restart|docker compose restart postgres: a clean fast shutdown, then start"
    "stop|stop postgres, wait DOWN_FOR seconds, start it"
    "kill|SIGKILL postgres (a crash: WAL recovery on start), start it at once"
    "pause|freeze postgres for DOWN_FOR seconds (connections open, no answers)"
    "restart-no-preping|restart, with the API's pool pre-ping off (the control)"
    "idle-restart|restart while the API is idle, then a burst onto its stale pool"
    "idle-restart-no-preping|idle-restart with pre-ping off (the control)"
)
# Any well-formed card ID nobody has: GET /cards/<it> runs one query, then 404s.
PROBE_CARD=00000000-0000-4000-8000-000000000000

now_utc() { date -u +%Y-%m-%dT%H:%M:%S.%3NZ; }

pg_ready() {
    compose exec -T postgres pg_isready -U authz -d authz_stack -q >/dev/null 2>&1
}

# Waits for Postgres to accept connections; prints when it first did.
wait_pg_ready() {  # fails after 120 s
    local end=$((SECONDS + 120))
    while ((SECONDS < end)); do
        pg_ready && { now_utc; return 0; }
        sleep 0.2
    done
    return 1
}

# When Postgres last logged "ready to accept connections" after <since>, as
# an ISO time; empty if it didn't. Its log lines start with
# "2026-12-11 22:26:07.812 UTC" (the image's log_timezone is UTC).
pg_logged_ready() {  # pg_logged_ready <postgres.log> <since>
    local since="${2%Z}"
    awk -v since="${since/T/ }" '/ready to accept connections/ && $3 == "UTC" {
            ts = $1 " " $2
            if (ts > since) last = ts
        }
        END { if (last != "") { sub(" ", "T", last); print last "Z" } }' "$1"
}

# /readyz every 0.1 s, "<time> <status>" per line (000: no answer), until
# the file named by $2 exists.
poll_readyz() {  # poll_readyz <log> <stop file>
    while [[ ! -e "$2" ]]; do
        printf '%s %s\n' "$(now_utc)" \
            "$(curl -s -o /dev/null -w '%{http_code}' --max-time 1 "$API/readyz")" >>"$1"
        sleep 0.1
    done
}

# <n> GET /cards/<unknown> requests, <concurrency> at a time; one HTTP
# status per line in <out> (000: no answer).
burst() {  # burst <n> <concurrency> <out>
    local key
    key=$(compose exec -T api cat /run/api-keys/api_reader_key)
    seq "$1" | xargs -P "$2" -I{} \
        curl -s -H "Authorization: Bearer $key" -o /dev/null -w '%{http_code}\n' --max-time 3 "$API/cards/$PROBE_CARD" >"$3"
}

statuses() {  # statuses <file>: "404 x396, 500 x4"
    sort "$1" | uniq -c | awk '{printf "%s%s x%s", sep, $2, $1; sep=", "}'
}

# Leaves Postgres running and unpaused, whatever a scenario did to it.
postgres_back() {
    [[ "$(docker inspect -f '{{.State.Paused}}' "$(compose ps -aq postgres)" 2>/dev/null)" == true ]] \
        && compose unpause postgres >/dev/null 2>&1
    compose start postgres >/dev/null 2>&1
}

run_scenario() {
    local name="$1" dir="$OUT/$1"
    rm -rf "$dir" simulator-runs/compose
    mkdir -p "$dir"
    local problems=()

    local preping=true
    [[ "$name" == restart-no-preping ]] && preping=false
    echo "== $name: bringing the stack up (pool pre-ping $preping)"
    postgres_back
    # A changed DB_POOL_PRE_PING recreates the api container.
    if ! DB_POOL_PRE_PING="$preping" compose up -d --wait --build >"$dir/up.log" 2>&1 \
        || ! compose build simulate >>"$dir/up.log" 2>&1; then
        echo "   the stack didn't come up (see $dir/up.log)" >&2
        return 2
    fi

    echo "   simulating ${SIM_SECONDS}s at ${SIM_RATE}/s on ${SIM_CARDS} cards"
    local sim_started
    sim_started="$(now_utc)"
    # --no-deps: compose would otherwise touch the stack's services itself.
    SIM_SECONDS="$SIM_SECONDS" SIM_RATE="$SIM_RATE" SIM_CARDS="$SIM_CARDS" \
        compose run --rm --no-deps simulate >"$dir/simulate.log" 2>&1 &
    local sim=$!
    while [[ ! -s simulator-runs/compose/run.jsonl ]] && kill -0 "$sim" 2>/dev/null; do
        sleep 0.5
    done
    local stop_poll="$dir/.stop-poll"
    poll_readyz "$dir/readyz.log" "$stop_poll" &
    local poller=$!
    sleep "$FAULT_AT"

    local fault_at pg_back_at pg_ready_at
    fault_at="$(now_utc)"
    case "$name" in
        restart|restart-no-preping) compose restart postgres >/dev/null 2>&1 ;;
        stop)
            compose stop postgres >/dev/null 2>&1
            sleep "$DOWN_FOR"
            compose start postgres >/dev/null 2>&1 ;;
        kill)
            compose kill postgres >/dev/null 2>&1
            compose start postgres >/dev/null 2>&1 ;;
        pause)
            compose pause postgres >/dev/null 2>&1
            sleep "$DOWN_FOR"
            compose unpause postgres >/dev/null 2>&1 ;;
    esac
    pg_back_at="$(now_utc)"
    if ! pg_ready_at="$(wait_pg_ready)"; then
        problems+=("Postgres didn't accept connections within 120 s of coming back")
        pg_ready_at="$pg_back_at"
    fi
    echo "   $name at $fault_at; postgres back $pg_back_at, ready $pg_ready_at"

    wait "$sim"
    local status=$?
    touch "$stop_poll"
    wait "$poller"
    rm -f "$stop_poll"
    [[ -d simulator-runs/compose ]] && cp -r simulator-runs/compose/. "$dir/"
    for svc in api delivery postgres; do
        compose logs --no-log-prefix --since "$sim_started" "$svc" >"$dir/$svc.log" 2>&1
    done
    # Postgres logs the moment it accepts connections, to the millisecond;
    # the pg_isready poll goes through `compose exec` and lands up to a
    # second later. Use the log's time when there is one (a pause has none:
    # Postgres never restarted, so the poll stands).
    # A paused Postgres never restarts: it is ready the moment it is thawed.
    local polled_ready_at="$pg_ready_at" logged_ready_at
    logged_ready_at="$(pg_logged_ready "$dir/postgres.log" "$fault_at")"
    if [[ -n "$logged_ready_at" ]]; then
        pg_ready_at="$logged_ready_at"
    elif [[ "$name" == pause ]]; then
        pg_ready_at="$pg_back_at"
    fi

    uv run --quiet python -m authz.simulator.pg_recovery verdict \
        --run-log "$dir/run.jsonl" --readyz-log "$dir/readyz.log" \
        --fault-at "$fault_at" --pg-back-at "$pg_back_at" --pg-ready-at "$pg_ready_at" \
        --max-lag-seconds "$MAX_LAG" \
        $([[ "$preping" == false ]] && echo --allow-failures-after-ready) \
        >"$dir/recovery.txt" 2>&1
    local recovery=$?

    compose run --rm --no-deps -T --entrypoint "" simulate \
        uv run python -m authz.simulator.chaos verdict \
        --receiver-url http://receiver:9000 --mode restart --faults 1 \
        --max-resend "$MAX_RESEND" \
        >"$dir/delivery-verdict.txt" 2>"$dir/delivery-verdict.err"
    local delivery=$?
    [[ $delivery -eq 2 ]] && cat "$dir/delivery-verdict.err" >>"$dir/delivery-verdict.txt"

    # What the logs say happened: requests the API failed, and how loudly
    # the workers complained while Postgres was away.
    # "request failed" is a traceback (an error nothing handled);
    # "database unavailable" is api/errors.py answering a lost connection.
    local api_failed api_unavailable batch_failed
    api_failed="$(grep -c '"request failed"' "$dir/api.log")"
    api_unavailable="$(grep -c '"database unavailable"' "$dir/api.log")"
    batch_failed="$(grep -c 'delivery batch failed' "$dir/delivery.log")"
    {
        echo "scenario: $name (pool pre-ping $preping)"
        echo "fault at: $fault_at  postgres back: $pg_back_at  ready: $pg_ready_at" \
            "(logged: ${logged_ready_at:--}, polled: $polled_ready_at)"
        echo "simulate_and_check exit: $status"
        echo "api log lines: 'request failed' $api_failed, 'database unavailable' $api_unavailable;" \
            "delivery 'batch failed' log lines: $batch_failed"
        echo
        echo "-- recovery"
        cat "$dir/recovery.txt"
        echo
        echo "-- webhooks"
        cat "$dir/delivery-verdict.txt"
    } >"$dir/result.txt"
    [[ "$status" -eq 0 ]] || problems+=("simulate_and_check exited $status (see $dir/simulate.log)")
    [[ "$recovery" -eq 0 ]] || problems+=("the recovery verdict failed (exit $recovery)")
    [[ "$delivery" -eq 0 ]] || problems+=("the delivery verdict failed (exit $delivery)")
    report "$dir" ${problems[@]+"${problems[@]}"}
}

run_idle_scenario() {
    local name="$1" dir="$OUT/$1"
    rm -rf "$dir"
    mkdir -p "$dir"
    local problems=()
    local preping=true
    [[ "$name" == idle-restart-no-preping ]] && preping=false
    echo "== $name: bringing the stack up (pool pre-ping $preping)"
    postgres_back
    if ! DB_POOL_PRE_PING="$preping" compose up -d --wait --build >"$dir/up.log" 2>&1; then
        echo "   the stack didn't come up (see $dir/up.log)" >&2
        return 2
    fi
    # Fill every API process's pool: 40 at a time is past the 4 x 8
    # in-flight cap, so each process holds as many connections as it can.
    burst "$BURST" 40 "$dir/warm.txt"
    local fault_at pg_ready_at after_at
    fault_at="$(now_utc)"
    compose restart postgres >/dev/null 2>&1
    if ! pg_ready_at="$(wait_pg_ready)"; then
        echo "   Postgres didn't come back within 120 s" >&2
        return 2
    fi
    # At once: the compose healthcheck's /readyz (every 5 s) would clear
    # one process's pool if it got there first.
    after_at="$(now_utc)"
    burst "$BURST" 16 "$dir/after.txt"
    compose logs --no-log-prefix --since "$fault_at" postgres >"$dir/postgres.log" 2>&1
    local failed shed
    failed="$(grep -cvE '^(404|503)$' "$dir/after.txt")"
    shed="$(grep -c '^503$' "$dir/after.txt")"
    {
        echo "scenario: $name (pool pre-ping $preping)"
        echo "restart at: $fault_at  postgres ready: $pg_ready_at  burst at: $after_at"
        echo "warm-up burst: $(statuses "$dir/warm.txt")"
        echo "burst after the restart: $(statuses "$dir/after.txt")"
        echo "failed after Postgres was back: $failed of $BURST ($shed shed, not counted)"
    } >"$dir/result.txt"
    if [[ "$preping" == true && "$failed" -ne 0 ]]; then
        problems+=("$failed requests met a dead pooled connection with pre-ping on")
    fi
    if [[ "$preping" == false && "$failed" -eq 0 ]]; then
        echo "note: no request failed without pre-ping: the healthcheck may have cleared the pools first" >>"$dir/result.txt"
    fi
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

case "${1:-restart}" in
    --list)
        for s in "${SCENARIOS[@]}"; do printf '%-24s %s\n' "${s%%|*}" "${s#*|}"; done
        exit 0 ;;
    -h|--help)
        sed -n '2,47p' "$SELF" | sed 's/^# \{0,1\}//'
        exit 0 ;;
esac
selected=("${@:-restart}")
[[ "${selected[0]}" == all ]] && selected=("${names[@]}")
for want in "${selected[@]}"; do
    [[ " ${names[*]} " == *" $want "* ]] || { echo "unknown scenario: $want (see --list)" >&2; exit 2; }
done
for tool in docker curl uv; do
    command -v "$tool" >/dev/null || { echo "needs $tool" >&2; exit 2; }
done

mkdir -p "$OUT"
failed=()
for want in "${selected[@]}"; do
    if [[ "$want" == idle-* ]]; then run_idle_scenario "$want"; else run_scenario "$want"; fi
    rc=$?
    [[ $rc -eq 2 ]] && { echo "FAIL: $want couldn't run"; exit 2; }
    [[ $rc -eq 0 ]] || failed+=("$want")
done

# Leave the stack as it was: Postgres up, the API with pre-ping on.
postgres_back
compose up -d --wait >/dev/null 2>&1 || true

echo
if [[ ${#failed[@]} -eq 0 ]]; then
    echo "PASS"
else
    echo "FAIL: ${failed[*]}"
    exit 1
fi
