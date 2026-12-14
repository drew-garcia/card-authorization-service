#!/usr/bin/env bash
# Run the network simulator against a real 4-worker server, then check the
# 7 hard rules with the invariant checker. CI runs this for 10 seconds; the
# acceptance run is 60.
#
#   DATABASE_URL=postgresql+psycopg://authz:authz@localhost:5433/authz_sim \
#   REDIS_URL=redis://localhost:6380/1 \
#     scripts/simulate_and_check.sh --seconds 60 --reset --migrations-base origin/main
#
# Use a throwaway database: the checker's strict mode expects every row to
# come from this run (exactly one outbox event per change), so a database
# that already has rows is refused unless --reset empties it first.
#
# Steps: migrate, start uvicorn, simulate, stop the server, check (pass 1),
# expire every hold still pending, check again (pass 2). The second pass
# covers the hold expiry path, which the simulator's own balance model
# leaves out. Exit code: 0 if the simulator and both checks passed, else 1
# (2 if something couldn't start).
#
# Against a server that is already running (the Docker Compose stack runs
# it this way: docker compose run --rm simulate):
#
#   scripts/simulate_and_check.sh --reset --api-url http://api:8000 \
#     --receiver-url http://receiver:9000 --repo /repo
#
# --api-url: don't start or stop uvicorn; wait for URL/readyz instead.
# --receiver-url: register the fake customer as the webhook endpoint after
#   the reset, and after each checker pass wait until delivery workers have
#   sent it every event (python -m authz.simulator.stack). Needs running
#   delivery workers. --delivery-timeout N: how long each of those waits may
#   take (default 120 s; a 100k-swipe run's expiry pass needs longer).
#   --repo: the repository the checker reads (default .).
#
# Besides run.jsonl, check-*.json and deliveries-*.txt, the output folder
# gets simulate.out (the simulator's printed summary), expired.txt (how
# many holds the expiry pass expired) and timings.txt (each step's
# wall-clock seconds, one "step seconds" line each). simulator-report
# turns the folder into a results table.
#
# Anything after -- goes to the simulator as is, for example the stand-in
# run (docker compose run --rm simulate-stand-in):
#
#   scripts/simulate_and_check.sh --reset ... -- --auth-url http://toxiproxy:8001 \
#     --stand-in-limit-cents 5000 --toxiproxy-api http://toxiproxy:8474 \
#     --toxic-latency-ms 1500

set -euo pipefail

seconds=10
seed=20261204
rate=""   # empty: the simulator's own default (Config.rate)
cards=""  # empty: the simulator's own default (Config.cards)
reset=0
out="simulator-runs/check-$(date -u +%Y%m%dT%H%M%SZ)"
port=8765
base=""
api_url=""
receiver_url=""
repo=""
delivery_timeout=120
extra_sim_args=()

usage() {
    sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//'
    echo "flags: --seconds N  --seed N  --rate N  --cards N  --reset  --out DIR  --port N"
    echo "       --migrations-base REF"
    echo "       --api-url URL  --receiver-url URL  --delivery-timeout N  --repo DIR"
    echo "       -- SIMULATOR FLAGS..."
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --seconds) seconds="$2"; shift 2 ;;
        --seed) seed="$2"; shift 2 ;;
        --rate) rate="$2"; shift 2 ;;
        --cards) cards="$2"; shift 2 ;;
        --reset) reset=1; shift ;;
        --out) out="$2"; shift 2 ;;
        --port) port="$2"; shift 2 ;;
        --migrations-base) base="$2"; shift 2 ;;
        --api-url) api_url="${2%/}"; shift 2 ;;
        --receiver-url) receiver_url="${2%/}"; shift 2 ;;
        --repo) repo="$2"; shift 2 ;;
        --delivery-timeout) delivery_timeout="$2"; shift 2 ;;
        --) shift; extra_sim_args=("$@"); break ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unknown flag: $1" >&2; usage >&2; exit 2 ;;
    esac
done

if [[ -z "${DATABASE_URL:-}" ]]; then
    echo "DATABASE_URL must be set (point it at a throwaway database)" >&2
    exit 2
fi
# REDIS_URL (velocity limits) comes from the environment or .env, like
# DATABASE_URL; the API refuses to start without it.

cd "$(dirname "$0")/.."
mkdir -p "$out"
: >"$out/timings.txt"

# timed STEP: appends "STEP SECONDS" for the time since the previous call.
# $SECONDS is bash's own count of seconds since the script started.
step_started=$SECONDS
timed() {
    echo "$1 $((SECONDS - step_started))" >>"$out/timings.txt"
    step_started=$SECONDS
}

echo "== migrating"
uv run alembic upgrade head

# Inline Python for the database steps, so they use the app's own models
# and settings (DATABASE_URL) instead of a second copy of the table list.
if [[ $reset -eq 1 ]]; then
    echo "== emptying every table"
    uv run python - <<'EOF'
from sqlalchemy import text
from sqlmodel import SQLModel

import authz.models  # noqa: F401  # registers the tables
from authz.db import get_engine

tables = ", ".join(t.name for t in SQLModel.metadata.sorted_tables)
with get_engine().begin() as conn:
    conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
EOF
    # The velocity windows too, so a rerun's cards start with clean limits.
    # Only REDIS_URL's own database (the stack's, or a throwaway one).
    echo "== emptying the velocity windows in Redis"
    uv run python - <<'EOF'
import redis

from authz.settings import get_settings

url = get_settings().redis_url
if url is None:
    print("REDIS_URL not set; nothing to empty")
else:
    try:
        redis.Redis.from_url(url, socket_connect_timeout=2).flushdb()
    except (redis.ConnectionError, redis.TimeoutError) as exc:
        # Redis down on purpose, to see the failure policy at work
        # (design-notes/redis-failure-policy.md). Nothing to empty: every
        # run makes new cards, so old windows could never match them.
        print(f"Redis unreachable ({exc}); not emptied. The API will fail open.")
EOF
fi

uv run python - <<'EOF'
import sys

from sqlalchemy import text

from authz.db import get_engine

with get_engine().connect() as conn:
    count = conn.execute(text("SELECT COUNT(*) FROM authorizations")).scalar_one()
if count:
    sys.exit(
        f"the database already has {count} authorizations; "
        "use a fresh database or pass --reset"
    )
EOF

if [[ -n "$api_url" ]]; then
    base_url="$api_url"
    stop_server() { :; }  # not ours to stop
    echo "== using the running server at $base_url"
    ready=0
    for _ in $(seq 1 300); do
        if curl -sf "$base_url/readyz" >/dev/null; then ready=1; break; fi
        sleep 0.2
    done
    if [[ $ready -eq 0 ]]; then
        echo "$base_url/readyz never answered" >&2
        exit 2
    fi
else
    echo "== starting uvicorn (4 workers) on port $port"
    # setsid: the server and its workers get their own process group, so one
    # kill reaches all of them (killing only the parent can orphan workers that
    # still hold database connections).
    # --log-config: uvicorn's own startup lines as JSON too, as in Docker
    # Compose; without it they are plain text and break jq on the log.
    setsid uv run uvicorn authz.main:app --workers 4 --host 127.0.0.1 --port "$port" \
        --no-access-log --log-config src/authz/uvicorn_log_config.json \
        >"$out/uvicorn.log" 2>&1 &
    server=$!

    stop_server() {
        if kill -0 "$server" 2>/dev/null; then
            kill -TERM -- "-$server" 2>/dev/null || true
            for _ in $(seq 1 100); do
                kill -0 "$server" 2>/dev/null || return 0
                sleep 0.1
            done
            kill -KILL -- "-$server" 2>/dev/null || true
        fi
    }
    trap stop_server EXIT

    for _ in $(seq 1 200); do
        if curl -sf "http://127.0.0.1:$port/openapi.json" >/dev/null; then
            break
        fi
        if ! kill -0 "$server" 2>/dev/null; then
            echo "uvicorn exited; its log:" >&2
            cat "$out/uvicorn.log" >&2
            exit 2
        fi
        sleep 0.1
    done

    base_url="http://127.0.0.1:$port"
fi

# After the reset (events created before an endpoint exists are never sent
# to it) and once the server answers (registration goes through the API).
if [[ -n "$receiver_url" ]]; then
    echo "== registering the fake customer at $receiver_url"
    uv run python -m authz.simulator.stack register \
        --api-url "$base_url" --receiver-url "$receiver_url" || exit 2
fi

# An array, so the optional flags are only passed when they were given.
sim_args=(--base-url "$base_url" --seconds "$seconds" --seed "$seed" --out "$out/run.jsonl")
if [[ -n "$rate" ]]; then sim_args+=(--rate "$rate"); fi
if [[ -n "$cards" ]]; then sim_args+=(--cards "$cards"); fi
# ${a[@]+"${a[@]}"}: an empty array under set -u, on older bash too.
sim_args+=(${extra_sim_args[@]+"${extra_sim_args[@]}"})

echo "== simulating for ${seconds}s (seed $seed${rate:+, $rate swipes/s}${cards:+, $cards cards})"
timed setup
# tee keeps the printed summary. PIPESTATUS[0] is the simulator's own exit
# code (plain $? would be tee's). Called as `run_simulator || ...`, so set -e
# doesn't stop the script when the simulator fails.
run_simulator() {
    uv run simulator "${sim_args[@]}" | tee "$out/simulate.out"
    return "${PIPESTATUS[0]}"
}
sim_status=0
run_simulator || sim_status=$?
timed simulate

# Stop the server before checking, so no request is still in flight. (The
# checker reads one snapshot and would be consistent anyway, but quiet is
# easier to reason about.)
stop_server

check_args=(--log "$out/run.jsonl")
if [[ -n "$repo" ]]; then
    check_args+=(--repo "$repo")
fi
if [[ -n "$base" ]]; then
    check_args+=(--migrations-base "$base")
fi

echo "== invariant checker, pass 1 (after the run)"
check1=0
uv run authz-check-invariants "${check_args[@]}" --json "$out/check-1.json" || check1=$?
timed check-1

# Every event the run created must reach the receiver, signed and once each.
wait_for_deliveries() {
    [[ -n "$receiver_url" ]] || return 0
    echo "== waiting for every event to reach $receiver_url"
    uv run python -m authz.simulator.stack wait --receiver-url "$receiver_url" \
        --timeout "$delivery_timeout" | tee "$out/deliveries-$1.txt"
    return "${PIPESTATUS[0]}"
}
deliver1=0
wait_for_deliveries 1 || deliver1=$?
timed deliveries-1

echo "== expiring every pending hold"
# HOLD_EXPIRY_SECONDS=1 makes every hold older than a second due, and
# run_once drains them batch by batch, as the worker would.
sleep 1
HOLD_EXPIRY_SECONDS=1 uv run python - <<'EOF' | tee "$out/expired.txt"
from authz.db import get_engine
from authz.settings import get_settings
from authz.workers.hold_expiry import run_once

print(f"expired {run_once(get_engine(), get_settings())} holds")
EOF
timed expire

echo "== invariant checker, pass 2 (after expiry)"
check2=0
uv run authz-check-invariants "${check_args[@]}" --json "$out/check-2.json" || check2=$?
timed check-2
deliver2=0
wait_for_deliveries 2 || deliver2=$?
timed deliveries-2

echo "== simulator exit $sim_status, checker exits $check1 and $check2," \
    "delivery checks $deliver1 and $deliver2; output in $out"
statuses=("$sim_status" "$check1" "$check2" "$deliver1" "$deliver2")
for s in "${statuses[@]}"; do
    if [[ $s -eq 2 ]]; then exit 2; fi
done
for s in "${statuses[@]}"; do
    if [[ $s -ne 0 ]]; then exit 1; fi
done
