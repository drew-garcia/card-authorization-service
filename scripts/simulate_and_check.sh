#!/usr/bin/env bash
# Run the network simulator against a real 4-worker server, then check the
# 7 hard rules with the invariant checker. CI runs this for 10 seconds; the
# acceptance run is 60.
#
#   DATABASE_URL=postgresql+psycopg://authz:authz@localhost:5433/authz_sim \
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

set -euo pipefail

seconds=10
seed=20261204
reset=0
out="simulator-runs/check-$(date -u +%Y%m%dT%H%M%SZ)"
port=8765
base=""

usage() {
    sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'
    echo "flags: --seconds N  --seed N  --reset  --out DIR  --port N  --migrations-base REF"
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --seconds) seconds="$2"; shift 2 ;;
        --seed) seed="$2"; shift 2 ;;
        --reset) reset=1; shift ;;
        --out) out="$2"; shift 2 ;;
        --port) port="$2"; shift 2 ;;
        --migrations-base) base="$2"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unknown flag: $1" >&2; usage >&2; exit 2 ;;
    esac
done

if [[ -z "${DATABASE_URL:-}" ]]; then
    echo "DATABASE_URL must be set (point it at a throwaway database)" >&2
    exit 2
fi

cd "$(dirname "$0")/.."
mkdir -p "$out"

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

echo "== starting uvicorn (4 workers) on port $port"
# setsid: the server and its workers get their own process group, so one
# kill reaches all of them (killing only the parent can orphan workers that
# still hold database connections).
setsid uv run uvicorn authz.main:app --workers 4 --host 127.0.0.1 --port "$port" \
    --no-access-log >"$out/uvicorn.log" 2>&1 &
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

echo "== simulating for ${seconds}s (seed $seed)"
sim_status=0
uv run simulator --base-url "http://127.0.0.1:$port" --seconds "$seconds" \
    --seed "$seed" --out "$out/run.jsonl" || sim_status=$?

# Stop the server before checking, so no request is still in flight. (The
# checker reads one snapshot and would be consistent anyway, but quiet is
# easier to reason about.)
stop_server

check_args=(--log "$out/run.jsonl")
if [[ -n "$base" ]]; then
    check_args+=(--migrations-base "$base")
fi

echo "== invariant checker, pass 1 (after the run)"
check1=0
uv run authz-check-invariants "${check_args[@]}" --json "$out/check-1.json" || check1=$?

echo "== expiring every pending hold"
# HOLD_EXPIRY_SECONDS=1 makes every hold older than a second due, and
# run_once drains them batch by batch, as the worker would.
sleep 1
HOLD_EXPIRY_SECONDS=1 uv run python - <<'EOF'
from authz.db import get_engine
from authz.settings import get_settings
from authz.workers.hold_expiry import run_once

print(f"expired {run_once(get_engine(), get_settings())} holds")
EOF

echo "== invariant checker, pass 2 (after expiry)"
check2=0
uv run authz-check-invariants "${check_args[@]}" --json "$out/check-2.json" || check2=$?

echo "== simulator exit $sim_status, checker exits $check1 and $check2; output in $out"
if [[ $sim_status -eq 2 || $check1 -eq 2 || $check2 -eq 2 ]]; then
    exit 2
fi
if [[ $sim_status -ne 0 || $check1 -ne 0 || $check2 -ne 0 ]]; then
    exit 1
fi
