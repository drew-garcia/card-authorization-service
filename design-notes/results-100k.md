# Results: 100,000+ simulated swipes in one run

**Question:** does the service stay correct over one long, continuous run of more than 100,000 swipes with the whole stack in Docker? That means every invariant, every repeat answered identically, every race with one winner, and every webhook delivered once.

**Answer on this box:** **yes.** One run of **102,000 swipes** at 20/s for 85 minutes (193,344 requests) found **no violation anywhere**:

- both invariant checker passes held all 7 rules and the velocity policy;
- 0 repeats got a different answer, and 1,632 of 1,632 capture/reversal races had exactly one winner;
- 3,600 of 3,600 card balances matched the simulator's books;
- 181,481 of 181,481 webhooks were delivered once, with no dead, bad-signature or out-of-order delivery.

Latency is the part that doesn't pass. Decisions took p50 37 ms but p99 451 ms, so only 80.8% met the 100 ms SLO. That is this shared 4-vCPU box running the stack and the simulator together (see Pilots).

Getting there took three fixes: the checker would have timed out at this size, long runs left most cards unchecked, and the sizing recipe was wrong (Findings).

```bash
docker compose up -d --wait
scripts/long_run.sh --name r100k --rate 20 --seconds 5100 --delivery-timeout 900
# -> simulator-runs/long/r100k/results.md (and the raw run beside it)
```

## Method

- **Target:** the whole Docker Compose stack:
  - API with `uvicorn --workers 4`, load shedding on, 100% trace sampling to Jaeger
  - 2 delivery workers, the hold expiry worker and the fake customer
  - Postgres 17, Redis 7.4 and Prometheus
- **One run, one database.** `scripts/long_run.sh` wraps `docker compose run --rm --build simulate`, which:
  - empties `authz_stack`;
  - simulates (swipes at a fixed rate with 5% duplicates, bursts on hot cards, a 1 s client timeout with same-ID retries, captures, partial captures, reversals and capture/reversal races);
  - then runs the invariant checker, waits for every webhook, expires every pending hold, runs the checker again and waits for webhooks again.

  Around that run the wrapper records the box and commit, `docker stats` and Postgres connections every 5 s, `pg_stat_database` counters and the API's own metrics from Prometheus. `simulator-report` then turns the folder into `results.md`.
- **20 swipes/s for 5,100 s:** 102,000 swipes planned, so a dip in the achieved rate still lands over 100,000. 20/s is the rate the pilots below sustained with no client timeouts and every card checked.
- **3,600 cards.** Two limits set the count, and the larger one wins (the pilots found the second the hard way):
  - **Funding:** a card starts with $200–$2,000 and nets about $35 of spend per approval, so it runs dry after about 30 approvals. 102,000 / 30 = 3,400 cards.
  - **Velocity:** at most N approvals per card per rolling 10 minutes. An average card should see a third of N per window, so that only hot cards with bursts trip the limit: 20 × 600 × 3 / N cards.
- **Velocity limits raised, not removed:** `VELOCITY_MAX_AUTHORIZATIONS=10` (default 5) and a $1,000,000 daily cap.
  - **Why raise them:** at the defaults, the $500-per-day cap alone allows about 10 approvals per card for the whole run, so most swipes would stop at `velocity_exceeded` (`design-notes/velocity-limits.md`, "Sizing a simulation").
  - **Why not remove them:** at 10, the limiter still declines some burst swipes, so `velocity_exceeded` and the checker's velocity policy stay exercised. Short CI runs keep the real limits.
- **The box:** one 4-vCPU, 8 GB Linux VM, running the stack and the simulator together, plus idle containers from other projects. Every rate here is for this box, not the service's ceiling.

## Pilots (10 minutes each, before the long run)

| Pilot | Rate | Cards | Approved | `insufficient_funds` | `velocity_exceeded` | Swipe attempts answered | Swipe p99 (client) | Unanswered, resent | Cards checked | Checker | Webhooks |
|---|---|---|---|---|---|---|---|---|---|---|---|
| pilot-r12 | 12/s | 240 | 33.1% | 3.8% | **63.1%** | 100.00% | 185.5 ms | 0 | 240 of 240 | pass / pass | every event once |
| pilot-r20 | 20/s | 400 | 33.2% | 2.5% | **64.3%** | 99.90% | 307.3 ms | 0 | 400 of 400 | pass / pass | every event once |
| pilot-r20-c3400 | 20/s | 3,400 | 91.5% | 0.8% | 7.7% | 99.80% | 449.6 ms | 34, all answered | 3,400 of 3,400 | pass / pass | every event once |

How to read it:

- **The first two pilots were sized by funding alone** (rate × seconds / 30 cards), which put about 30 swipes per card into one 10-minute velocity window. So two thirds of the swipes were velocity declines. That made the load lighter than the long run's (few approvals means few captures and reversals). With the long run's card count, `velocity_exceeded` fell to 7.7%. `long_run.sh` now sizes by both limits.
- **The decision SLO is missed at both rates with the simulator's full traffic.** The API's own metrics showed 96.4% of decisions under 100 ms at 12/s and 94.7% at 20/s, against a 99% target. The k6 baseline passes at 12/s (`design-notes/load-testing.md`), but there each request is a lone swipe, with nothing else running. Here the simulator sends about 2.6 requests per swipe (duplicates, retries, captures, reversals) and runs on the same 4 vCPUs as the stack. Going slower wouldn't have bought a pass, only hours, so the long run uses 20/s and reports latency as measured.

## Findings before the run (fixed in this branch)

### 1. The checker would have timed out at about 100k swipes (three quadratic queries)

Before the long run, I profiled the checker with `pg_stat_statements` on the 12k-swipe pilot database. Three statements did a lookup per row on a column with no usable index:

| Query | Lookup per row | Time at 12k swipes |
|---|---|---|
| a hold's status matches its captures and reversals | `COUNT(*)` on `captures.hold_id` and `reversals.hold_id` per hold | 7.1 s |
| card balances (`invariants.card_balance_problems`) | `SUM` on `holds.card_id` and `ledger_entries.card_id` per card | 2.8 s |
| an event describes a change that exists | `EXISTS` on `id::text` per event (the cast defeats the primary key) | 0.8 s |

Their time grows as rows squared, so 8.5× the rows would mean about 70× the time. The first two would pass the checker's 60 s statement timeout, and the run would have failed at the checker. Bug 5 in `bugs.md` was the same pattern.

- **The fix:** aggregate each table once (`GROUP BY`), then `LEFT JOIN`. The outbox check joins on the same text equality, which Postgres hashes; a malformed payload id still reports as missing instead of raising on a `::uuid` cast.
- **No index added:** the API never looks these columns up, and an index would cost every write.
- **The effect:** the whole checker went from 15.7 s to 4.2 s on the pilot database, with the worst statement at 0.3 s.
- **Tests:** the existing tests that break each check on purpose still pass, plus a new orphan-event test for each event type, including a malformed id.

### 2. Long runs skipped most cards' balance checks (now resent, as a network would)

The simulator checks each card's final balance against its own books. A card with any request that never got an answer is skipped, because the server may or may not have applied that request.

- **The failure:** in a 60 s smoke run at 20/s, 37 requests went unanswered (shed three times, or timed out). 36 of 400 cards were skipped. The bug bash's 10-minute runs checked as few as 16 of 700. One such request per card is enough, so over 100,000 swipes almost every card would be skipped.
- **The fix:** after the drain, the simulator sends every still-unanswered request again, with the same network ID and the same body, until it gets an answer (up to 3 sends, each admitted past shedding, with a 10 s timeout). That is what a real network does. Idempotency makes it safe: if the server applied the first copy, it returns that original answer; if it never saw one, it decides now. Either way the answer settles the card's books.
  - A swipe approved this way gets no settlement; its hold stays pending for the expiry pass.
  - A capture/reversal race whose two sides both turn out accepted is still reported as a violation.
- **The effect:** the same smoke run checked 400 of 400 cards after resending 28 requests (all answered), and the 3,400-card pilot checked every card.
- **Tests:**
  - `tests/unit/test_simulator_reconcile.py` uses an in-memory fake server that applies a request and then loses its answer. It covers swipes, captures, a correct race, a double-settling race, a server that never answers, reconcile off and stand-in.
  - The end-to-end timeout test now requires every card to be checked.
- `--no-reconcile` turns it off. Stand-in runs never resend: their advices settle unanswered swipes.

### 3. Fixed deadlines and sizes that only fit 10-minute runs

- **The final balance reads had one fixed 20 s deadline.** At about 300 reads a second, that's too short for thousands of cards. It now scales: 20 s, or 1 s per 50 cards past 1,000 (`--final-check-seconds`). Reconcile shares the same deadline.
- **Both webhook waits had a fixed 120 s.** The expiry pass after a long run emits thousands of `authorization.expired` events at once. `simulate_and_check.sh --delivery-timeout` (compose: `SIM_DELIVERY_TIMEOUT`) now sets it.
- **The simulator's printed summary went to stdout only, and every compose run overwrote `simulator-runs/compose/`.** The script now saves `simulate.out`, `expired.txt` and `timings.txt`, and `SIM_RUN_NAME` gives a run its own folder. The default is unchanged, so the chaos scripts still read `compose/`.
- **The README's long-run recipe didn't raise the velocity limits**, so it got the 83% `velocity_exceeded` of bug 7. It also used the 10-minute card rule. Both are fixed.

## The run

Generated by `simulator-report` from `simulator-runs/long/r100k/` (gitignored) and pasted unchanged. Run `fa059a0c`, commit `e5c867b`, 2026-12-13.

### Overview

|  |  |
|---|---|
| Run id, seed | `fa059a0c`, 20261204 |
| Started | 2026-12-13T20:25:15.486559+00:00 |
| Swipes | **102,000** at 20.0/s (target 20.0/s, 1 h 25 min 00 s of swipes) |
| Requests | 193,344 in 1 h 25 min 49 s (swipes, duplicates, retries, captures, reversals, setup, balance reads) |
| Cards | 3,600, balances $200.00–$2,000.00 |
| Swipe attempts answered (2xx or 4xx within the 1.0 s timeout; not shed) | 98.00% |
| Requests unanswered at the end of the run, resent with the same ID | 334, of which 334 answered |
| Swipes never answered, even resent | 0 |
| Card balances checked by the simulator | 3,600 of 3,600 (0 skipped: a request went unanswered) |

### Decisions

| decision | swipes | share |
|---|---|---|
| `approved` | 79,481 | 77.9% |
| `insufficient_funds` | 14,727 | 14.4% |
| `velocity_exceeded` | 7,792 | 7.6% |
| **decided** | **102,000** | 100.0% of swipes |

### Money paths

|  | count | amount |
|---|---|---|
| Approved (holds placed) | 79,481 | $3,742,824.90 |
| Captures accepted (partial) | 52,229 (17,161 partial) | $2,061,781.66 |
| Reversals accepted | 16,592 | $769,446.42 released |
| Capture/reversal races (sent at the same moment) | 1,632: one winner 1,632, two winners **0**, none 0 |  |
| Holds expired after the run | 10,660 |  |

### Idempotency and retries

|  | count |
|---|---|
| Duplicates sent (same network ID, same body) | 8,437 requests for 8,303 IDs; 8,285 answered 2xx |
| Network IDs whose 2xx answers differed | **0** |
| Identical repeats refused as a different body (409) | **0** |
| Retries (timeout, dropped connection or 5xx, same ID) | 2,249 attempts for 1,485 IDs; 1,485 of those IDs answered in the end |
| Client timeouts | 245 |
| Shed by load shedding (503, retried) | 5,163 |
| Server errors (5xx other than 503) | **0** |
| Connection errors | ReadError ×9 |

### Latency, as the network saw it

Client side (simulator), answered requests only (2xx and 4xx), including the time a request waited for a connection.

| kind | attempts | answered | p50 | p95 | p99 | p99.9 | max |
|---|---|---|---|---|---|---|---|
| swipe | 103,800 | 101,673 | 47.3 ms | 290.6 ms | 556.9 ms | 865.3 ms | 1,016.6 ms |
| duplicate_swipe | 5,046 | 4,910 | 40.5 ms | 271.6 ms | 497.2 ms | 918.4 ms | 1,001.6 ms |
| capture | 53,283 | 53,032 | 53.3 ms | 278.4 ms | 571.9 ms | 891.9 ms | 1,065.1 ms |
| duplicate_capture | 2,625 | 2,610 | 44.2 ms | 246.6 ms | 510.7 ms | 816.4 ms | 951.1 ms |
| reversal | 17,485 | 17,402 | 48.7 ms | 268.4 ms | 561.6 ms | 878.2 ms | 995.7 ms |
| duplicate_reversal | 766 | 765 | 40.0 ms | 202.3 ms | 439.6 ms | 686.3 ms | 709.3 ms |
| card | 5,573 | 3,600 | 43.2 ms | 194.0 ms | 296.1 ms | 368.2 ms | 391.7 ms |
| balance | 4,297 | 3,600 | 55.9 ms | 150.7 ms | 221.8 ms | 303.7 ms | 337.9 ms |
| health | 1 | 1 | 122.7 ms | 122.7 ms | 122.7 ms | 122.7 ms | 122.7 ms |
| resend | 468 | 334 | 272.1 ms | 584.8 ms | 723.5 ms | 960.7 ms | 1,025.5 ms |

### Over time (10-minute windows)

By when each answer arrived, from the simulator's start. A slowdown as the tables grow would show here.

| window | swipe attempts | answered in time | approved | insufficient funds | swipe p50 | swipe p99 | timeouts | shed |
|---|---|---|---|---|---|---|---|---|
| 0–10 min | 11,839 | 96.17% | 91.4% | 0.9% | 65.3 ms | 689.2 ms | 45 | 2,487 |
| 10–20 min | 12,475 | 95.56% | 86.2% | 2.7% | 63.2 ms | 623.4 ms | 58 | 585 |
| 20–30 min | 12,184 | 98.37% | 85.3% | 5.8% | 52.0 ms | 666.1 ms | 13 | 200 |
| 30–40 min | 12,501 | 95.06% | 82.3% | 9.5% | 54.9 ms | 662.8 ms | 96 | 685 |
| 40–50 min | 12,053 | 99.50% | 77.7% | 14.7% | 42.8 ms | 477.5 ms | 7 | 66 |
| 50–60 min | 12,036 | 99.70% | 74.7% | 18.0% | 40.2 ms | 356.6 ms | 0 | 41 |
| 60–70 min | 12,141 | 98.58% | 69.7% | 24.0% | 44.9 ms | 461.6 ms | 26 | 189 |
| 70–80 min | 12,029 | 99.76% | 65.6% | 28.9% | 39.0 ms | 347.7 ms | 0 | 32 |
| 80–90 min | 6,542 | 99.92% | 62.5% | 32.3% | 39.0 ms | 313.8 ms | 0 | 878 |

### Webhooks

| checked | events | delivered | pending | dead | applied by receiver | redelivered (deduplicated) | bad signatures | out of order | result |
|---|---|---|---|---|---|---|---|---|---|
| after the run | 170,821 | 170,821 | 0 | 0 | 170,821 | 0 | 0 | 0 | PASS |
| after expiry | 181,481 | 181,481 | 0 | 0 | 181,481 | 0 | 0 | 0 | PASS |

### Invariant checker

Pass 1 right after the run; pass 2 after every pending hold was expired.

| rule | title | after the run | after expiry |
|---|---|---|---|
| 1 | Money is integer cents (BIGINT, never float) | PASS (4 checks) | PASS (4 checks) |
| 2 | Each change commits in one transaction with its outbox event | PASS (8 checks) | PASS (8 checks) |
| 3 | Balances change only by row lock or conditional UPDATE | PASS (3 checks) | PASS (3 checks) |
| 4 | Network IDs are idempotency keys | PASS (10 checks) | PASS (10 checks) |
| 5 | Every ledger transaction sums to zero | PASS (3 checks) | PASS (3 checks) |
| 6 | Applied migrations are never edited | PASS (4 checks) | PASS (4 checks) |
| 7 | No secrets in code | PASS (5 checks) | PASS (5 checks) |
| policy 101 | Velocity limits hold unless an approval is flagged velocity_unchecked (Redis fail-open policy) | PASS (3 checks) | PASS (3 checks) |

### Server side (Prometheus, over the run)

|  | value |
|---|---|
| decisions recorded (increase over the run) | 107,190 |
| decision latency p50 (server, histogram estimate) | 36.8 ms |
| decision latency p95 (server, histogram estimate) | 228.7 ms |
| decision latency p99 (server, histogram estimate) | 451.4 ms |
| decision SLO: decided under 100 ms, shed counted as misses (target 99%) | 80.755% |
| swipes shed (503) | 4,914 |
| webhook SLO: delivered within 60 s (target 99.9%) | 100.000% |
| webhook attempts delivered 2xx | 181,600 |
| circuit breaker openings | 0 |
| velocity checks admitted | 96,548 |
| velocity checks exceeded | 7,989 |
| window | 5367s ending 1797198829 (epoch s), scrape every 5 s |

### Postgres

|  | value |
|---|---|
| deadlocks during the run | 0 |
| rolled-back transactions during the run | 267319 |
| committed transactions during the run | 1076733 |
| database size at the end | 309 MB |
| rows in reversals at the end | 16,592 |
| rows in captures at the end | 52,229 |
| rows in holds at the end | 79,481 |
| rows in ledger entries at the end | 104,458 |
| rows in webhook deliveries at the end | 181,481 |
| rows in authorizations at the end | 102,000 |
| rows in outbox events at the end | 181,481 |

### Steps

| step | wall clock |
|---|---|
| setup | 0 min 09 s |
| simulate | 1 h 25 min 52 s |
| check-1 | 0 min 45 s |
| deliveries-1 | 0 min 03 s |
| expire | 0 min 40 s |
| check-2 | 1 min 10 s |
| deliveries-2 | 0 min 03 s |

CPU and memory by container, sampled during the simulation:

```
container         mean CPU  peak CPU  peak memory
api-1                  83%      189%       456 MiB
postgres-1             37%      228%       533 MiB
delivery-1             36%       77%        98 MiB
delivery-2             36%       76%        97 MiB
receiver-1             19%       89%       154 MiB
simulate-run-24d6028e0eeb       15%      101%      1036 MiB
redis-1                 4%       11%        20 MiB
jaeger-1                3%      100%      1518 MiB
toxiproxy-1             3%        9%        16 MiB
grafana-1               3%       15%       381 MiB
hold-expiry-1           3%       33%        89 MiB
prometheus-1            2%        9%        78 MiB
alertmanager-1          1%        6%        25 MiB
(100% CPU is one core; samples every few seconds during the run)
```

### Configuration

```
date: 2026-12-13T21:53:56Z
commit: e5c867b
host: 4 vCPU, 7 GB RAM, Linux 6.8.0-147-generic
docker: 29.9.3
postgres: 17.12 (Debian 17.12-1.pgdg13+1)
redis: 7.4.12
python (api): Python 3.12.16
run: rate 20/s, seconds 5100, cards 3600, delivery timeout 900s, extra ''
api env (as the run left it):
  DB_IDLE_IN_TRANSACTION_TIMEOUT_MS=10000
  DB_LOCK_TIMEOUT_MS=2000
  DB_MAX_OVERFLOW=0
  DB_POOL_PRE_PING=true
  DB_POOL_SIZE=10
  DB_STATEMENT_TIMEOUT_MS=5000
  GC_FREEZE_AT_STARTUP=true
  LOAD_SHEDDING_ENABLED=true
  LOAD_SHED_RESERVED_SLOTS=2
  VELOCITY_DAILY_LIMIT_CENTS=100000000
  VELOCITY_DAILY_WINDOW_SECONDS=86400
  VELOCITY_ENABLED=true
  VELOCITY_MAX_AUTHORIZATIONS=10
  VELOCITY_WINDOW_SECONDS=600
```

### How to read it

- **Every independent check agrees.**
  - **From outside:** the simulator compared every repeat's answer and every race's outcome, then each of the 3,600 card balances with its own books.
  - **From inside:** the checker read the database in one snapshot, twice. Pass 2 came after 10,660 pending holds were expired.
  - **At the customer:** the fake customer counted each webhook.

  None of the three found anything.
- **All 3,600 cards were balance-checked** because of the resend step (finding 2). 334 requests had no answer when the run ended; resent with the same ID, all 334 got one. Without resending, every card with one of them would have been skipped.
- **The 503s and timeouts are load, not errors.** 5,163 sheds and 245 client timeouts were all retried with the same network ID, and each of those 1,485 IDs got an answer in the end. There were 0 server errors. The 9 `ReadError`s are dropped connections (see "Open questions").
- **No slowdown as the tables grew** (to 102,000 authorizations, 181,481 events and 309 MB). Latency and shedding are worst in the first 30–40 minutes and improve after. That is the load falling: as cards run dry, `insufficient_funds` climbs from 1% to 32%, and a decline needs no capture or reversal. The first 10 minutes also carry the setup and the cold caches.
- **The decision SLO is missed: 80.8% under 100 ms against 99%.** The p50 is 37 ms, but p99 is 451 ms on the server's own histogram. The pilots predicted this. The box runs the stack and a simulator sending 1.9 requests per swipe on 4 vCPUs. The API averaged 0.8 cores and peaked at 1.9, and Postgres peaked at 2.3 cores. The webhook SLO held at 100%.
- **No deadlocks**, and Postgres stayed under 0.6 GB of memory. The simulate container peaked at about 1 GB while the checker parsed the 132 MB log (it loads the whole log; fine at this size, a streaming read is the next step if runs grow 5×).

### Open questions

- **9 `ReadError`s in 193,344 requests:** the connection closed before an answer. Each was retried and answered, and the server logged no error. A guess, not checked: uvicorn closing an idle keep-alive connection (5 s) just as the client reuses it. That is a known HTTP/1.1 race.
- **267,319 rolled-back transactions against 1,076,733 commits** (`pg_stat_database`). There were no deadlocks and no server errors, so these are probably sessions that only read and then close (SQLAlchemy ends a transaction it didn't commit with `ROLLBACK`): repeat lookups, balance reads, the delivery workers' polls. I haven't traced which code paths they come from.


## Limits of this result

- **One box, one run.** It shows correctness under sustained load and retries, not the service's capacity. Capacity is in `design-notes/load-testing.md`.
- **Velocity limits were raised** (10 per 10 minutes, $1,000,000 per day). The real limits are covered by the CI runs, the concurrency tests and the checker's velocity policy (rule 101), which held here at the raised limits.
- **No faults were injected.** Process kills, Postgres restarts, Redis outages and Postgres latency are failure tests 1–4 (`design-notes/bugs.md`). This run's 503s and timeouts come only from load.
- **Client-side latency includes the simulator's own scheduling** on the same 4 vCPUs. The server-side histogram (Prometheus) is the cleaner decision-latency number. Neither is the k6 baseline, which isolates one request type.
