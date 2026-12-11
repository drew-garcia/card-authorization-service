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

# Failure bug bash: Redis stopped, killed, paused and slow

The bug bash above was about load. This one is about failures: simulator runs while Redis is stopped, killed, paused or slow, to see what breaks. **Done when:** the whole simulate-and-check run (simulator, both checker passes, both delivery checks) passes under every fault. It now does, in all 11 scenarios.

## Method

- **Harness:** `scripts/redis_fault_bash.sh` (`--list` shows the scenarios).
  - The stack runs with `docker-compose.faults.yml`, which puts a Toxiproxy (`redis-proxy`) between the API and Redis. Latency then slows only the velocity checks.
  - Each scenario is one `docker compose run --rm --no-deps simulate`: 60 s at 20 swipes/s on 200 cards, at the stack's default limits (5 per 10 minutes, $500 a day). With those limits, about a third of healthy swipes are declined `velocity_exceeded`, so the limits are visibly working whenever Redis is.
  - `--no-deps` matters: without it, compose starts a stopped Redis again, through `api -> redis: service_healthy`.
  - The fault goes on about 15 s into the simulation and comes off 15 s later. A whole-run fault is on from before the first swipe to after the last.
- **Checks on top of the run's own:** the script records the wall-clock time just before and just after each fault command, then queries Postgres:
  - no approval flagged before the fault;
  - every approval flagged during a full outage (stop, kill, pause, black hole), counting from when the stop *returned*: `docker compose stop` takes about a second, and swipes go on meanwhile;
  - none flagged from 15 s after the fault;
  - from then on, no unflagged approval takes its card over 5 in its window, counting the outage's flagged approvals (bug 14).
- **Evidence, per scenario:** a 5-second table of approved, flagged, `velocity_exceeded` and `insufficient_funds`; skipped checks by reason; breaker transitions with timestamps; the time from the fault ending to the last flagged approval ("recovery"); and every slot left in Redis, joined with the decision of the swipe holding it. Output goes to `simulator-runs/redis-faults/<scenario>/`, which is gitignored.
- **Before and after:** the matrix ran once on unmodified `main` (a copy of the repository, with only the harness added) and once on this branch.

## Runs

Approved / flagged are authorizations in Postgres. Skips are from the API log. Recovery is from the end of the fault (Redis started, unpaused or the toxic removed) to the last flagged approval. "Over" counts approvals after recovery that took a card over the limit with outage approvals counted (bug 14); "-" means not measured.

| Scenario | Fault | Before: approved / flagged | Before: recovery, over | After: approved / flagged | After: recovery, over | Skips after (error, timeout, circuit open) | Run, before and after |
|---|---|---|---|---|---|---|---|
| baseline | none, through the proxy | 812 / 0 | - | 812 / 0 | - | 0 | pass, pass |
| stop | `docker compose stop redis` | 998 / 421 | 7.1 s, **55** (rerun: 5.0 s) | 903 / 415 | 5.0 s, 0 | 35, 0, 400 | pass, pass |
| stop-direct | the same, without the proxy | 998 / 409 | 5.5 s, - | 893 / 410 | 4.7 s, 0 | 30, 2, 400 | pass, pass |
| kill | SIGKILL, then start | 989 / 410 | 7.4 s, - | 905 / 421 | 5.4 s, 0 | 3, 34, 410 | pass, pass |
| pause | `docker compose pause` | 948 / 314 | 1.3 s, - | 855 / 314 | 0.7 s, 0 | 0, 26, 301 | pass, pass |
| paused-reset | paused before the run and throughout | 1135 / 1135 | whole run | 1131 / 1131 | whole run | 0, 66, 1166 | pass, pass |
| latency-20 | 20 ms on every answer, whole run | 808 / 0 | - | 812 / 0 | - | 0 | pass, pass |
| latency-50-jitter | 50 ms ± 10 ms, whole run | 1112 / 1085 | whole run | 1108 / 1090 | whole run | 0, 88, 1114 | pass, pass |
| latency-200-down | 200 ms on answers | 953 / 320 | 1.3 s, **51** | 852 / 312 | 4.5 s, 0 | 0, 31, 293 | pass, pass |
| latency-200-up | 200 ms on requests | 958 / 322 | 1.7 s, - | 867 / 327 | 2.4 s, 0 | 0, 32, 310 | pass, pass |
| blackhole | `timeout` toxic: never answers | 958 / 325 | 1.9 s, - | 866 / 330 | 2.1 s, 0 | 0, 29, 311 | pass, pass |

How to read it:

- **No money was ever wrong.** Every checker pass, before and after, held all 7 rules. With Redis gone, cards got more approvals (no limit), but never past their balance; the simulator checked that card by card.
- **The runs passed before the fixes too**, which was the first finding (bug 10): nothing in the checks could see a Redis fault. "Over" was added to the harness after that first pass, so the before column has it only for the two scenarios rerun on `main`.
- **Fewer approvals after the fixes, in the outage scenarios** (903 against 998 for stop): that's bug 14's fix working. After recovery, the cards' outage approvals count, so more swipes are declined `velocity_exceeded` (283 against 185).
- **Recovery is still about 5 s after a restart.** That is one breaker reset: a probe that fails just before or during the restart opens the breaker for 5 s. Before bug 12's fix it was 5.5–7.4 s, because Redis spent 3.6–4.0 s loading.
- **503s vary a lot between runs** (2 to 216 swipe 503s, with the same faults), because another project's containers share this 4-vCPU box. A few runs left 2–33 swipes unanswered after three attempts. Those cards are skipped by the simulator's balance check, but still checked by the invariant checker.

## Bug 10: Redis faults were invisible to every check

**Symptom.** The first pass of the matrix: every scenario passed on unmodified `main`, including the ones where Redis was gone for the whole run and 1,135 approvals skipped the velocity check. A pass proved that the money was right, but nothing about the fail-open policy.

**Cause.** The checker read advices' `review_reason`, but never authorizations'. It never compared the event's `review_reason` with the row, and knew nothing about velocity limits. The simulator only warns about velocity declines.

**Fix.** The checker has a policy section, "Velocity limits hold unless an approval is flagged velocity_unchecked". It fails the run like a hard rule, and is in the JSON report under `policies`:
- only approvals are flagged, and only with `velocity_unchecked`;
- "event payloads match the rows they describe" now also compares `review_reason`, so the fraud system's webhook carries the same flag as the row;
- unflagged approvals stay within the count limit and the daily amount limit, per card.
  - Every unflagged approval went through the limiter and holds a slot, so no window can hold more than the limit. A violation means a slot was lost (Redis restarted without its data, or a slot was released for an approved swipe), or an approval skipped the check without its flag.
  - `created_at` is Postgres's `now()` at transaction start, a little after Redis admitted the swipe (up to the 30 s pool timeout). So the checker looks at windows 30 s shorter than the real ones: approvals that close together by Postgres time were admitted within the real window by Redis time. A shorter window can only hold fewer approvals, so it never reports a swipe the limiter rightly admitted.
  - Stand-in approvals (an advice that created its authorization) are left out: the network approved them, and our limiter never saw them.
  - The limits come from the same settings as the API's (the stack and `simulate_and_check.sh` share one environment). With velocity off, the limit checks are skipped and say so.

**Test.** `tests/integration/test_invariant_checker.py`:
- the policy holds after every kind of change;
- 6 unflagged approvals in 10 minutes fail the count check, and $600 in a day fails the amount check;
- flagged approvals, declines, another card's approvals, approvals 11 minutes apart, and a stand-in approval don't count;
- a flagged decline fails the flag check;
- a row flagged without its event fails rule 2;
- no limits, or a window shorter than the slack, means the limit checks are skipped;
- the CLI exits 1 and prints `policy FAIL`.

## Bug 11: nothing paged while velocity checks were skipped

**Symptom.** In every outage scenario the API flagged hundreds of approvals, and no alert fired: the decision SLO stays green, because skipping Redis is fast. In production, Redis could be down for hours with no limit on how often or how much a stolen card can spend. Only the breaker state on the dashboard showed it.

**Fix.**
- A counter, `authz_velocity_checks_total{result, reason}`: admitted, exceeded or skipped, and why a check was skipped (error, timeout, circuit_open).
- `VelocityChecksSkipped` (page) fires when more than 5% of checks are skipped for 5 minutes. A share, so a few timeouts in a latency spike don't fire it; 5 minutes, so a restart doesn't. Its runbook is in `design-notes/slos.md`.
- A dashboard stat shows the skipped share over the last 5 minutes.

**Test.**
- promtool:
  - it fires 5 minutes into an outage;
  - a restart's burst of 300 errors and a 1% timeout rate never fire it (evaluated every minute);
  - it resolves once Redis is back.
- `tests/integration/test_velocity_limiter.py`: each result and reason is counted once.

## Bug 12: a Redis restart answered LOADING for 4 seconds

**Symptom.** After `start` in the stop and kill scenarios, the API logged `BusyLoadingError` for about 4 s. A probe that failed on it reopened its breaker for another 5 s. Recovery took 5.5–7.4 s, against 1.3–1.9 s after a pause, where Redis never restarts. Redis's log: `DB loaded from incr file appendonly.aof.1.incr.aof: 3.557 seconds` (4.008 s in the kill run).

**Cause.** The append-only file had grown to 65 MB over a week of runs (each run's `FLUSHDB` is just another logged command) and had never been rewritten: `aof_rewrites:0`. Redis only rewrites once the file passes `auto-aof-rewrite-min-size`, 64 MB by default. The live data was 388 keys. On start, Redis replays the whole file and answers every command with `LOADING` until it's done. So the bigger the file, the longer every velocity check fails open after a restart, up to about 4 s here.

**Fix.** `--auto-aof-rewrite-min-size 8mb` in `docker-compose.yml`. After it, a restart loads in 0.36–0.41 s, and the file compacted to a 44 KB base plus a 0.6 MB incr. Recovery after a restart is now about one breaker reset (4.7–5.4 s).

**Test.** `tests/unit/test_compose_faults.py`: Redis's command sets the threshold, and still has `--appendonly` and `noeviction`.

## Bug 13: the simulator crashed at teardown if Toxiproxy was gone

**Symptom.** Found by reading `simulator/src/simulator/toxiproxy.py` while planning the latency scenarios. The `remove()` in `latency()`'s `finally` wasn't guarded. If Toxiproxy was unreachable, or refused the removal, at the end of a run, the exception escaped `run()`. The run's report and summary line were lost. And if the run itself had failed, its error was hidden behind Toxiproxy's.

**Fix.** The removal at teardown catches `ToxiproxyError` and prints a warning that the toxic may still be on the proxy. Failing to add the toxic is still a setup error (exit 2).

**Test.** `tests/unit/test_simulator_stand_in.py`: an unreachable Toxiproxy at teardown warns and the block's caller goes on; a 500 at teardown doesn't hide the block's own `RuntimeError`. Both fail without the fix.

## Bug 14: after an outage, every card got a fresh allowance

**Symptom.** Approvals made while Redis was down never took a slot. Once Redis came back, every card could be approved 5 more times, on top of however many it got during the outage. On `main`: 55 approvals in the stop scenario, and 51 in latency-200-down, took their card over 5 in its window once the outage's approvals were counted. `redis-failure-policy.md` listed this as a follow-up ("reconcile after an outage"). But it also said "the fraud window is bounded", which wasn't true while every outage reset every card.

**Fix.** `services/velocity_backfill.py`, run every 5 s (`VELOCITY_BACKFILL_INTERVAL_SECONDS`) on its own thread in the hold expiry worker:
- It reads approvals flagged `velocity_unchecked` from the last day, through the partial index `ix_authorizations_review_created_at`, in pages of 500.
- It adds each one to its card's windows with a Lua script, at its `created_at`, as if Redis had admitted it then.
  - `ZADD NX`, so it never moves or duplicates a slot (a `reserve()` whose answer timed out after Redis ran it already holds one). That makes it idempotent: safe to run twice, or from two workers.
  - It extends the keys' expiry so they last until the entry leaves the day.
- It keeps a watermark, so each pass rereads only what's new, plus 60 s of overlap: `created_at` is a transaction's start, so a swipe can commit after a later-started one. After a restart it starts from a whole day back.
- If Redis is still down, it logs a warning and the next pass retries from the same watermark.
- It only ever adds slots, so it can only make a card decline sooner, never approve more.
- After the fix: 0 over the limit in every scenario. The worker's heartbeat needs both threads alive, so a crashed backfill makes the container unhealthy.

**Not closed:** a swipe approved after Redis is back, but before the next pass (up to 5 s), doesn't see the outage's approvals yet. The harness's check starts 15 s after the fault for that reason.

**Test.** `tests/integration/test_velocity_backfill.py`:
- 4 flagged approvals are backfilled, then the card gets exactly one more;
- without the backfill, the card gets 5 more (the bug);
- it's idempotent and leaves a real slot's time alone;
- only flagged approvals within the day are backfilled;
- the watermark rereads the overlap and not before it;
- it pages through batches;
- with Redis down it raises, so the watermark doesn't move;
- the worker loop survives Redis being down, then backfills once it's back.

## Checked and fine

- **Slots leaked by timed-out checks.** If Redis runs the script but its answer misses the 50 ms timeout, the swipe keeps a slot it doesn't know about. The plan was to release it when the swipe was then declined. In latency-200-down and latency-200-up, every slot left in Redis belonged to an approved swipe (869 and 862), despite 28 and 27 timed-out checks. Only the first ~5 timeouts per worker reach Redis before the breaker opens; after that, checks aren't sent at all. And a decline after a timeout needs an insufficient balance on top. A release would also time out while Redis is slow. Not changed.
- **The reset step with Redis paused.** I expected `simulate_and_check.sh`'s `flushdb` to hang, since it sets only a connect timeout. It doesn't: redis-py 8 has a default read timeout of 5 s, so the reset printed `Timeout reading from redis:6379` and went on (paused-reset).
- **Stale pooled connections after a restart.** I expected each worker's pool to fail once per stale connection and keep reopening the breaker. redis-py checks a connection before reusing it (`can_read()` sees the closed socket) and reconnects, and the breakers closed on their first successful probe in every scenario.
- **The Docker DNS path.** With Redis stopped and no proxy, the name `redis` stops resolving; that fails fast and is an `error` like a refused connection (stop-direct matches stop).
- **SIGKILL and the append-only file.** `appendfsync everysec` loses up to a second of writes on a *host* crash, not when the process is killed (its writes are already in the kernel), and in the kill scenario the checker's limit checks passed: no card had more unflagged approvals than slots could have admitted.
- **NOSCRIPT after a restart.** redis-py reloads the script on the first call (`EVALSHA`, then `EVAL`); nothing logged an error for it.

## Finding (not fixed): a Redis that hovers around the timeout turns the limits off

At 50 ms ± 10 ms, about half the checks time out. The breaker opens after 5 failures in 10 s, and each probe has an even chance of failing again. 98% of approvals were flagged and 7 of 1,186 swipes were declined `velocity_exceeded` (one before the fixes), against a third of them when healthy. That's the policy working as designed (a Redis that fails half its calls is treated as down, and `VelocityChecksSkipped` would page). But it means a Redis slower than 50 ms is as good as no Redis. If real Redis latency ever approaches that (cross-zone, a busy shared instance), the answer is to put Redis closer or raise `REDIS_TIMEOUT_SECONDS`, which trades decision latency for limits that keep working. That's a decision for the owner, with production latency numbers.

## Known limits

- 60 s runs at 20 swipes/s, one seed. Long outages (hours, so the backfill reads tens of thousands of rows) were only tested at unit scale (pages of 3).
- The box is shared, so latency and 503 counts are noisy between runs. The pass/fail results aren't.
- The policy checks need the API's limits. A dev database whose Redis was flushed without truncating Postgres will fail the limit checks; `--reset` empties both.
- The plain `docker compose run --rm --build simulate` (10 s at its default 50 swipes/s) fails the simulator's overload rule on this box today, on unmodified `main` as well (33–47% of swipes answered within 1 s over six runs; 25–34% over five on this branch, interleaved). That rate is past the knee found in the first bug bash, and the box is shared. A per-swipe cost was ruled out: the new counter costs 4 µs, and the API's own durations were the same on both. At 35 swipes/s both pass every time (2 runs each; this branch shed 5 and 4 swipes, `main` 27 and 146). The stand-in run passes, and its new policy checks too.

# Failure test 1: kill a delivery worker mid-delivery

Delivery is at-least-once: a batch is marked delivered in the transaction that claimed it, after the customer's 2xx (`services/delivery.py`). A worker that dies between a 2xx and its COMMIT leaves those deliveries pending, and another worker sends them again. `tests/concurrency/test_delivery_workers.py` proved this for bare processes and seeded events. This test does it on the Compose stack, with live swipes, `docker kill` and a restart. **Done when:** zero events are lost, zero effects are duplicated, and `chaos/kill_delivery_worker.sh` prints PASS. It does, in all three scenarios.

## Method

- **Harness:** `chaos/kill_delivery_worker.sh [kill|kill-all|pause|all]` (`--list`). Each scenario is one `docker compose run --rm --no-deps simulate`: 60 s at 20 swipes/s on 200 cards, then both invariant checker passes and both delivery waits.
  - `--no-deps` matters, as in the Redis bug bash: without it, compose would start the killed worker again itself (simulate depends on `delivery: service_healthy`).
- **Landing mid-batch, on purpose.** The receiver answers each delivery after 200 ms (`FAKE_CUSTOMER_DELAY_MS`, a new environment default that survives the simulate run's `/reset`), and `/stats` has a new `in_flight` map: requests being answered right now, per worker. Twenty seconds in, the script polls it until a worker has a request in flight, then kills that worker's container straight away.
- **Fault, then back.** The worker stays down for 10 s, then comes back with `docker start` (or `docker unpause`). The script waits for its heartbeat healthcheck.
- **Verdict:** `python -m authz.simulator.chaos verdict` compares the database with the receiver.
  - **Lost:** receiver `unique` must equal the outbox's events, and every delivery must be delivered (none pending, unpublished or dead).
  - **Duplicated effects:** `applied` must equal `unique`.
  - **Order:** `out_of_order` must be 0.
  - **The kill must have cut a batch:** `total > unique`, no event more than once per kill, at most threads × batch size per killed worker. No redelivery at all means the kill missed, and that fails as INCONCLUSIVE, never passes.
  - **pause:** no redelivery at all.
  - **Back in service:** each target delivered again after it came back.
- **Output:** `simulator-runs/chaos/<scenario>/` (gitignored). It has `result.txt`, the receiver's stats at the fault and at the restart, the killed worker's log and the simulate run's own files.

## Runs

| Scenario | Fault | Events | Receiver total / unique / applied | Redelivered | Lost | Duplicated effects | Back healthy after | Result |
|---|---|---|---|---|---|---|---|---|
| kill | `docker kill` one of 2 workers mid-request, 10 s down | 2,013 | 2,031 / 2,013 / 2,013 | 18 (each twice) | 0 | 0 | 2 s | pass |
| kill (rerun) | the same | 2,013 | 2,036 / 2,013 / 2,013 | 23 | 0 | 0 | 1 s | pass |
| kill (rerun, from `chaos/`) | the same | 2,013 | 2,027 / 2,013 / 2,013 | 14 | 0 | 0 | 1 s | pass |
| kill-all | `docker kill` both workers, 10 s down | 2,013 | 2,035 / 2,013 / 2,013 | 22 | 0 | 0 | 1 s, 0 s | pass |
| pause | `docker pause` one worker mid-request, 11 s frozen | 2,002 | 2,002 / 2,002 / 2,002 | 0 | 0 | 0 | 6 s | pass |

How to read it:

- **Redelivery is the at-least-once edge, and it is bounded.** 14-23 events arrived twice: the ones the killed worker had sent (or was sending) in uncommitted batches. The receiver dedupes on `webhook-id`, so each was applied once. Every checker pass held all 7 rules, and no event was applied out of order: head-of-line ordering held across the crash, because a resent event is still the head of its authorization's line.
- **Docker's restart policy doesn't restart a killed container.** The stack uses `restart: unless-stopped`, but `docker kill` counts as a manual stop: 3 s after each kill, the worker was still exited with `RestartCount` 0. In this stack, something has to start it again: the script, an operator, or an orchestrator. A worker that crashes by itself (its process exits) *is* restarted by the policy; that case is not this test.
- **kill-all** loses nothing either: swipes keep committing their events to the outbox while no worker exists, and the backlog drains after the restart.

## Bug 15: a sender that died mid-request didn't count at the receiver

**Symptom.** The first run killed a worker with 3 requests in flight at the receiver and saw 0 redeliveries.

**Cause.** There were two. The script looked up the containers' hostnames with `docker inspect` *after* spotting the request in flight, which gave a 50 ms request time to finish before the kill. And the receiver slept *before* reading the body. Once the sender was gone, uvicorn answered the read with `http.disconnect`, so the event was never counted. The receiver silently hid the crash-after-receipt case: the one that causes redelivery. (The comment in the existing SIGKILL test said such a request "is counted". That test passed anyway, because earlier sends in the same batch were already duplicates.)

**Fix.** The receiver reads the body first, then sleeps: a slow customer that has the event and is still working on it. A unit test drives the app as raw ASGI with a client that vanishes mid-delay, and fails on the old order. The script looks up hostnames before polling and kills straight after the match. The delay is 200 ms, longer than a `docker kill` takes. The simulate run is at 20 swipes/s: the simulator's default 50/s fails its own overload rule on this box (49% answered within 1 s on the first try), as noted in the Redis bug bash.

## Finding (not fixed): a frozen worker holds its batch indefinitely

In the pause run, Postgres showed the frozen worker's **4 transactions still open 13 s in**: one per busy thread, each holding its claimed deliveries' row locks and an endpoint slot. Nothing bounds that. `idle_in_transaction_session_timeout`, `statement_timeout` and `tcp_keepalives_idle` are all 0 (off), and the httpx timeout only applies while the worker runs. The other worker skips the locked rows (`SKIP LOCKED`), and head-of-line ordering holds back every later event of those authorizations too. Nothing is lost: on unpause the worker got its 2xx and committed, with no redelivery. But a worker frozen for good (a hung VM, a stuck page fault, a `SIGSTOP`) would hold them until someone kills it. `WebhookOldestWaiting` (> 60 s for 1 minute) would page.

The obvious fix has a trap. Sends happen *between* statements of one transaction, so an `idle_in_transaction_session_timeout` would have to be longer than the worst-case batch, about 50 slow sends just under the 5 s timeout, roughly 4 minutes. Otherwise it would abort healthy batches and turn them into redeliveries. The options:
- a timeout around 5 minutes on the delivery workers' connections only (bounds a freeze at 5 minutes; costs nothing healthy);
- smaller batches, or a time budget per batch, to bring the bound down;
- TCP keepalives, which only help when the worker's *host* vanishes, not a frozen process.

That is a delivery-semantics decision for the owner, so it isn't changed here.

## Checked and fine

- **A kill during fan-out.** Fan-out is one statement under a transaction-scoped advisory lock. Postgres releases the lock when the connection drops, and the next fan-out takes the same events, since `published_at` was never committed. Covered by the same invariants (no event left unpublished); not aimed at separately.
- **Slots.** Endpoint slots are `pg_try_advisory_xact_lock`s, so a killed worker's slots were free again as soon as Postgres saw its connection close. The surviving worker's deliveries didn't stall: every run drained within the delivery wait.
- **The restarted worker took work again.** Each target delivered more after its restart, checked by the verdict through the receiver's per-worker counts. A restarted container keeps its hostname, so its User-Agent still matches (the verdict counts any PID under it).

## Known limits

- 60 s runs, one seed, one kill each. The verdict allows one redelivery per event per kill, so repeated kills in one run would also be judged correctly, but none were run.
- A `docker kill` closes the worker's TCP connections cleanly (the kernel sends FIN), so Postgres notices at once. A host that loses power or its network doesn't; that is the pause finding again, made worse by keepalives being off.
- The receiver is one process and keeps its dedupe set in memory. A real consumer must record the event id in the same transaction as the event's effect, or its own crash duplicates effects.
