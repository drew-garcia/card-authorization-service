# Load testing with k6: the baseline for POST /authorizations

**Question:** what is the highest swipe rate at which the API meets the decision SLO, **p99 under 100 ms with errors under 0.1%**, and what are the CPU and the database doing at that rate?

**Answer on this box:** **12 swipes/s** passes every time (2 of 2 runs, p99 66–71 ms). **15/s** is the edge: it passed 1 of 3 runs with the default configuration (p99 67, 108 and 113 ms). Errors stay at 0% up to 20/s. Shedding starts at about 30/s, and past 40/s the box is out of CPU. Postgres is never the limit: at most 2 connections are ever active at once.

```bash
scripts/load_test.sh                          # step search: 10 15 20 25 30 40 swipes/s
scripts/load_test.sh --rates "10 12 15"       # your own steps
scripts/load_test.sh --rate 15 --name knee    # one step
STACK_OTLP_ENDPOINT= scripts/load_test.sh --rate 20 --name no-tracing   # any compose variable
RATE=20 docker compose run --rm loadtest      # k6 alone, no reset and no sampling
```

The results go to `loadtest-runs/<name>/results.md` (the table below), `results.csv`, `config.txt` (commit, api settings) and one `step-*` directory per rate with k6's summary and the raw samples. The driver **empties `authz_stack`** before each step.

## How it works

- **k6 runs in a container.** The `loadtest` Compose service (profile `load`) uses the pinned `grafana/k6` image, so there's nothing to install on the host and no sudo needed. It joins the compose network and calls `http://api:8000`. `BASE_URL` overrides that, so the same script can run from another machine.
- **An open model: `ramping-arrival-rate`.** k6 starts `RATE` iterations a second however slow the answers are, the way a card network keeps sending swipes. A closed model (N users, each waiting for its answer) slows down along with the server and hides the overload. That error is called coordinated omission. Each step ramps from 0 to `RATE` over 20 s, then holds `RATE` for 60 s.
- **Only the steady phase is judged.** Each request is tagged `phase:ramp` or `phase:steady`, and the thresholds use the `{phase:steady}` submetrics. The ramp warms the connection pools and caches.
- **Thresholds** (`loadtest/authorizations.js`):
  - `http_req_duration{phase:steady}` p(99) < 100: every request counts, including a shed 503 and a timeout, as in the SLO.
  - `http_req_failed{phase:steady}` rate < 0.1%. Only a 200 is a success. A decline is a 200, because it's a valid answer. A 503, a 409, a 5xx or a timeout is an error.
  - `dropped_iterations` == 0. If k6 couldn't start an iteration on time (it ran out of VUs, or its own CPU was starved), the load wasn't delivered and the step doesn't count as a pass.
  - `authz_unexpected_declines` < 1%: a sizing guard. `velocity_exceeded`, `insufficient_funds` and `card_not_found` are cheaper than an approval, so a mis-sized run could pass by declining. None happened in any run.
- **The request timeout is 1 s**, the network's. k6's default of 60 s would record a lost swipe as merely slow.
- **Unique IDs.** `network_request_id` is `k6-<run id>-<iteration>`. The run id is random, so a repeat run never hits the idempotency path (cheaper) or a 409.
- **Realistic but uncontended traffic.** There are 1,000 cards with $1M each, a random card per swipe, and $1–$80 at six merchants. The velocity limits are raised (the documented recipe, `design-notes/velocity-limits.md`), so every swipe takes the full approval path: the Redis script, the conditional UPDATE, the hold, the outbox event. The limiter still runs every time.
- **Webhooks on.** Setup registers the fake customer as an endpoint, so the delivery workers send every event, as in production. `--no-webhooks` turns that off for comparison.
- **A clean slate per step.** `python -m authz.loadtest.reset`, run in the api container, empties every app table and the velocity windows. It refuses any database not named `*_stack` or `*_test`. Without the reset, each step would run against a bigger database than the step before.
- **Sampling, outside k6.** About every 3 s the driver records:
  - `docker stats` CPU per container (100% = one core);
  - `/proc/stat`, for the whole host;
  - `pg_stat_activity` for `authz_stack`, grouped by client address and state.

  The client addresses are mapped to containers through their Compose labels. Only samples inside the steady window count. k6's setup reports the window's wall-clock times.
- **After the last step,** the invariant checker runs against `authz_stack` with the same raised limits. All 7 rules held after every run below.

## Baseline (default configuration)

4 API workers, a load-shedding cap of 8 per worker (2 reserved), 100% trace sampling, webhooks on, and limits raised. Runs `baseline`, `refine` and `throughput`, on commit `e66c039`, 2026-12-10.

| rate (swipes/s) | p50 | p95 | p99 | errors | SLO pass | API CPU % (mean / peak) | Postgres CPU % | delivery CPU % | k6 CPU % | host CPU % | DB connections peak (total / active) |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 10 | 27.5 ms | 53.8 ms | 69.4 ms | 0.00% | yes | 30 / 73 | 18 / 25 | 36 / 61 | 2 / 3 | 45 / 58 | 25 / 1 |
| 12 | 24.8 ms | 51.7 ms | 70.5 ms | 0.00% | yes | 34 / 72 | 17 / 23 | 34 / 48 | 3 / 4 | 44 / 54 | 26 / 1 |
| 15 | 27.4 ms | 60.7 ms | 107.8 ms | 0.00% | no (p99) | 42 / 81 | 22 / 31 | 43 / 76 | 3 / 5 | 51 / 68 | 27 / 1 |
| 20 | 27.4 ms | 65.3 ms | 134.9 ms | 0.00% | no (p99) | 48 / 93 | 24 / 37 | 54 / 73 | 4 / 6 | 56 / 74 | 30 / 0 |
| 30 | 45.6 ms | 255.4 ms | 532.2 ms | 0.83% (15 shed) | no | 78 / 111 | 38 / 45 | 92 / 112 | 5 / 10 | 78 / 86 | 36 / 2 |
| 40 | 81.3 ms | 444.6 ms | 743.5 ms | 6.83% (159 shed, 5 timeouts) | no | 108 / 145 | 40 / 50 | 98 / 121 | 7 / 10 | 86 / 88 | 41 / 1 |
| 50 | 178.4 ms | 699.7 ms | 1,000 ms | 21.8% (616 shed, 39 timeouts) | no | 132 / 168 | 43 / 52 | 100 / 124 | 8 / 11 | 91 / 93 | 43 / 2 |
| 60 | 207.6 ms | 788.4 ms | 1,000 ms | 37.4% (1,301 shed, 47 timeouts) | no | 138 / 158 | 41 / 53 | 105 / 121 | 10 / 14 | 92 / 94 | 45 / 2 |

Every k6 run delivered its target rate exactly, with 0 dropped iterations. The CPU columns are per service, where 100% is one core of 4. "Host" is the whole box, 0–100%.

### Run-to-run noise near the edge

| rate | runs | p99 per run | passed |
|---|---|---|---|
| 10 | 3 | 69.4, 85.7, 82.8 ms | 3 of 3 |
| 12 | 2 | 70.5, 66.1 ms | 2 of 2 |
| 15 | 3 | 107.8, 113.4, 67.0 ms | 1 of 3 |

A single 60 s step at 15/s has about 900 requests, so its p99 rests on the slowest 9. One scheduling stall (below) is enough to move the result across 100 ms. That is why the baseline is the rate that passes **every** time, not the best single run. `highest_passing_rate` in the report applies the same rule within a run: a pass above a failure doesn't count.

## What limits it

- **Not the database.**
  - Peak connections were 25–45 across all of Postgres, of which the API held at most 27, against its pool of 4 × 10.
  - At most **2 were active** at any sample, even at 60/s with the box saturated.
  - Postgres used under half a core.
  - The load-shedding cap (8 per worker) is below the pool size (10), so the pool can't run dry, and `pool_timeout` (30 s) never comes into play.
- **Not webhook delivery** (see the comparisons below).
- **The latency SLO fails first, from CPU scheduling stalls, long before the box is busy.** At 15–20/s the host is only 51–56% busy, and errors are 0%. Yet the slowest 1% of swipes take over 100 ms while the median stays at 27 ms. Jaeger traces of the 20/s step compare 32 swipes over 100 ms with 60 under 40 ms. The slow ones are slower in every part at once:

  | median per swipe | slow (> 100 ms) | fast (< 40 ms) |
  |---|---|---|
  | before the first span (routing, body parsing, dependencies) | 29.0 ms | 5.1 ms |
  | INSERT | 16.9 ms | 3.6 ms |
  | SELECT | 11.2 ms | 1.2 ms |
  | UPDATE | 7.6 ms | 1.2 ms |
  | Redis EVALSHA | 4.0 ms | 1.0 ms |

  When every step is several times slower, no single query or lock is to blame. The process simply wasn't on a CPU, or was waiting for the GIL. This repeats the bug bash's "Finding (not fixed)" (`design-notes/bugs.md`) under a cleaner load. Each API worker runs its event loop, a threadpool, the span exporter and the JSON logger under one GIL. Postgres, Redis, two delivery workers, Jaeger, Prometheus, Grafana, k6 and another project's containers (about 22% of the host when idle) compete for the same 4 vCPUs.
- **The throughput ceiling is host CPU, at about 30/s.** At 30/s the host is 78% busy and shedding begins. At 40/s and above it sits at 86–94%: the API workers get only 1.1–1.4 cores between them, and shed 503s and timeouts climb. Load shedding behaves as designed. Accepted swipes at 40/s still answer in p99 718 ms, inside the network's 1 s, and the server returns 503 instead of letting every request time out.
- **The fast path is slower than its parts.** A fast swipe's spans add up to about 12 ms, but the swipe takes 27 ms at p50. The rest goes on the commit, response serialisation, the metrics and the log line, outside any span. A py-spy profile of one worker would show where (follow-ups).

## Comparisons (one run each unless noted)

| change | 15/s p99 | 20/s p99 | 25/s p99 | reading |
|---|---|---|---|---|
| default (100% sampling) | 107.8 / 113.4 / 67.0 ms | 134.9 ms (fail) | not run | 15/s is the edge |
| tracing off (`STACK_OTLP_ENDPOINT=`) | 79.8 ms | 97.9 ms | 94.3 ms | **passes up to 25/s** |
| 10% sampling (`TRACING_SAMPLE_RATIO=0.1`) | 73.7 ms | 147.8 ms (fail) | not run | inconclusive |
| no webhooks (`--no-webhooks`) | 132.9 ms (fail) | 85.2 ms | not run | within noise: delivery isn't the cause |
| hot card (10% of swipes on one card), 10/s | not run | not run | not run | p99 83.5 ms at 10/s; no visible lock cost at 1 swipe/s on one card |

- **Tracing is the biggest single lever found.** With exports off, 15, 20 and 25/s all passed. With 100% sampling, 20/s failed and 15/s passed only 1 in 3. That roughly doubles the SLO-compliant rate on this box. It fits the stall explanation: span creation and the exporter thread add CPU and GIL time to every request.
- **10% sampling didn't reproduce the gain** at 20/s in its one run. Only sampled requests skip span export, but every request still pays for the instrumentation hooks. With one run per setting, this is weak evidence either way. Repeat it before changing `TRACING_SAMPLE_RATIO`'s default.
- **Webhooks** made no consistent difference: one failure at 15/s, one pass at 20/s. The delivery workers' CPU (~0.4–0.5 core) isn't what pushes the tail over.
- **Rows locked by a hot card** cost nothing visible at 1 swipe/s on that card. `HOT_CARD_SHARE` is there for a heavier test; the race tests in `tests/concurrency/` already cover correctness under contention.

## Limits of these numbers

- **The load generator shares the box.** k6 itself used 2–14% of a core, which is small. But the whole stack, its observability and an unrelated project's containers all run on 4 vCPUs. These are a lower bound for this service, not its capacity on dedicated hardware. Running k6 from another machine (`BASE_URL=`) and putting the observability stack elsewhere is the next measurement.
- **Swipes only.** Production also sends captures, reversals and advices. The simulator covers that mix and the money paths; this test isolates the decision path the SLO is about.
- **60 s holds, few repeats.** The p99 of ~900 requests is noisy (see above). For decisions that hinge on a few ms, use longer holds (`--hold 300`) and repeat each step 3+ times.
- **Client-side latency.** k6 measures from its side of the compose network, including the event loop's time to accept and parse the request. The Prometheus decision histogram measures inside the handler and will read lower.

## Follow-ups (not done here; decisions for the owner)

`design-notes/optimization-pass.md` picked up the first, second and fourth of these. It ran a py-spy profile and pg_stat_statements, then interleaved A/B runs of trace sampling and of 2, 4 and 6 workers, and found GC pauses in the tail. Its "Why interleaved A/B" section explains why one block of runs per setting, as in the comparisons above, can mislead on this box.

- **Profile one API worker under 15/s with py-spy.** It would show what fills the ~15 ms outside spans, and how much the instrumentation, JSON logging and Pydantic cost.
- **Decide the tracing default.** Repeat runs at 15–25/s with sampling at 100%, 10% and off. If the gain holds, consider head sampling below 100%, or a cheaper exporter setup (larger batches, a separate process via an OpenTelemetry collector sidecar).
- **Measure off-box.** k6 on another machine, Jaeger/Prometheus/Grafana elsewhere, the same script. Terraform (on the roadmap) is a natural place to describe that setup.
- **Try 2 vs 4 vs 6 API workers** at 15/s. With 4 workers on 4 vCPUs plus everything else, fewer workers might cut context switching. `API_WORKERS=2 scripts/load_test.sh ...` runs it.
- **Re-check the load-shedding cap** once the box is quieter. At 30/s it shed 15 swipes (0.8%) while p99 was already 532 ms. The cap is doing its job, but the table in `design-notes/load-shedding.md` was tuned for the simulator's mixed traffic.
