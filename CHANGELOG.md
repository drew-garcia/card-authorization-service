# Changelog

Each release has an annotated Git tag. The repository's squash-merge rule can
leave the tag on its release commit while `main` holds the same file tree in a
combined commit. The numbers in brackets are pull requests.

## v1.0 (proposed)

- Added a concise [architecture and support overview](docs/v1-overview.md) that separates implemented behavior from measured capacity and remaining limits.
- Added a [five-minute local demo](docs/demo-v1.md) and a repeatable script for authorization replay, partial capture, reversal, ledger reads and event inspection.
- Corrected the stand-in advice documentation to describe the existing 404 response for unknown cards.
- Verified the v0.9 release checks before preparing this milestone. No authorization or money-handling behavior changed in v1.0.

## v0.9

### Performance and recovery

- Added an isolated k6 driver that requires a throwaway PostgreSQL database and a separate Redis database. It preserves the existing Compose stack data and checks invariants after every run.
- Measured the swipe-only latency limit on the four-CPU host. At 40 swipes/s, both 60-second runs met p99 under 100 ms with no steady-phase errors. A 60 swipes/s run missed both thresholds. The mixed network workload still misses its decision latency target.
- Added a Compose PostgreSQL backup and restore drill. It restores into a new database, checks row counts, upgrades the copy, verifies webhook signing secrets and checks invariants. A 102,000-swipe copy passed. A disposable v0.8-to-v0.7 schema rollback and re-upgrade passed.
- Documented the benchmark scope, backup procedure and recovery limits in [v0.9 performance and recovery verification](design-notes/v09-performance-recovery.md).

## v0.8

### Review and investigation

- Added an administrator review queue for flagged authorizations and advices. Resolutions record the reviewer, outcome, note and time. A review can be resolved once, and the resolution is immutable in PostgreSQL.
- Added read endpoints for authorization details, events, and a card's authorizations, holds and ledger transactions.
- Added regression tests for review resolution and investigation reads.

## v0.7

### Correctness

- Ledger balance checks now cover both transactions when an entry is reassigned.
- Every committed approval advances the card's durable velocity revision, allowing a stale, partially restored Redis window to be rebuilt from PostgreSQL before another admission.
- Added regression tests that failed with the original ledger and Redis behavior.

## v0.6

**Upgrade requires downtime.** Follow the [upgrade and rollback guide](design-notes/upgrade-v06.md)
before deploying. Stop writers, back up the database, provision credentials
and apply migrations `9bbce12f42a8` and `81ad38dce14f` together.

### API access and request handling

- Business routes now require [bearer keys](README.md#api-access) and enforce
  role permissions before reading JSON. Missing or invalid keys return 401.
  A key without the required role returns 403. Compose provisions demo keys.
- [Named keys](README.md#named-api-keys) allow independent revocation and
  overlapping credentials for callers sharing a role.
- JSON bodies over 64 KiB return 413 by default, including chunked uploads.
  Configure the byte limit with `MAX_REQUEST_BODY_BYTES`.
- Validation errors (422) omit rejected inputs, unknown field names and
  validator context. Use `type` and `loc` in each issue. Invalid binary
  input no longer needs to be encoded into the error response.

### Webhook delivery and secrets

- Operators must [approve exact webhook URLs](README.md#webhooks) on both
  the API and delivery workers. This includes existing endpoints, retries
  and replays. Compose approves the demo receiver by default.
- The API and workers use a shared [storage key](README.md#signing-secret-storage)
  to encrypt signing secrets in Postgres. Back it up separately. Use
  [offline key rotation](design-notes/webhook-storage-key.md) to verify or
  replace it without changing receiver credentials.
- Webhook and admin callers can [rotate signing secrets](README.md#rotate-a-webhook-signing-secret)
  with a dual-signature overlap and explicit completion or cancellation.
- Delivery workers discard cookies. Receivers relying on session cookies
  must switch to [signature verification](README.md#signatures).

### Logs, tracing and delivery history

- Request logs include the permission result and the configured ID and role
  for recognized keys. Update filters to use route templates for `path`.
  Unknown paths and dynamic paths shed before routing use `<unmatched>`.
  API server spans redact raw URL attributes.
- Webhook transport failures retain the error category and omit raw
  exception messages from logs, traces and new attempts. Existing history
  remains unchanged.

## v0.5 (2026-12-23)

All approvals consume velocity capacity once, including network stand-ins and approvals made while Redis was unavailable. Reversals and hold expiry restore the balance while the original approval stays in both rolling windows.

- Conflicting retries can no longer use a smaller swipe's velocity reservation.
- A lost Postgres commit reply triggers a check of the durable decision before releasing the slot. If that check fails, the slot stays reserved.
- The next new swipe on a card restores missing Redis windows from Postgres. The Redis flush experiment now requires both limits to hold throughout recovery.
- Webhooks follow outbox insertion order per authorization, including decisions and stand-in advices created together.

**Upgrade** — Stop the API and workers before running `uv run alembic upgrade head`, then restart them together. Revision `a8e73c01d915` backfills event sequences on existing outbox and delivery rows. Allow time for those table updates and index builds. Older delivery workers cannot populate the new required sequence column. Revision `f37b5c21e604` adds a per-card revision and an index for network overrides. The next checked swipe on each card refreshes its Redis history automatically.

## v0.4 (2026-12-15)

Tested under load and failure, and deployed once to AWS.

### Load and performance
- k6 load test of `POST /authorizations` with p99 and error-rate thresholds, a step search driver and a baseline: 12 swipes/s meets the decision SLO on the dev box [#40].
- Optimization pass: py-spy flame graphs, `pg_stat_statements` per step, and an interleaved A/B driver. Five changes were measured and one was adopted: a `gc.freeze()` at startup, which cut GC pauses from 88–118 ms to 10–23 ms [#41].

### Failure tests
- Failure bug bash: Redis stopped, killed, paused and slowed (bugs 10–14) [#39].
- Failure test 1: kill a delivery worker mid-delivery, with zero events lost and zero effects duplicated [#42].
- Failure test 2: restart Postgres under load and record the recovery time (the API serves again 0.11–0.31 s after Postgres is ready). An unhandled database error is now a 500 with Retry-After [#43].
- Failure tests 3 and 4: stop Redis mid-run and judge the fail-open policy; add 300 ms between the API and Postgres. Database timeouts (connect, pool, lock, statement, idle in transaction) now return a 503 with Retry-After [#44].

### Results
- One 102,000-swipe run (20/s for 85 min, 3,600 cards) with no invariant violation. The checker's queries were made linear, and unanswered requests are resent at the end of a run [#45].

### Deployment
- AWS on Terraform: one EC2 instance runs the Compose stack, with RDS Postgres, secrets in SSM Parameter Store and no inbound ports. `scripts/aws_demo.sh` covers the steps from preflight to verify-destroyed, and CI runs `terraform test` against a mocked provider. Deployed, demoed and destroyed once [#46].

### Quality
- Pyright runs in strict mode on the service's core modules: `api/`, `services/`, `workers/` and the modules they share. Stale `# pyright: ignore` comments are now errors.
- Coverage report in CI: branch coverage of the unit and integration tests (90.8%), with a floor of 88%, a table in the job summary and an HTML artifact. Subprocesses are measured too.
- One version number: `pyproject.toml` (0.4.0) feeds `/openapi.json` and the spans' `service.version`. Removed the `uv init` placeholder script and unused code. Ruff now flags unused imports.

## v0.3 (2026-12-09)

Usage limits in Redis, the Redis failure policy, stand-in advices, load shedding, tracing, metrics, SLOs and alerts.

- Bug bash: 10-minute simulations at rising rates (6 bugs) [#26].
- Velocity limits in Redis: 5 swipes per 10 min and $500 per 24 h, in one Lua script that fails open [#27].
- Redis 50 ms timeouts and a circuit breaker. When Redis fails, swipes fail open and approvals are flagged for review [#29].
- Stand-in processing: fallback approvals, `POST /advices`, Toxiproxy, and fallback overspends in the checker [#31].
- Load shedding: a cap on requests in flight per process, with a quick 503 past it [#32].
- OpenTelemetry tracing. Webhook deliveries join the authorization's trace [#33].
- Prometheus metrics and a Grafana dashboard [#34]. SLOs, burn-rate and stall alerts, and Alertmanager [#36, #37].

## v0.2 (2026-12-04)

Transactional outbox, signed webhooks, the network simulator, the invariant checker, the Compose stack and JSON logs.

- Authorization race fixes, compared, and authorizations idempotent on `network_request_id` [#9, #10, #11].
- Holds, captures, reversals, a double-entry ledger and the hold expiry worker [#13, #14, #15].
- Transactional outbox and a delivery worker (SKIP LOCKED, ordered per authorization, backoff) [#18, #19].
- Signed webhooks with recorded retries, dead deliveries, replay and per-endpoint caps [#20].
- Network simulator and an invariant checker for the 7 hard rules, with simulate-and-check in CI [#21, #22].
- The whole stack in Docker Compose, and structured JSON logs carrying a request ID [#23, #24].

## v0.1 (2026-11-20)

Postgres-backed authorizations and CI.

- Authorization request schema, cards and authorizations in Postgres, and a concurrent authorization race test [#3–#7].
- GitHub Actions: Postgres, ruff, pyright, migrations and pytest [#8].
