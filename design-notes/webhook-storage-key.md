# Rotate the webhook storage key

Use `authz-rekey-webhooks` during a maintenance window. The command changes the encryption of active and pending signing secrets in Postgres. Endpoint IDs, signing keys, rotation IDs and queued deliveries stay intact. Receivers need no configuration change.

**Before starting**, identify the target database, take a backup and confirm you have the matching old storage key. Generate a separate 32-byte random key encoded as 64 hex characters, such as with `openssl rand -hex 32`. Store it securely outside the repository and back it up. In the examples, `NEXT` is the path to that private file. Use the same file throughout the procedure.

Stop every API and delivery worker using this database. Keep them stopped until the installed key passes verification. The command refuses to apply if another writer already holds a conflicting table lock. A lock cannot prevent an old process from writing after commit.

## Native deployment

Keep the current key configured while running these commands.

```bash
uv run authz-rekey-webhooks --verify
uv run authz-rekey-webhooks --key-file "$NEXT"
uv run authz-rekey-webhooks --apply --key-file "$NEXT"
uv run authz-rekey-webhooks --verify --key-file "$NEXT"
```

Check each exit status before continuing. The second command runs a read-only preview. Only `--apply` writes, in one transaction. The last command checks every stored secret with the replacement key.

Install the verified key in your secret manager, `WEBHOOK_ENCRYPTION_KEY` or the mounted `webhook_encryption_key` file for the API, delivery workers and migrations. Run `uv run authz-rekey-webhooks --verify` with the updated configuration before restarting.

## Local Compose stack

Use images built from this version. Keep Postgres running. Pass the key over stdin so the container needs no host key mount.

```bash
docker compose stop api delivery
docker compose run --rm --no-deps -T migrate authz-rekey-webhooks --verify
docker compose run --rm --no-deps -T migrate authz-rekey-webhooks --key-file - < "$NEXT"
docker compose run --rm --no-deps -T migrate authz-rekey-webhooks --apply --key-file - < "$NEXT"
docker compose run --rm --no-deps -T migrate authz-rekey-webhooks --verify --key-file - < "$NEXT"
```

After all four commands succeed, replace the mounted key using the only service with write access to the volume. The temporary file and destination are on the same filesystem.

```bash
docker compose run --rm --no-deps -T api-keys sh -ec '
  cd /run/webhook-key
  tmp=$(mktemp ./replacement.XXXXXX)
  cat > "$tmp"
  mv "$tmp" webhook_encryption_key
' < "$NEXT"
docker compose run --rm --no-deps -T migrate authz-rekey-webhooks --verify
```

After verification succeeds, run `docker compose up -d --wait api delivery` and check delivery. Retain the old key securely for as long as backups encrypted with it exist.

## Failure and recovery

- Exit 0 means all endpoints passed. Exit 1 indicates a database or authentication failure. Exit 2 indicates invalid input or configuration. Exit 3 means the table is empty, so there is no evidence to verify either key. For a confirmed empty installation, configure the new key directly.
- An unreadable secret aborts the whole transaction. Investigate the key and stored data before retrying.
- If the commit result is uncertain, keep services stopped. Run `--verify --key-file` separately with the old and new files. Install the one that verifies all endpoints. If neither works, check the target database and recover using the backup and its original key.
- To reverse a successful change, use the verified new key as the current key and repeat the procedure with the old key as the replacement. Never roll back by switching configuration alone.
