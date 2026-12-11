# Optimization pass: where a swipe's time goes, and what changed it

**Question:** the k6 baseline (`design-notes/load-testing.md`) left 15/s as the edge of the decision SLO (p99 under 100 ms, errors under 0.1%). Where does the time go, and which change moves it?

**Answer:**
- **The tail came from the garbage collector.** Each API worker ran a full (generation 2) collection about once a minute under load. Each one walked ~158,000 objects, mostly startup objects that live as long as the process, and paused the worker for 88–118 ms. Every swipe that worker held waited that long.
- **The fix:** `gc.freeze()` at the end of each worker's startup. It cut those pauses to 10–23 ms. **Adopted** (`GC_FREEZE_AT_STARTUP`, default on). The interleaved k6 A/B leaned its way but was **not conclusive** in 5 pairs (p95 better in 4 of 5, p99 in 3 of 5). Keeping it is a judgment call on the measured mechanism (change 5).
- **No knob was a win:**
  - pool pre-ping off: no measurable effect;
  - 2 or 6 API workers instead of 4: both worse;
  - pool size: never the constraint.
- **Trace sampling at 10% won every paired run.** Its default stays at 100%; that's the owner's call (below).
- **No index was justified.** Every hot-path statement is a primary-key or unique-index probe that takes 0.04–0.27 ms in Postgres.
- **Fewer round trips inside `authorize()` is the remaining lever.** That is the owner's code, so it's a proposal at the end.

## Method

### Tools (new in this branch)

- **pg_stat_statements.**
  - Postgres preloads it (`docker-compose.yml`), and the extension lives in the `postgres` maintenance database. Its view covers every database (the driver filters by `dbid`). In `authz_stack` its float columns would fail the invariant checker's rule 1, which they did on the first run.
  - `scripts/load_test.sh` resets the counters when each step's steady phase starts. It waits for k6's setup to insert the cards first, or the card INSERTs top the list. After the step it saves the top 50 statements to `step-*/pg_stat_statements.csv`: calls, total, mean and max time, rows, and buffers.
- **py-spy flame graphs.**
  - `scripts/load_test.sh --profile` runs the `profile` Compose service during the steady phase. It shares the api container's process list (`pid: "service:api"`, `SYS_PTRACE`) and records every uvicorn worker (`scripts/profile_api.sh`) into `step-*/flame.svg`.
  - It pauses each worker for every sample. Without that (`--nonblocking`), a third of the stacks came back torn.
  - A profiled step is slower (p99 311 ms at 20/s), so profiles are never measured runs.
- **`--repeat N`** runs each rate N times. The report adds one row per rate: passes, p99 per run, the median, and API CPU per swipe.
- **API CPU ms per swipe**: the API's mean CPU (from `docker stats`) divided by the achieved rate. It's much steadier than a p99 over ~1,500 requests.
- **`scripts/ab_load_test.sh`** runs two configurations interleaved, A B A B..., into `loadtest-runs/<name>-a` and `-b` (why below).

### Why interleaved A/B, not blocks of runs

The first comparison ran pre-ping off as a block of 6 runs after the 6-run baseline:

| block (pre-ping) | 20/s passed | 20/s p99 per run | API CPU ms / swipe |
|---|---|---|---|
| on (baseline, first) | 0 of 3 | 110.9, 154.9, 156.2 ms | 25.6 |
| off (next) | 3 of 3 | 68.7, 68.8, 88.2 ms | 20.2 |
| **on again (control, last)** | **3 of 3** | **98.6, 62.4, 79.3 ms** | **22.9** |

It looked like a large win until the control run. With nothing changed, it passed too. The background load on this shared box (another project's containers, the observability stack) had dropped over the hour, and blocks of runs confounded that drift with the change.

So every comparison below is an **interleaved A/B at 25/s**: 120 s holds, a fresh database per step, and 3–5 pairs. A and B run back to back, so drift lands on both arms equally. A change counts only if it wins **in most pairs**, on p50/p95 as well as p99, and on CPU per swipe. A p99 over ~3,000 requests still moves by tens of ms between identical runs.

25/s was chosen because the box got quieter after the baseline, and 20/s passed even unchanged. At 25/s it sits at the edge again, where differences show.

## What the profile and pg_stat_statements showed (20/s, default config)

### Flame graph

![py-spy flame graph of the 4 API workers at 20 swipes/s](../docs/images/flame-api-20rps.svg)

On-CPU samples, all 4 workers and the supervisor, 70 s at 100 Hz (7,000 samples):

| where | share of samples |
|---|---|
| inside `create_authorization` (the request) | 54% |
| … `psycopg` `Connection.wait`: the thread waiting for Postgres's reply (py-spy counts it as active) | 24% |
| … SQLAlchemy (ORM, compile cache lookups, result handling) | ~20% (self time ~36% of all samples, counting the waits under it) |
| … the connection pre-ping (`do_ping`) | 5.2% |
| … the idempotency lookup `_find` | 10.5% |
| … `outbox.append_event` (the INSERT; most of it is the wait) | 14.1% |
| … Redis `EVALSHA` | 3.3% |
| event loops idle (`Runner.run`) | 20% |
| threadpool threads idle (`Condition.wait`) | 7% |
| OpenTelemetry export thread (encode + send) | ~3% |
| logging | 0.5% |
| Pydantic, `request_hash`, prometheus_client | under 0.5% each |

Reading:
- **A swipe is a sequence of database round trips.** Nearly half of a request's samples are spent waiting for Postgres's replies, and most of the rest is SQLAlchemy preparing the next statement.
- Logging, Pydantic and the metrics barely register.
- The C extensions are in use (`psycopg[binary]` is the binary implementation, SQLAlchemy reports its compiled extension, and uvicorn runs on uvloop and httptools), so the pure-Python fallbacks aren't the cost.
- **What the profile could not show:** time inside the garbage collector. CPython runs it in C, inside whatever Python line triggered the allocation, so py-spy spreads it over every frame. Only a direct measurement found it (change 5).

### pg_stat_statements

Over one 120 s step at 20/s (2,400 swipes), the decision path:

| statement | calls | mean | buffers / call |
|---|---|---|---|
| `INSERT INTO holds ... RETURNING created_at, updated_at` | 2,384 | 0.274 ms | 18.0 |
| `INSERT INTO authorizations ... ON CONFLICT DO NOTHING RETURNING id` | 2,384 | 0.153 ms | 8.1 |
| `INSERT INTO outbox_events` | 2,384 | 0.143 ms | 6.6 |
| `UPDATE cards ... WHERE available_cents >= $1 RETURNING` | 2,384 | 0.111 ms | 6.1 |
| `SELECT ... FROM authorizations WHERE network_request_id = $1` (fast path) | 2,384 | 0.041 ms | 2.0 |
| `BEGIN` / `COMMIT` / `ROLLBACK` (all clients) | 11,888 / 6,620 / 5,268 | 0.002 ms | 0 |

Reading:
- **Postgres spends about 0.7 ms per swipe** against a p50 of 22–29 ms. The statements are not slow. The cost is the number of trips and the client work around each one.
- **The pre-ping is invisible here.** SQLAlchemy's psycopg dialect pings with an empty query (`;`), which pg_stat_statements doesn't record. It's still a network round trip per checkout, and a swipe checks out a connection twice. Only the flame graph shows it.
- **The holds INSERT is the costliest statement on the path**, at 18 buffers per call. It has two foreign keys (to `authorizations` and `cards`), whose checks read both parents, plus 3 indexes. The card row is already locked by this transaction's UPDATE, so the key-share lock it takes never waits.
- **The busiest statement overall is the delivery worker's fan-out CTE** (`outbox_events → webhook_deliveries`): 2,839 calls at 0.31 ms. It's the poll, served by the partial index `ix_outbox_events_unpublished`, 0.84 rows per call. It's fine.

### Indexes: none added

- Every statement on the decision path uses a primary key or a unique constraint: `cards_pkey`, `uq_authorizations_network_request_id`, `holds_pkey`, `uq_holds_authorization_id`.
- The worker polls use their partial indexes.
- The one unindexed foreign key, `holds.card_id`, is never filtered on by the app (the only reader is the invariant checker, which aggregates the whole table). An index there would make every approval's INSERT maintain a fourth index for no read.

So no index qualified, and none was added.

## The changes, one at a time

Each row is an interleaved A/B at 25/s, with means over the pairs. "Better in" counts the pairs where B beat A on that metric.

| # | change (A → B) | pairs | p50 | p95 | p99 (median of runs) | API CPU ms / swipe | runs passing SLO | B better in (p50 / p95 / p99 / CPU) | verdict |
|---|---|---|---|---|---|---|---|---|---|
| 1 | DB pool pre-ping on → **off** | 4 | 24.1 → 23.5 ms | 63.0 → 59.1 ms | 133.9 → 107.2 ms | 20.9 → 20.7 | 1/4 → 0/4 | 2/4, 2/4, 2/4, 2/4 | no effect; **kept on** |
| 2 | API workers 4 → **2** | 4 | 24.3 → 25.5 ms | 65.2 → 81.1 ms | 131.6 → 203.5 ms | 20.5 → 21.1 | 0/4 → 0/4 | 1/4, 1/4, 1/4, 2/4 | worse (errors 0.06% → 0.27%); **kept 4** |
| 3 | API workers 4 → **6** | 3 | 23.8 → 24.3 ms | 60.4 → 65.4 ms | 106.9 → 124.8 ms | 20.2 → 22.1 | 0/3 → 1/3 | 1/3, 2/3, 1/3, 0/3 | costlier per swipe; **kept 4** |
| 4 | trace sampling 100% → **10%** | 4 | 23.7 → 21.7 ms | 58.2 → 53.0 ms | 108.4 → 90.1 ms | 20.7 → 19.2 | 2/4 → 3/4 | **4/4, 4/4, 4/4, 4/4** | wins; default **left at 100%** for the owner |
| 5 | GC freeze off → **on** | 5 | 26.0 → 25.5 ms | 72.8 → 71.9 ms | 149.6 → 145.6 ms | 21.3 → 21.5 | 0/5 → 1/5 | 3/5, 4/5, 3/5, 3/5 | leans better but inconclusive end to end; GC pauses measured 88–118 → 10–23 ms; **adopted** (see 5) |

Pool size wasn't an A/B. The API's peak was 11–19 connections across all of its workers in every run, so no worker's pool ever grew past 3–5 of its 10. A smaller or larger pool can't change a run that never waits for a connection (details below).

### 1. Pool pre-ping off: no measurable effect, kept on

- **What:** `DB_POOL_PRE_PING=false` (new setting, default `true`) skips the `;` ping on each checkout: 2 of a swipe's 11 Postgres round trips.
- **Result:** no consistent effect. Each metric was better in 2 of 4 pairs and worse in the other 2. The profile's 5% is mostly wait on a local socket, which costs microseconds when the box isn't starved.
- **The trade-off, pinned by a test** (`tests/integration/test_pool_reconnect.py`, real Postgres, pooled connections killed with `pg_terminate_backend`):
  - with pre-ping on, no request fails;
  - with it off, the first request on a dead connection fails and the rest recover. SQLAlchemy treats the error as a lost database and replaces every older pooled connection, so it's 1 failed swipe per process, not 1 per connection.
- **Kept on.** Paying a round trip that measures as nothing buys never failing a swipe after a Postgres restart or failover. The setting stays for a deployment where a check really costs something (a remote database, a proxy in between).

### 2 and 3. API workers: 4 stays

- **2 workers:** worse in 3 of 4 pairs, with p95 up 16 ms and shed 503s and timeouts at 0.27%. With fewer processes, each holds more requests in flight under one GIL. The total load-shedding cap also halves (2 × 8), so bursts are shed sooner.
- **6 workers:** API CPU per swipe was higher in all 3 pairs (+1.9 ms). The latency was mixed. More processes than cores on a 4-vCPU box shared with Postgres, Redis and the delivery workers means more context switching for no extra CPU. It also costs more Postgres connections (6 × (10 + 2) possible).
- 4 is right for this box. On a dedicated host, re-run with `API_WORKERS` around the core count.

### 4. Trace sampling at 10%: a consistent win, default unchanged

- **Result:** better in every pair on every metric: p50 −2.0 ms, p95 −5.2 ms, p99 −18 ms, and CPU −1.5 ms per swipe (−7%). 3 of 4 runs passed against 2 of 4.
- **Why:** a sampled-out request still runs the instrumentation hooks, but records no spans, encodes nothing, and the export thread has 90% less to send. That settles the open question in `load-testing.md` ("10% sampling didn't reproduce the gain"): its single block run was noise.
- **Not changed.** At 10%, 9 of 10 swipes can't be found by `authz.request_id` in Jaeger, and that matters for debugging a disputed swipe. Options for the owner, in order of how much they keep:
  1. Keep 100% and accept the ~1.5 ms per swipe.
  2. Tail sampling in an OpenTelemetry Collector: keep every slow or failed swipe and 10% of the rest. It needs a collector service in Compose.
  3. `TRACING_SAMPLE_RATIO=0.1`: one line, with the cost above.

### 5. GC freeze at startup: adopted

**Evidence first.** A throwaway probe (a `sitecustomize.py` with `gc.callbacks` timing every collection, mounted into the api by a Compose override; not committed) at 25/s, default config. Generation 2 collections in each worker:

| worker | tracked objects | under load (time into the steady phase: pause) |
|---|---|---|
| 1 | 158,061 | 38.9 s: **96.8 ms** |
| 2 | 162,164 | 14.3 s: **118.5 ms** |
| 3 | 161,015 | 19.0 s: **90.2 ms** |
| 4 | 159,794 | 24 s before the steady phase: **88.6 ms** |

Each worker also ran two at startup, before any traffic. Generation 0 and 1 collections were all under 15 ms.

The arithmetic:
- A full collection walks every tracked object. Almost all of a worker's ~160,000 are modules, classes, functions, SQLAlchemy mappers and Pydantic schemas, and they live as long as the process.
- At 25/s, about once a minute each worker stopped for ~100 ms with its swipes inside.
- 1% of a 3,000-request run is 30 requests, so a handful of these pauses across 4 workers is enough to make the p99.

**The change** (`src/authz/main.py`, `freeze_startup_objects`):
- At the end of each worker's lifespan startup, `gc.collect()` then `gc.freeze()`.
- The freeze moves every object alive at that moment into the permanent generation, which no later collection walks.
- The collect first frees startup garbage instead of freezing it: frozen objects are never freed, and a test pins that.
- Everything created afterwards (the engine and its pool, caches, requests) is collected as before.
- `GC_FREEZE_AT_STARTUP=false` turns it off, for comparison only.

**Mechanism, the same probe with the freeze on:**
- ~140,400 objects frozen per worker, leaving 14,000–21,000 tracked.
- Full collections under load paused for **10.3–23.1 ms** instead of 88–118 ms.
- Startup collections were unchanged (they happen before the freeze, and before traffic).

**Effect, interleaved A/B (5 pairs at 25/s):** in favour, but not conclusive.

| metric | off → on (mean of 5) | on better in |
|---|---|---|
| p50 | 26.0 → 25.5 ms | 3 of 5 |
| p95 | 72.8 → 71.9 ms | 4 of 5 (−3.3, −8.2, −3.0, −25.6, +35.6 ms) |
| p99 | median 149.6 → 145.6 ms; per run 150, 242, 300, 137, 109 → 224, 116, 237, 75, 146 | 3 of 5 |
| API CPU per swipe | 21.3 → 21.5 ms | 3 of 5 |
| runs passing | 0 of 5 → 1 of 5 | |

The box was noisier during this experiment than during changes 1–4: both arms' p99 sat near 150 ms, against 107–134 ms for the same default config earlier. With ~100 ms swings in p99 between identical runs, removing 4 pauses a minute isn't separable in 5 pairs. Other stalls (CPU scheduling on a box at 55–60%, hypervisor steal) still make most of the tail.

**Why it's adopted anyway.**
- The mechanism is measured directly: per worker per minute, the worst stop-the-world pause went from ~100 ms to ~15 ms, and nothing else changes.
- It has no correctness or observability cost, and one variable turns it off.
- This is the one place where this pass bends its own rule ("inside the noise band → revert"), and it's called out for the owner's review.
- The clean end-to-end test is the off-box measurement in `load-testing.md`'s follow-ups, where the scheduling noise is gone and a 100 ms pause would be most of the remaining tail.

**Edge cases:**
- **Memory.** Frozen objects are ones that would never be freed anyway. The only risk is garbage reachable at freeze time, which the `gc.collect()` handles.
- **Tests never freeze the pytest process.** The suite's `TestClient` isn't used as a context manager, so the lifespan doesn't run. The unit tests that call the freeze undo it afterwards.
- **Not applied to the delivery or hold-expiry workers.** Their pauses don't sit on the decision path. The same two lines would help their webhook latency if that SLO ever tightens.
- **Python version.** `gc.freeze` has existed since 3.7. Python 3.14's incremental collector would shrink these pauses on its own. Re-measure on upgrade.

## Final configuration

| setting | before | after |
|---|---|---|
| `GC_FREEZE_AT_STARTUP` | (didn't exist) | **true** |
| `DB_POOL_PRE_PING` | (always on) | true (now a setting) |
| `API_WORKERS` | 4 | 4 |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | 10 / 0 | 10 / 0 (now passed to the api by Compose) |
| `TRACING_SAMPLE_RATIO` | 1.0 | 1.0 (10% measured better; owner's call) |

There's no "highest passing rate, before vs after" row, on purpose. The baseline ran in a quieter hour than the last experiment. A 15/s, 20/s or 25/s verdict from either end of tonight would mostly measure the box (see "Why interleaved A/B"). The paired table above is the comparison that holds.

### Pool size: why there was no run

- The API's peak connection count across all of its workers was 11–19 in every run of this pass, against 4 × 10 available. So no worker's pool grew past 3–5. QueuePool opens connections only on demand, and the shedding cap (8 in flight per worker) keeps it under 10 anyway.
- Shrinking the pool to the cap would change nothing in these runs.
- Shrinking it below the cap is already handled by design: `test_pool_pressure.py` and `test_load_shedding_flood.py` run a pool of 2 under a cap of 8, and requests wait for a connection safely (bug 1). So a "pool ≥ cap" validator was considered and dropped, because it would forbid a configuration those tests rely on.
- Growing the pool would only add idle connections (Postgres `max_connections` is 200 for the whole stack).
- Revisit when off-box runs reach rates where the API holds more than ~8 connections per worker.

## Proposal for the owner: fewer round trips inside `authorize()`

`authorize()` is the correctness core (CLAUDE.md), so none of this was changed. Today an approval makes **11 Postgres round trips** and 1 Redis call:

| # | trip | from |
|---|---|---|
| 1 | pre-ping `;` (kept, see change 1) | pool checkout |
| 2 | `BEGIN` | psycopg sends it before the first statement |
| 3 | `SELECT ... WHERE network_request_id` (fast path for repeats) | `_find` |
| 4 | `ROLLBACK` (ends the read before the Redis call; bug 1) | `session.rollback()` |
| – | Redis `EVALSHA` (velocity) | `limiter.reserve` |
| 5 | pre-ping `;` | second checkout |
| 6 | `BEGIN` | |
| 7 | `UPDATE cards ... WHERE available_cents >= $1 RETURNING` | `_decide` |
| 8 | `INSERT INTO authorizations ... ON CONFLICT DO NOTHING RETURNING id` | `_record` |
| 9 | `INSERT INTO holds ... RETURNING created_at, updated_at` (ORM flush) | `session.add` + commit |
| 10 | `INSERT INTO outbox_events` | `outbox.append_event` |
| 11 | `COMMIT` | |

The profile puts about half of a swipe's handler time in waiting for those replies. Three changes, from largest to smallest:

1. **One statement for the decision record, hold and event (trips 8–10 → 1).**
   - A data-modifying CTE: `WITH a AS (INSERT INTO authorizations ... ON CONFLICT DO NOTHING RETURNING id), h AS (INSERT INTO holds ... SELECT ... FROM a), o AS (INSERT INTO outbox_events ... SELECT ... FROM a) SELECT id FROM a`.
   - Every value is already known in Python (the ids come from `uuid4()`, and the payload is built before the INSERT).
   - When the authorization conflicts, `a` is empty, so neither the hold nor the event is written, and the repeat path is unchanged.
   - The decline variant just leaves out `h`.
   - Saves 2 trips and two ORM flush passes (the holds INSERT goes through the unit of work today, 7% of samples).
2. **Run the fast-path lookup outside a transaction (trips 2 and 4 → 0).**
   - With the `_find` SELECT on an autocommit connection (`execution_options(isolation_level="AUTOCOMMIT")`, for example a short `engine.connect()` of its own), there's no BEGIN to send and no ROLLBACK to end it.
   - The read is a single statement, so READ COMMITTED gives it exactly the snapshot it has today.
   - Saves 2 trips.
3. **Keep the connection across the Redis call?** No. That's the bug 1 trade-off (a pooled connection held idle while Redis answers). It would save a checkout (trip 5) but brings the starvation back under a slow Redis. Listed only to rule it out.

Together, 1 and 2 take an approval from 11 trips to 7.

**Tests that would guard them**, mostly existing:
- `tests/concurrency/` repeat and race tests: one hold and one event per network id under concurrent repeats.
- `tests/integration/test_repeat_fast_path.py`.
- The invariant checker's rule 2, which checks the same `now()` for a change and its writes, so a CTE that split the transaction would fail.
- New: a concurrency test that races an original against its repeat while the original is between its UPDATE and the CTE, and asserts exactly one hold and one outbox event.
- New: a test that the autocommit lookup leaves no transaction open (`pg_stat_activity` shows no `idle in transaction` for the request's connection).

## Limits

- **One shared 4-vCPU box** runs k6, the whole stack and its observability, plus another project's containers. The interleaving cancels slow drift but not a stall inside one run: one pre-ping run at 15/s hit 35 timeouts during a host-wide burst with hypervisor steal.
- **3–5 pairs per change.** Enough to call a consistent 4-of-4 or 5-of-5 a win, and a 2-of-4 noise. Not enough to price a 1 ms effect.
- **25/s, swipes only, 1,000 uncontended cards.** Captures, reversals and advices (the simulator's mix) and hot cards were not re-measured.
- **The GC probe** ran in the measured process. Its per-collection cost is two `perf_counter()` calls, but it isn't free, so the A/B ran without it.
