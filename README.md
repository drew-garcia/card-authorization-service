# Card authorization service

[![CI](https://github.com/drew-garcia/card-authorization-service/actions/workflows/ci.yml/badge.svg)](https://github.com/drew-garcia/card-authorization-service/actions/workflows/ci.yml)

A FastAPI and Postgres service that approves or declines card swipes in real time.

It stays correct under concurrency, retries and failures: one run of 102,000
simulated swipes broke no invariant ([Results](#results)). Release notes are in
[CHANGELOG.md](CHANGELOG.md).

For a short tour, see the [v1.0 overview](docs/v1-overview.md) and
[five-minute demo](docs/demo-v1.md). They summarize what this portfolio
service supports and where its measured limits are.

The [v0.9 performance and recovery report](design-notes/v09-performance-recovery.md)
records isolated k6 results, a 102,000-swipe database restore drill and the
limits of those checks. Its benchmark driver uses a disposable database and
leaves the existing Compose stack data in place.

Upgrading an existing v0.5 installation? Follow the [v0.6 upgrade and
rollback guide](design-notes/upgrade-v06.md) before starting the new services.

## Quick start

| I want to... | Needs | Run | Then |
|---|---|---|---|
| Try the whole system | Docker | `docker compose up -d --wait` | API on <http://localhost:8080> (docs at `/docs`), fake customer's stats on <http://localhost:9000/stats> |
| Demonstrate a swipe through settlement | Docker, curl, jq, Python 3 | `docker compose up -d --build --wait && scripts/demo_v1.sh` | Card balance, replay, capture, reversal, ledger and events are checked; see the [walkthrough](docs/demo-v1.md) |
| Simulate a card network against it and check every invariant | Docker | `docker compose run --rm --build simulate` | exit code 0 = every check passed; reports in `simulator-runs/compose/` |
| Watch it work | Docker | `docker compose up -d --wait`, then a simulation | Grafana dashboard on <http://localhost:3000>, traces on <http://localhost:16686> (see [Metrics, dashboard and alerts](#metrics-dashboard-and-alerts)) |
| Develop | Docker, [uv](https://docs.astral.sh/uv/) | see [Running locally](#running-locally) | API on <http://localhost:8000> with reload |
| Run the tests | Docker, uv | `docker compose up -d postgres redis && uv run pytest` | see [Tests](#tests) |

A first swipe against the Docker stack (`jq` only pulls out the card id):

```bash
API_KEY=$(docker compose exec -T api cat /run/api-keys/api_admin_key)
CARD=$(curl -s localhost:8080/cards -H "Authorization: Bearer $API_KEY" -H 'content-type: application/json' \
  -d '{"initial_balance_cents": 5000}' | jq -r .id)
curl -s localhost:8080/authorizations -H "Authorization: Bearer $API_KEY" -H 'content-type: application/json' -d '{
  "network_request_id": "demo-'"$CARD"'", "card_id": "'"$CARD"'", "amount_cents": 1250,
  "currency": "USD", "merchant_name": "Corner Cafe", "merchant_category_code": "5814"}'
# -> {"decision": "approved", "decline_reason": null, ...}; send it again: the same answer, no second debit
curl -s localhost:8080/cards/$CARD -H "Authorization: Bearer $API_KEY"   # -> "available_cents": 3750
```

Stop with `docker compose down` (data is kept in the `pgdata` volume) or
`docker compose down -v` (deletes it). `docker compose ps` shows each service's
health and `docker compose logs -f api` follows its [JSON logs](#logs).

## API access

Send one `Authorization: Bearer <key>` header. In `/docs`, choose **Authorize**
and paste the key alone. Missing or invalid keys get 401 with a Bearer challenge.
A recognized key without the required permission gets 403. Business routes
check permissions before reading the request body, so malformed JSON returns
422 only after access is granted. The outer load limiter can still return
503 before the route runs.

### Review and investigation

Administrators can list flagged decisions with `GET /reviews?status=open&limit=50&offset=0`.
Use `status=resolved` or `status=all` to inspect completed work. Each item has a
`source_type` (`authorization` or `advice`) and a `source_id`. Read one at
`GET /reviews/{source_type}/{source_id}` and its resolution history at
`GET /reviews/{source_type}/{source_id}/history`. Resolve once with
`POST /reviews/{source_type}/{source_id}/resolve` and a JSON body such as
`{"outcome":"escalated","note":"Investigate overspend"}`. Allowed outcomes are
`confirmed`, `dismissed` and `escalated`. The API records the authenticated
client ID as reviewer. A second resolution returns 409.

Reader and administrator keys can inspect `GET /authorizations/{id}` and
`GET /authorizations/{id}/events`, plus `GET /cards/{id}/authorizations`,
`GET /cards/{id}/holds` and `GET /cards/{id}/transactions`. Card history
endpoints accept `limit` (1–100) and `offset`. These are read-only views.

Routes that accept JSON allow up to 65,536 bytes (64 KiB) per request by
default, including whitespace. Set `MAX_REQUEST_BODY_BYTES` to a positive
byte count and restart the native API or recreate the Compose API to change
it. A larger `Content-Length` gets 413 before any body read. The API also
counts bytes while reading, including for chunked uploads. On 413, reduce
the payload before retrying. This limit bounds what the API collects for
JSON parsing. Configure upload timeouts separately at the proxy.

For a 422 response, use `detail[].type` and `detail[].loc` to identify the error.
For example, a missing swipe amount in a stand-in advice has type `missing`
and location `["body", "authorization", "amount_cents"]`. Unexpected fields
point to their containing object so the response never repeats the unknown
key. Each issue includes a short `msg`. Submitted values and validator context
are omitted.

| Server setting | Allowed operations |
| --- | --- |
| `API_NETWORK_KEY` | POST authorizations, captures, reversals and advices |
| `API_READER_KEY` | GET cards, webhook endpoint metadata and event deliveries |
| `API_WEBHOOK_KEY` | Manage webhook endpoints and signing secrets, inspect deliveries and replay events |
| `API_ADMIN_KEY` | All of the above plus creating cards |

Each key grants its role across the entire service. There is no per-customer
isolation. Use TLS outside local development. Keep
`/metrics`, `/healthz`, `/readyz` and the OpenAPI documentation on a trusted
network because they remain unauthenticated. Webhook signing secrets are separate.

**Compose** generates all four keys on first startup in the `api-keys` volume.
Read a key with `docker compose exec -T api cat /run/api-keys/api_network_key`
(substitute the lower-case setting name). The simulation and k6 containers
use the admin key for setup and traffic. Treat them as trusted clients.
To rotate a key, stop the API, remove just that role's file using the
`api-keys` service, then run `docker compose up -d --wait` and update clients.
Deleting the volume rotates all four.

**Native deployments** must configure at least one role before starting the
API. Supply distinct random keys via environment variables, a local ignored
`.env` or files in `API_KEYS_DIR` named as above, in that precedence order.
Use 32–128 letters, digits, underscores or hyphens. Generate a fresh key for
each role with `openssl rand -hex 32`. Restart all API workers after changes.
The simulator and timing script read the client credential from the exported
`API_KEY` variable. The simulator also sends it to an optional `--auth-url`,
so only specify a trusted proxy.

### Named API keys

For separate credentials per caller, set `API_CLIENTS_FILE` to a private UTF-8
JSON file. The API reads it at startup alongside any role keys above. You can
also use the file alone. Keep it outside the repository. In Compose, mount
it read-only into the API container alone and set `API_CLIENTS_FILE` there
to the container path. Leave the shared demo volume for demo keys.

Replace both placeholders with distinct keys from `openssl rand -hex 32`.

```json
[
  {"id": "issuer-a-01", "role": "network", "key": "<first key>"},
  {"id": "issuer-b-01", "role": "network", "key": "<second key>"}
]
```

Use `network`, `reader`, `webhook` or `admin` as the role. These names are
reserved as log IDs for the corresponding role keys. Choose unique, public
IDs of 1–31 lowercase ASCII letters, digits, underscores or hyphens starting
with a letter. Missing files, empty lists, invalid entries, duplicate IDs
and reused keys prevent startup.

To rotate a key, add a second entry with a fresh ID and the same role,
restart all API workers, then switch the client. Check `api_client_id` in
request logs before removing the old entry. Revocation takes effect on each
worker when it restarts. To retire the last named key, unset
`API_CLIENTS_FILE` and ensure at least one role key remains.

## Architecture

```mermaid
flowchart LR
    net["Card network<br/>(simulator/)"]
    cust["Customer webhook endpoint<br/>(receiver: fake customer)"]

    subgraph app["Service processes"]
        api["api<br/>FastAPI on uvicorn, 4 workers<br/>routers, then services"]
        expiry["hold-expiry worker"]
        delivery["delivery workers x2<br/>8 threads each"]
    end

    subgraph pg["Postgres 17"]
        money[("cards, authorizations, holds<br/>captures, reversals, advices<br/>ledger_transactions, ledger_entries")]
        outbox[("outbox_events")]
        hooks[("webhook_endpoints<br/>webhook_deliveries<br/>webhook_delivery_attempts")]
    end

    redis[("Redis 7.4<br/>velocity windows")]
    obs["Prometheus, Grafana,<br/>Alertmanager, Jaeger"]
    checker["authz-check-invariants"]

    net -- "POST /cards, /authorizations,<br/>/captures, /reversals, /advices" --> api
    api -- "Lua: check and reserve<br/>(50 ms, fail open)" --> redis
    api -- "change + its event,<br/>one transaction" --> money
    api --> outbox
    expiry -- "expire stale pending holds,<br/>FOR UPDATE SKIP LOCKED" --> money
    expiry --> outbox
    outbox -- "fan out, one row per endpoint" --> hooks
    delivery -- "claim batches,<br/>FOR UPDATE SKIP LOCKED,<br/>advisory-lock slots" --> hooks
    delivery -- "signed POST (Standard Webhooks)<br/>with X-Request-ID" --> cust
    checker -. "read-only snapshot,<br/>run log, git history" .-> pg
    obs -. "scrape /metrics,<br/>receive traces" .-> app
```

- **The API never talks to customers.** It records each decision, capture, reversal
  and expiry together with an `outbox_events` row in one transaction; the delivery
  workers send them later. A slow or broken customer can't slow a swipe down or
  undo one, and a crash between the change and the webhook loses nothing.
- **Every process is stateless,** so any of them can be run many times over.
  Postgres arbitrates: a conditional `UPDATE` for balances, row locks for holds,
  unique constraints for network IDs, `SKIP LOCKED` so workers never claim the same
  row, and advisory locks for per-endpoint concurrency.
- **Routers are thin.** `src/authz/api/` validates and calls `src/authz/services/`,
  which holds every SQL statement and every transaction. The workers in
  `src/authz/workers/` call the same services.

One swipe, start to finish:

```mermaid
sequenceDiagram
    autonumber
    participant N as Card network
    participant A as api
    participant R as Redis
    participant P as Postgres
    participant D as delivery worker
    participant C as Customer

    N->>A: POST /authorizations (network_request_id)
    A->>R: Lua: take a slot in the card's sliding windows (5 / 10 min, $500 / 24 h)
    Note over A,R: over a limit: no debit, recorded as declined (velocity_exceeded).<br/>Redis down: skip the check (fail open). A decline gives the slot back.
    A->>P: BEGIN
    A->>P: UPDATE cards SET available_cents = available_cents - amount<br/>WHERE id = card AND available_cents >= amount
    Note over A,P: no row back: declined (insufficient_funds or card_not_found)
    A->>P: INSERT authorization ON CONFLICT (network_request_id) DO NOTHING
    alt repeat of a network_request_id
        A->>P: ROLLBACK (undoes the debit)
        A-->>N: same body: the original answer. Different body: 409
    else first time
        A->>P: INSERT hold (if approved), INSERT outbox_events
        A->>P: COMMIT
        A-->>N: 200 approved or declined
    end
    D->>P: fan out to webhook_deliveries, claim a batch (SKIP LOCKED)
    D->>C: POST event, signed, webhook-id = event id
    C-->>D: 2xx
    D->>P: mark delivered, record the attempt, COMMIT
    Note over N,P: later, one of: POST /captures, POST /reversals or the<br/>hold-expiry worker locks the hold and settles it once,<br/>with ledger entries and its own outbox event
```

Why each step is safe under concurrency, retries and crashes is in
[Correctness guarantees](#correctness-guarantees); webhook retries, ordering and
replay in [Webhooks](#webhooks); the Compose layout in
[design-notes/compose-stack.md](design-notes/compose-stack.md).

## The whole stack in Docker

Needs only Docker. From a fresh clone:

```bash
docker compose run --rm --build simulate   # build, start everything, simulate 10 s, check; exit 0 = pass
docker compose up -d --wait                # or just start the stack and leave it running

# A longer, harder run: 10 minutes at 20 swipes/s. Raise the velocity limits on
# the same command (it recreates the api with them), or most swipes stop at
# velocity_exceeded; 3,600 cards keep cards from running dry or hitting the
# per-window limit (design-notes/results-100k.md, "Method").
VELOCITY_MAX_AUTHORIZATIONS=10 VELOCITY_DAILY_LIMIT_CENTS=100000000 \
  SIM_SECONDS=600 SIM_RATE=20 SIM_CARDS=3600 docker compose run --rm --build simulate

# Any length, with the box, metrics and a results table recorded around it
# (the 100,000-swipe run in Results below):
scripts/long_run.sh --name my-run --rate 20 --seconds 600
```

| Service | Host port | What it is |
|---|---|---|
| `api` | 8080 | `uvicorn --workers 4`; `/healthz` (process up) and `/readyz` (database reachable) |
| `delivery` | – | 2 webhook delivery workers |
| `hold-expiry` | – | the hold expiry worker |
| `receiver` | 9000 | the fake customer; stats at `/stats` |
| `postgres` | 5433 | Postgres 17; the stack uses its own `authz_stack` database |
| `redis` | 6380 | Redis 7.4: per-card velocity windows (append-only file, no eviction) |
| `prometheus` | 9090 | Prometheus 3.16: scrapes the API and the workers, evaluates the SLO and alert rules |
| `alertmanager` | 9093 | routes firing alerts by severity (no real receiver yet) |
| `grafana` | 3000 | the provisioned `Card authorization` dashboard; anonymous viewers, no login needed to look |
| `jaeger` | 16686, 4318 | Jaeger v2: trace UI and the OTLP/HTTP endpoint the services send to |
| `migrate`, `stack-db` | – | one-offs: create `authz_stack` if missing, then `alembic upgrade head` |
| `simulate` | – | one-off (profile `sim`): the simulator and the invariant checker |
| `toxiproxy`, `simulate-stand-in` | – | profile `sim`: adds latency between the simulator and the API, so the network stands in ([Fallback approvals](#fallback-approvals-stand-in)) |

`simulate` **empties `authz_stack`** first: the checker's strict mode expects every
row to come from the run. It registers the receiver as the webhook endpoint,
simulates, checks, waits until the delivery workers have sent the receiver every
event (signed, once each), expires the pending holds and checks again. The run log
and reports land in `simulator-runs/compose/`. Your dev database (`authz`) and the
tests' (`authz_test`) are never touched. Ports, worker counts and the run length are
set in `.env` (see `.env.example`); none is needed. Published ports listen on
`127.0.0.1` only (`BIND_ADDRESS` changes that). Design and edge cases:
`design-notes/compose-stack.md`.

Workers have no HTTP port, so they touch a heartbeat file while all their threads
are alive, and the health check fails when it goes stale. Plain Docker Compose only
reports `unhealthy`; it restarts a container when its process exits.

## On AWS (Terraform)

The same stack on one EC2 instance, with Postgres on RDS and the passwords in SSM
Parameter Store (`infra/terraform/`). No inbound ports and no SSH key: commands
and the Grafana tunnel go through SSM Session Manager. The deploy goes up, runs a
short simulation, gets a dashboard screenshot, and comes down again, at about
$0.09/hour. A $20 AWS Budgets alert, created by hand, is required before anything
is applied.

```bash
scripts/aws_demo.sh preflight && scripts/aws_demo.sh plan   # read the plan
scripts/aws_demo.sh apply && scripts/aws_demo.sh wait && scripts/aws_demo.sh up
scripts/aws_demo.sh simulate && scripts/aws_demo.sh screenshot
scripts/aws_demo.sh destroy                                 # then checks nothing is left
```

`docker-compose.aws.yml` is the override that swaps the Postgres container for RDS
(TLS with `verify-full`, 2 API workers to fit db.t4g.micro's ~80 connections). The
Terraform has offline tests against a mocked provider (`terraform test`, run in CI).
Design, the review of the delegated first draft, cost, runbook and what doesn't work
there yet: [design-notes/aws-deploy.md](design-notes/aws-deploy.md).

## Running locally

Needs [uv](https://docs.astral.sh/uv/) and Docker.

```bash
umask 077                     # new files are private to your user
cp .env.example .env          # first setup only, preserve existing keys on upgrades
export API_KEY=$(openssl rand -hex 32)  # client key for this shell
printf 'API_ADMIN_KEY=%s\n' "$API_KEY" >> .env
printf 'WEBHOOK_ENCRYPTION_KEY=%s\n' "$(openssl rand -hex 32)" >> .env
docker compose up -d postgres redis # Postgres 17 on localhost:5433, Redis on 6380 (plain `up` starts the whole stack)
uv sync
uv run alembic upgrade head   # create the tables
uv run fastapi dev            # API on http://localhost:8000, docs at /docs
```

Data lives in the `pgdata` Docker volume, so it survives `docker compose restart`
and `docker compose down`. `docker compose down -v` deletes it.

The tests' `authz_test` database is created by `docker/initdb/` only when the volume
is first initialised. If yours predates it (the tests fail with `database
"authz_test" does not exist`), create it once:
`docker compose exec postgres createdb -U authz authz_test`.

## Correctness guarantees

These hold however requests interleave, across any number of API processes and
expiry workers. Each one is enforced by Postgres (a constraint, a lock or a single
statement), not by Python checking first. The ones that depend on timing have
concurrency tests, which CI runs 10 times against real Postgres.

- **A card is never over-approved.** The balance check and the debit are one
  conditional `UPDATE cards ... WHERE available_cents >= :amount`. A concurrent swipe
  on the same card waits for the row lock, then re-checks against the committed
  balance. The one way below zero is a stand-in advice: the network has already
  approved that swipe, so it is recorded in full, and the shortfall is stored as
  `overspend_cents` and flagged for review ([Fallback approvals](#fallback-approvals-stand-in)).
  The checker allows exactly that much below zero and no more.
- **Checked swipes must fit both velocity limits** (5 approvals per 10 minutes
  and $500 per rolling 24 hours). A Redis Lua script checks and reserves a
  slot atomically. Network stand-ins and approvals during a Redis outage can
  exceed these limits. Both count against subsequent checked swipes.
  See [Usage limits](#usage-limits) and [Redis policy](#redis-policy).
- **Money is whole cents.** Every amount is an integer number of cents (`BIGINT` in
  Postgres), never a float.
- **Every network ID is processed once.** `network_request_id`, `network_capture_id`
  and `network_reversal_id` have unique constraints. A repeat with the same body gets
  the original response; a repeat with a different body gets `409`.
- **A hold is settled at most once.** A capture, a reversal and the expiry worker
  all lock the hold row first, so exactly one of them moves it out of `pending`. The
  expiry worker uses `FOR UPDATE SKIP LOCKED`, so many copies can run at once.
- **Each change commits whole or not at all.** A debit and its hold, a capture and its
  ledger entries, a release and its hold update each happen in one transaction.
- **Every change announces itself exactly once.** Each authorization decision,
  capture, reversal, expiry and advice writes one row to `outbox_events` in the same
  transaction as the change (a transactional outbox). If the transaction rolls back,
  even at `COMMIT`, the event goes with it; a retry or a `409` writes none.
- **Webhooks are delivered at least once, signed, in order per authorization.**
  Each event goes to every registered endpoint. A delivery is marked delivered in
  the same transaction that claimed it, after the endpoint answered `2xx`. Normally,
  SIGTERM included, each event reaches each endpoint once; a crash between the `2xx`
  and the commit sends that batch again, so receivers dedupe on `webhook-id`.
- **One slow customer can't hold up the others.** Each endpoint has `max_in_flight`
  concurrency slots (Postgres advisory locks, freed even if a worker is killed), so
  it never has more requests in flight than that, across every worker.
- **The ledger always balances.** A deferred constraint trigger refuses any commit
  in which a ledger transaction's entries don't sum to zero.
- **Balances match the books.** For every card, available = limit - pending holds -
  captured. `authz.invariants.check_invariants()` checks this and the ledger rules
  after 1,000 random concurrent operations in `tests/concurrency`.

### How the authorization race was fixed

Two swipes on the same card could both read the same balance, both decide it fits,
and both subtract it. Three fixes were measured with 50 concurrent $10 swipes,
`uvicorn --workers 4` and Postgres 17. Each cell is the median of 5 bursts, shown as
`pass 1 / pass 2`. **Way 2 shipped.** The full write-up, code for each way and how to
rerun the numbers are in [design-notes/race-fixes.md](design-notes/race-fixes.md).

| | Correct? | Race test, 20 runs | p50, one card (ms) | p99, one card (ms) | p50, a card each (ms) | p99, a card each (ms) | Retries per 50 swipes | 503s per 50 swipes |
|---|---|---|---|---|---|---|---|---|
| 1. `SELECT ... FOR UPDATE` | Yes | 20 / 20 | 612 / 461 | 922 / 733 | 377 / 398 | 495 / 574 | 0 | 0 |
| 2. Conditional `UPDATE` (shipped) | Yes | 20 / 20 | 438 / 474 | 635 / 670 | 335 / 326 | 520 / 442 | 0 | 0 |
| 3. `SERIALIZABLE` + 3 retries | Money yes, availability no | 3 / 20 | 972 / 937 | 1186 / 1204 | 502 / 443 | 647 / 573 | 106–120 (one card), 0–1 (a card each) | 25–32 (one card), 0 (a card each) |

Way 2 is correct with no retries and no `503`s, as fast as way 1 or faster, and keeps
the whole invariant in one statement. Way 3 keeps the money right but turns away
about half the swipes on a busy card.

## Results

One continuous run of **102,000 simulated swipes** against the whole Docker stack
found **no violation**. The network simulator sent duplicates, bursts, same-ID
retries, captures, partial captures, reversals and capture/reversal races. Then the
invariant checker ran twice: after the run, and after every pending hold had expired.

| | 102,000-swipe run |
|---|---|
| Swipes | **102,000** in one run, 20/s for 85 minutes, 3,600 cards; 193,344 requests in all |
| Decisions | 79,481 approved (77.9%), 14,727 `insufficient_funds` (14.4%), 7,792 `velocity_exceeded` (7.6%) |
| Money paths | $3,742,824.90 authorized; 52,229 captures (17,161 partial), $2,061,781.66; 16,592 reversals; 10,660 holds expired |
| Duplicates (same ID, same body) | 8,437 sent; **0** answered differently, **0** refused as a different body |
| Retries | 2,249, after 245 timeouts, 5,163 load-shed 503s and 9 dropped connections; every retried ID answered in the end; **0** server errors |
| Capture/reversal races | 1,632, each with **exactly one** winner |
| Card balances vs the simulator's books | **3,600 of 3,600** match (334 unanswered requests resent with the same ID, all answered) |
| Invariant checker (7 hard rules + velocity policy) | **all pass**, after the run and after expiry |
| Webhooks | 181,481 events, **181,481 delivered once**; 0 dead, 0 bad signatures, 0 out of order |
| Deadlocks | 0 |
| Decision latency (server) | p50 36.8 ms, p95 228.7 ms, p99 451.4 ms: **80.8% under 100 ms, SLO (99%) missed** |
| Webhook latency | 100% within 60 s (SLO 99.9%: met) |
| Box | one shared 4-vCPU, 8 GB VM running the stack and the simulator; commit `e5c867b`, 2026-12-13 |

The latency SLO is the one miss. This box runs the stack's 12 containers and a simulator
sending 1.9 requests per swipe on 4 vCPUs. The k6 baseline, which sends only swipes,
meets it at 12/s ([Load test](#load-test-k6)).

Before the run could pass, three things had to be fixed:

- three checker queries were quadratic and would have hit their 60 s timeout;
- requests left unanswered at the end of a run used to take their cards out of the
  balance check (the simulator now resends them by network ID);
- the long-run sizing recipe was wrong.

Method, pilots, every table and the open questions:
[design-notes/results-100k.md](design-notes/results-100k.md). Reproduce it
(about 95 minutes, results in `simulator-runs/long/r100k/results.md`):

```bash
docker compose up -d --wait
scripts/long_run.sh --name r100k --rate 20 --seconds 5100 --delivery-timeout 900
```

## Usage limits

Each card has two velocity limits. Over either one, the swipe is declined with
`velocity_exceeded`:

| Limit | Default | Setting |
|---|---|---|
| approvals in a sliding 10 minutes | 5 | `VELOCITY_MAX_AUTHORIZATIONS`, `VELOCITY_WINDOW_SECONDS` |
| approved cents in a sliding 24 hours | 50,000 ($500) | `VELOCITY_DAILY_LIMIT_CENTS`, `VELOCITY_DAILY_WINDOW_SECONDS` |

`VELOCITY_ENABLED=false` turns both off.

- **One Lua script, one atomic step.** Each card has a Redis sorted set (network ID
  → time admitted) and a hash (network ID → cents). One script drops old entries,
  counts and sums the window, and reserves a slot if the swipe fits. Redis runs a
  script with nothing in between, so two API processes can't both see "4 so far".
  It reads the time from Redis (`TIME`), so every process shares one clock.
- **Only approvals count.** A `velocity_exceeded` decline never takes a slot, and
  an `insufficient_funds` decline gives its slot back. Someone short of funds isn't
  locked out after topping up. The cost: it doesn't stop card testing, which would
  need a separate attempt-rate limit.
- **Retries count once.** Committed requests replay from Postgres before taking a
  lock. For new requests the API locks the card and checks the ID again. Redis
  rejects a reservation with the same ID and a different amount.
- **If the commit reply is lost**, the API checks for a committed approval under
  the card lock before freeing the slot. If Postgres is still unreachable, the
  slot stays reserved until it expires. This can cause an early decline.
- **After Redis loses its windows**, the next new swipe on each card restores
  its recent approvals from Postgres before admission. A background worker
  continues to add approvals flagged during outages. The card lock spans the
  Redis check, so a slow Redis can increase database pool and lock waits.
- **All approvals count once.** A [stand-in](#fallback-approvals-stand-in)
  that creates or overrides a decision counts from the advice. A match keeps
  the original approval time. Reversals and expiries release funds, but the
  approval still counts until each window ends. For example, four ordinary
  approvals and one network approval in ten minutes use all five slots.

Longer simulations need higher limits, or most swipes stop at `velocity_exceeded`
and money barely moves. Put the limits on the same `run` command, because `run`
recreates the api with them:

```bash
VELOCITY_MAX_AUTHORIZATIONS=1000 VELOCITY_DAILY_LIMIT_CENTS=100000000 \
SIM_SECONDS=600 SIM_RATE=25 SIM_CARDS=500 docker compose run --rm --build simulate
```

Details and tests: [design-notes/velocity-limits.md](design-notes/velocity-limits.md).

## Redis policy

Redis holds only the velocity windows, never money. That decides how it fails.

**When Redis is slow or down: fail open, and flag.**

- Every Redis call gives up after **50 ms** (`REDIS_TIMEOUT_SECONDS`), with
  redis-py's retries off. Healthy, it answers in about 1 ms.
- If Redis doesn't answer, the swipe is decided on the balance alone. The
  conditional `UPDATE` in Postgres still stops anyone spending money they don't
  have. Only "how often" and "how much per day" go unchecked.
- Each approval made that way is stored with `review_reason = 'velocity_unchecked'`
  and carries the same field in its `authorization.approved` webhook. A partial
  index makes `WHERE review_reason IS NOT NULL` a cheap review queue. Declines
  aren't flagged, because they moved no money.
- A **circuit breaker** in each API process stops calling Redis after 5 failures in
  10 s, skips it for 5 s, then lets one call through to test it
  (`VELOCITY_BREAKER_*`). During an outage, swipes don't each wait out the timeout.
- **Why not fail closed?** Declining every swipe because a fraud control is down
  turns our outage into every cardholder's outage. The loss from failing open is
  bounded: limits return within about 5 s of Redis coming back, and the balance is
  enforced throughout. Fail closed is right for a control that guards money
  directly, or for a card program whose risk team asks for it.

**How Redis keeps the data: append-only file, `noeviction`.**

- If Redis evicted a window key under memory pressure, that card's limit would
  quietly reset. With `noeviction`, a full Redis refuses writes instead. That's an
  error, so the policy above applies: fail open, and flag.
- With the append-only file, a restart keeps the windows. Without it, every card
  would get a fresh set of limits.

The [Redis-outage screenshot](#metrics-dashboard-and-alerts) shows the breakers
opening and decisions continuing. Reasoning, the timeout's edge cases and the
outage test: [design-notes/redis-failure-policy.md](design-notes/redis-failure-policy.md).

## Fallback approvals (stand-in)

If we don't answer a swipe within the network's 1 s, the network **stands in**. It
approves small swipes itself (up to $50 in the simulator) and declines the rest,
then sends us the decision with `POST /advices`. The merchant has already been
told, so an advice for a known card is binding; we reconcile it with whatever
we have for the same `network_request_id`. An advice for an unknown card
returns 404 and is not recorded, because this project has no suspense account.

| Ours | Advice | Outcome | Money |
|---|---|---|---|
| nothing yet | approved | `created` | debit and a new hold, even past zero |
| nothing yet | declined | `created` (declined, `stand_in_declined`) | none |
| same decision | same | `matched` | none |
| declined | approved | `approved_override` | debit and a new hold, even past zero |
| approved, hold pending | declined | `released_hold` | hold voided, cents back |
| approved, hold already settled | declined | `unreconciled` | none, flagged |

- **Overspend is recorded, not hidden.** If the balance doesn't cover an approved
  advice, the card goes below zero. The shortfall is stored as `overspend_cents`,
  and the advice is flagged `stand_in_overspend`. A card below zero declines every
  ordinary swipe until money comes back.
- **The only unguarded debit.** Every other debit is
  `UPDATE ... WHERE available_cents >= :amount`. The checker's static scan allows
  exactly this one function. It reports fallback overspends in their own section,
  not as failures.
- **Idempotent on `advice_id`** (hard rule 4): a repeat gets the original answer,
  and a different body gets `409`.

```bash
docker compose run --rm --build simulate-stand-in    # Toxiproxy adds 1.5 s to swipes; exit 0 = every rule holds
SIM_TOXIC_STREAM=upstream docker compose run --rm simulate-stand-in   # delay requests instead of answers
```

Lock order, conflicts and the review queue:
[design-notes/stand-in-advices.md](design-notes/stand-in-advices.md).

### Load shedding

Stand-in kicks in when we're slow, so being slow on purpose is better than being
slow by accident. Each API process runs at most `MAX_IN_FLIGHT_REQUESTS` (8)
requests at once. Past that, a request gets `503` with `Retry-After: 1` in about a
millisecond, before any work is done, so it is always safe to resend. Two slots
are kept for advices, captures and reversals (`LOAD_SHED_RESERVED_SLOTS`). Health
probes and `/metrics` are never shed. At 50 swipes/s on the test box, this cut
client timeouts from 18,520 to 93
([design-notes/load-shedding.md](design-notes/load-shedding.md)).

## Hold expiry worker

Approved swipes put a pending hold on the card. If the network never captures or
reverses it, the hold expiry worker expires it and gives the money back:

```bash
uv run authz-hold-expiry      # or: uv run python -m authz.workers.hold_expiry
```

Every `HOLD_EXPIRY_INTERVAL_SECONDS` (default 60) it expires pending holds older
than `HOLD_EXPIRY_SECONDS` (default 7 days), `HOLD_EXPIRY_BATCH_SIZE` (default 100)
per transaction. It claims holds with `FOR UPDATE SKIP LOCKED`, so any number of
copies can run at once without releasing a hold twice. Stop it with Ctrl-C or SIGTERM.

## Webhooks

Each registered endpoint receives signed JSON events. An operator must first
approve its exact URL in `WEBHOOK_ALLOWED_URLS` on both the API and delivery
workers. The native default is an empty list. Compose defaults to
`["http://receiver:9000/events"]`. An override replaces the list, so include
the receiver if you run the simulator.

For the native fake customer, add this line to `.env` before starting the API
and worker, then restart any running processes.

```dotenv
WEBHOOK_ALLOWED_URLS='["http://127.0.0.1:9000/events"]'
```

**Upgrade existing installations** by listing all approved endpoints first.
The service compares normalized HTTP or HTTPS URLs including path and query.
Use HTTPS and domains you control outside local development. The policy trusts
the approved host's DNS and network routing. Workers ignore environment proxy
settings and never follow redirects.

Unlisted registrations return 403. After a worker restart, removing a URL
also blocks sends to previously registered endpoints, including retries and
replays. The worker records a failed attempt without an HTTP status and uses
the usual retry and dead delivery rules. Removing approval leaves the stored
registration intact.

Delivery workers reuse HTTP connections across deliveries. They discard
`Set-Cookie` on every response, including redirects and errors, and send no
`Cookie` header. Receivers should verify each delivery using its signature.
Retries and replays follow the same rule.

Register the endpoint with a webhook or admin key, then start the worker.

```bash
curl -s localhost:8000/webhook-endpoints -H "Authorization: Bearer $API_KEY" -H 'content-type: application/json' \
  -d '{"url": "http://127.0.0.1:9000/events", "max_in_flight": 4}'
# -> {"id": "...", "secret": "whsec_...", ...}  the secret is only shown here

uv run authz-delivery         # run as many as you like
```

Until an endpoint exists, events wait in the outbox rather than being dropped. A new
endpoint receives events created from then on. Try it with the fake customer, which
verifies signatures, counts deliveries per event and applies each event once:

```bash
FAKE_CUSTOMER_SECRET=whsec_... uv run authz-fake-customer   # stats at :9000/stats
```

### Signatures

Deliveries follow [Standard Webhooks](https://www.standardwebhooks.com), so any of
its libraries can verify them (the tests check ours against the reference Python
one):

- `webhook-id`: the event id. The same on every retry and replay: the dedupe key.
- `webhook-timestamp`: Unix seconds, signed afresh on every attempt, so a retry an
  hour later still passes the receiver's 5-minute freshness check.
- `webhook-signature`: `v1,<base64 HMAC-SHA256>` of `{id}.{timestamp}.{body}` with
  the endpoint's secret. Verify the raw body, before parsing it.

`authz.services.signing.verify()` is a reference receiver check.

Each delivery also sends `X-Request-ID`: the ID of the API request that caused the
event (see [Logs](#logs)). It is not signed, it isn't part of the body, and events
written before it existed don't have one. Quote it to find the request in our logs.

### Signing secret storage

The API encrypts both active and pending signing secrets before writing them
to Postgres. The delivery worker decrypts them when loading a batch. Each
AES-256-GCM ciphertext is bound to the endpoint ID and the signing secret's
rotation ID. If authentication fails, the batch rolls back before sending
and remains pending. Restore the correct key or repair the affected data
before resuming delivery.

**Native setup** requires a separate 32-byte random key encoded as 64 hex
characters. Supply the same `WEBHOOK_ENCRYPTION_KEY` to the API, migration
process and delivery workers via your secret manager or local `.env`.
Alternatively put the hex value in a file named `webhook_encryption_key`
under `WEBHOOK_KEY_DIR`. See [Running locally](#running-locally) for first
setup. Keep this key stable across restarts and signing-secret rotations.

**Compose** generates the key in the `webhook-key` volume. The API, delivery
workers and migration container mount it read-only. Back up the key separately
from the database. Losing this volume while retaining Postgres, including
when replacing the AWS demo instance with an existing RDS database, requires
restoring the matching key. Creating a new key cannot recover the secrets.

**Upgrade** with a database backup and the storage key available. Stop the API
and delivery workers, apply `uv run alembic upgrade head` using the new code,
then start the upgraded services. For Compose, stop `api` and `delivery` and
run `docker compose up -d --build --wait`. Revision `81ad38dce14f` locks
`webhook_endpoints` while rewriting existing keys in one transaction. It
preserves ongoing rotations. Downgrading to `9bbce12f42a8` requires the same
key and restores plaintext. Protect older backups, logs and database snapshots
that may still contain plaintext.

To change the storage key, follow the [offline rotation runbook](design-notes/webhook-storage-key.md).
The `authz-rekey-webhooks` command verifies keys, previews a change and
re-encrypts existing secrets only with `--apply`. Keep API and delivery
workers stopped through the database change and key installation.
Receivers keep their signing secrets.

### Rotate a webhook signing secret

Use the webhook or admin role. Run `uv run alembic upgrade head` and upgrade
all delivery workers and API processes before the first rotation. Existing
endpoints keep their original secret.

1. Send `POST /webhook-endpoints/{endpoint_id}/rotations` with no body. The
   201 response contains `rotation_id` and a fresh `secret`. Store the secret
   securely now. It is only returned once.
2. Install the new secret on the receiver alongside the old one. During the
   overlap, new batches carry two space-separated signatures in one
   `webhook-signature` header. Check that the receiver verifies the replacement
   against the raw body. The overlap lasts until you explicitly end it.
3. Send `POST /webhook-endpoints/{endpoint_id}/rotations/{rotation_id}` with
   `{"action":"complete"}` to promote the replacement or `{"action":"cancel"}`
   to discard it. Both return 204. Keep the selected key on the receiver.
   Workers load keys once per batch, so let batches already in progress drain
   before removing the retired key from the receiver. Retries and replays
   use the keys loaded for their new batch.

Only one rotation can be pending. A competing start or a stale decision
returns 409. If a response is lost, check `GET /webhook-endpoints/{endpoint_id}`.
The `pending_rotation_id` identifies an open rotation. The `active_rotation_id`
identifies the most recently promoted secret and is null for the original.
If the replacement secret was lost, cancel its pending rotation and start
again. Endpoint reads never return signing secrets.

### Retries, dead deliveries and replay

- **Fan-out.** The worker copies each new event into `webhook_deliveries`, one row
  per endpoint, in one statement, so an event goes to all endpoints or none.
- **Retries.** A failed attempt (refused, timed out after `DELIVERY_TIMEOUT_SECONDS`,
  or not `2xx`) ends that endpoint's batch, and the delivery waits 2, 4, 8, ...
  seconds (up to `DELIVERY_MAX_BACKOFF_SECONDS`) before the next try. Every attempt,
  successful or not, is a row in `webhook_delivery_attempts` with its status code,
  error and duration.
- **Dead.** After `DELIVERY_MAX_ATTEMPTS` (default 8, about 4 minutes with the
  default backoff) failures in a row, the delivery is marked `dead` and logged. A
  dead delivery no longer holds up later events of its authorization.
- **History.** `GET /events/{id}/deliveries` shows each endpoint's status and every
  attempt. For new transport failures, the worker records the exception
  category (for example, `DeliveryError: ReadTimeout`) and a null status.
  Logs and traces omit the underlying transport message, which can contain
  private URL values. HTTP failures still include the response status.
  Existing history keeps its original text.
- **Replay.** `POST /events/{id}/replay` (optionally `?endpoint_id=...`) sends a
  delivered or dead event again with a fresh set of attempts; a delivery that is
  still pending is left alone, so replaying twice in a row sends once. `webhook-id`
  stays the same, so a receiver that already applied the event drops it.

### Ordering and concurrency

- **Ordering.** Postgres assigns a sequence at each outbox insert, including
  multiple inserts in one transaction. A delivery waits while an earlier
  event of the same authorization is pending for that endpoint. An event
  that exhausts its retries stops blocking later deliveries. Replaying it
  can deliver it after newer events. Timestamps alone cannot break ties.
- **Concurrency.** Each worker process runs `DELIVERY_CONCURRENCY` threads (default
  8; it must fit in `DB_POOL_SIZE`). A batch must hold one of its endpoint's
  `max_in_flight` slots; an endpoint with every slot busy is skipped, not waited for.
- **Shutdown.** On SIGTERM or Ctrl-C every thread finishes the batch in hand,
  commits, then the process exits.

## Logs

The API and the workers write one JSON object per line to stderr, so `jq` or a log
store can filter on fields. Every line has `ts` (UTC), `level`, `logger`, `msg`,
`request_id` and `thread`, plus fields for what happened:

```json
{"ts": "2026-12-05T00:36:39.903+00:00", "level": "INFO", "logger": "authz.api.authorizations",
 "msg": "authorization decided", "request_id": "trace-demo-1", "thread": "AnyIO worker thread",
 "network_request_id": "demo-1", "authorization_id": "ed9b2cac-...", "card_id": "d877399d-...",
 "amount_cents": 1250, "decision": "approved", "decline_reason": null}
```

**Request IDs.** Each API request gets one: the caller's `X-Request-ID` header if it
is 1-128 characters of `A-Z a-z 0-9 . _ : -`, otherwise a fresh random one (an
unsafe value is replaced, never logged). It is echoed in the response's
`X-Request-ID` header and is on every line logged while handling the request. Each
outbox event stores it (`outbox_events.request_id`), and the delivery worker sets
it again while it sends that event. So one ID covers the request, the decision
and every delivery attempt, retries and replays included:

```bash
curl -s localhost:8080/authorizations -H "Authorization: Bearer $API_KEY" -H 'X-Request-ID: trace-demo-1' \
  -H 'content-type: application/json' -d '{...}'
docker compose logs --no-log-prefix api delivery | jq -c 'select(.request_id == "trace-demo-1")'
# authorization decided -> request completed -> webhook delivered (one per endpoint and attempt)
```

| Line | Where | Key fields |
| --- | --- | --- |
| `request completed` / `request failed` (with `exc`) | every request | `method`, `path`, `status`, `duration_ms`, plus `api_access` when access was checked and `api_client_id`, `api_role` for recognized keys |
| `authorization decided` | `POST /authorizations` | `authorization_id`, `network_request_id`, `decision`, `decline_reason` |
| `idempotency conflict` (WARNING) | 409 on a reused network ID | `network_request_id` |
| `capture recorded` / `reversal recorded`, `... rejected` (WARNING) | captures, reversals | `authorization_id`, `released_cents`, `hold_status` / `status`, `reason` |
| `webhook delivered` / `webhook delivery failed` (WARNING) | delivery worker, per attempt | `event_id`, `event_type`, `authorization_id`, `endpoint_id`, `attempt`, `status_code` |
| `expired N holds` | hold expiry worker, per batch | `expired`; `request_id` is `expiry-<hex>`, also stored on those events |

Things to know:

- API request logs use route templates such as `/cards/{card_id}` for `path`.
  Unknown URLs use `<unmatched>`. Requests shed before routing retain known
  fixed business paths and use `<unmatched>` for dynamic paths. API
  server spans retain `http.route` when available and replace raw URL, path
  and query attributes with `[redacted]`. Use `request_id` to find one
  request. Keep secrets out of URLs and request IDs. Proxies and clients
  can log those independently.
- `api_access` records the permission check (`missing`, `invalid`, `role_denied`
  or `granted`). A granted request can still fail validation or a business rule.
- A network retry (same `network_request_id`) is a new request with its own ID. Its
  `authorization decided` line has the original `authorization_id`, and the event keeps
  the first request's ID, since a retry writes no event. Follow retries by
  `authorization_id` or `network_request_id`.
- Health checks (`/healthz`, `/readyz`) log at DEBUG unless they fail.
- Lines outside a request (startup, shutdown, batch errors) have `request_id: null`.
- An unhandled error logs `request failed` with the traceback and the ID, but its
  500 response may lack the header: Starlette sends it from outside the middleware.
- `LOG_LEVEL` (default `INFO`) sets the level. The API's uvicorn writes JSON from the
  first line via `--log-config src/authz/uvicorn_log_config.json`; under
  `uv run fastapi dev` its own startup lines stay plain text until the app loads.
- Secrets aren't logged: endpoints appear by id, never by URL or secret.
- While a trace span is active, lines also carry `trace_id` and `span_id` (see Traces).

## Traces

With the Compose stack up, Jaeger is at <http://localhost:16686>. Pick service
`authz-api`, operation `POST /authorizations`, or search by tag
`authz.request_id=<X-Request-ID>`. One trace shows the whole swipe: the request,
its SQL and Redis calls, and then, from the delivery worker, `webhook.deliver`,
its POST and the fake customer receiving it. The trace context (W3C
`traceparent`) is stored on each outbox event in the same transaction, so the
worker resumes the trace later in another process. The webhook POST carries
`traceparent` too.

Tracing is off unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set (the stack sets it
to Jaeger; `STACK_OTLP_ENDPOINT=` turns it off). `TRACING_SAMPLE_RATIO` keeps a
share of new traces, and a webhook always follows its swipe's decision. Design and
edge cases: `design-notes/tracing.md`.

## Metrics, dashboard and alerts

With the stack up: Grafana at <http://localhost:3000> (the dashboard is the home
page, no login), Prometheus at <http://localhost:9090>, its alerts at
<http://localhost:9090/alerts>, Alertmanager at <http://localhost:9093>, and the
API's raw metrics with `curl localhost:8080/metrics`. Each uvicorn worker keeps its
own counters, so the API sums them in prometheus-client's multiprocess mode.

![The Card authorization dashboard during a 5-minute simulation at 15 swipes/s: decisions by result, decision latency, webhook lag and attempts, dead deliveries, circuit breakers, SLO tiles](docs/images/dashboard.png)

*A 5-minute simulation at 15 swipes/s with raised velocity limits. Every breaker
stays closed, and a trickle of swipes is shed with a quick 503. Webhooks are
delivered at a p95 under 1 s, and none die. At the right edge the run ends: the
remaining captures and reversals are sent at once and every pending hold is
expired, so about 500 events queue for a few seconds (lag peaks near 2.5 s, far
inside the 60 s SLO). All 8,575 events were delivered once, and the checker passed
all 7 rules. The one alert firing is a decision-latency burn-rate alert, which is
explained below.*

![The same dashboard while Redis was paused for 60 seconds: all four circuit breakers open, decisions keep flowing](docs/images/dashboard-redis-outage.png)

*A 7-minute run of the same shape, with `docker compose pause redis` for 60 s at 00:50:44. All
four API processes open their breaker within seconds and close it again once Redis
is back. Decisions continue throughout (fail open), and approvals made while a
breaker was open are flagged `velocity_unchecked`. Afterwards the checker passed
all 7 rules, and all 11,690 webhooks had been delivered once.*

To take them again, run the long-simulation command from [Usage limits](#usage-limits)
(15 swipes/s, 300 cards). For the outage, run `docker compose pause redis` and then
`unpause` mid-run. Open the dashboard in kiosk mode (`?kiosk`), with the time range
set to the run's span so that series from earlier API processes stay out.

The red **Decision SLO** tile is a real finding, not a broken panel. (The tiles
cover the hour up to the right edge of the time range, which here includes the
API's cold start.) This shared 4-vCPU box runs Postgres, Redis, 4 API workers, the
delivery workers, the observability stack and the simulator at once, and it can't
decide 99% of swipes within 100 ms at this rate. Traces show the latency is
CPU-bound, not lock-bound ("Finding (not fixed)" in
[design-notes/bugs.md](design-notes/bugs.md)). The k6 load test below puts a
number on it.

| Panel | Shows |
|---|---|
| Decisions per second, by result | approved, each decline reason, and shed `503`s, stacked |
| Decision latency | p50, p95, p99, with the network's 1 s timeout as a red line |
| Webhook event lag | delivered p50 and p95, and the age of the oldest waiting event |
| Webhook attempts per second | by outcome and status class |
| Dead deliveries | dead now, newly dead per minute, and pending for context |
| Circuit breaker state | one row per API process: closed, half-open or open |
| SLO, alert and overdue-hold tiles | each SLO over the last hour, alerts firing, holds past their expiry |

The dashboard is provisioned from `docker/grafana/dashboards/authz.json`, and the
UI can't save over it. Edit the JSON in the repository.

**Two SLOs** ([design-notes/slos.md](design-notes/slos.md)):

- **Decisions:** 99% of swipes decided in under 100 ms. A shed `503` counts as a
  miss.
- **Webhooks:** 99.9% delivered within 60 s of the event, retries included.

Both thresholds are histogram bucket edges, so the ratio is exact, and a unit test
fails if a bucket is removed. Multi-window burn-rate alerts watch each one: 14.4×
over 1 h and 5 min pages, 6× over 6 h and 30 min opens a ticket.

| Alert | Fires when |
|---|---|
| `DecisionLatencyBudgetBurnFast` / `Slow` | the decision SLO's error budget burns at 14.4× / 6× |
| `WebhookDeliveryBudgetBurnFast` / `Slow` | the same for webhook delivery |
| `WebhookDeliveryStalled` | the oldest undelivered event is over 60 s old |
| `DeliveryWorkersDown` | no delivery worker is up (inhibits the stall alert) |
| `WebhookDeliveriesDead` | any delivery has used up its retries |
| `ApiScrapeDown` | Prometheus can't scrape the API |
| `HoldExpiryStalled` | pending holds are past their expiry, so the worker isn't keeping up |

The alert can't depend on the thing that broke: the backlog gauges are read from
Postgres by the API's scrape, so stopping every delivery worker still fires the
stall alert. Each alert has a runbook in `design-notes/slos.md`.

```bash
scripts/test_alert_rules.sh   # promtool unit tests for the rules (Docker only)
scripts/check_alerts.sh       # live: stop delivery, watch alerts fire, start it, watch them resolve
```

## Network simulator

`simulator/` is a separate package (a uv workspace member) that plays the card
network. It only talks HTTP to the API and never imports `authz`.

```bash
uv run uvicorn authz.main:app --workers 4      # one dev process tops out near 60 req/s
# In a second shell, export API_KEY with the same admin key used above.
uv run simulator --cards 100 --rate 50 --seconds 60
```

What it sends:

- **Swipes at a fixed rate.** `--rate` new swipes per second, each started on
  schedule whether or not earlier ones were answered (open loop), so a slow server
  shows up as latency instead of quietly lowering the load.
- **Bursts.** 10% of cards are hot: now and then one gets 5 to 15 simultaneous
  swipes, which also drains it into `insufficient_funds` and `velocity_exceeded`
  declines. A burst uses up
  its share of the rate, so the average stays at `--rate`.
- **Duplicates.** 5% of swipes, captures and reversals are sent twice with the same
  network ID: half at the same moment as the original, half up to 0.5 s later.
- **Timeouts and retries.** Each attempt has a 1 s wall-clock limit (`--timeout`).
  A timeout, a dropped connection or a `5xx` is retried with the same body and ID,
  up to 3 attempts in all; a `4xx` is not. `POST /cards` is never retried: it has
  no idempotency key, so a retry could open a second card.
- **Settlement.** 2 to 10 s after an approval: 65% are captured (a third of those
  partially), 20% reversed, 2% get a capture and a reversal at the same moment, and
  the rest are left pending for the expiry worker. After `--seconds`, settlements
  still waiting are sent at once, and the run waits up to `--drain-seconds` for them.

What it checks, from responses alone (exit code 1 on any violation):

- every `2xx` answer to one network ID is identical, and no identical repeat is
  refused as "a different request body";
- a capture/reversal race has at most one winner, and settling a fresh pending hold
  is accepted;
- at the end, each card's balance is its starting balance minus approvals plus
  released cents, counting each network ID once. First, every request that never
  got an answer is sent again with the same network ID and body until it does, as a
  real network would: idempotency makes that safe, and the answer says what the
  server did. A card whose request still has no answer is skipped
  (`--no-reconcile` skips them all, as before).

If fewer than half the swipe attempts are answered within the timeout it prints
`OVERLOADED` and exits 1: past its capacity the server keeps working on requests
the client has already given up on, the retries multiply the load, and almost
nothing can be checked (design-notes/bugs.md, bugs 2 and 4). Exit code 2 means the run
couldn't start (bad flags, or the API isn't up). `--seed` repeats a run's plan:
which cards, amounts, bursts, duplicates and settlements, though not its timing.
`uv run simulator --help` lists every flag.

Every request and response goes to `simulator-runs/<timestamp>-<run id>.jsonl`
(gitignored; `--out` to change it): a `run` line with the config and seed, one
`attempt` line per HTTP request (`kind`, `network_id`, `attempt`, `request`,
`status`, `response`, `error`, `latency_ms`, ...), and a closing `summary` line.
Network IDs look like `sim-<run id>-req-17`, so runs never collide in a database
that isn't wiped between them.

`uv run simulator-report <folder>` turns a `simulate_and_check.sh` output folder into
`results.md`: decisions, money paths, idempotency and retries, latency per request
kind, 10-minute windows, webhooks and both checker passes, read from the log in one
streaming pass. `scripts/long_run.sh` runs it after a compose run, together with the
box's configuration, CPU and memory per container, Postgres counters and the API's
own metrics from Prometheus.

## Load test (k6)

k6 runs in a Compose container, so there's nothing to install. It drives
`POST /authorizations` with the `ramping-arrival-rate` executor (an open model:
the rate holds however slow the answers get) and unique network IDs. A step
passes when its steady phase has a p99 under 100 ms, errors under 0.1% and no
dropped iterations.

```bash
scripts/load_test.sh                        # steps 10 15 20 25 30 40/s; empties authz_stack
scripts/load_test.sh --rates "10 12 15"     # your own steps
RATE=20 docker compose run --rm loadtest    # one step, k6 alone
```

Baseline on this shared 4-vCPU box, with the whole stack on it
([design-notes/load-testing.md](design-notes/load-testing.md)):

| swipes/s | p50 | p95 | p99 | errors | SLO |
|---|---|---|---|---|---|
| 10 | 27.5 ms | 53.8 ms | 69.4 ms | 0% | pass |
| 12 | 24.8 ms | 51.7 ms | 70.5 ms | 0% | pass (2 of 2 runs) |
| 15 | 27.4 ms | 60.7 ms | 107.8 ms | 0% | edge (1 of 3 runs passed) |
| 20 | 27.4 ms | 65.3 ms | 134.9 ms | 0% | fail |
| 30 | 45.6 ms | 255.4 ms | 532.2 ms | 0.83% (shed) | fail |
| 40 | 81.3 ms | 444.6 ms | 743.5 ms | 6.8% | fail |

The highest rate that passes every time is **12/s**. Postgres is never the
limit: at most 2 connections are active at once. The tail comes from CPU
scheduling stalls, in which every span of a slow swipe is several times slower.
Turning tracing off let 25/s pass in a single run. The note has CPU per service,
connections, the comparisons and follow-ups.

## Invariant checker

`uv run authz-check-invariants` checks the 7 hard rules in `CLAUDE.md` and exits 1
if any is broken (2 if it can't run). It only reads: every database check runs in
one `REPEATABLE READ, READ ONLY` snapshot, so it is safe against a live database.

```bash
# After a simulator run: cross-check the log too, and compare migrations with main.
uv run authz-check-invariants --log simulator-runs/<run>.jsonl --migrations-base origin/main

# The whole loop CI runs (10 s there), against a throwaway database:
docker compose exec postgres createdb -U authz authz_sim
DATABASE_URL=postgresql+psycopg://authz:authz@localhost:5433/authz_sim \
REDIS_URL=redis://localhost:6380/1 \
  scripts/simulate_and_check.sh --seconds 60 --reset --migrations-base origin/main
# --rate N (swipes/s, default 50) and --cards N (default 100) go to the simulator.
```

| Rule | What is checked |
|---|---|
| 1. Integer cents | every `*_cents` column is `BIGINT`, no float/numeric columns, every `*_cents` value in event payloads and in the run log is an integer |
| 2. One transaction with its event | exactly one outbox event per change; the change, its hold, ledger rows and event carry the same `now()` (Postgres's transaction start time, so equal means same transaction); holds agree with their captures and reversals; event payloads agree with their rows |
| 3. No read-check-write | `available <= limit`, never below zero except by the recorded overspends of stand-in advices, `available = limit - pending holds - captured`, and a static scan of `src/authz` for balance writes not computed from the column or debits without a `WHERE available_cents >= ...` guard |
| 4. Idempotency keys | a unique index on each network ID, well-formed request hashes, and for every ID in the run log: repeats got the original answer, that answer matches the row, a different body never got a `2xx`, and a committed request was never answered `4xx`. Stand-in advices are covered too: `advice_id` is unique, and every stand-in decision in the log was recorded as an advice. Fallback overspends get their own section of the report and never fail it (`design-notes/stand-in-advices.md`) |
| 5. Ledger sums to zero | the existing ledger checks, plus the deferred balance trigger is still installed |
| 6. Migrations never edited | no file under `migration/versions/` that existed at `--migrations-base` was changed, one migration head, the database at head, and the schema matching the models (`alembic check`) |
| 7. No secrets | no tracked `.env`, no credential patterns in tracked files or the run log, no credential defaults in `Settings`, no secrets in event payloads or delivery errors |

`scripts/simulate_and_check.sh` migrates, starts `uvicorn --workers 4`, runs the
simulator, stops the server, checks, expires every hold still pending, and checks
again, so the expiry path is covered too. It refuses a database that already has
rows (pass `--reset` to empty it), because strict mode expects exactly one event per
change; `--allow-legacy-rows` relaxes that for databases with rows from before the
outbox existed, such as an old dev database. A line in a tracked file can opt out of
the secret scan with `# secret-scan: allow` on it or on the line before.

## Tests

```bash
uv run pytest                 # integration tests need `docker compose up -d postgres redis`
uv run pytest tests/concurrency --count 10   # the concurrency suite, 10 times, as CI runs it
uv run ruff check . && uv run pyright   # pyright is strict on the service's core modules
uv run pytest --cov --ignore=tests/concurrency && uv run coverage html   # coverage, as CI measures it
```

Integration tests use a separate `authz_test` database. They rebuild its schema from
the Alembic migrations on every run and empty the tables after each test.

**Coverage.** CI measures branch coverage of the unit and integration tests. At v0.4 that
was 90.8%, and the build fails under 88% (`fail_under` in `pyproject.toml`). The job
summary shows the table, and the HTML report is uploaded as the `coverage-html` artifact.
`[tool.coverage.run]` also measures the subprocesses the concurrency suite starts (uvicorn
workers, delivery workers), so `uv run pytest --cov` over every folder gives about 95%. CI
doesn't run that suite under coverage, because tracing slows its live servers enough to
fail its latency assertions.

**Type checking.** Pyright runs in strict mode on `api/`, `services/`, `workers/` and the
modules they share (the list is under `[tool.pyright]` in `pyproject.toml`). The tools
(`simulator/`, `checker/`, `loadtest/`) and the tests stay in standard mode. A
`# pyright: ignore` that no longer hides anything is an error.

## How I used a coding agent

I'm learning Python and backend engineering by building this, with a coding agent
(Claude Code) doing much of the typing. Every task ends with a short entry in
[design-notes/agent-log.md](design-notes/agent-log.md), 35 of them so far. This
section is what that log taught me.

**The split.** I write the correctness core: anything that locks rows, changes a
balance, handles idempotency or posts to the ledger. The agent writes everything
around it, such as scaffolding, migrations, Compose, the simulator, the invariant
checker, dashboards and alerts, and it reviews my code and proposes tests that could
break it. When I did ask it to write core code (the ledger, hold expiry, the outbox
call sites, advices), the log entry says so as "owner-core, needs review", and that
review is mine to do.

**The rules that made it work.** They live in [`CLAUDE.md`](CLAUDE.md), which the
agent reads at the start of every session:

- Seven hard rules (integer cents, one transaction per change and its event, no
  read-check-write, idempotency keys, a balanced ledger, no edited migrations, no
  secrets). The invariant checker turns each one into a check that runs on every
  simulation in CI, so a rule is enforced rather than just remembered.
- Nothing is done until tests, ruff, pyright and the checker pass. The agent may
  never weaken, skip or delete a failing test to get there.
- Tests run against real Postgres and Redis, never mocks, and anything
  concurrency-sensitive gets a concurrency test that CI runs 10 times.
- Every log entry ends with "Not sure about:". That line has been the most useful
  part of the log. It is where the open questions are: the 30 s `pool_timeout`, the
  per-process breaker state, the fact that 8 in-flight requests was tuned on one
  busy box.

**What the tests and runs caught**, including the agent's own mistakes:

- **Velocity slots (#27).** The agent's first version gave back the slots of
  approved swipes when concurrent copies of one swipe split the Redis slot and the
  Postgres row lock. The race test caught it in 5 of 20 runs. A single run would
  most likely have passed.
- **The connection pool (#14).** A new ledger concurrency test got 124 `500`s from
  Postgres "too many clients". The cause was `@lru_cache` on `get_engine()`, which
  doesn't lock while it builds, so one worker's first burst built several engines
  (44 connections from one worker). A test with a `threading.Barrier` reproduced it
  (4 to 24 engines from 50 threads) before the fix.
- **The stack on the internet (#26).** A 10-minute bug bash found Postgres
  receiving outside login attempts: Docker's `"5433:5432"` binds every interface
  and bypasses the host firewall. Every port now binds `127.0.0.1`, and a unit
  test fails if one doesn't.
- **A pass that proved little (#37).** After velocity limits, 83% of a simulation's
  swipes were `velocity_exceeded`, so money barely moved and the run still passed.
  The agent's first fix raised the limits on `docker compose up`, which `run`
  silently undoes. The simulator now warns when velocity declines dominate a run.
- **An alert that went quiet (#36).** The backlog gauges came only from the
  delivery worker, so stopping it also stopped the stall alert. The fix came from
  testing on the live stack (`scripts/check_alerts.sh`), not from reading the rules.
- **A false positive (#33).** CodeQL flagged a test's URL assertion. It was a list
  membership check, not a substring check, but the agent rewrote it as an exact
  equality instead of dismissing the warning.

**What I'd do differently.**

- Run the long simulation and read the logs after every feature, not only in bug
  bashes. The exposed ports went unnoticed for weeks, and the velocity-dominated
  runs for four days. CI's 10-second simulation is too short to show either.
- Write the measurement before the tuning. The load-shedding cap was tuned on
  traffic that turned out to be mostly cheap declines.
- Review the "owner-core, needs review" items as they land, not in batches. Some
  are still open, listed in each design note's follow-ups.
