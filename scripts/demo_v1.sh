#!/usr/bin/env bash
# A short, non-destructive demonstration of authorization and settlement.
# Uses the Compose API at localhost:8080 unless API_URL and API_KEY are set.
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ $# -ne 0 ]]; then
    echo "usage: API_URL=http://localhost:8080 API_KEY=... $0" >&2
    exit 2
fi
for command in curl jq python3; do
    if ! command -v "$command" >/dev/null; then
        echo "$command is required" >&2
        exit 2
    fi
done
api_url="${API_URL:-http://localhost:8080}"
api_url="${api_url%/}"
if [[ -z "${API_KEY:-}" ]]; then
    if [[ "$api_url" != "http://localhost:8080" && "$api_url" != "http://127.0.0.1:8080" ]]; then
        echo "Set API_KEY explicitly when using another API_URL" >&2
        exit 2
    fi
    API_KEY="$(docker compose exec -T api cat /run/api-keys/api_admin_key)"
fi
curl -fsS "$api_url/readyz" >/dev/null

post_json() {
    curl -fsS "$api_url/$1" -H "Authorization: Bearer $API_KEY" \
        -H 'Content-Type: application/json' -d "$2"
}
get_json() {
    curl -fsS "$api_url/$1" -H "Authorization: Bearer $API_KEY"
}

card="$(post_json cards '{"initial_balance_cents":5000}' | jq -er .id)"
first_body="$(jq -nc --arg card "$card" '{network_request_id:("demo-first-"+$card),card_id:$card,amount_cents:1250,currency:"USD",merchant_name:"Corner Cafe",merchant_category_code:"5814"}')"
first="$(post_json authorizations "$first_body")"
first_id="$(jq -er .authorization_id <<< "$first")"
[[ "$(jq -r .decision <<< "$first")" == approved ]]
replay="$(post_json authorizations "$first_body")"
[[ "$(jq -Sc . <<< "$first")" == "$(jq -Sc . <<< "$replay")" ]]
[[ "$(get_json "cards/$card" | jq -er .available_cents)" == 3750 ]]

capture_body="$(jq -nc --arg id "$first_id" --arg network "demo-capture-$card" '{network_capture_id:$network,authorization_id:$id,amount_cents:750}')"
capture="$(post_json captures "$capture_body")"
[[ "$(jq -r .released_cents <<< "$capture")" == 500 ]]
[[ "$(get_json "cards/$card" | jq -er .available_cents)" == 4250 ]]

second_body="$(jq -nc --arg card "$card" '{network_request_id:("demo-second-"+$card),card_id:$card,amount_cents:600,currency:"USD",merchant_name:"Corner Cafe",merchant_category_code:"5814"}')"
second_id="$(post_json authorizations "$second_body" | jq -er .authorization_id)"
reversal_body="$(jq -nc --arg id "$second_id" --arg network "demo-reversal-$card" '{network_reversal_id:$network,authorization_id:$id}')"
post_json reversals "$reversal_body" >/dev/null
final_balance="$(get_json "cards/$card" | jq -er .available_cents)"
[[ "$final_balance" == 4250 ]]
[[ "$(get_json "cards/$card/transactions" | jq -er '.[0].card_spend_cents')" == -750 ]]
[[ "$(get_json "authorizations/$first_id/events" | jq -er length)" == 2 ]]

echo "Approved 1250 cents, replayed the same decision, captured 750 cents, then reversed a second 600-cent hold."
echo "Final available balance: $final_balance cents. Card ID: $card"
echo "Inspect its records at $api_url/cards/$card/authorizations"
