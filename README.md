# Card authorization service

[![CI](https://github.com/drew-garcia/card-authorization-service/actions/workflows/ci.yml/badge.svg)](https://github.com/drew-garcia/card-authorization-service/actions/workflows/ci.yml)

A FastAPI and Postgres service that approves or declines card swipes in real time.

## Running locally

Needs [uv](https://docs.astral.sh/uv/) and Docker.

```bash
cp .env.example .env          # DATABASE_URL for the local database
docker compose up -d          # Postgres 17 on localhost:5433
uv sync
uv run alembic upgrade head   # create the tables
uv run fastapi dev            # API on http://localhost:8000, docs at /docs
```

Data lives in the `pgdata` Docker volume, so it survives `docker compose restart`
and `docker compose down`. `docker compose down -v` deletes it.

## Correctness guarantees

These hold however requests interleave, across any number of API processes and
expiry workers. Each one is enforced by Postgres (a constraint, a lock or a single
statement), not by Python checking first. The ones that depend on timing have
concurrency tests, which CI runs 10 times against real Postgres.

- **A card is never over-approved.** The balance check and the debit are one
  conditional `UPDATE cards ... WHERE available_cents >= :amount`. A concurrent swipe
  on the same card waits for the row lock, then re-checks against the committed
  balance. A `CHECK (available_cents >= 0)` constraint backs it up.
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
- **Events are delivered at least once, in order per authorization.** The delivery
  worker marks an event sent in the same transaction that claimed it, after the
  customer accepted it. Normally, SIGTERM included, each event arrives exactly once;
  a crash between the customer's `2xx` and the commit sends that batch again, so
  consumers dedupe on `X-Event-Id`.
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

## Delivery worker

The delivery worker sends outbox events to a customer webhook (`DELIVERY_URL`) as
JSON `POST`s. Try it locally with the fake customer, which counts deliveries per
event id:

```bash
uv run authz-fake-customer                      # http://127.0.0.1:9000, stats at /stats
DELIVERY_URL=http://127.0.0.1:9000/events uv run authz-delivery   # run as many as you like
```

- **Batches.** Each transaction claims up to `DELIVERY_BATCH_SIZE` (default 50) due
  events with `FOR UPDATE SKIP LOCKED`, sends them, marks them published and
  commits. Copies never claim the same event, so you can run several side by side.
- **Ordering.** An event isn't claimed while an earlier event for the same
  authorization is still unsent, so `captured` never arrives before `approved`.
  Other authorizations aren't held up.
- **Retries.** A failed send (refused, timed out after `DELIVERY_TIMEOUT_SECONDS`, or
  not `2xx`) ends the batch. That event waits 2, 4, 8, ... seconds, up to
  `DELIVERY_MAX_BACKOFF_SECONDS` (default 1 hour), before it's tried again.
  `attempts` and `last_error` on the row show what happened.
- **Shutdown.** On SIGTERM or Ctrl-C it finishes the batch in hand, commits, then exits.
- **Headers.** `X-Event-Id` (the dedupe key), `X-Event-Type`, and
  `User-Agent: authz-delivery/<host>-<pid>`.

## Tests

```bash
uv run pytest                 # integration tests need `docker compose up -d`
uv run pytest tests/concurrency --count 10   # the concurrency suite, 10 times, as CI runs it
uv run ruff check . && uv run pyright
```

Integration tests use a separate `authz_test` database. They rebuild its schema from
the Alembic migrations on every run and empty the tables after each test.
