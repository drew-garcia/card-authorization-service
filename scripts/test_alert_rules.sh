#!/usr/bin/env bash
# Check the Prometheus and Alertmanager configs and run the alert rules' unit
# tests (docker/prometheus/rules/tests/), with the same images the stack
# runs, so nothing needs installing on the host but Docker. CI runs this too.
#
#   scripts/test_alert_rules.sh
#
# promtool test rules feeds synthetic series through the rules and checks
# which alerts fire when; see design-notes/slos.md.
set -euo pipefail

cd "$(dirname "$0")/.."

# Read the image tags from docker-compose.yml, so this always tests with the
# versions the stack really runs.
prometheus_image=$(grep -m1 -oE 'prom/prometheus:[^[:space:]]+' docker-compose.yml)
alertmanager_image=$(grep -m1 -oE 'prom/alertmanager:[^[:space:]]+' docker-compose.yml)

echo "== promtool check config ($prometheus_image)"
docker run --rm -v "$PWD/docker/prometheus:/etc/prometheus:ro" \
  --entrypoint promtool "$prometheus_image" \
  check config /etc/prometheus/prometheus.yml

echo "== promtool test rules"
docker run --rm -v "$PWD/docker/prometheus:/etc/prometheus:ro" \
  --entrypoint promtool "$prometheus_image" \
  test rules /etc/prometheus/rules/tests/alerts.test.yml

echo "== amtool check-config ($alertmanager_image)"
docker run --rm -v "$PWD/docker/alertmanager:/etc/alertmanager:ro" \
  --entrypoint amtool "$alertmanager_image" \
  check-config /etc/alertmanager/alertmanager.yml
