# Card authorization service v1.0

This is a portfolio backend that accepts simulated card-network requests. It
demonstrates money-safe concurrency, idempotency, settlement, asynchronous
webhook delivery, failure handling and observable operations. The
[five-minute demo](demo-v1.md) shows a small transaction from authorization
through settlement. The [README architecture diagram](../README.md#architecture)
shows every process and data store.

## How a swipe moves through the system

| Step | Component | Durable result |
|---|---|---|
| Check | FastAPI and Redis | An atomic velocity reservation, or a flagged fail-open decision if Redis cannot answer |
| Decide | FastAPI and PostgreSQL | A guarded balance update, one authorization, a pending hold for an approval, and one outbox event in one transaction |
| Settle | Capture, reversal or expiry worker | The hold changes state once. A capture writes balanced ledger entries. Each change writes an event. |
| Notify | Delivery workers | Events fan out to registered endpoints and are retried until delivered or marked dead. Receivers deduplicate by `webhook-id`. |
| Investigate | Review and read APIs | Flagged decisions enter the review queue. A resolution records the client identity, outcome and note. |

PostgreSQL enforces the financial invariants with conditional updates,
uniqueness constraints, row locks and a deferred ledger-balance trigger.
The [invariant checker](../README.md#invariant-checker) verifies the resulting
state and can compare it with a simulator run log. Redis holds only velocity
windows. Money and review history stay in PostgreSQL.

## Supported behavior

- USD amounts in whole cents, card balances, authorization decisions, one
  capture or reversal per pending hold, hold expiry and double-entry capture
  postings.
- Idempotent network request IDs and at-least-once signed webhook delivery.
  Receivers must deduplicate by event ID.
- Velocity limits, fail-open approvals flagged for review, stand-in advice
  reconciliation for known cards, a paginated review queue and a recorded
  review resolution.
- Local Docker Compose operation, a disposable AWS demo, structured logs,
  traces, metrics, alerts, a simulator, failure tests and migration checks.

## Verified limits

| Evidence | What it supports | Limit |
|---|---|---|
| [102,000-swipe run](../design-notes/results-100k.md) | Financial invariants, retries and delivery over an 85-minute run | An older commit on one four-CPU host; 80.8% of decisions met the 100 ms target, below the 99% objective |
| [v0.9 k6 runs](../design-notes/v09-performance-recovery.md) | A native API met the p99 and error thresholds at 40 swipes/s twice | Swipe-only traffic, raised velocity limits, no webhook endpoint; 60 swipes/s failed |
| [v0.9 restore drill](../design-notes/v09-performance-recovery.md) | A 102,000-swipe PostgreSQL copy restored, upgraded and passed its invariants | One Compose host and a logical backup; no host-loss or failover exercise |
| [CI and failure tests](../README.md#tests) | Schema, service, concurrency and selected fault behaviors | Tests exercise specified scenarios, not every external failure |

The [full-stack k6 baseline](../README.md#load-test-k6) passed consistently at
12 swipes/s on its measured configuration. The mixed network simulator still
misses the decision latency objective. These results describe their test
setups and do not define a production capacity guarantee.

## Boundaries

The simulator stands in for a card network. The service has no real network
connection, card-number vault, multi-currency settlement, collections or
charge-offs. An advice for an unknown card returns 404 and is not stored in a
suspense account. A stand-in approval can make a card's available balance
negative, and the service flags it for review.

The AWS configuration is a disposable single-instance demo with RDS backups
disabled. The [Compose restore drill](../design-notes/v09-performance-recovery.md)
does not replace automated backups or disaster recovery for a durable
installation. The webhook signing-key storage key must be retained separately
from a database backup. See the [upgrade guide](../design-notes/upgrade-v06.md)
for existing installations with older plaintext signing secrets.
