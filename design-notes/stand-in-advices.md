# Stand-in processing: fallback approvals and advices

**What:** when we don't answer a swipe within the network's 1 second, the network **stands in**: it approves anything up to **$50** by itself (and declines the rest), then tells us with **`POST /advices`**. We record every advice, **even one that takes the card below zero**. We **flag it for review**, and we are **idempotent on `advice_id`** (hard rule 4).

**Where:**
- `src/authz/services/advices.py` (owner-core, needs review) and `src/authz/api/advices.py`
- the `advices` table, migration `ea3621f7afc9`
- the simulator's `_stand_in` / `_advise` in `simulator/src/simulator/run.py`
- Toxiproxy in `docker-compose.yml` (`toxiproxy`, `simulate-stand-in`)
- the checker in `src/authz/checker/db.py` and `runlog.py`, with its own report section in `report.py`

```bash
docker compose run --rm --build simulate-stand-in     # 1.5 s of latency on swipes, stand-in on, check
SIM_TOXIC_STREAM=upstream docker compose run --rm simulate-stand-in   # delay requests instead of answers
```

## Why the network's decision wins

The merchant has already been told "approved" (or "declined"). Refusing the advice can't undo that; it would only mean our books disagree with what happened. So:

- **An approved advice debits the card in full, even past zero.** The DB CHECK `available_cents >= 0` is gone (migration `ea3621f7afc9`).
  - Every *ordinary* debit is still the conditional `UPDATE ... WHERE available_cents >= :amount`.
  - The only unguarded debit in the code is `advices._debit`. The checker's static scan allows exactly that one function (`UNGUARDED_DEBITS_ALLOWED` in `checker/repo.py`), and it must still be relative to the column.
- **The overspend is recorded**, not just logged: `advices.overspend_cents` is the part of the amount the balance didn't cover. It's computed from the balance the `UPDATE ... RETURNING` actually applied to, under the row lock. A card already below zero covers none of the amount.
- **A card below zero declines every ordinary swipe** until money comes back, because the conditional `UPDATE` can't pass.

## Reconciliation: the late swipe usually arrives too

Latency doesn't lose the swipe; it only delays it. So an advice is reconciled with whatever we have for the same `network_request_id`:

| ours | advice | outcome | money | review_reason |
|---|---|---|---|---|
| nothing yet | approved | `created` | debit (may go negative), new hold | `stand_in_overspend` if it overspent |
| nothing yet | declined | `created` (a declined authorization, reason `stand_in_declined`) | none | – |
| approved | approved | `matched` | none | – |
| declined | declined | `matched` | none | – |
| declined | approved | `approved_override` | debit (may go negative), new hold | `stand_in_overspend`, else `stand_in_override` |
| approved, hold pending | declined | `released_hold` | hold → `voided`, cents back | `stand_in_override` |
| approved, hold already captured/reversed/expired | declined | `unreconciled` | none | `stand_in_unreconciled` |

- **Our authorization row never changes:** it's what *we* decided. The advice row is what the *network* decided, and the hold follows the network.
- **`created` writes an authorization row with the swipe's own `request_hash`.** A late swipe arriving after the advice hits authorize's fast path and replays the network's decision. It is never decided a second time.
- **`voided`** is a new final hold state, like `reversed` but caused by an advice. Captures and reversals of it get 409.
- **`unreconciled`** is rare: we approved, the hold was already settled, and only then the decline arrived. Nothing can be undone automatically, so a human decides.

### Review queue

`SELECT * FROM advices WHERE review_reason IS NOT NULL ORDER BY created_at`, backed by a partial index (`ix_advices_review_created_at`), like the velocity queue. Each advice also emits an **`authorization.advised`** outbox event, with outcome, overspend and review reason, so fraud and ops systems hear about it through webhooks.

## Idempotency and conflicts (409s)

- **Same `advice_id`, same body:** the original response.
- **Same `advice_id`, different body:** 409.
- **A different `advice_id` for a swipe that already has one:** 409. The network decides a swipe once, so there is one advice per authorization (`uq_advices_authorization_id`).
- **The embedded swipe differs from the one stored for its `network_request_id`:** 409.
- **Unknown card:** 404, and nothing is stored. There is no balance to debit. A real issuer would still have to account for it; that's a follow-up.

## Concurrency: lock order

- **No authorization yet:** card (the debit) first, then the new authorization's unique key. That's the same order as `authorize()`. Whoever inserts the authorization second rolls back (undoing its debit) and reconciles instead.
- **Authorization exists:** its hold (`FOR UPDATE`), then the card. That's the same order as captures, reversals and expiry. `authorize()` never locks an existing hold, so no cycle is possible.
- **Two identical advices for a decline** have no hold to serialize them. The advice row's unique keys settle it: the loser rolls back and replays. Found by the simulator: one copy saw the other commit between two lookups and got a wrong 409. Now it looks the advice up again by `advice_id` before refusing (regression test in `tests/concurrency/test_advice_race.py`).

## What the checker says

- **Rule 3:** the lower bound on a balance is now `-(sum of the card's overspend_cents)` instead of 0.
  - Ordinary debits never take a card below zero, and each advice goes at most its own overspend further. So a card below that bound means a real bug.
  - A card below zero with no overspending advice still fails.
- **Rule 2:**
  - every advice has exactly one `authorization.advised` event in its transaction
  - its outcome follows from both decisions (the table above, in SQL)
  - an override's hold and a void share the advice's timestamp
  - `voided` holds have exactly one releasing advice
- **Rule 4:**
  - `advice_id` is a unique key
  - advices are in the request-hash and run-log idempotency checks
  - every `stand_in` line the simulator logged has a recorded advice with the same decision and amount
- **Fallback (stand-in) overspends** are their own section of the report, after the rules: count, total cents, the worst cards and their advices, and the flagged reasons. It is reported, never a failure (`Findings.ok` ignores it). It's in `--json` as `fallback_overspends`.

## The simulator and Toxiproxy

- **Stand-in is off by default** (`--stand-in-limit-cents`), so plain runs keep their timeout-and-retry behaviour.
- With stand-in on:
  - A swipe with no answer within `--timeout` is **never retried**. The network decides, logs a `stand_in` line, and sends the advice after `--advice-delay`.
  - The advice is retried up to `--advice-max-attempts` with `--advice-timeout`, and sometimes sent twice.
  - An approved advice's `authorization_id` is settled like any approval.
  - It never stands in for a swipe a duplicate already got an answer for. An earlier version did, and double-counted the card (caught by the end-to-end test).
- **Toxiproxy sees TCP, not HTTP**, so it can't slow one path. Only swipes go through it (`--auth-url`); captures, reversals, advices and setup go straight to the API.
  - The simulator adds the latency toxic through Toxiproxy's API (`--toxiproxy-api`, `--toxic-latency-ms`) and keeps it until the drain ends. Removing it earlier handed in-flight swipes their answers early.
  - `downstream` delays answers: we decide on time and the network hears late, so advices mostly reconcile.
  - `upstream` delays requests, so advices often arrive first (`created`).
- **Overload** in stand-in mode is judged on advices: unanswered swipes are the point.

## Verified

`docker compose run --rm --build simulate-stand-in`: 10 s at 20 swipes/s, 50 cards with $10–$150, 1.5 s of latency.

| | downstream | upstream |
|---|---|---|
| stand-ins | 206 (113 approved, 93 declined) | 206 (113 approved, 93 declined) |
| advices answered | 100% | 100% |
| outcomes | 148 matched, 43 approved_override, 15 released_hold | 29 created, 123 matched, 38 approved_override, 16 released_hold |
| fallback overspends | 38 advices, 58,170 cents on 9 cards | 39 advices, 56,263 cents on 9 cards |
| checker | all rules hold, before and after hold expiry | all rules hold, before and after hold expiry |
| webhooks | every event delivered once | every event delivered once |

The plain `simulate` run still passes at 25/s. At its default 50/s it is overloaded on this shared 4-vCPU box, as before this change (agent log, bug bash).

## Velocity accounting

A network approval is binding even when the card is at its limit. Each new
stand-in debit increments the card's velocity revision in the same transaction.
The next checked swipe refreshes both windows under the card lock. A matched
approval, a retry or a later release leaves the original approval counted once.
See [velocity limits](velocity-limits.md).

## Follow-ups

- **Advices for unknown cards** are refused with 404. A real issuer would need a suspense account for them.
- **A per-card stand-in limit or a cap on total overspend** is the network's setting, not ours. We only report.
- **The ledger:** an overspend isn't a ledger posting until it's captured, like every other hold. Collections and charge-offs for negative balances are out of scope.
