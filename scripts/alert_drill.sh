#!/usr/bin/env bash
# Alert drill: stop the delivery workers and check that the alerts fire,
# then start them again and check that the stall alert resolves
# (design-notes/slos.md). CI runs it after the compose simulations.
#
#   docker compose run --rm --build simulate   # registers the webhook endpoint
#   scripts/alert_drill.sh
#
# Steps:
#   1. Bring the stack up (a no-op if it's up) and wait until Prometheus has
#      loaded the rules and neither alert is firing: a drill that starts
#      from a broken stack proves nothing.
#   2. docker compose stop delivery, and make 3 swipes. Their events wait in
#      the outbox, and the oldest one's age climbs.
#   3. Wait for DeliveryWorkersDown (about 1 min) and WebhookDeliveryStalled
#      (about 2 min: 60 s to be late, then `for: 1m`) to be firing.
#   4. docker compose up -d --wait delivery (also run on any exit, so a
#      failed drill never leaves the workers stopped), and wait for
#      WebhookDeliveryStalled to resolve.
#
# Exit code: 0 if every step happened in time, 1 if one didn't, 2 if the
# stack wasn't ready to drill. Needs Docker Compose, curl and python3 (for
# the JSON); talks to the published ports on localhost.
#
# --api-url (default http://localhost:${API_PORT:-8080}) and
# --prometheus-url (default http://localhost:${PROMETHEUS_PORT:-9090})
# override where those are.

set -euo pipefail

API_URL="http://localhost:${API_PORT:-8080}"
PROMETHEUS_URL="http://localhost:${PROMETHEUS_PORT:-9090}"
# Generous: DeliveryWorkersDown needs ~65 s and WebhookDeliveryStalled ~130 s
# after the stop, plus scrape and evaluation intervals (5 s each).
FIRE_TIMEOUT_SECONDS=300
RESOLVE_TIMEOUT_SECONDS=180
BASELINE_TIMEOUT_SECONDS=180

while [[ $# -gt 0 ]]; do
  case "$1" in
    --api-url) API_URL="$2"; shift 2 ;;
    --prometheus-url) PROMETHEUS_URL="$2"; shift 2 ;;
    -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

started=$(date +%s)
log() { printf '[%4ss] %s\n' "$(( $(date +%s) - started ))" "$*"; }

# The state of one alert: firing, pending or inactive (not in the list).
alert_state() {
  curl -sf "$PROMETHEUS_URL/api/v1/alerts" | python3 -c '
import json, sys
name = sys.argv[1]
states = {a["state"] for a in json.load(sys.stdin)["data"]["alerts"]
          if a["labels"].get("alertname") == name}
print("firing" if "firing" in states else "pending" if "pending" in states else "inactive")
' "$1"
}

# wait_for <alert> <state> <timeout>: poll every 5 s; log each change.
wait_for() {
  local name="$1" want="$2" timeout="$3" deadline last="" state
  deadline=$(( $(date +%s) + timeout ))
  while true; do
    state=$(alert_state "$name" || echo "unknown")
    if [[ "$state" != "$last" ]]; then
      log "$name: $state"
      last="$state"
    fi
    [[ "$state" == "$want" ]] && return 0
    if (( $(date +%s) >= deadline )); then
      log "FAIL: $name did not become $want within ${timeout}s"
      return 1
    fi
    sleep 5
  done
}

# Is <alert> anything but firing? (The baseline: pending is fine, it may be
# settling after the stack started.)
wait_not_firing() {
  local name="$1" timeout="$2" deadline state
  deadline=$(( $(date +%s) + timeout ))
  while true; do
    state=$(alert_state "$name" || echo "unknown")
    [[ "$state" == "inactive" || "$state" == "pending" ]] && return 0
    if (( $(date +%s) >= deadline )); then
      log "$name is $state before the drill started"
      return 1
    fi
    sleep 5
  done
}

swipe() {
  local card_id="$1"
  curl -sf -o /dev/null -X POST "$API_URL/authorizations" \
    -H 'Content-Type: application/json' \
    -d "{\"network_request_id\": \"drill-$(date +%s%N)\", \"card_id\": \"$card_id\",
         \"amount_cents\": 500, \"currency\": \"USD\",
         \"merchant_name\": \"Alert drill\", \"merchant_category_code\": \"5814\"}"
}

restore_workers() {
  log "starting the delivery workers again"
  docker compose up -d --wait delivery >/dev/null 2>&1 \
    || log "WARNING: docker compose up -d --wait delivery failed"
}

# --- 1. baseline ----------------------------------------------------------------
log "bringing the stack up"
if ! docker compose up -d --wait >/dev/null 2>&1; then
  log "docker compose up -d --wait failed; see docker compose ps -a"
  exit 2
fi
log "waiting for Prometheus to load the rules"
deadline=$(( $(date +%s) + 60 ))
until curl -sf "$PROMETHEUS_URL/api/v1/rules" | grep -q WebhookDeliveryStalled; do
  if (( $(date +%s) >= deadline )); then
    log "Prometheus at $PROMETHEUS_URL has no WebhookDeliveryStalled rule"
    exit 2
  fi
  sleep 2
done
for alert in DeliveryWorkersDown WebhookDeliveryStalled; do
  if ! wait_not_firing "$alert" "$BASELINE_TIMEOUT_SECONDS"; then
    log "the stack isn't healthy enough to drill. Is a webhook endpoint registered?" \
      "(docker compose run --rm simulate registers one)"
    exit 2
  fi
done
log "baseline: neither alert is firing"

# --- 2. stop the workers, make events ---------------------------------------------
trap restore_workers EXIT
log "stopping the delivery workers"
docker compose stop delivery >/dev/null 2>&1
card_id=$(curl -sf -X POST "$API_URL/cards" -H 'Content-Type: application/json' \
  -d '{"initial_balance_cents": 100000}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
for _ in 1 2 3; do swipe "$card_id"; done
log "3 swipes made; their events wait undelivered"

# --- 3. the alerts fire -----------------------------------------------------------
wait_for DeliveryWorkersDown firing "$FIRE_TIMEOUT_SECONDS"
wait_for WebhookDeliveryStalled firing "$FIRE_TIMEOUT_SECONDS"

# --- 4. recovery ------------------------------------------------------------------
trap - EXIT
restore_workers
wait_for WebhookDeliveryStalled inactive "$RESOLVE_TIMEOUT_SECONDS"
wait_for DeliveryWorkersDown inactive "$RESOLVE_TIMEOUT_SECONDS"
log "PASS: stopping the delivery workers fired both alerts, and they resolved"
