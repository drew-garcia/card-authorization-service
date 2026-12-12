# Load shedding: a cap on requests in flight, and a quick 503 past it

**What:** each API process runs at most `MAX_IN_FLIGHT_REQUESTS` requests at once (default **8**). Past that cap a request gets **`503` with `Retry-After: 1`** within about a millisecond. It does not wait in a queue past the network's 1 s timeout.

**Where:**
- `src/authz/api/load_shedding.py` (`LoadShedMiddleware`), registered in `src/authz/main.py` inside `RequestIdMiddleware`
- the settings `LOAD_SHEDDING_ENABLED`, `MAX_IN_FLIGHT_REQUESTS` and `LOAD_SHED_RESERVED_SLOTS` in `src/authz/settings.py`, passed through `docker-compose.yml`
- the simulator's summary (`shed`, `shed_latency_ms`) and its retry on a 503 during setup (`Sender.send_until_admitted`)

```bash
# A flood, with and without shedding (empties authz_stack):
SIM_SECONDS=120 SIM_RATE=50 SIM_CARDS=1000 docker compose run --rm --build simulate
LOAD_SHEDDING_ENABLED=false docker compose up -d --wait   # then the same run
```

## Why

Bug bash run r050 (`bugs.md`): at 50 swipes/s the server decided 26,653 of 30,001 swipes, but almost none within 1 s. Every worker accepted every request, so they all shared the CPU, the 40 threadpool threads and the 10 pooled connections, and all of them slowed down together. The network gave up on each one at 1 s and retried, which tripled the load.

A request that will be answered after the network has given up is wasted work. It also slows down the requests that could still have made it in time. A process that is full should say so at once:

- the network can then retry, or stand in, while it still has time;
- the requests it does accept stay fast.

## How it decides

The middleware decides when a request arrives, before the body is read and before any route, dependency or database session runs. **A shed request has had no effect at all.** So it is safe to send it again, even a request that isn't idempotent, such as `POST /cards`. The 503 goes out through `RequestIdMiddleware`, so it carries `X-Request-ID` and is logged as `request completed` with status 503.

The counter is a plain `int` with no lock. Every ASGI call runs on the process's single event-loop thread, and the code doesn't `await` between checking the counter and increasing it, so no other request can run in between. The counter goes back down in a `finally`, after the route has finished. That covers the case where the app raises an exception, and also the case where the client has gone away: until the route returns, its work is still holding a thread and a connection.

**Three tiers:**

| tier | paths | limit |
|---|---|---|
| exempt | `/healthz`, `/readyz` | never shed, never counted |
| critical | `POST /advices`, `POST /captures`, `POST /reversals` | the full cap |
| sheddable | everything else, new swipes included | cap - `LOAD_SHED_RESERVED_SLOTS` (default 8 - 2 = 6) |

- **Probes are exempt.** A shed `/readyz` would get the container marked unhealthy, then restarted or pulled from the load balancer, exactly when it is busiest. That would make the overload worse. Probes aren't counted either, so a probe stuck on a dead database can't take a slot.
- **Critical requests get a reserve.** Advices, captures and reversals settle money the network has already moved or approved. A flood of new swipes shouldn't be able to crowd them out completely.

**The cap is per process.** With `--workers 4` the whole API accepts up to 4 × 8 = 32 requests at once.

## Why not uvicorn's `--limit-concurrency`

uvicorn's flag already answers 503 past a limit, but it doesn't fit here:

- **It counts open connections, idle keep-alive ones included.** The simulator keeps hundreds of connections open (`ShardedClient`), as a real network's connection pool would. uvicorn would shed while the server sat idle.
- **It can't exempt the probes or reserve slots** for advices and captures.
- **Its 503 has no `X-Request-ID`** and isn't logged as a request.

## Choosing the cap

By Little's law, the time a request spends in the server is about the number of requests in flight times the time each one needs. The cap therefore sets the worst-case wait. Too high, and accepted swipes queue up to the timeout anyway. Too low, and the server sheds swipes at loads it could have served.

On the bug bash box (4 vCPUs, shared by the simulator, Postgres, 4 API workers and the other containers), each in-flight slot cost about 35-40 ms under load, not the 20 ms of CPU a request costs when the box is quiet. Each row below is one 120 s run, with `SIM_CARDS` = 20 × rate and 4 API workers:

| rate | cap / reserved | swipe attempts answered (not 5xx) | accepted swipe p50 / p99 (simulator) | timeouts | swipe 503s | 503 p50 (server) | approved | cards checked | exit |
|---|---|---|---|---|---|---|---|---|---|
| 50/s | off | 2% | 62 / 922 ms (of the 2% answered) | 18,520 | 0 | – | 314 | 0 of 1,000 | 1 (overloaded) |
| 50/s | 24 / 4 | 1% | 146 / 1,000 ms | 18,360 | 228 | 0.2 ms | 182 | 0 of 1,000 | 1 |
| 50/s | 12 / 2 | 37% | 463 / 973 ms | 530 | 6,896 | 0.2 ms | 3,424 | 206 of 1,000 | 1 |
| 50/s | **8 / 2** | 35% | 303 / 830 ms | 93 | 7,825 | 0.2 ms | 3,382 | 201 of 1,000 | 1 |
| 50/s | 4 / 1 | 39% | 94 / 381 ms | 0 | 7,158 | 0.2 ms | 3,585 | 246 of 1,000 | 1 |
| 25/s | off | 100% | 38 / 405 ms | 0 | 0 | – | 2,109 | 500 of 500 | 0 |
| 25/s | 12 / 2 | 100% | 30 / 261 ms | 0 | 0 | – | 2,109 | 497 of 500 | 0 |
| 25/s | **8 / 2** | 96.5% | 40 / 465 ms | 0 | 108 (all approved on retry) | 0.2 ms | 2,106 | 496 of 500 | 0 |

How to read it:

- **Shedding turns a collapse into a capacity limit.** With shedding off, or with too high a cap, at 50/s almost every swipe timed out and the network's retries kept the load high. With a cap of 8, timeouts fell from 18,520 to 93, and approvals rose from 314 to 3,382. Accepted swipes were answered in 303 ms (p50) and 830 ms (p99). The rest got a 503 that cost the server 0.2 ms.
- **The 50/s runs still fail, as they should.** This box can't serve 50 swipes/s plus their captures, so most swipes get a 503. The simulator counts a 503 as unanswered (see below), and the run is flagged as overloaded.
- **24 was the first guess and too high for this box.** The server shed 4,633 requests itself, but only 239 503s reached the simulator in time. Accepted requests spent 800 ms inside the server (24 × about 33 ms), and most requests reached the middleware after the network had already given up.
- **8 is the default: the smallest cap that barely sheds at 25/s.** A cap of 4 is faster in a flood, but sheds more at moderate load. 12 sheds nothing at 25/s, but lets accepted swipes reach the timeout at 50/s.
- **False shedding has a cost.** At 25/s with a cap of 8, 108 swipes were shed during short bursts, and all of them were approved on retry. In stand-in mode, though, a 503 makes the network stand in at once. That is an approval up to $50 that we don't check, and it can overspend. So when the hardware changes, retune:
  - if accepted p99 nears the network's timeout under load, lower the cap;
  - if loads you can serve shed swipes, raise it.

### The CI runs (hot cards, row locks)

The two compose runs in CI use few cards, so captures and advices often wait on the same card's row lock. A request waiting on a lock holds a slot just as a CPU-bound one does. So the critical tier fills up and gets shed too: its reserve keeps swipes out of the last slots, but it can't make lock waits shorter. Both runs pass with shedding on or off, and every rule holds:

| run (defaults: 10 s) | shedding | swipes answered | captures: 200 / 503 / timeout | advices: 200 / 503 | cards checked |
|---|---|---|---|---|---|
| `simulate` (50/s, 100 cards) | off | 504 of 507 | 92 / 0 / 435 | – | 14 of 100 |
| `simulate` | on (8 / 2) | 459 of 690 attempts | 153 / 224 / 49 | – | 25 of 100 |
| `simulate-stand-in` (20/s, 50 cards, +1.5 s) | off | stand-in for all 206 | 78 / 0 / 48 | 206 / 0 (p99 1.9 s) | 50 of 50 |
| `simulate-stand-in` | on (8 / 2) | stand-in for all 206 | 58 / 82 / 0 | 206 / 85, every advice settled on retry | 38 of 50 |

In `simulate`, shedding traded some swipe answers for captures that no longer time out, so more cards could be checked. In `simulate-stand-in`, every advice was still recorded: the network sends an advice up to 10 times, and a 503 is a fast, safe reason to try again. But 12 cards ended uncertain, because their last capture attempt was shed. Overspends were unchanged (36 vs 37 advices).

### Where the rest of the time goes

The flood test (`tests/concurrency/test_load_shedding_flood.py`) sends 300 swipes at once to one worker:

| | server: accepted p50 / p99 | client: accepted p50 |
|---|---|---|
| shedding off | 3.7-4.2 s / 4.1-4.7 s | 4.7-5.1 s |
| on (cap 4) | 60-110 ms / 350-450 ms | 0.9-1.3 s |

With shedding on, the client still waits about 1 s, for its 503s too. The server answers a 503 in 0.1 ms. The gap comes before the middleware runs: one event loop has to accept and parse 300 requests arriving at once, and log one JSON line for each.

A burst of 300 requests to a path that doesn't exist (`/nope`, a 404 with no route work) shows the same 0.8 s p50 on this box. Load shedding can't remove that cost. It is the work of reading a request at all, and it is why a cap on requests in flight helps less when the CPU itself is the bottleneck, as `bugs.md` predicted. More processes, more CPU, or cheaper logging per request would help there.

## What the simulator does with a 503

- **A 503 isn't an answer.** `swipe_answer_rate` and `advice_answer_rate` count only answers below 500. Otherwise a run that sheds 90% of its swipes in a millisecond would look healthy.
- **Shed attempts are reported on their own.** The summary has `shed` and `shed_latency_ms`, and `latency_ms` covers definite answers only.
- **Swipes:** a 503 is retried like any 5xx (or, with stand-in on, the network stands in), unchanged.
- **Setup and final checks** (`POST /cards`, `GET /cards/{id}`, `GET /openapi.json`) go through `Sender.send_until_admitted`. A 503 is sent again, with capped backoff, up to 25 times. A timeout or a 500 is still final, because it may have created the card. Before this change, the first shed `POST /cards` ended the run in setup.

## Under a slow database

Failure test 4 (`chaos/pg_latency.sh`, `bugs.md`, "Failure test 4") adds 300 ms to every Postgres round trip, so each request holds its slot about 3.3 s. The cap fills, sheds in a few milliseconds, never sheds a probe, and the critical tier's reserve gets every advice recorded in the end, though most advice *attempts* are shed and resent. The swipes that do hold slots are ones the network has already given up on: see the deadline proposal there.

## Tests

- `tests/unit/test_load_shedding.py`: the tiers, a quick 503 past the soft cap, the reserve, probes when full, slots freed on an exception or a disconnect, disabled, and non-HTTP scopes. A per-test timeout turns a broken middleware into a failure instead of a hang. Each mutation tried (an off-by-one in the limit, no decrement, no reserve) fails them.
- `tests/integration/test_api_load_shedding.py`: on the real app, a shed swipe is a 503 with `X-Request-ID`, one `request completed` log line and no rows written. The same swipe is approved once there is room.
- `tests/concurrency/test_load_shedding_flood.py`: 300 concurrent swipes against one worker with a cap of 4.
  - Every swipe gets a 200 or a 503, with no timeouts and no 500s.
  - The server's slowest 503 is under 50 ms, and accepted p99 is under 1 s.
  - The connections still work after 503s whose bodies the server never read.
  - Every shed network ID, sent again, is approved exactly once, and the card ends exactly empty.
- The live servers in `tests/concurrency/conftest.py` run with shedding **off** by default. The race tests send hundreds of requests at once on purpose; shedding would turn some into 503s and lower the concurrency they exist to test.

## Follow-ups (not done here)

- **A short bounded wait instead of an instant 503.** For example, wait up to 100 ms for a slot. That would absorb the bursts that cause false shedding at moderate load, and still answer well inside 1 s. The task asked for an immediate 503, so it isn't built.
- **`pool_timeout` is still 30 s.** That is far past the network's 1 s. With the cap below the pool size it rarely matters, but a lower value (or one tied to a deadline) would bound the worst case.
- **A deadline from the caller.** A header saying how long the network will wait would let the server drop work whose deadline has already passed.
- **Metrics.** `shed_count` is on the middleware instance. Once Prometheus is in, it becomes a counter per tier, with an in-flight gauge.
- **Adaptive limits** (for example, adjusting the cap from observed latency, as Netflix's concurrency-limits does) instead of a fixed cap per hardware.
