# Card authorization service

[![CI](https://github.com/drew-garcia/card-authorization-service/actions/workflows/ci.yml/badge.svg)](https://github.com/drew-garcia/card-authorization-service/actions/workflows/ci.yml)

A FastAPI and Postgres service that approves or declines card swipes in real time.

## Quick start

| I want to... | Needs | Run | Then |
|---|---|---|---|
| Try the whole system | Docker | `docker compose up -d --wait` | API on <http://localhost:8080> (docs at `/docs`), fake customer's stats on <http://localhost:9000/stats> |
| Simulate a card network against it and check every invariant | Docker | `docker compose run --rm --build simulate` | exit code 0 = every check passed; reports in `simulator-runs/compose/` |
| Develop | Docker, [uv](https://docs.astral.sh/uv/) | see [Running locally](#running-locally) | API on <http://localhost:8000> with reload |
| Run the tests | Docker, uv | `docker compose up -d postgres redis && uv run pytest` | see [Tests](#tests) |

A first swipe against the Docker stack (`jq` only pulls out the card id):

```bash
CARD=$(curl -s localhost:8080/cards -H 'content-type: application/json' \
  -d '{"initial_balance_cents": 5000}' | jq -r .id)
curl -s localhost:8080/authorizations -H 'content-type: application/json' -d '{
  "network_request_id": "demo-'"$CARD"'", "card_id": "'"$CARD"'", "amount_cents": 1250,
  "currency": "USD", "merchant_name": "Corner Cafe", "merchant_category_code": "5814"}'
# -> {"decision": "approved", "decline_reason": null, ...}; send it again: the same answer, no second debit
curl -s localhost:8080/cards/$CARD   # -> "available_cents": 3750
```

Stop with `docker compose down` (data is kept in the `pgdata` volume) or
`docker compose down -v` (deletes it). `docker compose ps` shows each service's
health and `docker compose logs -f api` follows its [JSON logs](#logs).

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
        money[("cards, authorizations, holds<br/>captures, reversals<br/>ledger_transactions, ledger_entries")]
        outbox[("outbox_events")]
        hooks[("webhook_endpoints<br/>webhook_deliveries<br/>webhook_delivery_attempts")]
    end

    checker["authz-check-invariants"]

    net -- "POST /cards, /authorizations,<br/>/captures, /reversals" --> api
    api -- "change + its event,<br/>one transaction" --> money
    api --> outbox
    expiry -- "expire stale pending holds,<br/>FOR UPDATE SKIP LOCKED" --> money
    expiry --> outbox
    outbox -- "fan out, one row per endpoint" --> hooks
    delivery -- "claim batches,<br/>FOR UPDATE SKIP LOCKED,<br/>advisory-lock slots" --> hooks
    delivery -- "signed POST (Standard Webhooks)<br/>with X-Request-ID" --> cust
    checker -. "read-only snapshot,<br/>run log, git history" .-> pg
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

# A longer, harder run (as in design-notes/bugs.md): 10 minutes at 25 swipes/s.
# About 20 cards per swipe/s keeps cards from running dry, so approvals,
# captures and the ledger stay exercised for the whole run.
SIM_SECONDS=600 SIM_RATE=25 SIM_CARDS=500 docker compose run --rm --build simulate
```

| Service | Host port | What it is |
|---|---|---|
| `api` | 8080 | `uvicorn --workers 4`; `/healthz` (process up) and `/readyz` (database reachable) |
| `delivery` | – | 2 webhook delivery workers |
| `hold-expiry` | – | the hold expiry worker |
| `receiver` | 9000 | the fake customer; stats at `/stats` |
| `postgres` | 5433 | Postgres 17; the stack uses its own `authz_stack` database |
| `redis` | 6380 | Redis 7.4: per-card velocity windows (append-only file, no eviction) |
| `migrate`, `stack-db` | – | one-offs: create `authz_stack` if missing, then `alembic upgrade head` |
| `simulate` | – | one-off (profile `sim`): the simulator and the invariant checker |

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

## Running locally

Needs [uv](https://docs.astral.sh/uv/) and Docker.

```bash
cp .env.example .env          # DATABASE_URL and REDIS_URL for the local databases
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
  balance. A `CHECK (available_cents >= 0)` constraint backs it up.
- **A card never exceeds its velocity limits** (5 approvals per 10 minutes, $500 per
  rolling 24 hours), while Redis is up. The one exception to "enforced by Postgres":
  each card's sliding windows live in Redis, and the check and the reservation are
  one Lua script, which Redis runs with nothing in between. 20 simultaneous swipes
  give exactly 5 approvals, 20 runs in a row in CI. Only approvals count; if Redis
  is down or slower than 50 ms, swipes are decided on the balance alone (fail open)
  and those approvals are flagged for review; a circuit breaker stops calling a
  failing Redis for 5 seconds at a time. Why, and what happens when Postgres fails
  after Redis counted a swipe:
  [design-notes/velocity-limits.md](design-notes/velocity-limits.md),
  [design-notes/redis-failure-policy.md](design-notes/redis-failure-policy.md).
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
  capture, reversal and expiry writes one row to `outbox_events` in the same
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

Every outbox event is delivered to every registered endpoint as a signed JSON
`POST`. Register an endpoint, then run the delivery worker:

```bash
curl -s localhost:8000/webhook-endpoints -H 'content-type: application/json' \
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
  attempt.
- **Replay.** `POST /events/{id}/replay` (optionally `?endpoint_id=...`) sends a
  delivered or dead event again with a fresh set of attempts; a delivery that is
  still pending is left alone, so replaying twice in a row sends once. `webhook-id`
  stays the same, so a receiver that already applied the event drops it.

### Ordering and concurrency

- **Ordering.** A delivery waits while an earlier event of the same authorization
  is still pending for that endpoint, so `captured` never arrives before `approved`.
  Other authorizations and other endpoints aren't held up. A replayed old event can
  arrive after newer ones; receivers that care should compare `created_at`.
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
curl -s localhost:8080/authorizations -H 'X-Request-ID: trace-demo-1' \
  -H 'content-type: application/json' -d '{...}'
docker compose logs --no-log-prefix api delivery | jq -c 'select(.request_id == "trace-demo-1")'
# authorization decided -> request completed -> webhook delivered (one per endpoint and attempt)
```

| Line | Where | Key fields |
| --- | --- | --- |
| `request completed` / `request failed` (with `exc`) | every request | `method`, `path`, `status`, `duration_ms` |
| `authorization decided` | `POST /authorizations` | `authorization_id`, `network_request_id`, `decision`, `decline_reason` |
| `idempotency conflict` (WARNING) | 409 on a reused network ID | `network_request_id` |
| `capture recorded` / `reversal recorded`, `... rejected` (WARNING) | captures, reversals | `authorization_id`, `released_cents`, `hold_status` / `status`, `reason` |
| `webhook delivered` / `webhook delivery failed` (WARNING) | delivery worker, per attempt | `event_id`, `event_type`, `authorization_id`, `endpoint_id`, `attempt`, `status_code` |
| `expired N holds` | hold expiry worker, per batch | `expired`; `request_id` is `expiry-<hex>`, also stored on those events |

Things to know:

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

## Network simulator

`simulator/` is a separate package (a uv workspace member) that plays the card
network. It only talks HTTP to the API and never imports `authz`.

```bash
uv run uvicorn authz.main:app --workers 4      # one dev process tops out near 60 req/s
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
  released cents, counting each network ID once. A card with a request that never got
  an answer is skipped: whether the server applied it is unknown.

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
| 3. No read-check-write | `0 <= available <= limit`, `available = limit - pending holds - captured`, and a static scan of `src/authz` for balance writes not computed from the column or debits without a `WHERE available_cents >= ...` guard |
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
uv run ruff check . && uv run pyright
```

Integration tests use a separate `authz_test` database. They rebuild its schema from
the Alembic migrations on every run and empty the tables after each test.
