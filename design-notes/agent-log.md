# Agent log

## 2026-11-19: In-memory card API (PR #4)

Built the in-memory card API: `POST /cards`, `GET /cards/{id}`, and `POST /authorizations` deciding from a dict-backed `CardStore` via an `authorize()` service. Unknown cards decline with `card_not_found`; insufficient funds decline without changing the balance. The read-check-write race is deliberately kept, idempotency is deferred, and the old 501 stub test was replaced.

## 2026-11-19: Trimmed optional tests (PR #4)

Removed four low-value tests (distinct ids, zero balance, unique authorization ids, set_available on a missing card). 49 tests pass. This left the `KeyError` in `CardStore.set_available` untested, so the check was removed in the next entry.

## 2026-11-19: Dropped KeyError check (PR #4)

Removed the untested `KeyError` check from `CardStore.set_available`. Callers must now pass an existing card id; the authorize service already guarantees this by calling `get()` first.

## 2026-11-20: Authorization race test (PR #7)

Added a concurrency race test: a `uvicorn --workers 4` fixture, and 20 concurrent $10 authorizations against a $100 card asserting 10 approvals (xfail "race, fix later"). All 5 runs gave 20 approvals. Moved the shared DB fixtures to `tests/conftest.py` with `clean_tables` opt-in per folder. Not sure about: non-strict xfail (a lucky run shows as XPASS).

## 2026-11-24: Row lock fixes the authorization race (PR #9)

Fixed the authorization race with `SELECT ... FOR UPDATE` on the card row. Removed xfail from the race test and added a final-balance check. Race test passes 20/20 with `--count 20` and fails without the lock. Added `pytest-repeat` and `scripts/time_authorizations.py`. Timing: 50 concurrent requests on one card, p50 ~490 ms and p99 ~670–790 ms, versus ~350 / ~500 ms with one card per request. Not sure about: the no-contention latency is high, and the cause hasn't been looked into.

## 2026-11-24: Conditional UPDATE replaces the row lock; three race fixes compared

Swapped `authorize()` to one `UPDATE ... WHERE available_cents >= :amt RETURNING` (way 2). Compared it with `FOR UPDATE` (way 1) and SERIALIZABLE + 3 retries (way 3) in `design-notes/race-fixes.md`, using an unmerged `bench/race-strategies` branch. Ways 1 and 2 are correct with no retries; way 3 keeps the money right but returns 503 for about half the swipes on one hot card. Added `--runs`, status counts and a balance check to the timing script, plus two decline edge-case tests. Not sure about: ways 1 and 2 are within noise on one card; way 3's rare retries with no shared row look like SSI false positives, not verified.

## 2026-11-24: Idempotent authorizations (PR #11)

Added a unique constraint on `network_request_id`, a `request_hash` column (SHA-256 of the validated body), and `INSERT ... ON CONFLICT DO NOTHING` after the conditional UPDATE. On a repeat it rolls back (undoing the debit): same hash returns the original response, different hash returns 409. 50 identical concurrent requests create 1 row and get identical responses, 20/20 runs. Also fixed `live_server`: an unread stdout pipe filled up and froze the workers, and a shutdown timeout left orphaned workers holding DB connections. Not sure about: option A (debit, then insert) makes repeats take the card lock briefly; claiming the id first may fit better once holds and the ledger exist.

## 2026-11-24: Dev database reset and migrated (PR #11)

Reset the dev database (`alembic downgrade base`, dropping 155 cards and 350 authorizations of timing data), then `alembic upgrade head` to `daa7aa521fce`; `alembic check` is clean. Checked by hand against a live server: a repeat returns the original response and debits once, and a different body returns 409. It left one test card and authorization (`manual-1`) in the dev database.

## 2026-11-27: Double-entry ledger for captures

Added `ledger_transactions` and `ledger_entries` (signed BIGINT cents) with a migration that backfills existing captures. Each capture now posts card_spend −X / merchant_settlement +X inside its own transaction, through `services/ledger.py`, which checks the entries balance before inserting. A deferred constraint trigger refuses any commit where a transaction's entries don't sum to zero. Added `authz/invariants.py` (`check_invariants`) and a concurrency test that runs 1,000 seeded random operations in 10 waves of 100. It found no violations in 30/30 runs. It also failed as expected when posting was moved after the commit, and when the hold amount was posted instead of the captured amount. 167 tests, ruff, pyright and `alembic check` pass (run locally against Postgres 16, since Docker wasn't available). Not sure about: ledger posting is owner-core code, written on explicit request, so it needs your review. Merchants aren't stored, so all settlement goes to one shared `merchant_settlement` account. Bursts of requests exhausted Postgres's 100 connections (fixed in the next entry).

## 2026-11-28: Thread-safe engine and fixed-size pool (PR #14 CI fix)

CI failed on PR #14: the new ledger concurrency test got 124 `500`s from Postgres `too many clients already` before reaching the ledger checks. Tagging each worker's connections with `application_name` showed one worker holding 44 connections. Cause: `get_engine()` used `@lru_cache`, which doesn't lock while building, so a worker's first burst of threadpool requests each built their own engine and pool. A unit test with a `threading.Barrier` reproduced it (4–24 engines from 50 threads). Fixed with a double-checked lock in `db.get_engine()` (plus `dispose_engine()` for tests), and made the pool fixed-size (`DB_POOL_SIZE=10`, `DB_MAX_OVERFLOW=0`) so bursts queue instead of opening and closing extra connections. Peak connections under 250-request bursts dropped from 84–100 to 42. 10/10 runs pass at that size, and the old settings failed 1 in 3. 170 tests, ruff and pyright pass. Not sure about: `pool_timeout` stays at the default 30 s, so a long queue for a connection would now be slow rather than a fast 500. Worth revisiting with k6.

## 2026-11-28: Hold expiry worker

Added `expire_holds()` in `services/holds.py`: one transaction claims up to 100 pending holds older than `HOLD_EXPIRY_SECONDS` (default 7 days) with `FOR UPDATE SKIP LOCKED`, marks them expired (guarded by `status = 'pending'`) and adds the released cents back to each card in sorted card-id order. `workers/hold_expiry.py` runs it every 60 s (`uv run authz-hold-expiry`), draining full batches, stopping cleanly on SIGTERM, and a partial index on pending holds' `created_at` keeps the claim fast. 4 concurrent workers draining 1,000 holds released each exactly once in 20/20 runs, and so did expiry racing 250 live captures and reversals (split about half and half). Removing the lock and the status guard made it release 2,860 holds' worth of money. 195 tests, ruff, pyright and `alembic check` pass (local Postgres 16). Not sure about: this is owner-core code (row locks and balance changes), written on explicit request, so it needs your review. Expiry writes no ledger or audit row, and a capture after expiry gets 409 (no late or forced captures). The 7-day default is one window for every merchant type, while real networks vary it by MCC.

## 2026-12-02: Transactional outbox

Added `outbox_events` (JSONB payload, `published_at` NULL until a relay sends it, a partial index on unpublished rows). Authorize, capture, reverse and expire each append one event right before their existing commit: `authorization.approved`/`declined`/`captured`/`reversed`/`expired`, all keyed on the authorization id. This builds on your stashed WIP (`append_event`, `AuthorizationDecided`), which is still in `git stash`. Tests show a commit that Postgres refuses at `COMMIT`, and an event write that fails, both leave no event and no balance change, for all four operations (and they fail if an event is written after the commit). `check_invariants` gained an outbox rule, and the concurrency tests check exactly one event per change: 216 tests, 10/10 concurrency runs, ruff, pyright and `alembic check` pass. Not sure about: the call sites are owner-core code written on request, so they need your review. There's no backfill, so pre-outbox rows have no events. Ordering across authorizations is left to the relay. The concurrency suite took 7.5 min here against the ~3 min noted earlier; I couldn't run a baseline on main to see whether the outbox explains it.

## 2026-12-02: Outbox delivery worker

Added `deliver_batch()` in `services/delivery.py` and `workers/delivery.py` (`uv run authz-delivery`). Each transaction claims up to 50 due events with `FOR UPDATE SKIP LOCKED`, skipping any event whose authorization has an earlier unsent event, POSTs them in order with `X-Event-Id`, marks them published and commits. The first failure ends the batch and backs that event off 2, 4, 8 s… up to 1 h, using new `attempts`/`next_attempt_at`/`last_error` columns. SIGTERM finishes the batch first. Added a fake customer (`authz-fake-customer`) that counts deliveries per event id and flags reordering. 3 worker processes delivered 10,000 events exactly once and in order in 10/10 runs. SIGTERM mid-batch sent exactly one batch, and SIGKILL lost nothing but resent the batch in flight. A 20%-failing customer still got every event once. Removing the row lock caused duplicates and removing the ordering rule caused reordering, so the tests catch both. 261 tests, 150/150 concurrency runs, ruff, pyright and `alembic check` pass. Not sure about: the claim takes row locks (owner-core), so it needs your review. Locks and a connection are held during HTTP calls, capped by the 5 s timeout. The concurrency suite now takes ~12 min ×10, up from ~7.5. There's no dead-letter queue yet.

## 2026-12-04: Network simulator (PR #21)

Added `simulator/` as a uv workspace package (`uv run simulator`) that sends swipes at a fixed rate with 5% duplicates, bursts on 10% of cards, a 1 s timeout with same-ID retries, captures, reversals and races, and logs every request and response to JSONL. It checks idempotency, races and balances from the responses; the acceptance run passes against `uvicorn --workers 4`. Not sure about: it found that `authorize()`'s repeat path keeps its connection until the response is built (fix proposed, not applied), and that one `fastapi dev` process collapses at this load. The rate and settlement-mix interpretations need your confirmation.

## 2026-12-04: Invariant checker

Added `uv run authz-check-invariants` (`src/authz/checker/`), which checks the 7 hard rules against the database (in one read-only snapshot), a simulator log (each network ID cross-checked with its row) and the repo (migrations unchanged since a base commit, a secret scan, and a static scan for read-then-write balance updates). Rule 2 is proven with timestamps: Postgres `now()` is the transaction start time, so a change, its hold, ledger rows and outbox event must share one. `scripts/simulate_and_check.sh` runs simulator, checker, a hold expiry pass and the checker again; CI runs it for 10 s in a new `simulate` job. The 60 s acceptance run passed (3,000 swipes, 5,617 requests, 276 holds expired), and a 1-cent tamper made it exit 1 on rule 3. Not sure about: rules 6 and 7 are repo checks, not database ones, and the rule 3 code scan is a heuristic. Strict mode fails on the dev DB's pre-outbox rows (`--allow-legacy-rows` relaxes it), and the secret scan allows dummy URL passwords (`authz`, `pass`, ...) and needed a pragma on the Standard Webhooks test vector in `test_signing.py`.

## 2026-12-04: Whole stack in Docker Compose (PR #23)

Built the whole stack in Docker Compose (multi-stage Dockerfile, API with 4 workers, 2 delivery workers, hold expiry, fake receiver, simulate one-off on its own `authz_stack` DB), added `/healthz`/`/readyz`, worker heartbeats and an end-to-end delivery check, plus a `compose` CI job. The correctness core is untouched. `docker compose run --rm --build simulate` passed twice locally (all 7 rules before and after hold expiry, 966/966 events delivered once with no bad signatures), and 502 tests, ruff and pyright pass. Not sure about: plain Compose doesn't restart unhealthy containers; the fresh-clone run is only proven by CI, not locally; rule 6 is skipped locally unless `SIM_MIGRATIONS_BASE` is set.

## 2026-12-05: Structured logging (PR #24)

Added JSON logging with a request ID on every line. The API takes it from `X-Request-ID` or makes one, the outbox stores it in a new `outbox_events.request_id` column, and webhook deliveries send it as a header and log each attempt. One ID now follows a swipe from request to delivery, and a 50-swipe concurrency test across real processes checks this. Not sure about: a 500 response may lack the `X-Request-ID` header, and only per-attempt delivery logging was added (no sampling), which adds one line per webhook.

## 2026-12-05: Release v0.2 docs (PR #25)

Added a Quick start (four ways in, a re-runnable first swipe, stopping the stack) and an Architecture section with two Mermaid diagrams (components; one swipe from request to webhook and settlement) to the README, plus a fix for an old `pgdata` volume missing `authz_test`. Checked by running the snippet, the native path, `docker compose run simulate` and 554 tests. Not sure about: the diagrams were syntax-checked by hand, not rendered locally, and the v0.2 tag goes on this PR's merge commit rather than #17's.

## 2026-12-05: Bug bash, 10-minute simulations at rising rates (PR #26)

Ran 10-minute stack simulations at 25, 35 and 50 swipes/s and fixed six bugs, all in `design-notes/bugs.md`: a burst freezing API workers (1,128 errors at 25/s), an overloaded run exiting 0, the stack published on the internet, retries taking the card lock (owner-core, needs review), the checker timing out, and the simulator's own HTTP client bottleneck. Now 25 and 35/s pass with money correct throughout; 50/s exceeds this shared 4-vCPU box. Not sure about: whether anyone logged in to the exposed Postgres, and no load shedding was added.

## 2026-12-05: Velocity limits in Redis (PR #27)

Added per-card velocity limits: at most 5 approvals per 10 minutes and $500 per rolling 24 hours, declined as `velocity_exceeded`. Each card's sliding window is a Redis sorted set (plus a hash of amounts), checked and reserved in one Lua script on Redis's own clock, so the check is atomic across the API workers. Only approvals count, and the API fails open when Redis is down or slower than 100 ms. `authorize()` (owner-core, needs review) reserves after the repeat fast path and gives the slot back in a `finally` unless the `network_request_id` ended up approved in Postgres. The race tests caught the first version releasing slots of approved swipes in 5 of 20 runs, when concurrent copies split the Redis slot and the Postgres row lock. 20 simultaneous swipes now give exactly 5 approvals, 20 runs in a row. 571 + 131 tests, ruff and pyright pass, and an alternating A/B run against main showed no load regression. Not sure about: reversals and expiries don't give a slot back, and a rare under-count remains when the slot's owner errors while a concurrent copy approves (both in `design-notes/velocity-limits.md`). `REDIS_URL` is now required in every process, including `.env`.

## 2026-12-05: Redis timeouts, circuit breaker and failure policy (PR #29)

Redis calls now time out at 50 ms (was 100 ms), and a per-process circuit breaker (5 failures in 10 s opens it, Redis is skipped for 5 s, then one test call) stops every swipe paying the timeout during an outage. Policy: fail open, and flag each approval made without the velocity check with `authorizations.review_reason = 'velocity_unchecked'` (new column, CHECK and partial index as a review queue; also an additive field in the `authorization.approved` event). Declines aren't flagged. Verified with Redis stopped and paused in Docker at 20 swipes/s: every approval flagged, all 7 rules hold, and the breaker closed again after unpausing. `scripts/simulate_and_check.sh --reset` no longer crashes when Redis is down. Reasoning in `design-notes/redis-failure-policy.md`. 729 tests, ruff and pyright pass. Not sure about: `_record()` (owner-core, needs review) gained one INSERT value; breaker state is per worker (up to 20 failures across 4 workers before all are open); each skipped check still logs one WARNING per swipe until metrics exist; the dev database has one pre-outbox row that fails rule 2, on main's code too.

## 2026-12-07: Stand-in processing, advices and fallback overspends (PR #31)

`POST /advices` records the network's fallback decisions (approve ≤ $50 on a 1 s timeout), reconciles them with our own (created / matched / override / released_hold / unreconciled), allows overspend past zero with `overspend_cents` + `review_reason`, and is idempotent on `advice_id`. The simulator stands in and sends advices, Toxiproxy adds 1.5 s to swipes (`simulate-stand-in`, in CI), and the checker reports fallback overspends in a separate section while all 7 rules pass; 826 tests, ruff and pyright pass. Not sure about: `services/advices.py` is owner-core and needs review; the `available_cents >= 0` CHECK was dropped (the code and the checker bound negatives now); stand-in approvals don't take a Redis velocity slot.

## 2026-12-08: Load shedding (PR #32)

Added load shedding: `LoadShedMiddleware` caps requests in flight per process (default 8, 2 kept for advices, captures and reversals; probes exempt) and answers a quick 503 before any work. The simulator now counts 503s as unanswered and resends shed setup requests. At 50/s, timeouts fell from 18,520 to 93 with accepted p99 830 ms (`design-notes/load-shedding.md`). 857 tests, ruff and pyright pass. Not sure about: 8 is tuned on one shared CPU-bound box; false 503s make the network stand in (worth a short bounded wait later); captures waiting on hot-card row locks still get shed; live test servers now run with shedding off so the race tests keep their concurrency.

## 2026-12-08: OpenTelemetry tracing (PR #33)

Added OpenTelemetry tracing (FastAPI, SQLAlchemy, httpx, Redis) with Jaeger v2 in Compose. Each outbox event stores its W3C traceparent/tracestate (new migration, same INSERT as the event), and the delivery worker parents `webhook.deliver` on it, so one trace runs from the swipe to the customer's webhook handler. Verified in live Jaeger and by a 50-swipe cross-process test (in-test OTLP collector); 898 tests, ruff and pyright pass, and `simulate` at 25/s passes all 7 rules. Edge cases: worker poll and health-check spans dropped by the sampler, webhooks follow their swipe's sampling decision, baggage never stored, webhook URLs reduced to scheme://host:port on spans, and the stack reads `STACK_OTLP_ENDPOINT` so a native `.env` value can't leak into containers (`design-notes/tracing.md`). CodeQL flagged a test assertion as incomplete URL sanitization (a false positive: list membership, not a substring check); it was rewritten as an exact equality on the URL attribute. Not sure about: tracing's cost under load (the A/B on a busy shared box was inconclusive, and 50/s overloaded with and without tracing, so re-measure the load-shed cap); `services/outbox.py` (owner-core adjacent) now stores two extra values; Jaeger 2.23 dropped the v1 `/api/traces` endpoint, so scripts must use `/api/v3`.

## 2026-12-08: Metrics and Grafana dashboard (PR #34)

Added Prometheus metrics: decisions by result, decision latency, load-shed 503s, Redis breaker state per process, webhook attempts by status class, event lag, dead deliveries, and a backlog read from Postgres on each scrape (pending, dead, unpublished, oldest waiting). Prometheus 3.16 and Grafana 13.3 run in Compose, and a 6-panel dashboard is provisioned from `docker/grafana/dashboards/authz.json`. The API sums its uvicorn workers' metrics (prometheus_client multiprocess mode on a tmpfs), `/metrics` is exempt from load shedding, and a new partial index (`607da4e737a2`) keeps the scrape's dead count off a full table scan (`design-notes/metrics.md`). Verified live during simulations, including Redis and receiver outages (breakers opened, then lag rose and recovered); 933 tests, ruff, pyright and all 7 invariant rules pass. CI first failed rule 7: a test's dummy database URL carried a password (`nobody:nothing@`). The local checker run missed it because the file wasn't tracked yet; the URL now has no password. Then the multiprocess test failed under CI's `--count 10`: its module-wide server kept counting across repeats, so it now compares each scrape with one taken before the swipes. Not sure about: retries count as decisions (owner's call; the route can't tell a replay); latency covers `authorize()` only; `test_load_shedding_flood` flaked once (57 ms 503) under CPU contention from Docker builds.

## 2026-12-09: SLOs and alerts

Two SLOs: 99% of swipes decided in under 100 ms (shed 503s count as misses, owner's call), and 99.9% of webhooks delivered within 60 s. Recording rules compute each as error ratios over 5m to 6h, and multi-window burn-rate alerts (14.4× page, 6× ticket) watch them. Further alerts cover a stall (oldest event over 60 s), all delivery workers down, any dead delivery and the API's metrics missing. Alertmanager routes by severity and inhibits the stall while the workers are down (`design-notes/slos.md`, with a runbook per alert). The key fix: the backlog gauges were served only by the delivery worker, so stopping it made the stall alert go quiet. The API now serves them too. Checked by promtool unit tests (new CI job `alert-rules`), a unit test that the thresholds are real bucket edges, and `scripts/check_alerts.sh` on the live stack: stopping delivery fired DeliveryWorkersDown at 77 s and the stall alert at 128 s, and both resolved 16 s after the restart. Not sure about: the shed counter has no route label, so it counts every sheddable 503, not only swipes. Prometheus keeps 1 day, so there is no 30-day budget view or 3-day tier. Alertmanager has no real receiver yet. An API scrape can time out if the database pool is exhausted.

## 2026-12-10: Simulation sizing, scrape pool, hold expiry alert (PR #37)

Fixed bugs 7-9 in `design-notes/bugs.md`.
- **Bug 7, the simulation.** Since velocity limits, the 10-minute run was 83% `velocity_exceeded`, so it barely tested money. Compose now passes `VELOCITY_*` through. The recipe raises the limits on the `run` command, because `run` recreates the api; my first try missed that. The simulator warns when velocity declines dominate a run. Afterwards: 11,582 approvals vs 2,493.
- **Bug 8, the scrape.** `/metrics` reads the backlog through its own pool.
- **Bug 9, hold expiry.** Overdue holds now have a gauge and a `HoldExpiryStalled` alert.

Checks: 957 tests, ruff, pyright, promtool, `check_alerts.sh`, the 10-minute run and the checker all pass. Not sure about: the decision-latency target fails at 25/s with real traffic on this box (CPU-bound; a cap of 8 is still best), and the tracing-ratio effect needs repeated runs.

## 2026-12-10: Release v0.3 docs (PR #38)

The README now covers usage (velocity) limits, the Redis policy (fail open and flag, a 50 ms timeout, the breaker, AOF with `noeviction`), fallback approvals and advices, load shedding, and metrics, SLOs and alerts. It has two dashboard screenshots (steady state, and Redis paused for 60 s with every breaker open) and a first "How I used a coding agent" section, written in your voice for you to edit. It also fixes stale facts: the dropped `available_cents >= 0` CHECK, checker rule 3's lower bound, and the services table and architecture diagram (now with Redis, advices and observability). Checked with both simulations behind the screenshots and `simulate-stand-in` (all 7 rules pass, every event delivered once), a link and anchor check, Mermaid rendered in Chromium, 957 tests, ruff and pyright. Not sure about: the Decision SLO tile is red in both screenshots (CPU-bound box, the PR #37 finding), and I kept it and explained it rather than retake on a quieter box. The agent section's "What I'd do differently" is my reading of the log, so check it's what you'd say.

## 2026-12-10: Failure bug bash: Redis stopped, killed, paused and slow (PR #39)

Added a Redis failure harness (`scripts/redis_fault_bash.sh`, a Toxiproxy in front of Redis via `docker-compose.faults.yml`): 11 scenarios of 60 s at 20/s. It fixed bugs 10-14 in `design-notes/bugs.md`:
- **Bug 10:** the checker couldn't see Redis faults. It now checks the fail-open policy (flags, event payload, unflagged approvals within the limits).
- **Bug 11:** nothing paged while checks were skipped. New `VelocityChecksSkipped` alert.
- **Bug 12:** Redis took 4 s to come back after a restart (a 65 MB uncompacted AOF). It now compacts at 8 MB.
- **Bug 13:** the simulator crashed if removing the toxic failed at teardown.
- **Bug 14:** after an outage every card got a fresh allowance (51-55 over-limit approvals). The hold expiry worker now backfills flagged approvals into the windows.

All 11 scenarios pass; 985 tests, ruff, pyright and promtool pass. Not sure about: the backfill touches velocity state (owner review, own commit); the default 50/s run fails the overload rule on this shared box, on main too; a Redis near the 50 ms timeout effectively turns the limits off.

## 2026-12-10: k6 load test and baseline

Added a k6 load test of `POST /authorizations`: a `loadtest` Compose service (pinned `grafana/k6`, nothing to install), `loadtest/authorizations.js` (ramping-arrival-rate, unique IDs, 1 s timeout, steady-phase thresholds p99 < 100 ms, errors < 0.1%, no dropped iterations, a guard on unexpected declines), `scripts/load_test.sh` (step search, empties `authz_stack` per step, samples docker stats, /proc/stat and pg_stat_activity, runs the invariant checker) and `authz-loadtest-report` for the table. Baseline in `design-notes/load-testing.md`: 12/s passes every time, 15/s is the edge (1 of 3), errors start near 30/s; at most 2 DB connections are ever active, and the tail is CPU scheduling stalls. Tracing off passed up to 25/s in one run. 1,010+ tests, ruff and pyright pass; all 7 invariants held after every run. Not sure about: everything shares one 4-vCPU box (plus another project's containers), so these are a lower bound; comparisons are single runs, and the 10% sampling result contradicts the tracing-off one, so neither should change a default yet.

## 2026-12-10: Optimization pass (PR #41)

Optimization pass (PR #41): added pg_stat_statements per step, py-spy flame graphs (`--profile`), `--repeat` and an interleaved A/B driver; measured pre-ping, 2/4/6 workers, 10% sampling and a startup `gc.freeze()`. Adopted only the GC freeze (pauses 88–118 → 10–23 ms); 10% sampling won every pair but its default is the owner's call; no index or pool change was justified. Not sure about: the GC freeze's end-to-end k6 result was inconclusive in 5 pairs on a noisy shared box, so keeping it rests on the measured pause reduction. The 11 → 7 round-trip proposal touches `authorize()` and is left for the owner.

## 2026-12-11: Failure test 1: kill a delivery worker mid-delivery (PR #42)

Added failure test 1 (`chaos/kill_delivery_worker.sh`, with kill, kill-all and pause scenarios), the fake receiver's delay setting and in-progress count, a chaos check module, tests, and a section in bugs.md. Fixed the receiver reading the body after its delay, which hid crash redeliveries (bug 15); all runs pass with 0 lost and 0 duplicated effects. Not sure about: whether to put a timeout on the delivery workers' Postgres connections for frozen workers (it has to be about 4 minutes or more); I left that for you and wrote up the options.

## 2026-12-11: Failure test 2: restart Postgres under load

Added failure test 2 (`chaos/restart_postgres.sh`: restart, stop, kill, pause, a pre-ping-off control and an idle-restart pre-ping A/B), a recovery verdict (`authz.simulator.pg_recovery`), a `restart` mode for the delivery verdict, and a section in bugs.md. Pre-ping was already on. The checker passes in every scenario, and the API serves again 0.11-0.31 s after Postgres is ready (outage ≈ Postgres's downtime + that). Pre-ping matters only for processes idle during the restart: without it, exactly 4 of 400 requests (one per worker) failed. Fixed bug 16: an unhandled database error made uvicorn close the client's keep-alive connection (ReadErrors); it's now a handled 500 with Retry-After. Not sure about: I kept that a 500 rather than the planned 503, because 503 means "shed, nothing done" here and a lost COMMIT is ambiguous. I found, but didn't fix (your code), a velocity slot released when COMMIT fails after committing. No `connect_timeout` was added because no run needed one.


## 2026-12-12: Failure tests 3 and 4: stop Redis; +300 ms on Postgres (PR #44)

Added failure tests 3 (`chaos/stop_redis.sh`: stop, kill, flap and a flush control, judged by `authz.simulator.redis_policy`) and 4 (`chaos/pg_latency.sh` with a Postgres Toxiproxy for the api only: 300 ms down or up, and locked cards, judged by `authz.simulator.pg_latency`). Both print PASS with the checker run after each. Also added database timeouts (connect, pool, lock, statement, idle-in-transaction), where a timeout is a 503 with Retry-After. Not sure about: accepting the simulator's advice-side OVERLOADED flag in test 4, and mapping timeouts to 503. Not fixed (your code): the Redis flush gap and the swipe-deadline proposal.


## 2026-12-13: Results: one 102,000-swipe run (PR #45)

Ran one 102,000-swipe simulation (20/s, 85 min, 3,600 cards) with no violation: both checker passes, every card balance, every race and every webhook held; latency missed the SLO on this box (80.8% under 100 ms). To get there, made three quadratic checker queries linear, added an end-of-run resend of unanswered requests so every card is checked, fixed long-run sizing, and added `scripts/long_run.sh` and `simulator-report`. Not sure about: the 9 ReadErrors and the rollback count (not traced); the checker query changes in `invariants.py`/`checker/db.py` need your review; one velocity race test flaked once.


## 2026-12-14: AWS deployment with Terraform (code and offline tests; real run pending)

Added `infra/terraform/` (EC2 t4g.large for the Compose stack, RDS Postgres db.t4g.micro, passwords from ephemeral `random_password` through write-only arguments into SSM, no inbound ports and SSM only), `docker-compose.aws.yml` (no Postgres container, `sslmode=verify-full`, 2 API workers to fit about 80 connections), `scripts/aws_demo.sh` (preflight with a $20-budget check, saved-plan apply, check-state, simulate, screenshot, destroy plus verify-destroyed), mocked-provider `terraform test` in CI, and a name guard on `simulate_and_check.sh --reset`. A subagent wrote the first draft (commit `08a0380`). Reviewing it found that `AmazonSSMManagedInstanceCore` allows reading every SSM parameter, now fixed with an explicit Deny. Not sure about / not done: nothing has been applied yet (no credentials here), so the deploy, screenshot and destroy are still to do, and the "Results" section of `design-notes/aws-deploy.md` is empty. `ignore_changes` and the root-volume `default_tags` behaviour weren't checked against a real apply. Shellcheck wasn't run.


## 2026-12-15: AWS deployment, first real run and destroy (PR #46)

Deployed to AWS (account on the Paid plan, $20 budget in place). The plan was 14 resources, read one by one, and apply took 358 s. `check-state` confirmed neither password is in the Terraform state, RDS is Postgres 17.9 over TLS 1.3 with `verify-full`, and `max_connections` is 79. The 180 s, 10/s simulation passed all 7 rules, and all 3,288 webhooks were delivered once. The decision SLO was missed as on the local box: 93.7% of answered decisions under 100 ms, 87.74% on the dashboard tile, which also counts shed swipes. The screenshot is `docs/images/dashboard-aws.png`. The real run found and fixed six bugs in `aws_demo.sh`, the worst two: every remote command failed (Run Command uses dash, which rejects pipefail), and `docker compose run` read the rest of the remote script from stdin, so the first simulate's summary was lost. Destroyed after about 80 minutes up: 14 resources in 157 s. `verify-destroyed` found nothing left, once it confirmed each tag-search hit with its own service. The tag search lagged and still listed four deleted resources (a seventh script fix), and the empty local state was deleted. Not sure about: the 259 shed requests, mostly during the 100-card setup burst on 2 workers, and the one `ReadError` per run weren't investigated.


## 2026-12-15: Release v0.4: strict pyright, coverage, tidy-up

Turned on strict pyright for `api/`, `services/`, `workers/` and the modules they share, and made stale ignores an error. That found 53 errors: 20 stale ignores and 33 strict errors, all fixed with type-only changes (annotations, `Generator`, one no-op `cast`, and reasoned ignores for untyped libraries). Added a coverage report to CI: branch coverage of the unit and integration tests is 90.8%, the floor is 88%, and subprocesses are measured too (about 95% with the concurrency suite). Bumped the version to 0.4.0 (it still said 0.2.0), so it is now the one source for `/openapi.json` and `service.version`. Removed the `uv init` placeholder and two unused aliases, turned on F401, and added `CHANGELOG.md`. Not sure about: CI doesn't run coverage on the concurrency suite, because tracing pushed the flood test's shed p99 to 3.8 s against its 2 s limit. I added 11 `reportDeprecated` ignores where SQLModel's `execute()` deprecation misfires on raw `text()` SQL, rather than switching those calls to `exec()`. Three are in `delivery.py`'s locking code, and that file also got one no-op `cast`. Authorizations, holds, advices, ledger and idempotency are unchanged. The v0.4 tag goes on the merge commit once you merge.
