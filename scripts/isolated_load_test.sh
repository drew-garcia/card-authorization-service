#!/usr/bin/env bash
# Run the existing k6 swipe test against a native API on a throwaway database.
# The Compose stack and its authz_stack database are left alone.
# DATABASE_URL and REDIS_URL must point at isolated resources.
# Example:
#   DATABASE_URL=postgresql+psycopg://authz:authz@localhost:5433/authz_v09_sim \
#   REDIS_URL=redis://localhost:6380/14 scripts/isolated_load_test.sh 12 60 v09-12
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ $# -ne 3 || ! "$1" =~ ^[1-9][0-9]*$ || ! "$2" =~ ^[1-9][0-9]*$ || ! "$3" =~ ^[a-zA-Z0-9._-]+$ ]]; then
    echo "usage: $0 RATE HOLD_SECONDS RUN_NAME" >&2
    exit 2
fi
rate="$1" hold="$2" name="$3"
if [[ -z "${DATABASE_URL:-}" || -z "${REDIS_URL:-}" ]]; then
    echo "Set DATABASE_URL and REDIS_URL to isolated resources" >&2
    exit 2
fi
database=$(uv run python -c 'import os; from sqlalchemy import make_url; print(make_url(os.environ["DATABASE_URL"]).database or "")')
redis_db=$(uv run python -c 'import os; from redis.connection import parse_url; print(parse_url(os.environ["REDIS_URL"]).get("db", 0))')
if [[ ! "$database" =~ _sim$ || ! "$redis_db" =~ ^[1-9][0-9]*$ ]]; then
    echo "DATABASE_URL must name a *_sim database and REDIS_URL must use a nonzero database" >&2
    exit 2
fi
out="loadtest-runs/$name"
if [[ -e "$out" ]]; then
    echo "run directory already exists: $out" >&2
    exit 2
fi
port=8768
if ! uv run python -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 8768)); s.close()'; then
    echo "port $port is already in use" >&2
    exit 2
fi
export API_KEY="$(uv run python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export API_ADMIN_KEY="$API_KEY"
export WEBHOOK_ENCRYPTION_KEY="$(uv run python -c 'import secrets; print(secrets.token_hex(32))')"
export VELOCITY_MAX_AUTHORIZATIONS=1000 VELOCITY_DAILY_LIMIT_CENTS=100000000
uv run python -m authz.loadtest.reset --check
uv run alembic upgrade head
uv run python -m authz.loadtest.reset

mkdir -p "$out"
{
    echo "commit: $(git rev-parse --short HEAD)"
    echo "host CPUs: $(nproc)"
    echo "rate: $rate swipes/s"
    echo "ramp: 10 s; hold: $hold s; cards: 500"
    echo "API workers: 4; webhooks: off; Redis database: $redis_db"
    echo "database: $database"
} > "$out/config.txt"
setsid uv run uvicorn authz.main:app --workers 4 --host 127.0.0.1 --port "$port" \
    --no-access-log --log-config src/authz/uvicorn_log_config.json > "$out/uvicorn.log" 2>&1 &
server=$!
stop_server() { kill -TERM -- "-$server" 2>/dev/null || true; wait "$server" 2>/dev/null || true; }
trap stop_server EXIT
ready=0
for _ in $(seq 1 100); do
    if curl -fsS "http://127.0.0.1:$port/readyz" >/dev/null 2>&1; then ready=1; break; fi
    if ! kill -0 "$server" 2>/dev/null; then break; fi
    sleep 0.2
done
if [[ $ready -ne 1 ]]; then
    echo "isolated API did not start; see $out/uvicorn.log" >&2
    exit 2
fi

echo "k6 at $rate swipes/s for ${hold}s; summary in $out/summary.json"
status=0
docker run --rm --network host --user "$(id -u):$(id -g)" \
    -e API_KEY -e K6_NO_USAGE_REPORT=true -e BASE_URL="http://127.0.0.1:$port" \
    -e WEBHOOKS=0 -e RATE="$rate" -e RAMP_S=10 -e HOLD_S="$hold" \
    -e CARDS=500 -e SUMMARY_FILE=/results/summary.json \
    -v "$PWD/loadtest:/scripts:ro" -v "$PWD/$out:/results" \
    grafana/k6:1.4.2 run --quiet /scripts/authorizations.js > "$out/k6.log" 2>&1 || status=$?
stop_server
trap - EXIT
uv run authz-check-invariants > "$out/invariants.log"
tail -1 "$out/invariants.log"
echo "k6 exit $status; result in $out/k6.log"
exit "$status"
