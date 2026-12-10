# Bug bash: 10-minute simulations at rising rates

Every bug the 10-minute simulator runs turned up, with its evidence, cause, fix and the test that pins it. Bugs in the correctness core are marked **owner-core, needs review**.

## Method

- **Target:** the whole Docker Compose stack: API (`uvicorn --workers 4`), 2 delivery workers, hold expiry, the fake customer. Each run was `docker compose run --rm --build simulate` with `SIM_SECONDS=600`, `SIM_RATE=R` and `SIM_CARDS=20R`. Those two variables are new in this branch, as are `--rate` and `--cards` on `scripts/simulate_and_check.sh`.
- **Why 20 cards per swipe/s:** a swipe nets about $35 of spend after captures and releases, and a card starts with about $1,100 on average, so a card runs dry after about 30 approvals. With the default 100 cards, a 10-minute run would be almost all `insufficient_funds` after two minutes, and it would stop testing approvals, captures and the ledger.
- **Since velocity limits (#27), raise them for these runs.** At this sizing a card gets about 30 swipes in 10 minutes against a limit of 5 per 10 minutes, so a run at the real limits is 83% `velocity_exceeded`. Put `VELOCITY_MAX_AUTHORIZATIONS=1000 VELOCITY_DAILY_LIMIT_CENTS=100000000` on the `docker compose run` command itself (it recreates the api with them); see `design-notes/velocity-limits.md`, "Sizing a simulation". The simulator warns when velocity declines are over half the decisions.
- **Each run:**
  - the simulator, then checker pass 1, a delivery check, expiry of every pending hold, checker pass 2 and a second delivery check (unchanged from `scripts/simulate_and_check.sh`);
  - `pg_stat_activity` sampled every 5 s;
  - `pg_stat_database` deadlock and rollback counts before and after;
  - the stack's JSON logs.

  The raw output sits under `simulator-runs/bugbash/<run>/`, which is gitignored, so the numbers that matter are quoted here.
- **Host:** one 4-vCPU, 8 GB Linux VM, running the stack and the simulator together. Two other projects' containers (Postgres 16, Redis) were idle on it too. Every rate below is for this box, not the service's ceiling.

## Runs

| Run | Code | Rate (swipes/s) | Cards | Swipe attempts answered in 1 s | Server errors | Cards balance-checked | Checker pass 1 / pass 2 | Deliveries | Script exit |
|---|---|---|---|---|---|---|---|---|---|
| r025 | main | 25 (22.9 achieved) | 500 | 24% | 1,128 × 500 (pool timeout), 8 × 503 `/readyz` | 0 of 500 | pass / pass | 6,683 once each | **0** (bug 2) |
| r025-fixed | bugs 1-3 fixed | 25 | 500 | 17% (0% for 6 min) | none | 0 of 500 | pass / **error** (bug 5) | 17,790 once each | 1 (2 from pass 2) |
| r025-fastpath | bugs 1-5 fixed | 25 | 500 | 80% (45-55% for the first 2.5 min, then 100%) | none | 46 of 500 | pass / pass | every event once | 0 |
| r035 | bugs 1-6 fixed | 35 | 700 | 69% (38% and 2% in minutes 2-3, then 100% for 7 min) | none | 16 of 700 | pass / pass | every event once | 0 |
| r025-hot | bugs 1-6 fixed | 25 | 100 (hot cards) | 100%, no timeouts | none | **100 of 100** | pass / pass | every event once | 0 |
| r050 (first try) | bugs 1-5 fixed | 50 | 1,000 | 6% before it was stopped; the simulator stalled (bug 6) | none | - | - | - | stopped |
| r050 | bugs 1-6 fixed | 50 | 1,000 | 0% (the server decided 26,653 of 30,001 swipes, but almost all after 1 s) | none | 0 of 1,000 | pass / pass | every event once | 1 (overloaded) |

How to read the table:

- **r035 and r025-hot ran the final code** (only documentation changed after them). r035 is the final check at the highest rate this box sustains. The knee is between 35 and 50 swipes/s.
- **r025-hot is the strongest money check.** With 100 cards, the cards run dry within minutes (73% of swipes declined), so the load is light. Every request got an answer, and all 100 cards' final balances matched the simulator's books.
- **"Cards balance-checked" is low on the other runs** because a card with any unanswered request is skipped. The invariant checker still checks every card against the database, and it passed every time.

## Bug 1: a burst wedges an API worker (threadpool vs connection pool)

**Symptom.** In r025, 80 seconds into a 25 swipes/s run, API requests started failing with `sqlalchemy.exc.TimeoutError: QueuePool limit of size 10 overflow 0 reached, connection timed out, timeout 30.00`: 1,128 of them, about 150 a minute until the end. `pg_stat_activity` showed up to 35 API connections "idle in transaction", some for more than 200 s, all with an `authorize()` repeat-path `SELECT` as their last statement. Only 24% of swipe attempts were answered within the simulator's 1 s timeout. Docker's `/readyz` probe got 503s.

**Reproduction.** One worker with `DB_POOL_SIZE=3` and 100 concurrent `GET /cards/{id}`: no answer within 60 s. 30 concurrent duplicate swipe pairs: all 60 timed out after 10 s, and the whole pool sat "idle in transaction". Every 500's traceback ended in `QueuePool._do_get`, raised in an endpoint's threadpool thread. In one run, a stuck worker kept its 3 connections "idle in transaction" for more than 200 s, and its graceful shutdown never finished.

**Cause.** A uvicorn worker runs sync routes on anyio's threadpool, 40 threads by default, but its connection pool holds 10. `get_session` closes the session after its `yield`. FastAPI runs that cleanup only after it has built the response, and for a sync route it validates the return value with `run_in_threadpool`. That needs one of the 40 threads again. Any route whose session still had a transaction open when it returned kept its connection through that wait:

- every read (`GET /cards/{id}`, `/readyz`, webhook GETs),
- `create_card` (the row is reloaded after commit),
- and `authorize()`'s repeat path (a `SELECT` after the rollback).

In a burst, all 40 threads hold a request waiting for a connection, while the requests that hold the 10 connections wait for a thread to build their response. Nothing moves until the pool's 30 s timeout turns the waiters into 500s. With traffic still arriving, the freed threads go to new requests that wait again. Client retries, which become repeats, keep the loop going. FastAPI's `Depends(..., scope="function")` doesn't help: in FastAPI 0.163 the function-scope cleanup also runs after response validation. I tried it, and the reproduction still hung.

**Fix.**
- **What:** `SessionClosingRoute` in `src/authz/api/deps.py`, an `APIRoute` subclass that every router now uses.
- **How:** it wraps each sync endpoint (with `functools.wraps`, so FastAPI still reads the original signature) and closes the session's argument in the endpoint's own thread, before FastAPI touches the response. The connection goes back to the pool before the request can wait for a second thread.
- **Why it's safe:** routes only return Pydantic models built in the services, never ORM rows, so nothing needs the session after the route returns.

**Test.** `tests/concurrency/test_pool_pressure.py`: one worker with a 2-connection pool takes a burst of 300 concurrent `GET /cards/{id}`, then 100 network IDs sent 3 times each at once. Every request must get a 200 within 20 s, each network ID must have one authorization, the card must be debited exactly once per ID, and `/readyz` must answer at once afterwards. With the wrapper disabled, all 300 requests in both tests time out. Also: `start_server` / `run_server` in `tests/concurrency/conftest.py` start a server with its own worker count and settings.

**Verified.** The same reproduction scripts afterwards: 300 concurrent GETs got 300 × 200 in 6.1 s, and 100 × 3 concurrent duplicates got 300 × 200. r025-fixed had no 5xx at all.

## Bug 2: an overloaded run passes

**Symptom.** In r025 the simulator answered 24% of swipe attempts, checked 0 of 500 card balances and left 13,295 requests unanswered, but it printed "OVERLOADED" and exited 0. So `simulate_and_check.sh`, and CI, would have called the run green.

**Cause.** `Report.ok` looked only at violations. A run that can check nothing has no violations.

**Fix.** The summary has a new `overloaded` flag: fewer than half the swipe attempts answered in time, which is the threshold the simulator already printed a warning at. `Report.ok` is now false when that flag is set, so the simulator exits 1. The CLI's docstring lists the new exit reason.

**Test.** `tests/unit/test_simulator_checks.py`: exactly half answered is not overloaded and passes; a third answered is overloaded and fails, with no violations.

**Verified.** r025-fixed: "OVERLOADED: only 17% ... the run fails", simulator exit 1.

## Bug 3: the stack's Postgres, API and receiver were on the internet

**Symptom.** The receiver's logs had requests from outside addresses (`35.206.188.198`, `35.210.204.204`: `GET /`, `OPTIONS /`, `/favicon.ico`, and "Invalid HTTP request received"). Postgres's logs had 54 failed logins from outside the Docker network, 47 of them as `root`, about every 20 minutes. `ss -ltn` showed 5433, 8080 and 9000 listening on `0.0.0.0` and `[::]`.

**Cause.** `docker-compose.yml` published `"5433:5432"`, `"8080:8000"` and `"9000:9000"`. With no host address, Docker binds every interface, and it goes around a host firewall like ufw. The database password is the dev default `authz`.

**Fix.** Every published port now binds `${BIND_ADDRESS:-127.0.0.1}`. Native dev, pytest and CI all connect through localhost, so nothing else changes. `.env.example` documents `BIND_ADDRESS` (set it to `0.0.0.0` only on a trusted network).

**Test.** `tests/unit/test_compose_ports.py` reads every `ports:` entry in `docker-compose.yml` and fails if one isn't local-only by default. It fails on main.

**Not done (yours to decide).**
- Postgres doesn't log successful connections by default, so nothing here can show whether anyone logged in with `authz`/`authz`. The data is simulator data, but if this VM's `authz` databases hold anything else, rotate the password (`docker compose down -v` re-creates the volume).
- This machine's `stand-clear-db-1` (Postgres 16 on `0.0.0.0:5432`) and `stand-clear-redis-1` (`0.0.0.0:6379`) belong to another project and are exposed the same way.

## Bug 4: every repeat takes its card's row lock [owner-core, needs review]

**Symptom.** In r025-fixed (bugs 1-3 fixed), the API served about 26 swipes/s at about 110 ms until one blip at 12:58:50 pushed latency past the 1 s client timeout. The simulator then retried, the API's request rate jumped to 60-100/s, its average latency stayed around 1.5 s, and for six minutes almost every answer arrived after the client had given up (0.0% of swipe attempts answered in time). `pg_stat_activity` showed 15-20 transactions "idle in transaction" right after `UPDATE cards ...`, holding a hot card's row lock while their Python thread waited for CPU, and 10-20 more `UPDATE cards` waiting on those locks (`Lock/transactionid`, `Lock/tuple`). In the API logs, 59% of `authorization decided` lines in 5 minutes (5,722 for 2,324 network IDs) were repeats.

**Cause.** `authorize()` ran its conditional `UPDATE` on the card first, then `INSERT ... ON CONFLICT DO NOTHING`. A repeat therefore took the card's row lock and debited it, only to find the network ID taken at the `INSERT` and roll back. This was a known trade-off (agent log, PR #11). Under load it turns into a feedback loop: timeouts cause retries, retries queue on the hottest cards' locks behind live swipes, and that causes more timeouts.

**Fix.** `authorize()` now looks the network ID up first. A repeat whose original has committed, which is the common case since a network retries after its timeout, is answered from the stored row (or refused with 409 on a different body) without touching the card. The `ON CONFLICT` path still settles a repeat whose original is still in flight. Both replay paths now go through `_replay()`, which builds the response and then rolls back, so a repeat no longer leaves a read transaction open behind it. That transaction was the "idle in transaction" seen in bug 1.

- **Trade-off:** one more indexed `SELECT` (on the `network_request_id` unique index) per new swipe.
- **Why it's still correct:** the lookup reads no balance and writes nothing. A row that exists never changes, and if no row exists yet, the unique key still decides the race as before. Rule 3 doesn't apply to it.

**Test.** `tests/integration/test_repeat_fast_path.py`: another transaction holds the card's row lock (as a live swipe would), and the repeat runs with `lock_timeout = 1s`. A same-body repeat must come back with the original answer, leave no transaction open, and leave the card debited once. A different-body repeat must raise `IdempotencyConflict`. Both failed before the fix with `LockNotAvailable`.

**Verified.** r025-fastpath, the same 25/s run with this fix:

| | r025-fixed (before) | r025-fastpath (after) |
|---|---|---|
| Swipe attempts answered in 1 s | 17% | 80% |
| Retries | 19,950 | 3,195 |
| Decided swipes | 5,648 of 15,004 | 13,907 of 15,004 |
| Longest retry storm | 6 min (12:58:50-13:05) | 10-30 s each (two of them, both in the first 2.5 min) |

The storms still start, at a blip past 1 s, but they now die down on their own, because a retry costs one indexed read.

## Bug 5: the checker times out on a 10-minute run

**Symptom.** In r025-fixed, checker pass 2 (after expiry released 7,605 holds; 14,938 authorizations, 25,395 events) failed with `QueryCanceled: canceling statement due to statement timeout` (60 s) on "each change has exactly one outbox event", and exited 2.

**Cause.** That check counted events with a correlated scalar subquery per row, for example `(SELECT COUNT(*) FROM outbox_events o WHERE o.event_type = 'authorization.expired' AND o.payload->>'hold_id' = h.id::text)`. Postgres runs one of those per row, and nothing indexes `payload->>'hold_id'`, so every expired hold scanned every event: about 190 million comparisons. The `JOIN`s on payload keys in the other rule 2 checks are fine, because Postgres hash-joins them in one pass.

**Fix.** Count the events once, grouped by (kind of change, key), then `LEFT JOIN` the changes to those counts.

**Test.** `tests/integration/test_invariant_checker.py`:
- a missing event and a duplicated event, for each of the four kinds of change (the duplicate case wasn't tested before);
- `EXPLAIN` of the check must contain no `SubPlan`, which fails on the old query.

**Verified.** The whole checker took 7 s on r025-fixed's database, with all rules passing.

## Bug 6: the simulator, not the service, was the bottleneck at 50/s

**Symptom.** The first 50/s run (1,000 cards) stopped sending requests about 20 s in. The API sat idle (`/readyz` in 24 ms, no requests logged) while the simulate container used 100% of a core. Attempts were recorded as `timeout` with `latency_ms` of 17,465 for a 1 s timeout. 2,800 of the first 2,978 swipe attempts "timed out". The run was stopped as invalid.

**Cause.** A 40 s `cProfile` of the simulator at 50/s showed two things:

1. **httpcore's connection-pool scan.** httpcore's `AsyncConnectionPool._assign_requests_to_connections` took 29 s of the run. It scans every connection for every queued request each time a request starts or ends, so its cost grows with (connections × queued). One `httpx.AsyncClient` allowed 520 connections, and every timed-out attempt is cancelled, which closes its connection and opens a new one.
2. **A failing import.** httpcore runs `import sniffio` each time it makes a lock. `sniffio` wasn't installed (newer anyio no longer depends on it), and Python doesn't cache a failed import, so 35,560 imports searched `sys.path` again (214,000 `stat` calls, about 10 s).

The event loop fell seconds behind, so answers the server sent in milliseconds were recorded as timeouts. The simulator then retried them, which added load the server never caused.

**Fix.**
- `ShardedClient` (`simulator/src/simulator/client.py`) spreads requests round-robin over 8 clients. Each client's pool still allows every in-flight request a connection, and the in-flight semaphore caps the total, so no attempt waits for a connection inside its timeout.
- `sniffio` is now a simulator dependency.

**Test.** `tests/unit/test_simulator_client.py`: the sharded client sends requests a, b, c, a, b, c, with their method, path and body intact, and refuses an empty list.

**Verified.** The same 40 s profile:

| | Before | After |
|---|---|---|
| Time in the pool scan | 29 s | 3.6 s |
| Max schedule lag | 2,416 ms | 288 ms |
| Where the event loop spends its time | the pool scan | idle, in `epoll` |

The server, not the simulator, is now what limits a 50/s run on this host.

**Every run storms early.** Every run since bug 1 was fixed started its storm in the first 1-3 minutes; at 25 and 35/s it then ran clean. Early traffic is the heaviest: cards are full, so about 95% of swipes approve (60% by the end of a run), and the captures for those approvals follow 2-10 s later. In r035, minute 2 carried about 68 requests/s, against about 59/s for the rest of the run. Caches are cold too, because every run starts with a truncate and freshly recreated containers. Near its knee, that is enough to set off a retry storm. Since bug 4, the storms end on their own.

## Bug 7: since velocity limits, a 10-minute run barely touches money

Found re-running the bug bash's recipe on main after #36 (2026-12-09).

**Symptom.** `SIM_SECONDS=600 SIM_RATE=25 SIM_CARDS=500` passed every check, but its decisions were 2,493 approved, 12,435 `velocity_exceeded` (83%) and 23 `insufficient_funds`.

**Cause.** Velocity limits (#27, 5 approvals per card per 10 minutes) landed after this note's sizing rule. 500 cards × 5 = 2,500 approvals is the most a run can get, so captures, reversals, partial captures and the ledger saw about a sixth of the traffic the runs above relied on. A pass proved much less than it seemed to. The same goes for every load measurement taken since #27, including the load-shedding cap (`design-notes/load-shedding.md`), which was tuned on traffic that was 83% cheap velocity declines.

**Fix.**
- Compose passes the `VELOCITY_*` settings through (defaults unchanged).
- The 10-minute recipe raises them on the `run` command. `docker compose run` recreates the api with the values it sees, so raising them on an earlier `up` is silently undone; the first try of the recipe fell into that trap.
- The simulator warns when more than half the decisions are `velocity_exceeded`.
- Sizing math: `design-notes/velocity-limits.md`, "Sizing a simulation".

**Test.** `tests/unit/test_simulator_checks.py`: the warning at 83%, none at 30% or exactly 50%, no share with no decisions, and the tracker's own warnings unchanged.

**Verified.** These are the same 10-minute runs at 25/s on 500 cards, before and after.

| | default limits | raised limits |
|---|---|---|
| approved | 2,493 | 11,582 |
| `insufficient_funds` | 23 | 3,121 |
| `velocity_exceeded` | 12,435 | 0 |
| captures answered 200 | 1,680 | 7,616 |
| reversals answered 200 | 508 | 2,410 |
| events delivered once | 17,461 | 26,378 |
| holds expired after the run | 312 | 1,579 |
| checker, both passes | all 7 rules hold | all 7 rules hold |

## Bug 8: a scrape during pool exhaustion blinds the SLO alerts

**Symptom.** Known since #36 (`design-notes/slos.md`, edge cases), not fixed then: the API's `/metrics` read the webhook backlog through the request pool.

**Cause.** Under an overload every pooled connection is busy, so the scrape waited for one. Past Prometheus's 4 s timeout the whole scrape failed, decision metrics included, which is when the decision SLO matters most.

**Fix.** The scrape reads through its own pool (`db.get_metrics_engine`: 1 connection, 1 spare, 1 s `pool_timeout`), up to 8 more Postgres connections for 4 workers.

**Test.**
- `tests/integration/test_api_metrics.py`: with the request pool's only connection held, the scrape answers in under 2 s with the backlog. This fails on the old wiring: it waited out the pool and dropped the backlog. With the scrape pool stuck, the scrape answers 200 in under 3 s without the backlog.
- `tests/unit/test_db_pool.py`: the pool's size, its timeout, and that it is separate.

## Bug 9: nothing notices a stopped hold expiry worker

**Symptom.** The hold expiry worker serves no metrics, and no alert reads anything about it. If it stops or keeps failing, pending holds stay pending past `HOLD_EXPIRY_SECONDS`, and their cents stay subtracted from customers' cards, with no signal at all.

**Fix.**
- The backlog read also counts pending holds past the window, through the partial index `ix_holds_pending_created_at`. The API and the delivery workers serve the result as `authz_holds_overdue` and `authz_hold_oldest_overdue_seconds`.
- `HoldExpiryStalled` (ticket) fires after 10 minutes of overdue holds. It has a runbook in `design-notes/slos.md` and a stat panel on the dashboard.

**Test.**
- promtool:
  - it fires after 10 minutes;
  - a healthy worker's once-a-minute blips never fire it;
  - it resolves once the worker catches up.
- `tests/integration/test_api_metrics.py`:
  - only pending holds past the window count;
  - expiring them clears the gauge;
  - the count uses the partial index;
  - the API serves the gauges with no expiry worker running.

## Finding (not fixed): the decision latency SLO doesn't hold at 25/s on this box

With traffic that really moves money (bug 7), the decision SLO's bad share was 15-36% in every minute of the 10-minute run, against a 1% budget. 2,095 requests were shed, and 287 of 500 cards could be balance-checked. Correctness held throughout. The causes, from traces and samples:

- **CPU, not locks.**
  - Slow swipes (over 100 ms) are about 10× slower in every part at once: a `SELECT` 16 ms against 1.3 ms, the Redis `EVALSHA` 9 ms against 0.9 ms, and 46 ms before the handler's first span against 5 ms.
  - `pg_stat_activity` showed no lock waits.
  - The run queue spiked to 6-7 on 4 vCPUs, while the API used about 15 ms of CPU per request and the delivery workers about 10 ms per webhook.
  - A shed 503 took 60 ms to reach the client, against 0.2 ms of server work.
- **The cap of 8 is still right.** These are 3-minute runs at 25/s with raised limits:

  | cap | bad decisions | shed | swipe timeouts | swipe p50 / p99 |
  |---|---|---|---|---|
  | 8 (twice) | 34%, 43% | 958, 1,898 | 22, 73 | 93 / 781, 116 / 874 ms |
  | 12 | 59% | 2,353 | 294 | 193 / 958 ms |
  | 16 | 47% | 1,523 | 424 | 128 / 954 ms |

  A higher cap lets more requests share a CPU-starved worker, so more of them reach the network's timeout.
- **Tracing costs something, but the runs are noisy.** At the default cap these were single 3-minute runs: 100% sampling gave 43% bad and 1,898 shed; 10% gave 26% and 693; tracing off gave 34% and 1,120. `design-notes/tracing.md` already says to lower `TRACING_SAMPLE_RATIO` first if tracing hurts. That needs repeated runs before a default changes.

What would move it, each a decision for the owner:
- Profile an API worker's CPU per request (py-spy): logging, Pydantic, the ORM, OpenTelemetry.
- Run the simulator and the observability stack off the box.
- Lower the default sampling ratio.
- Accept that this box's SLO-compliant rate is below 25/s with real traffic, and find that rate.

## Checked and fine

- **No money was ever wrong.** Every checker pass that ran found all 7 rules holding, including r025's, where 1,128 requests failed. No deadlocks were counted (`pg_stat_database.deadlocks` stayed at 0).
- **Every event was delivered once** to the receiver, with valid signatures and in order (6,683 and then 17,790 events), even while the API was overloaded.
- **The 400s in the API log are not a bug.** Under overload the API logged `400` for some `POST`s, with nothing invalid in their bodies (376 in r025). These are requests whose client had already timed out and disconnected before the body was read; FastAPI reports a failed body read as 400 "There was an error parsing the body". Nothing is written, and the client never sees it. A dedicated "client closed request" status (nginx's 499) would read better in the logs; not changed.
- **Indexes.** Every hot lookup has one: holds by `authorization_id`, network IDs, `ledger_entries.ledger_transaction_id` (used by the ledger's deferred trigger), pending deliveries. The delivery claim already avoids an anti-join.

## Also fixed along the way

- **500s now carry `X-Request-ID`.** An unhandled error's 500 was sent by Starlette's `ServerErrorMiddleware`, which sits outside the request ID middleware, so the response had no `X-Request-ID` (flagged as unsure in the PR #24 agent log). The middleware now sends the 500 itself when nothing has been sent yet, then re-raises so uvicorn still logs it. Test: `test_an_unhandled_error_still_echoes_the_id`.
- **Native runs log JSON.** `scripts/simulate_and_check.sh` started uvicorn without `--log-config`, so its `uvicorn.log` mixed plain `INFO: Uvicorn running...` lines with JSON and broke `jq`. It now passes `src/authz/uvicorn_log_config.json`, as Compose does.

## Known limits

These are what the 50/s runs show. They are capacity, not correctness: no money was ever wrong.

- **Where this box tips over.** At 50 swipes/s the host's load average was 15-19 on 4 vCPUs (median 5 at 25/s). The simulator, Postgres, 4 API workers, 2 delivery workers and the receiver all share it. The API used about 20 ms of CPU per request (one `docker stats` sample: 134% CPU at about 61 requests/s).
- **Time spent outside the API's own measurement.** In r050 the API's middleware measured 600-1,200 ms per authorization, but the simulator saw almost none answered within 1 s. The rest of each request is time before the middleware starts or after it ends, on a CPU-starved event loop.
- **Retries triple the load.** A 1 s client timeout with 3 attempts triples the load at the first slow second, and the server still finishes every request whose client has gone. Bug 4 makes those repeats cheap, which is why 25/s now recovers within seconds, but at 50/s the first attempts alone are more than the box can serve in time.
- **Next steps, if higher rates matter** (not done here: each is a design decision, not a bug fix):
  - Run the simulator on another machine.
  - Profile an API worker's CPU per request (JSON logging, Pydantic, ORM).
  - Shed load (done since: `design-notes/load-shedding.md`; a cap on requests in flight, which also limits how many compete for the CPU): answer 503 before touching the database when a request has already waited longer than the network will (a deadline header, or a queue-time budget). This would only help where requests wait for a thread or a connection. Here, an estimated 100 requests were in flight (140 requests/s × 0.7 s) across 160 threadpool threads, so time was lost to CPU contention instead, and a deadline check at the start of the endpoint would catch little.
