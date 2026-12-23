# Velocity limits in Redis

**Rules:** at most **5 approved authorizations per card in any 10 minutes**, and at most **$500 (50,000 cents) approved per card in any 24 hours**. A swipe over either limit is declined with `velocity_exceeded`. Both windows slide: "per day" means the last 24 hours, not a calendar day. The numbers are settings (`VELOCITY_*` in `src/authz/settings.py`).

**Where:** `src/authz/services/velocity.py` (the Lua scripts and `VelocityLimiter`), called from `authorize()` in `src/authz/services/authorizations.py`.

## How it works

The three per-card keys share a Redis Cluster hash tag so Lua can access them together.

| Key | Type | Holds |
|---|---|---|
| `velocity:{<card_id>}:times` | sorted set | member `network_request_id`, score = when it was admitted (ms, Redis clock) |
| `velocity:{<card_id>}:amounts` | hash | `network_request_id` → `amount_cents` |
| `velocity:{<card_id>}:ready` | string | the card revision used to load its active window |

1. Replay a committed ID immediately. For a new swipe, lock the card row and
   check the ID again after waiting. A concurrent request with another body
   gets a 409. A reservation left behind in Redis must match the amount too.
2. When the revision differs or data is missing, read active approvals from
   Postgres. Include all approved authorizations and add approved overrides
   from the advice table. A match already has an approval, so it counts once.
   Merge this history at its original times
   and check the incoming swipe in one Lua call. New approvals persist the
   Redis timestamp in `velocity_at`. Legacy and unchecked approvals use
   `created_at`, the transaction time shared by the event and the hold.
   The background worker can add flagged approvals individually. Only the
   API marks a window complete.
3. Reserve only if both limits allow the swipe. Over a limit, record
   `velocity_exceeded` without debiting the card. Otherwise perform the
   guarded debit, record the decision, hold and event, and commit.
4. Release a new reservation on a decline or confirmed failure. If the commit
   outcome is uncertain, follow the recovery procedure below.

Stand-in debits and ordinary approvals without a Redis reservation increment
`cards.velocity_revision` in the debit transaction. A rollback leaves the
revision unchanged. A delayed cleanup can release a slot only in the revision
that issued it, so it cannot erase an override that was counted later.

The lock protects the interval between reservation and commit. If Redis is
flushed during that interval, the next request waits for the decision before
reconstructing the window. This holds a database connection during the Redis
call. A cold window requires an extra round trip and a query proportional to
the card's active approvals. Measure hot-card contention and pool waits before
reusing the historical throughput numbers below.

**Why one Lua script:** Redis runs a script start to finish with nothing else in between. So the count, the sum and the add are one atomic step across all 4 API processes. Without it, two swipes could both read "4 so far" and both get added. That's the same read-check-write race that hard rule 3 bans in Postgres.

**Why Redis `TIME`:** the script reads the clock inside Redis, so 4 processes (or 40 machines) share one clock. A drifting API host can't widen or narrow the window.

## Decision 1: declined attempts don't count

Only approvals use up the limits:
- A `velocity_exceeded` decline never takes a slot.
- An `insufficient_funds` or `card_not_found` decline gives its slot back.

**Why:** the rule says "authorizations", and the spending limit is about money that actually left. If declines counted, a customer short of funds who tried their card 5 times would also be locked out for 10 minutes after topping up.

**What it costs:** it does nothing against card testing, where a fraudster makes many small attempts that mostly decline. That needs its own attempt-rate limit, which would be a separate sorted set (see follow-ups).

## Decision 2: Redis down → fail open

If Redis errors, or doesn't answer within `REDIS_TIMEOUT_SECONDS` (50 ms since [redis-failure-policy.md](redis-failure-policy.md), which also adds a circuit breaker and flags these approvals for review), the swipe is decided on the balance alone. Each skipped check logs a `WARNING` (`velocity check skipped: redis unavailable`) with the `request_id`, card and network ID.

- **The client gives up fast.** redis-py's default is 3 retries with backoff, which during an outage would add seconds to every swipe. `make_client()` turns retries off.
- **The money is still safe.** Velocity is a fraud control. The balance check in Postgres still stops over-spending.
- **The trade-off:** during an outage the limits aren't enforced. Once Prometheus is in, the warning should become a counter with an alert.

## What happens if Postgres fails after Redis counted the swipe

A pre-commit failure releases the new slot. Once COMMIT starts, a lost
acknowledgment leaves the outcome unknown. The API opens a fresh transaction
and locks the same card. That waits for any pending commit and excludes a
concurrent retry while it checks the stored decision. A committed approval
keeps the reservation. A confirmed rollback releases it before unlocking.
If Postgres remains unreachable or the process dies, the reservation can
cause an early decline until its original expiry.

## Other edge cases

- **Order of checks.** The card is locked before the Redis call. Velocity takes precedence over insufficient funds.
- **One swipe over $500** is always `velocity_exceeded`.
- **Reversals and expiries don't give the window back.** The approval happened, and the spending limit counts approvals. This matches common issuer practice. If it should change, captures and reversals would need to know the authorization's `network_request_id`, which they do through the hold.
- **Redis restart.** The append-only file (`--appendonly yes`, fsync every second) keeps the windows; at worst the last second is lost. Redis also forgets loaded scripts on restart. `register_script` sends `EVALSHA` and falls back to `EVAL` (tested).
- **Memory.** Every key expires 24 h after the card's last approval. `--maxmemory-policy noeviction`: if memory fills up, writes fail and swipes fail open (logged). An eviction policy would silently reset limits instead.
- **Webhooks.** `decline_reason` gains a value, `velocity_exceeded`. That's additive, so `schema_version` stays 1. A consumer that switches on the reason needs a default branch.
- **`REDIS_URL` is required by every process,** including the workers that don't use it. The invariant checker's rule 7 refuses a default on any `*_url` setting, since URLs can carry passwords. `VELOCITY_ENABLED=false` turns the limits off.

## Tests

| Test | What it proves |
|---|---|
| `tests/integration/test_velocity_limiter.py` | the script against real Redis: count limit, $500 to the cent, both windows sliding (and forgetting amounts), a retry counted once, release, TTLs, dead Redis → `Unavailable` in under 1 s, reloading after `SCRIPT FLUSH` |
| `tests/integration/test_api_velocity.py` | through the API: the decline is recorded with its event, no hold and no debit; a repeat gets the same answer after the window; balance and unknown-card declines take no slot; a Postgres failure releases the slot; fail open; disabled |
| `tests/concurrency/test_velocity_race.py` | a 4-worker server with the real limits, each test **20 runs in a row**: 20 simultaneous $10 swipes → exactly 5 approvals (the done condition); 20 × $150 → exactly 3 approvals; 20 copies of one swipe → one slot; one ID with two bodies → one slot; balance declines under load give their slots back |

The other concurrency tests run with limits they can't reach (`server_env_unreachable_limits`), so their balance races assert what they always did, while every swipe still goes through Redis.

## Load: no regression at the box's limit

`docker compose run --rm --build simulate` (50 swipes/s, 10 s). It was run alternately on `main` and on this branch, with one stack up at a time on the same 4-vCPU VM (load average about 7 from other work):

| Run | main: swipes answered in 1 s | branch: swipes answered in 1 s | branch decisions |
|---|---|---|---|
| 1 | 37%, overloaded (exit 1) | 36%, overloaded (exit 1) | 234 approved, 84 velocity_exceeded |
| 2 | pass | pass | 301 approved, 107 velocity_exceeded |
| 3 | pass | pass | 290 approved, 103 velocity_exceeded |

- Both fail the same way at the same rate. That's the overload `bugs.md` describes ("at 50/s the first attempts alone are more than the box can serve in time"); this change didn't cause it.
- The branch sent about 10% fewer requests: a velocity decline takes no row lock and needs no capture.
- The invariant checker passed every run on both.
- A native run (`scripts/simulate_and_check.sh --reset --seconds 10`) passed: 390 approved, 143 `velocity_exceeded`, 4 `insufficient_funds`, all 7 rules hold, no fail-open warnings.

## Sizing a simulation

The limits cap how many approvals a run can get:

    approvals ≤ cards × velocity_max_authorizations × (run length / velocity_window_seconds)

The simulator picks a card uniformly for each swipe (plus bursts on hot cards), so a card gets about `rate × seconds / cards` swipes. At the bug bash's sizing (`SIM_RATE=25`, `SIM_CARDS=500`, 10 minutes), that's 30 swipes per card against a limit of 5. The first run after velocity limits landed got 2,493 approvals (the cap is 500 × 5 = 2,500) and 12,435 `velocity_exceeded`: 83% of swipes. Captures, reversals, partial captures and the ledger saw a sixth of the traffic the bug bash relied on, and `insufficient_funds` came up 23 times. All 7 rules held, but the run proved much less than it seemed to.

Two ways to get a run that exercises money:

- **Raise the limits for the run (the 10-minute recipe).** Compose passes the `VELOCITY_*` variables through from the shell or `.env`, defaulting to `settings.py`'s values. Put them on the `run` command itself:

  ```bash
  VELOCITY_MAX_AUTHORIZATIONS=1000 VELOCITY_DAILY_LIMIT_CENTS=100000000 \
    SIM_SECONDS=600 SIM_RATE=25 SIM_CARDS=500 docker compose run --rm --build simulate
  ```

  `simulate` depends on the api, so `docker compose run` recreates the api with whatever limits that command sees before the simulator starts. That cuts both ways: raising them in a separate `docker compose up` and then running `simulate` without them silently puts the defaults back (found the hard way: the first try of this recipe was still 83% `velocity_exceeded`). The next plain `docker compose run --rm simulate` restores the defaults. The limiter still runs (Lua script, slot release, breaker); it just never says no. The short default runs (CI, `docker compose run --rm simulate`) keep the real limits, so `velocity_exceeded` stays covered. If the summary still shows the velocity warning, the limits didn't reach the api: `docker compose exec api env | grep VELOCITY`.
- **Add cards.** Keep the limits and use about `120 × rate` cards (5 approvals per card per 10 minutes): 3,000 at 25/s. The daily $500 cap holds too, since the average swipe is about $50.

**Longer runs need both limits at once** (`design-notes/results-100k.md`, "Method"). Size the cards for funding over the whole run (about rate × seconds / 30) *and* for one 10-minute window (rate × 600 × 3 / `VELOCITY_MAX_AUTHORIZATIONS`), and take the larger. A 10-minute pilot sized by funding alone came out 63% `velocity_exceeded` even with the limit raised to 10. `scripts/long_run.sh` sizes this way by default.

The simulator's summary now warns when more than half the decisions are `velocity_exceeded` (`VELOCITY_WARNING_SHARE` in `simulator/checks.py`). It's a warning, not a failure, because a run that tests the limits on purpose is valid.

## Follow-ups (not in this PR)

- **Attempt-rate limit** against card testing (decision 1).
- **Metric and alert** for fail-open checks (decision 2).
- **Invariant checker rule** replaying the windows from `authorizations.created_at`. Redis's clock and Postgres's `now()` differ by milliseconds, so it would need a tolerance, or it would flag false violations at the window edges.
