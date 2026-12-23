# Redis failure policy: 50 ms timeouts, a circuit breaker, fail open and flag

**What:** every Redis call gives up after **50 ms**. After **5 failures in 10 seconds** a circuit breaker stops calling Redis for **5 seconds**, then lets one call through to test it. While Redis can't answer, swipes are **decided on the balance alone (fail open)**, and every approval made that way is **flagged for review** (`authorizations.review_reason = 'velocity_unchecked'`).

**Where:** `src/authz/services/circuit_breaker.py`, `src/authz/services/velocity.py` (`make_client`, `VelocityLimiter`), `authorize()` in `src/authz/services/authorizations.py`, migration `4f2e7b079bff`. Settings: `REDIS_TIMEOUT_SECONDS`, `VELOCITY_BREAKER_*` in `src/authz/settings.py`.

This builds on decision 2 of [velocity-limits.md](velocity-limits.md), which already failed open with a 100 ms timeout.

## Decision: fail open, and flag for review

The choice was fail open (skip the check, flag the approval) or fail closed (decline every swipe while Redis is down).

**Fail open, because:**

- **Velocity limits are a fraud control, not a money control.** The balance check is a conditional `UPDATE` in Postgres (hard rule 3), and it doesn't depend on Redis. With Redis down, no card can spend money it doesn't have. What's lost is the limit on *how often* and *how much per day*.
- **Failing closed makes our outage everyone's outage.** Redis being down would decline every swipe for every cardholder: people stuck at checkouts, merchants losing sales, and cardholders who reach for another card. That's a certain, large, visible cost to stop a possible, bounded fraud cost.
- **The fraud window is bounded.** The breaker retries every 5 seconds, so the limits come back within about 5 seconds of Redis. During the outage, a card can still only spend its balance.
- **Card networks expect it.** Issuers commonly "stand in" with simpler rules when a risk system is unavailable, rather than decline everything.

**What makes it safe to fail open: the flag.** Logging alone isn't enough: logs roll over and can't be joined with the money. So each approval decided without the velocity check is recorded with `review_reason = 'velocity_unchecked'`:

- In the row: `SELECT * FROM authorizations WHERE review_reason IS NOT NULL ORDER BY created_at` is the review queue. A partial index (`ix_authorizations_review_created_at`) holds only flagged rows, so the queue stays cheap however many authorizations there are.
- In the `authorization.approved` event: a new field, `review_reason`, so a fraud system subscribed to webhooks can act on it. Additive with a default, so `schema_version` stays 1 (the same reasoning as adding `velocity_exceeded`).
- **Only approvals are flagged.** A decline during the outage moved no money, so there's nothing to review.
- **Not in the API response.** The network doesn't need it, and the response is a contract with them.
- **A repeat** is answered from the stored row (hard rule 4), so it keeps the original's flag, even after Redis comes back.

**When fail closed would be right:** a control that protects money directly (if Redis held balances), or a card program whose risk team prefers declining over unchecked approvals (high-risk merchants, a card already under a fraud alert). That would be a per-card or per-program setting. It's not needed today.

## The 50 ms timeout

- A healthy Redis answers the script in about a millisecond, even on this busy VM. 50 ms is far above normal and well under what a network allows for a whole authorization (often 1–2 seconds end to end).
- `make_client()` sets both `socket_connect_timeout` (the TCP connect) and `socket_timeout` (each read and write) to 50 ms, and turns off redis-py's retries. One script call is one round trip, so that's the whole call.
- **Exceptions to "50 ms per call":**
  - After a Redis restart, the first `EVALSHA` gets `NOSCRIPT` and is sent again as `EVAL`: two round trips, so up to 100 ms, once per process.
  - Resolving the host name isn't covered by either timeout. In Docker, a stopped container's name fails in about 3 ms (measured), but a slow DNS server could stall the first connection. In production, point `REDIS_URL` at an IP or use a local resolver cache.
- **A timeout after Redis ran the script:** the script may have taken a slot, but we treat the call as failed. We don't own the slot, so we never release it. The card's window over-counts by one swipe (it may decline sooner) for up to 10 minutes. That's the safe side. If the script said "over the limit" but the answer was lost, we approve anyway, and the approval is flagged.

## The circuit breaker

Without it, every swipe during an outage pays the timeout: a paused Redis costs every swipe 50 ms, and with the API's thread pool that's 50 ms of a thread held per swipe. With it, the outage costs each swipe nothing after the first few.

```
CLOSED --(5 failures within 10 s)--> OPEN --(5 s pass)--> HALF_OPEN --(probe succeeds)--> CLOSED
                                       ^                       |
                                       +----(probe fails)------+
```

- **Closed:** every call goes to Redis. Failure times go into a deque; those older than 10 s are dropped. 5 in the window opens the breaker. A success in between doesn't reset the count, so a Redis that fails every other call still trips it.
- **Open:** `reserve()` returns `Unavailable("circuit_open")` without touching the network, and `release()` is skipped (the slot stays taken, the safe side).
- **Half-open:** exactly one call is let through as a probe; everyone else keeps skipping. If the probe's caller never reports back, another may probe after 5 s, so the breaker can't get stuck.
- **What counts as a failure:** any `RedisError`: connection refused, timeout, and also `ResponseError` (for example OOM under `noeviction`). An "over the limit" answer is Redis working, not a failure.
- **One breaker per process.** The 4 API workers each have their own, so up to 20 calls fail before all are open, and each worker probes on its own. Sharing state would need... Redis. Not worth it for a few extra 50 ms timeouts.
- **Logs:** the breaker logs `circuit opened` (WARNING) and `circuit closed` (INFO) on transitions only. Each skipped check still logs one `velocity check skipped: redis unavailable` WARNING with `reason` (`error`, `timeout` or `circuit_open`), so every flagged approval can be traced by its `request_id`.
- **A fake clock in tests.** The breaker takes a `clock` argument (default `time.monotonic`, which never jumps when the wall clock is adjusted). The unit tests move time without sleeping.

## Verified with Redis stopped

The whole stack in Docker (`docker compose up -d --wait`), 10-second simulator runs at 20 swipes/s with `docker compose run --rm --no-deps simulate` (`--no-deps`, or compose starts Redis again):

| Redis | Decisions | Flagged | Skipped checks (API logs) | Simulator, checker |
|---|---|---|---|---|
| up | 150 approved, 51 `velocity_exceeded` | 0 | 0 | pass, all 7 rules hold |
| stopped (`docker compose stop redis`) | 186 approved, 15 `insufficient_funds` | all 186 approvals, no declines | errors, then `circuit_open` | pass, all 7 rules hold, all 100 card balances checked |
| paused (`docker compose pause redis`: connects, never replies) | 186 approved, 15 `insufficient_funds` | all 186 approvals | 23 `timeout`, 183 `circuit_open` | pass, all 7 rules hold |

- With Redis stopped, more swipes are approved (no velocity limit) but never beyond a card's balance, which the simulator checks card by card.
- After `docker compose unpause redis`, the next swipes logged `circuit closed` within one reset period, and the skip warnings stopped.
- At the default 50 swipes/s, both runs time out client requests (overloaded), with Redis up as well as down. That's the box's limit described in `bugs.md`, not this change.
- `scripts/simulate_and_check.sh --reset` used to crash when Redis was down, because it empties the velocity windows first. It now prints a notice and goes on (each run makes new cards, so old windows could never match them).

## Tests

| Test | What it proves |
|---|---|
| `tests/unit/test_circuit_breaker.py` | the state machine on a fake clock: 4 failures stay closed, 5 in 10 s open, spread-out failures don't, the window edge, successes don't reset, the reset time, one probe, probe success and failure, a probe that never reports back, late failures, transition logs, 32 threads in half-open get one probe |
| `tests/integration/test_velocity_limiter.py` | a server that accepts and never replies times out in 40–250 ms; refused is an `error`, not a `timeout`; 5 timeouts open the breaker and the next 45 calls make no connection; probe closes it when Redis is back; a failed probe keeps it open; `Exceeded` never trips it; OOM counts as a failure |
| `tests/integration/test_api_velocity.py` | Redis down: approvals flagged in the row and the event, the decline not; a flagged swipe replays the same answer after Redis is back; a hung Redis costs exactly 5 connections for 20 swipes; healthy approvals aren't flagged |

## Follow-ups

Done since, in the failure bug bash (`bugs.md`, "Failure bug bash", bugs 10–14):

- **Metrics and alerts.** `authz_velocity_checks_total{result, reason}` counts every check (admitted, exceeded, skipped, and why). `VelocityChecksSkipped` pages when more than 5% are skipped for 5 minutes (runbook in `slos.md`). The dashboard has a stat for the skipped share. The breaker's state was already on it.
- **Reconcile after an outage.** The hold expiry worker adds approvals flagged `velocity_unchecked` to their cards' windows every 5 s, at the time they were approved (`services/velocity_backfill.py`). So once Redis is back, a card's outage approvals count against its limits, rather than the card getting a fresh 5 on top. That makes "the fraud window is bounded" above true: before this, the outage reset every card's allowance.
- **The invariant checker checks this policy.** Only approvals are flagged, the event carries the same flag as the row, and the unflagged approvals stay within both limits. A lost slot, or an approval that skipped the check without its flag, fails the run.
- **Restart time.** Redis replays its append-only file on start and answers `LOADING` until it's done. The stack now compacts the file at 8 MB, not 64 MB, so that takes well under a second instead of up to 4.

Failure test 3 (`chaos/stop_redis.sh`, `bugs.md`, "Failure test 3") checks the whole policy end to end with Redis stopped, killed or flapping mid-run, including how long the limits take to come back and that clients see no errors or extra timeouts. The `flush` scenario now requires zero excess approvals. An empty window is [rebuilt on the next swipe](velocity-limits.md) while the API holds the card lock.

Still open:

- **A review endpoint or report** reading the queue (`GET /authorizations?review_reason=...`), and a way to mark a flagged authorization as reviewed.
- **Readiness:** `/readyz` doesn't check Redis, on purpose: failing open means the API is still useful without it. A Redis outage pages through `VelocityChecksSkipped`, and doesn't take the API out of the load balancer.
- **The first few seconds after recovery.** A swipe on a still-populated window after Redis returns, but before the next backfill pass (up to 5 s), doesn't see the outage's approvals yet. Only a short gap, and both swipes are in the windows afterwards.
