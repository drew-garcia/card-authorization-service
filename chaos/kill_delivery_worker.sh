#!/usr/bin/env bash
# Failure test 1: kill a delivery worker mid-delivery (design-notes/bugs.md,
# "Failure test 1").
#
#   chaos/kill_delivery_worker.sh            # the test: scenario kill
#   chaos/kill_delivery_worker.sh all        # kill, kill-all, pause
#   chaos/kill_delivery_worker.sh pause      # any of them by name
#   chaos/kill_delivery_worker.sh --list
#
# Works from any directory (cd chaos && ./kill_delivery_worker.sh too).
#
# Each scenario is one `docker compose run --no-deps simulate` against the
# stack (a reset, swipes, both invariant checker passes, both delivery
# waits; exit 0 = pass). FAULT_AT seconds in, the script waits until a
# delivery worker has a request in flight at the fake receiver, so the
# fault lands mid-batch, applies the fault, waits DOWN_FOR seconds and
# brings the worker back (docker start / unpause), then waits for its
# heartbeat healthcheck. The receiver answers each delivery after DELAY_MS,
# so batches are long enough to land in.
#
# Then python -m authz.simulator.chaos compares the database with the
# receiver's counts. PASS needs, on top of the run's own exit code:
#   - zero events lost: every outbox event reached the receiver and every
#     delivery is delivered (none pending or dead);
#   - zero duplicated effects: applied == unique;
#   - kill: some events arrived twice (total > unique: the batch in flight
#     was sent but never committed), each at most once per kill, no more
#     than the killed workers could have had in flight. No redelivery means
#     the kill missed, and that is a FAIL (INCONCLUSIVE), not a pass;
#   - pause: no redelivery at all (the worker resumes and commits);
#   - the worker delivered again after it came back.
#
# Settings (environment): SIM_SECONDS (60), SIM_RATE (20: the simulator's
# own 50/s overloads this box, design-notes/load-testing.md), SIM_CARDS
# (200), FAULT_AT (20), DOWN_FOR (10), DELAY_MS (200: longer than a `docker
# kill` takes, so the request seen in flight is still in flight when the
# kill lands), OUT (simulator-runs/chaos). The last line printed is PASS or
# FAIL.

set -uo pipefail

# The script's own path, absolute: --help reads it after the cd below.
SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
cd "$(dirname "$0")/.."

SIM_SECONDS="${SIM_SECONDS:-60}"
SIM_RATE="${SIM_RATE:-20}"
SIM_CARDS="${SIM_CARDS:-200}"
FAULT_AT="${FAULT_AT:-20}"
DOWN_FOR="${DOWN_FOR:-10}"
DELAY_MS="${DELAY_MS:-200}"
OUT="${OUT:-simulator-runs/chaos}"
RECEIVER="http://127.0.0.1:${RECEIVER_PORT:-9000}"
# What one killed worker can have sent but not committed: its threads x a
# batch (DELIVERY_CONCURRENCY x DELIVERY_BATCH_SIZE, settings.py's defaults).
PER_WORKER_IN_FLIGHT=$((8 * 50))

compose() { docker compose -f docker-compose.yml "$@"; }

# name | what it does
SCENARIOS=(
    "kill|docker kill one delivery worker mid-request, then docker start it"
    "kill-all|docker kill every delivery worker at once, then start them"
    "pause|docker pause one worker mid-request (frozen, connection open), then unpause"
)

now_utc() { date -u +%Y-%m-%dT%H:%M:%S.%3NZ; }
stats() { curl -sf --max-time 3 "$RECEIVER/stats"; }

psql_stack() {
    compose exec -T postgres psql -U authz -d authz_stack -At -v ON_ERROR_STOP=1 -c "$1"
}

# The container (by id) whose worker has a request in flight right now; the
# /stats that showed it goes to <file>. The User-Agent is
# authz-delivery/<hostname>-<pid>, and a container's hostname is its short
# id. Hostnames are looked up once, before polling: the caller kills as soon
# as this returns, and every millisecond between seeing the request and the
# kill is a chance for it to finish. Polls for up to 30 s.
busy_worker() {  # busy_worker <file> <ids...>
    local file="$1" end=$((SECONDS + 30)) s id
    shift
    local -A host_of=()
    for id in "$@"; do host_of[$id]="$(docker inspect -f '{{.Config.Hostname}}' "$id")"; done
    while ((SECONDS < end)); do
        s="$(stats)" || { sleep 0.05; continue; }
        for id in "$@"; do
            if jq -e --arg p "authz-delivery/${host_of[$id]}-" \
                'any(.in_flight | keys[]; startswith($p))' <<<"$s" >/dev/null; then
                printf '%s\n' "$s" >"$file"
                echo "$id"
                return 0
            fi
        done
        sleep 0.02
    done
    return 1
}

wait_healthy() {  # wait_healthy <id>: seconds it took, or fails after 90 s
    local id="$1" start=$SECONDS
    while ((SECONDS - start < 90)); do
        [[ "$(docker inspect -f '{{.State.Health.Status}}' "$id" 2>/dev/null)" == healthy ]] \
            && { echo $((SECONDS - start)); return 0; }
        sleep 0.5
    done
    return 1
}

# Transactions a delivery worker holds open, from Postgres's side: count
# and the oldest one's age. A frozen worker keeps its batch's row locks and
# its endpoint slot for as long as these stay open.
open_transactions() {  # open_transactions <container id>
    local ip
    ip="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$1")"
    psql_stack "SELECT count(*) || ' open, oldest '
                       || COALESCE(round(extract(epoch FROM max(now() - xact_start))::numeric, 1)::text, '-') || ' s'
                FROM pg_stat_activity
                WHERE datname = 'authz_stack' AND client_addr = '$ip'
                  AND state LIKE 'idle in transaction%'"
}

run_scenario() {
    local name="$1" dir="$OUT/$1"
    rm -rf "$dir" simulator-runs/compose
    mkdir -p "$dir"
    local problems=()

    echo "== $name: bringing the stack up (receiver delay ${DELAY_MS} ms)"
    if ! FAKE_CUSTOMER_DELAY_MS="$DELAY_MS" compose up -d --wait --build >"$dir/up.log" 2>&1 \
        || ! compose build simulate >>"$dir/up.log" 2>&1; then
        echo "   the stack didn't come up (see $dir/up.log)" >&2
        return 2
    fi
    local all_ids
    all_ids="$(compose ps -q delivery | sort)"
    if [[ -z "$all_ids" ]]; then
        echo "   no delivery workers are running" >&2
        return 2
    fi

    echo "   simulating ${SIM_SECONDS}s${SIM_RATE:+ at ${SIM_RATE}/s}${SIM_CARDS:+ on ${SIM_CARDS} cards}"
    # --no-deps: otherwise compose would start a killed worker again itself.
    SIM_SECONDS="$SIM_SECONDS" SIM_RATE="$SIM_RATE" SIM_CARDS="$SIM_CARDS" \
        compose run --rm --no-deps simulate >"$dir/simulate.log" 2>&1 &
    local sim=$!
    while [[ ! -s simulator-runs/compose/run.jsonl ]] && kill -0 "$sim" 2>/dev/null; do
        sleep 0.5
    done
    sleep "$FAULT_AT"

    local target targets fault_at
    # Unquoted $all_ids: one argument per container id.
    # shellcheck disable=SC2086
    if ! target="$(busy_worker "$dir/stats-at-fault.json" $all_ids)"; then
        echo "   no worker had a request in flight within 30 s" | tee "$dir/no-target.txt"
        problems+=("no worker was ever mid-request: nothing to kill")
        wait "$sim"
        report "$dir" "${problems[@]}"
        return
    fi
    if [[ "$name" == kill-all ]]; then targets="$all_ids"; else targets="$target"; fi
    fault_at="$(now_utc)"
    # shellcheck disable=SC2086
    case "$name" in
        kill|kill-all) docker kill $targets >/dev/null ;;
        pause) docker pause $targets >/dev/null ;;
    esac
    local faults
    faults="$(wc -w <<<"$targets")"
    local in_flight
    in_flight="$(jq -c '.in_flight' "$dir/stats-at-fault.json")"
    echo "   $name at $fault_at: $(for t in $targets; do docker inspect -f '{{.Name}}' "$t"; done | tr '\n' ' ')(in flight then: $in_flight)"

    # Docker's own restart policy (unless-stopped): does it bring a killed
    # container back by itself? Recorded, not relied on.
    sleep 3
    local self_restarted=""
    for t in $targets; do
        self_restarted+="$(docker inspect -f '{{.Name}} running={{.State.Running}} paused={{.State.Paused}} restarts={{.RestartCount}}' "$t"); "
    done
    echo "   3 s later: $self_restarted"
    local held=""
    if [[ "$name" == pause ]]; then
        held="$(open_transactions "$target")"
        echo "   the frozen worker's transactions in Postgres: $held"
    fi

    sleep "$((DOWN_FOR > 3 ? DOWN_FOR - 3 : 0))"
    if [[ "$name" == pause ]]; then
        local held_late
        held_late="$(open_transactions "$target")"
        echo "   ...and just before unpausing: $held_late"
        held+=" | before unpause: $held_late"
        docker unpause $targets >/dev/null
    else
        docker start $targets >/dev/null
    fi
    local back_at healthy_after="" t s
    back_at="$(now_utc)"
    for t in $targets; do
        if ! s="$(wait_healthy "$t")"; then
            problems+=("$(docker inspect -f '{{.Name}}' "$t") not healthy 90 s after restart")
        else
            healthy_after+="${s}s "
        fi
    done
    stats >"$dir/stats-at-restart.json"
    echo "   back at $back_at, healthy after: ${healthy_after:--}"

    wait "$sim"
    local status=$?
    [[ -d simulator-runs/compose ]] && cp -r simulator-runs/compose/. "$dir/"
    for t in $targets; do
        docker logs "$t" >"$dir/worker-$(docker inspect -f '{{.Config.Hostname}}' "$t").log" 2>&1
    done

    local mode=kill
    [[ "$name" == pause ]] && mode=pause
    local host_args=()
    for t in $targets; do host_args+=(--target-host "$(docker inspect -f '{{.Config.Hostname}}' "$t")"); done
    compose run --rm --no-deps -T --entrypoint "" simulate \
        uv run python -m authz.simulator.chaos verdict \
        --receiver-url http://receiver:9000 --mode "$mode" --faults "$faults" \
        --max-resend "$((faults * PER_WORKER_IN_FLIGHT))" "${host_args[@]}" \
        --restart-stats "/app/$dir/stats-at-restart.json" \
        >"$dir/verdict.txt" 2>"$dir/verdict.err"
    local verdict=$?
    # compose's own "Container ... Created" lines go to stderr; keep them out
    # of the report unless the verdict couldn't run.
    [[ $verdict -eq 2 ]] && cat "$dir/verdict.err" >>"$dir/verdict.txt"
    {
        echo "scenario: $name"
        echo "fault at: $fault_at  back at: $back_at  healthy after: ${healthy_after:--}"
        echo "targets: $(for t in $targets; do docker inspect -f '{{.Name}}' "$t"; done | tr '\n' ' ')"
        echo "in flight at the fault: $in_flight"
        echo "3 s after the fault: $self_restarted"
        [[ -n "$held" ]] && echo "open transactions while frozen: $held"
        echo "simulate_and_check exit: $status"
        echo
        cat "$dir/verdict.txt"
    } >"$dir/result.txt"
    [[ "$status" -eq 0 ]] || problems+=("simulate_and_check exited $status (see $dir/simulate.log)")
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

case "${1:-kill}" in
    --list)
        for s in "${SCENARIOS[@]}"; do printf '%-10s %s\n' "${s%%|*}" "${s#*|}"; done
        exit 0 ;;
    -h|--help)
        sed -n '2,35p' "$SELF" | sed 's/^# \{0,1\}//'
        exit 0 ;;
esac
selected=("${@:-kill}")
[[ "${selected[0]}" == all ]] && selected=("${names[@]}")
for want in "${selected[@]}"; do
    [[ " ${names[*]} " == *" $want "* ]] || { echo "unknown scenario: $want (see --list)" >&2; exit 2; }
done
for tool in docker jq curl; do
    command -v "$tool" >/dev/null || { echo "needs $tool" >&2; exit 2; }
done

mkdir -p "$OUT"
failed=()
for want in "${selected[@]}"; do
    run_scenario "$want"
    rc=$?
    [[ $rc -eq 2 ]] && { echo "FAIL: $want couldn't run"; exit 2; }
    [[ $rc -eq 0 ]] || failed+=("$want")
done

# Leave the stack as it was: every worker running, the receiver without delay.
compose up -d --wait >/dev/null 2>&1 || true

echo
if [[ ${#failed[@]} -eq 0 ]]; then
    echo "PASS"
else
    echo "FAIL: ${failed[*]}"
    exit 1
fi
