# Five-minute local demo

This walkthrough creates two swipes on one new card. It checks idempotency,
captures part of a hold, reverses another hold and reads the card's ledger.
The script uses unique network IDs, so it can run again without resetting
existing data. It needs Docker, `curl`, `jq` and Python 3.

## Start the stack

From a fresh checkout, run the following command. Compose applies migrations
and waits for healthy services.

```bash
docker compose up -d --build --wait
```

The API is at `http://localhost:8080` and its interactive schema is at
`http://localhost:8080/docs`.

## Run the money flow

```bash
scripts/demo_v1.sh
```

The script reads the local demo administrator key from the API container. It
does not print the key. It opens a card with 5,000 cents, approves 1,250 cents,
replays the exact same swipe and checks that the balance remains 3,750 cents.
It captures 750 cents and releases the unused 500 cents, leaving 4,250 cents
available. A second 600-cent swipe is approved and reversed, leaving the same
4,250-cent balance. It then checks the `card_spend` ledger entry and two events
for the captured authorization. A failed assertion or HTTP request exits
nonzero.

To use another API, set `API_URL` and `API_KEY` explicitly. The default key is
read only for the local Compose URL.

## Explore the result

The script prints the card ID. Use it to inspect the new rows.

```bash
API_KEY=$(docker compose exec -T api cat /run/api-keys/api_admin_key)
CARD_ID='paste-the-card-id-printed-by-the-script'
curl -fsS "http://localhost:8080/cards/$CARD_ID/authorizations" \
  -H "Authorization: Bearer $API_KEY" | jq .
curl -fsS "http://localhost:8080/cards/$CARD_ID/transactions" \
  -H "Authorization: Bearer $API_KEY" | jq .
```

Grafana is at `http://localhost:3000`. The [README](../README.md#metrics-dashboard-and-alerts)
explains its dashboard, traces and alerts. For a larger end-to-end run, use
`docker compose run --rm --build simulate`. That command resets the Compose
stack's `authz_stack` database, including these demo rows, before it starts.
It does not reset a separate development database.
