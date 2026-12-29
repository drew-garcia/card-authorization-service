# Upgrade from v0.5 to v0.6

Schedule a maintenance window. v0.6 requires bearer credentials, checks
webhook destinations against an operator list and encrypts existing
webhook signing secrets. Keep the v0.5 binaries stopped while the database
contains encrypted secrets.

## Before stopping traffic

1. Inventory the existing webhook endpoints and pending deliveries. Record
   the expected endpoint count. Treat URLs as private. Set
   `WEBHOOK_ALLOWED_URLS` on the API and delivery workers to a JSON array
   of [approved exact URLs](../README.md#webhooks), including path and query.
   The native default is empty. Compose includes only the demo receiver.
   A blocked delivery consumes attempts and can become dead.
2. Prepare [API keys](../README.md#api-access) for callers and stage their
   `Authorization: Bearer <key>` headers. Use TLS outside the local demo.
   Check clients for bodies over 65,536 bytes and dependencies on validation
   error text. Check receivers for reliance on cookies. Keep their existing
   signing secrets and verify signatures on every delivery.
3. Stop incoming traffic, drain requests and stop the API, delivery workers
   and hold expiry worker. Take a recoverable database backup. Protect it
   as plaintext signing material. Confirm the database is at the v0.5
   revision `f37b5c21e604`.

## Upgrade

Use the v0.6 code for all migration commands. The first revision adds
rotation state. The second takes an exclusive lock on `webhook_endpoints`
and encrypts the signing secrets in one transaction. Existing event IDs,
delivery IDs and receiver signing keys stay the same.

### Native

Provision and separately back up a new [storage key](../README.md#signing-secret-storage).
Set the same `WEBHOOK_ENCRYPTION_KEY` or mounted key file for migrations,
the API and every delivery worker. Confirm `DATABASE_URL` targets the intended
database.

```bash
uv sync --locked
uv run alembic current
uv run alembic upgrade head
uv run alembic current
uv run authz-rekey-webhooks --verify
```

### Local Compose

Use the original Compose project and volumes. Leave Postgres running. Stop
the writers before taking the backup described above. Build the v0.6 runtime
and provision persistent demo credentials.

```bash
docker compose stop api delivery hold-expiry
# Take the database backup here.
docker compose build migrate
docker compose run --rm --no-deps api-keys
docker compose run --rm --no-deps migrate alembic current
```

Back up `webhook_encryption_key` from the `webhook-key` volume separately
from Postgres. Preserve the `api-keys` volume. Do not run the simulation
against this database during verification because it resets the demo data.

```bash
docker compose run --rm --no-deps migrate alembic upgrade head
docker compose run --rm --no-deps migrate alembic current
docker compose run --rm --no-deps migrate authz-rekey-webhooks --verify
```

## Check before reopening traffic

- Expect revision `81ad38dce14f` and a verified endpoint count matching
  the inventory. Exit 3 means the table is empty. Accept it only if you
  expected zero endpoints. For any other failure, leave writers stopped
  and check the target database and key before proceeding.
- Start the upgraded services. For Compose use `docker compose up -d --wait`.
  Check that `GET /readyz` returns 200 and `GET /openapi.json` reports
  `info.version` equal to `0.6.0`.
- Check a business route without a key (401), then with a permitted key.
  For an existing event, use a reader key with
  `GET /events/{event_id}/deliveries`. Confirm the expected endpoints and
  verify that queued deliveries resume with the original receiver secrets.
  Review blocked destinations before [replaying dead deliveries](../README.md#retries-dead-deliveries-and-replay).

## Roll back to v0.5

Keep traffic isolated. v0.5 lacks the API credential checks and URL allowlist,
so establish equivalent access restrictions before reopening traffic.
Finish or cancel any pending rotations on v0.6 first. Confirm each receiver
accepts its active secret. Stop all writers and back up the current database
and matching key.

Using v0.6 and the matching storage key, run
`uv run alembic downgrade f37b5c21e604` or
`docker compose run --rm --no-deps migrate alembic downgrade f37b5c21e604`.
This restores plaintext secrets and drops rotation state. Verify the revision
before starting v0.5. If decryption fails, keep writers stopped and recover
the matching key. Restoring an older database snapshot can lose later
transactions, so reconcile changes before resuming traffic.
