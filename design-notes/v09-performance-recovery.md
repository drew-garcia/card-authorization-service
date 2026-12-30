# v0.9 performance and recovery verification

## Isolated decision capacity

The existing Compose database contains the 102,000-swipe long run, so the
normal load-test driver would erase useful evidence. `scripts/isolated_load_test.sh`
uses a separate `*_sim` PostgreSQL database and a nonzero Redis database. It
starts a native four-worker API, then runs the same k6 swipe script with Docker
host networking. It refuses the Compose stack database and never starts the
Compose load-test driver.

This host has four CPUs and also runs the idle Compose stack. The measurements
used commit `7074d36`, a 10-second ramp, a 60-second hold, 500 funded cards,
raised velocity limits, and no webhook endpoint. Each step reset only the
throwaway database. k6 used its one-second request timeout. The table reports
the steady phase. The acceptance threshold is p99 below 100 ms and errors
below 0.1%, with no dropped iterations. The invariant checker passed after
every step.

| Swipes/s | Steady requests | p99 | Errors | Verdict |
|---:|---:|---:|---:|---|
| 12 | 721 | 40.0 ms | 0% | Pass |
| 15 | 900 | 40.1 ms | 0% | Pass |
| 20 | 1,200 | 55.5 ms | 0% | Pass |
| 25 | 1,500 | 69.1 ms | 0% | Pass |
| 30 | 1,800 | 51.4 ms | 0% | Pass |
| 40, run 1 | 2,400 | 66.8 ms | 0% | Pass |
| 40, run 2 | 2,400 | 68.4 ms | 0% | Pass |
| 60 | 3,600 | 124.3 ms | 0.111% | Fail |

For this isolated swipe-only setup, **40 swipes/s passed twice**, and 60/s
failed. This is a measured bound on this host and workload. It does not set
the capacity of the whole Compose stack. The network simulator's mixed
60-second run at 12 swipes/s sent captures, reversals and balance reads too.
Its swipe p99 was 282.6 ms and it shed 162 requests of all types. All 720
swipes eventually received decisions and both invariant checks passed. That
mixed run missed the decision latency target. The reported isolated capacity
must therefore not be used as a full-stack service level promise.

To repeat a step, first create a disposable database and set a dedicated
Redis database. The script migrates and empties only the named `*_sim`
database and its selected nonzero Redis database. It writes k6 output,
configuration and the invariant report under `loadtest-runs/`.

```bash
docker compose exec -T postgres createdb -U authz authz_v09_sim
DATABASE_URL=postgresql+psycopg://authz:authz@localhost:5433/authz_v09_sim \
REDIS_URL=redis://localhost:6380/14 \
  scripts/isolated_load_test.sh 40 60 v09-repeat
```

No performance code change was justified by these measurements. The next
performance investigation should run the complete stack against an isolated
database with webhook delivery enabled, then profile whichever operation
misses its target.

## Backup and restore drill

`scripts/restore_drill.sh` makes a custom-format PostgreSQL archive, checks
that it can be read, restores it into a new `*_sim` or `*_test` database,
compares important row counts, upgrades only the restored copy to the current
Alembic head, verifies the webhook storage key when endpoints exist, and
runs the invariant checker. It refuses an existing target database or archive
and never drops anything. Stop writers before taking a backup intended to
represent one settled point in time. A live `pg_dump` is consistent, but the
post-dump source counts can change if writers remain active.

The webhook storage key is separate from the database archive. Supply the
existing key when restoring an encrypted installation, and retain it with
the backup. For a pre-encryption database, supply a new key and retain that
key after upgrading the copy. The archive can contain customer data and
signing material. The script creates it with owner-only permissions.

```bash
WEBHOOK_ENCRYPTION_KEY="$WEBHOOK_ENCRYPTION_KEY" \
  scripts/restore_drill.sh authz_stack authz_restore_sim /path/to/backup.dump
```

The drill was run on a copy of the 102,000-swipe database. Its source was
at Alembic revision `607da4e737a2`. The archive restored 3,600 cards,
102,000 authorizations, 181,481 outbox events and one webhook endpoint.
The copy upgraded to `d5e41c9b7a02`, its endpoint secret verified, and all
financial and schema invariants passed. The original database was not
modified. A fresh database with no webhook endpoints also passed the drill.

On a disposable restored copy with no review resolutions, Alembic downgraded
from `d5e41c9b7a02` to `c89f0a7e31d2` and upgraded back to head. The
invariant checker passed afterward. That downgrade drops the review resolution
table, so a rollback of a live v0.8 installation must retain a database backup
if review history matters.

This validates logical backup restoration and migration on one Compose host.
The demo RDS configuration still has automated backups disabled, and this
drill does not test host loss, point-in-time recovery or failover.
