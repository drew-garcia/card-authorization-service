#!/usr/bin/env bash
# Failure bug bash: simulate while Redis is stopped, killed, paused or slow,
# then check (design-notes/bugs.md, "Failure bug bash").
#
#   scripts/redis_fault_bash.sh all          # every scenario, one after another
#   scripts/redis_fault_bash.sh stop pause   # just these
#   scripts/redis_fault_bash.sh --list
#
# Each scenario is one `docker compose run --no-deps simulate` (a reset, the
# simulator, both checker passes, both delivery checks; exit 0 = pass) with a
# fault applied FAULT_AT seconds after the simulator starts and removed
# FAULT_FOR seconds later. The stack runs with docker-compose.faults.yml, so
# the api reaches Redis through Toxiproxy (service redis-proxy) and the
# latency scenarios slow only the velocity checks.
#
# On top of the run's own exit code, the script checks the fail-open policy
# against Postgres, using the wall-clock times it applied and removed the
# fault (the containers share the host's clock):
#   - before the fault, no approval is flagged velocity_unchecked;
#   - during a full outage (stop, kill, pause, black hole), every approval
#     is flagged;
#   - from RECOVERY_SECONDS after the fault, none is: the breaker closed;
#   - and from then on no unflagged approval takes a card over 5 in its
#     window, counting the outage's flagged approvals: they were backfilled
#     into the windows (services/velocity_backfill.py).
#
# --no-deps matters: without it, compose would start a stopped Redis again,
# through api -> redis (service_healthy).
#
# Settings (environment): SIM_SECONDS (60), SIM_RATE (20), SIM_CARDS (200),
# FAULT_AT (15), FAULT_FOR (15), RECOVERY_SECONDS (15), OUT
# (simulator-runs/redis-faults). The velocity limits are the stack's
# defaults (5 per 10 minutes, $500 a day), so they bite in the healthy
# phases: with 200 cards, a card gets about 6 swipes a minute.

set -uo pipefail

cd "$(dirname "$0")/.."

SIM_SECONDS="${SIM_SECONDS:-60}"
SIM_RATE="${SIM_RATE:-20}"
SIM_CARDS="${SIM_CARDS:-200}"
FAULT_AT="${FAULT_AT:-15}"
FAULT_FOR="${FAULT_FOR:-15}"
RECOVERY_SECONDS="${RECOVERY_SECONDS:-15}"
# The stack's defaults (docker-compose.yml); this script doesn't change them.
VELOCITY_MAX_AUTHORIZATIONS=5
VELOCITY_WINDOW_SECONDS=600
OUT="${OUT:-simulator-runs/redis-faults}"

faults=(-f docker-compose.yml -f docker-compose.faults.yml)
compose() { docker compose "${faults[@]}" "$@"; }
plain() { docker compose -f docker-compose.yml "$@"; }

# name | what it does | whole outage? (every approval in the window flagged)
SCENARIOS=(
    "baseline|no fault, through the proxy|no"
    "stop|docker compose stop redis, then start|yes"
    "stop-direct|the same, without the proxy (the Docker DNS path)|yes"
    "kill|docker compose kill redis (SIGKILL), then start|yes"
    "pause|docker compose pause redis, then unpause|yes"
    "paused-reset|Redis paused before the run and through it|yes"
    "latency-20|20 ms on every Redis answer, the whole run|no"
    "latency-50-jitter|50 ms +- 10 ms on every answer|no"
    "latency-200-down|200 ms on answers: the script runs, the answer is late|no"
    "latency-200-up|200 ms on requests: the script runs after the client gave up|no"
    "blackhole|timeout toxic: connections accepted, nothing ever comes back|yes"
)

now_utc() { date -u +%Y-%m-%dT%H:%M:%S.%3NZ; }

psql_stack() {
    plain exec -T postgres psql -U authz -d authz_stack -At -v ON_ERROR_STOP=1 -c "$1"
}

toxic_add() {  # toxic_add <type> [cli args...]
    local type="$1"; shift
    compose exec -T redis-proxy /toxiproxy-cli toxic add -n fault -t "$type" "$@" redis >/dev/null
}
toxic_remove() {
    compose exec -T redis-proxy /toxiproxy-cli toxic remove -n fault redis >/dev/null 2>&1 || true
}

# Applied FAULT_AT s after the simulator starts. Whole-run toxics go on before.
fault_on() {
    case "$1" in
        stop|stop-direct) compose stop redis >/dev/null 2>&1 ;;
        kill) compose kill redis >/dev/null 2>&1 ;;
        pause) compose pause redis >/dev/null 2>&1 ;;
        latency-200-down) toxic_add latency -a latency=200 ;;
        latency-200-up) toxic_add latency -a latency=200 -u ;;
        blackhole) toxic_add timeout -a timeout=0 ;;
    esac
}
fault_off() {
    case "$1" in
        stop|stop-direct|kill) compose start redis >/dev/null 2>&1 ;;
        pause|paused-reset) compose unpause redis >/dev/null 2>&1 ;;
        latency-*|blackhole) toxic_remove ;;
    esac
}
# Faults that span the whole run, applied before the simulate container starts.
fault_before() {
    case "$1" in
        paused-reset) compose pause redis >/dev/null 2>&1 ;;
        latency-20) toxic_add latency -a latency=20 ;;
        latency-50-jitter) toxic_add latency -a latency=50 -a jitter=10 ;;
    esac
}
windowed() {
    case "$1" in
        stop|stop-direct|kill|pause|latency-200-down|latency-200-up|blackhole) return 0 ;;
        *) return 1 ;;
    esac
}

bring_up() {  # bring_up <with proxy: yes|no>
    # Leave Redis running and unpaused whatever a previous scenario did.
    plain unpause redis >/dev/null 2>&1 || true
    plain start redis >/dev/null 2>&1 || true
    if [[ "$1" == yes ]]; then
        compose up -d --wait --build >/dev/null || return 1
        toxic_remove
    else
        # Recreates the api with REDIS_URL pointing at redis again.
        plain up -d --wait --build >/dev/null || return 1
    fi
    plain build simulate >/dev/null || return 1
}

run_scenario() {
    local name="$1" outage="$2"
    local dir="$OUT/$name"
    rm -rf "$dir" simulator-runs/compose
    mkdir -p "$dir"
    local proxy=yes
    [[ "$name" == stop-direct ]] && proxy=no
    echo "== $name: bringing the stack up (proxy: $proxy)"
    if ! bring_up "$proxy"; then
        echo "   the stack didn't come up" >&2
        return 2
    fi

    # Four times per fault: just before and just after the command that
    # starts it, and the same for the one that ends it. "Before the fault"
    # is up to on_begin; the outage is from on_done to off_begin (docker
    # compose stop can take a second or more, and swipes go on meanwhile);
    # recovery counts from off_done.
    local on_begin="" on_done="" off_begin="" off_done="" started
    case "$name" in
        paused-reset|latency-20|latency-50-jitter)
            on_begin="$(now_utc)"; fault_before "$name"; on_done="$(now_utc)" ;;
    esac

    started="$(now_utc)"
    echo "   simulating ${SIM_SECONDS}s at ${SIM_RATE}/s on ${SIM_CARDS} cards (from $started)"
    SIM_SECONDS="$SIM_SECONDS" SIM_RATE="$SIM_RATE" SIM_CARDS="$SIM_CARDS" \
        compose run --rm --no-deps simulate >"$dir/simulate.log" 2>&1 &
    local sim=$!

    # The simulator writes its log once the reset is done and it has started.
    local waited=0
    while [[ ! -s simulator-runs/compose/run.jsonl ]] && kill -0 "$sim" 2>/dev/null; do
        sleep 0.5
        waited=$((waited + 1))
        # paused-reset: the reset is what's being tested. Give up after 2
        # minutes, which is the bug (it used to wait forever).
        if [[ "$name" == paused-reset && $waited -ge 240 ]]; then
            echo "   the reset is still stuck after 120 s with Redis paused" | tee "$dir/stuck.txt"
            off_begin="$(now_utc)"; fault_off "$name"; off_done="$(now_utc)"
            break
        fi
    done
    local sim_started
    sim_started="$(now_utc)"

    if windowed "$name"; then
        sleep "$FAULT_AT"
        on_begin="$(now_utc)"; fault_on "$name"; on_done="$(now_utc)"
        echo "   fault on: $on_begin .. $on_done"
        sleep "$FAULT_FOR"
        off_begin="$(now_utc)"; fault_off "$name"; off_done="$(now_utc)"
        echo "   fault off: $off_begin .. $off_done"
    fi

    wait "$sim"
    local status=$?
    # Whole-run faults come off once the run is over (paused-reset: after
    # the reset gave up and the run went on with Redis paused throughout).
    if [[ -z "$off_done" && -n "$on_done" ]]; then
        off_begin="$(now_utc)"; fault_off "$name"; off_done="$(now_utc)"
    fi
    [[ -d simulator-runs/compose ]] && cp -r simulator-runs/compose/. "$dir/"

    report "$name" "$outage" "$status" "$sim_started" "$dir" \
        "$on_begin" "$on_done" "$off_begin" "$off_done"
}

# Every slot left in the windows, joined with the decision of the swipe that
# holds it. Only approvals should hold one: a slot held by a decline is
# leaked (the card declines sooner than it should for 10 minutes), and one
# with no authorization at all is a swipe that never committed.
slot_decisions() {
    local ids
    ids="$(plain exec -T redis sh -c \
        'redis-cli --scan --pattern "velocity:*:times" | while read -r k; do redis-cli zrange "$k" 0 -1; done' \
        2>/dev/null | grep -v '^$' | sed "s/'/''/g; s/.*/('&')/" | paste -sd, -)"
    if [[ -z "$ids" ]]; then
        echo "none (or Redis unreachable)"
        return
    fi
    psql_stack "SELECT holder || ': ' || count(*)
                FROM (SELECT COALESCE(a.decision || COALESCE(' ' || a.decline_reason, ''),
                                      'no authorization') AS holder
                      FROM (VALUES $ids) AS s(id)
                      LEFT JOIN authorizations a ON a.network_request_id = s.id) x
                GROUP BY holder ORDER BY holder"
}

report() {
    local name="$1" outage="$2" status="$3" sim_started="$4" dir="$5"
    local on_begin="$6" on_done="$7" off_begin="$8" off_done="$9"
    local problems=()
    [[ -f "$dir/stuck.txt" ]] && problems+=("$(cat "$dir/stuck.txt" | sed 's/^ *//')")
    {
        echo "scenario: $name"
        echo "simulate_and_check exit: $status"
        echo "simulator started: $sim_started"
        echo "fault on: ${on_begin:--} .. ${on_done:--}  off: ${off_begin:--} .. ${off_done:--}"
        echo
        echo "per 5 s (since the first swipe): approved | flagged | velocity_exceeded | insufficient_funds"
        psql_stack "
            WITH t0 AS (SELECT min(created_at) AS t FROM authorizations)
            SELECT format('%s-%ss  %s | %s | %s | %s',
                   b * 5, b * 5 + 5,
                   count(*) FILTER (WHERE decision = 'approved'),
                   count(*) FILTER (WHERE review_reason = 'velocity_unchecked'),
                   count(*) FILTER (WHERE decline_reason = 'velocity_exceeded'),
                   count(*) FILTER (WHERE decline_reason = 'insufficient_funds'))
            FROM (SELECT a.*, floor(extract(epoch FROM a.created_at - t0.t) / 5)::int AS b
                  FROM authorizations a, t0) x
            GROUP BY b ORDER BY b"
        echo
        echo "totals: decisions, approved, flagged"
        psql_stack "SELECT count(*), count(*) FILTER (WHERE decision = 'approved'),
                           count(*) FILTER (WHERE review_reason IS NOT NULL) FROM authorizations"
        echo
        echo "api log since the run started: velocity skips by reason, breaker transitions, slots not released"
        plain logs --no-log-prefix --since "$sim_started" api 2>/dev/null >"$dir/api.log"
        grep -E '^\{' "$dir/api.log" | jq -r '
            if .msg == "velocity check skipped: redis unavailable" then "skipped " + .reason
            elif .msg == "circuit opened" or .msg == "circuit closed"
                 or .msg == "velocity slot not released" then .msg
            else empty end' | sort | uniq -c
        echo
        echo "velocity slots in Redis, by the decision of the swipe holding each:"
        slot_decisions
        echo
        echo "breaker transitions (each API worker has its own breaker):"
        grep -E '^\{' "$dir/api.log" | jq -r '
            select(.msg == "circuit opened" or .msg == "circuit closed")
            | "\(.ts) \(.msg) \(.error // "")"'
    } >"$dir/result.txt" 2>&1

    if [[ -n "$on_begin" && -n "$off_done" ]]; then
        local before during after last_flag over_after
        before="$(psql_stack "SELECT count(*) FROM authorizations
            WHERE review_reason IS NOT NULL AND created_at < '$on_begin'")"
        after="$(psql_stack "SELECT count(*) FROM authorizations
            WHERE review_reason IS NOT NULL
              AND created_at > timestamptz '$off_done' + interval '$RECOVERY_SECONDS seconds'")"
        # Approvals that weren't flagged, strictly inside the outage (1 s of
        # margin each side for swipes that reserved just before or after).
        local inside="created_at > timestamptz '$on_done' + interval '1 second'
              AND created_at < timestamptz '$off_begin' - interval '1 second'"
        during="$(psql_stack "SELECT count(*) FROM authorizations
            WHERE decision = 'approved' AND review_reason IS NULL AND $inside")"
        # Once Redis is back (and the backfill has run), the outage's flagged
        # approvals count too: an unflagged approval after recovery must fit
        # the count limit with them included. Before bug 14's fix, every card
        # got a fresh allowance on top of its outage approvals. The window is
        # 30 s short of the real one, as in the checker (VELOCITY_SLACK_SECONDS).
        over_after="$(psql_stack "SELECT count(*) FROM authorizations a
            WHERE a.decision = 'approved' AND a.review_reason IS NULL
              AND a.created_at > timestamptz '$off_done' + interval '$RECOVERY_SECONDS seconds'
              AND (SELECT count(*) FROM authorizations b
                   WHERE b.card_id = a.card_id AND b.decision = 'approved'
                     AND b.created_at > a.created_at - interval '$((VELOCITY_WINDOW_SECONDS - 30)) seconds'
                     AND b.created_at <= a.created_at) > $VELOCITY_MAX_AUTHORIZATIONS")"
        last_flag="$(psql_stack "SELECT COALESCE(round(extract(epoch FROM
                max(created_at) - timestamptz '$off_done')::numeric, 2)::text, '-')
            FROM authorizations WHERE review_reason IS NOT NULL")"
        if [[ "$during" -gt 0 ]]; then
            {
                echo
                echo "unflagged approvals inside the outage (s after the fault was on):"
                psql_stack "SELECT round(extract(epoch FROM created_at - timestamptz '$on_done')::numeric, 3)
                    || ' ' || network_request_id FROM authorizations
                    WHERE decision = 'approved' AND review_reason IS NULL AND $inside
                    ORDER BY created_at"
            } >>"$dir/result.txt"
        fi
        {
            echo
            echo "flagged before the fault: $before"
            echo "unflagged approvals inside the outage: $during"
            echo "flagged more than ${RECOVERY_SECONDS}s after the fault: $after"
            echo "last flagged approval, seconds after the fault ended: $last_flag"
            echo "approvals after recovery over the count limit, outage approvals included: $over_after"
        } >>"$dir/result.txt"
        # A whole-run fault was on before the first swipe: nothing is "before".
        [[ "$before" -eq 0 ]] || problems+=("$before approvals flagged before the fault")
        [[ "$outage" == no || "$during" -eq 0 ]] \
            || problems+=("$during approvals inside the outage not flagged")
        [[ "$after" -eq 0 ]] || problems+=("$after approvals flagged after recovery")
        [[ "$over_after" -eq 0 ]] \
            || problems+=("$over_after approvals after recovery over the limit with the outage's counted")
    else
        local flagged
        flagged="$(psql_stack "SELECT count(*) FROM authorizations WHERE review_reason IS NOT NULL")"
        [[ "$flagged" -eq 0 ]] || problems+=("$flagged approvals flagged with no fault")
    fi
    [[ "$status" -eq 0 ]] || problems+=("simulate_and_check exited $status")

    {
        echo
        if [[ ${#problems[@]} -eq 0 ]]; then
            echo "RESULT: pass"
        else
            printf 'RESULT: FAIL: %s\n' "${problems[@]}"
        fi
    } >>"$dir/result.txt"
    cat "$dir/result.txt"
    [[ ${#problems[@]} -eq 0 ]]
}

names=()
for s in "${SCENARIOS[@]}"; do names+=("${s%%|*}"); done

if [[ $# -eq 0 ]]; then
    sed -n '2,33p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
fi
if [[ "$1" == --list ]]; then
    for s in "${SCENARIOS[@]}"; do IFS='|' read -r n d _ <<<"$s"; printf '%-20s %s\n' "$n" "$d"; done
    exit 0
fi
selected=("$@")
[[ "$1" == all ]] && selected=("${names[@]}")

mkdir -p "$OUT"
failed=()
for want in "${selected[@]}"; do
    found=""
    for s in "${SCENARIOS[@]}"; do
        IFS='|' read -r n _ outage <<<"$s"
        if [[ "$n" == "$want" ]]; then found="$outage"; fi
    done
    if [[ -z "$found" ]]; then echo "unknown scenario: $want (see --list)" >&2; exit 2; fi
    run_scenario "$want" "$found" || failed+=("$want")
done

# Leave the stack as it was: Redis up, the api talking to it directly.
plain unpause redis >/dev/null 2>&1 || true
plain start redis >/dev/null 2>&1 || true
plain up -d --wait >/dev/null 2>&1 || true
compose rm -sf redis-proxy >/dev/null 2>&1 || true

echo
if [[ ${#failed[@]} -eq 0 ]]; then
    echo "== every scenario passed: ${selected[*]}"
else
    echo "== failed: ${failed[*]}"
    exit 1
fi
