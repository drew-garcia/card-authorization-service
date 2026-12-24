#!/usr/bin/env bash
# End to end: stopping the delivery workers fires the alerts, starting them
# resolves them (design-notes/slos.md). Runs against the Compose stack.
#
#   scripts/check_alerts.sh            # about 4 minutes
#   scripts/check_alerts.sh --no-build # reuse the images already built
#
# Steps:
#   1. bring the stack up; a 5 s simulate run EMPTIES authz_stack and
#      registers the fake customer as the only webhook endpoint
#   2. swipe, and wait until those events are delivered (the baseline is quiet)
#   3. docker compose stop delivery, swipe again
#   4. wait for DeliveryWorkersDown and WebhookDeliveryStalled to fire in
#      Prometheus, and for Alertmanager to hold DeliveryWorkersDown active
#      with the stall inhibited (one cause, one page)
#   5. docker compose start delivery, and wait for both to resolve
#
# Swipes are for unknown cards: each one is declined (card_not_found) and
# still writes an outbox event, so no cards need creating.
# Exit code: 0 if every step passed, 1 otherwise. Delivery is started again
# on any exit.
set -euo pipefail

cd "$(dirname "$0")/.."

build=(--build)
if [[ "${1:-}" == "--no-build" ]]; then
  build=()
fi

API=${API_URL:-http://localhost:${API_PORT:-8080}}
# Only send a stack credential to the local stack.
if [[ -n "${API_URL:-}" && -z "${API_KEY:-}" ]]; then
  echo "Set API_KEY when overriding API_URL" >&2
  exit 2
fi
PROM=${PROMETHEUS_URL:-http://localhost:${PROMETHEUS_PORT:-9090}}
AM=${ALERTMANAGER_URL:-http://localhost:${ALERTMANAGER_PORT:-9093}}
FIRE_TIMEOUT=${FIRE_TIMEOUT:-240}
RESOLVE_TIMEOUT=${RESOLVE_TIMEOUT:-180}

# --progress quiet: no pull and build progress bars (they go to stderr).
dc() { docker compose --progress quiet "$@"; }

log() { printf '%s  %s\n' "$(date +%H:%M:%S)" "$*"; }
fail() { log "FAIL: $*"; exit 1; }

restart_delivery() { dc start delivery >/dev/null 2>&1 || true; }
trap restart_delivery EXIT

swipe() {
  local n=$1 key
  if [[ -n "${API_URL:-}" ]]; then
    key=$API_KEY
  else
    key=$(dc exec -T api cat /run/api-keys/api_network_key)
  fi
  for _ in $(seq "$n"); do
    curl -fsS -H @- <<<"Authorization: Bearer $key" -o /dev/null -X POST "$API/authorizations" \
      -H 'content-type: application/json' \
      -d "{\"network_request_id\":\"alert-check-$(date +%s%N)-$RANDOM\",
           \"card_id\":\"$(python3 -c 'import uuid; print(uuid.uuid4())')\",
           \"amount_cents\":100,\"currency\":\"USD\",
           \"merchant_name\":\"Alert check\",\"merchant_category_code\":\"5814\"}"
  done
}

# Prometheus: the state of one alert (firing, pending or inactive).
prom_state() {
  curl -fsS "$PROM/api/v1/alerts" | python3 -c '
import json, sys
name = sys.argv[1]
states = {a["state"] for a in json.load(sys.stdin)["data"]["alerts"]
          if a["labels"]["alertname"] == name}
print("firing" if "firing" in states else "pending" if states else "inactive")
' "$1"
}

# Alertmanager: active, suppressed (inhibited or silenced) or none.
am_state() {
  curl -fsS "$AM/api/v2/alerts" | python3 -c '
import json, sys
name = sys.argv[1]
states = {a["status"]["state"] for a in json.load(sys.stdin)
          if a["labels"]["alertname"] == name}
print(next(iter(states)) if states else "none")
' "$1"
}

oldest_waiting() {
  curl -fsS "$PROM/api/v1/query" \
    --data-urlencode 'query=max(authz_webhook_oldest_waiting_age_seconds)' \
    | python3 -c '
import json, sys
r = json.load(sys.stdin)["data"]["result"]
print(r[0]["value"][1] if r else "none")
'
}

# wait_for TIMEOUT DESCRIPTION COMMAND...: rerun COMMAND every 5 s until it succeeds.
wait_for() {
  local timeout=$1 what=$2
  shift 2
  local deadline=$((SECONDS + timeout))
  until "$@"; do
    ((SECONDS < deadline)) || fail "timed out after ${timeout}s waiting for: $what"
    sleep 5
  done
  log "ok: $what"
}

is() { [[ "$("${@:2}")" == "$1" ]]; }
not_firing() { [[ "$(prom_state "$1")" != "firing" ]]; }
nothing_waiting() { [[ "$(oldest_waiting)" == "0" ]]; }

log "starting the stack"
dc up -d --wait "${build[@]}" >/dev/null
# A short simulate run first: it empties authz_stack, registers the fake
# customer as the only webhook endpoint, and checks the invariants. Without
# the reset, an endpoint left from an earlier run (registered with a secret
# the receiver no longer has) gets 401s, its deliveries stay pending, and
# the stall alert is already firing before anything is stopped.
log "resetting authz_stack with a 5 s simulate run (registers the endpoint)"
SIM_SECONDS=5 dc run --rm "${build[@]}" simulate >/dev/null \
  || fail "the simulate run failed"

log "baseline: 10 swipes with every worker running"
swipe 10
# Two scrapes (every 5 s), so the check below sees these swipes rather than
# the number from before them.
sleep 11
wait_for 60 "events delivered (oldest waiting = 0)" nothing_waiting
wait_for 30 "DeliveryWorkersDown inactive" is inactive prom_state DeliveryWorkersDown

log "stopping every delivery worker"
dc stop delivery >/dev/null
stopped_at=$SECONDS
swipe 10

wait_for "$FIRE_TIMEOUT" "DeliveryWorkersDown firing in Prometheus" \
  is firing prom_state DeliveryWorkersDown
log "  ($((SECONDS - stopped_at)) s after the stop)"
wait_for "$FIRE_TIMEOUT" "WebhookDeliveryStalled firing in Prometheus" \
  is firing prom_state WebhookDeliveryStalled
log "  ($((SECONDS - stopped_at)) s after the stop; oldest waiting $(oldest_waiting) s)"
wait_for 60 "Alertmanager: DeliveryWorkersDown active" \
  is active am_state DeliveryWorkersDown
wait_for 60 "Alertmanager: WebhookDeliveryStalled suppressed (inhibited)" \
  is suppressed am_state WebhookDeliveryStalled

log "starting the delivery workers again"
dc start delivery >/dev/null
started_at=$SECONDS
wait_for "$RESOLVE_TIMEOUT" "DeliveryWorkersDown resolved" not_firing DeliveryWorkersDown
wait_for "$RESOLVE_TIMEOUT" "WebhookDeliveryStalled resolved" not_firing WebhookDeliveryStalled
wait_for 60 "backlog drained (oldest waiting = 0)" nothing_waiting
log "  ($((SECONDS - started_at)) s after the start)"

# Expected, not a failure: the stalled events were delivered more than 60 s
# late, so the delivery budget really did burn.
log "delivery fast burn after the stall: $(prom_state WebhookDeliveryBudgetBurnFast) (expected: the late events count against the SLO)"
log "PASS"
