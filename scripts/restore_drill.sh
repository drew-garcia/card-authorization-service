#!/usr/bin/env bash
# Back up one Compose Postgres database and restore it into a new throwaway one.
# Usage: scripts/restore_drill.sh SOURCE_DB RESTORE_DB ARCHIVE
# The restore target must be absent and end in _sim or _test. Nothing is dropped.
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ $# -ne 3 ]]; then
    echo "usage: $0 SOURCE_DB RESTORE_DB ARCHIVE" >&2
    exit 2
fi
source_db="$1"
restore_db="$2"
archive="$3"
if [[ ! "$source_db" =~ ^[a-z][a-z0-9_]*$ || ! "$restore_db" =~ ^[a-z][a-z0-9_]*_(sim|test)$ ]]; then
    echo "database names must be lowercase identifiers; restore target must end in _sim or _test" >&2
    exit 2
fi
if [[ "$source_db" == "$restore_db" || -e "$archive" ]]; then
    echo "source and restore databases must differ, and the archive must not exist" >&2
    exit 2
fi
if [[ -z "${WEBHOOK_ENCRYPTION_KEY:-}" && -z "${WEBHOOK_KEY_DIR:-}" ]]; then
    echo "Set WEBHOOK_ENCRYPTION_KEY or WEBHOOK_KEY_DIR to verify the restored signing secrets" >&2
    exit 2
fi
if ! docker compose exec -T postgres psql -U authz -d postgres -Atc \
    "SELECT 1 FROM pg_database WHERE datname = '$source_db'" | grep -qx 1; then
    echo "source database does not exist" >&2
    exit 2
fi
if docker compose exec -T postgres psql -U authz -d postgres -Atc \
    "SELECT 1 FROM pg_database WHERE datname = '$restore_db'" | grep -qx 1; then
    echo "restore database already exists" >&2
    exit 2
fi

umask 077
mkdir -p "$(dirname "$archive")"
echo "backing up $source_db"
docker compose exec -T postgres pg_dump -U authz -Fc -d "$source_db" > "$archive"
docker compose exec -T postgres pg_restore --list < "$archive" > /dev/null
sha256sum "$archive"

echo "restoring into $restore_db"
docker compose exec -T postgres createdb -U authz "$restore_db"
docker compose exec -T postgres pg_restore -U authz --exit-on-error --no-owner \
    -d "$restore_db" < "$archive"

source_counts=$(docker compose exec -T postgres psql -U authz -d "$source_db" -Atc \
    "SELECT (SELECT count(*) FROM cards), (SELECT count(*) FROM authorizations), (SELECT count(*) FROM outbox_events), (SELECT count(*) FROM webhook_endpoints)")
restore_counts=$(docker compose exec -T postgres psql -U authz -d "$restore_db" -Atc \
    "SELECT (SELECT count(*) FROM cards), (SELECT count(*) FROM authorizations), (SELECT count(*) FROM outbox_events), (SELECT count(*) FROM webhook_endpoints)")
if [[ "$source_counts" != "$restore_counts" ]]; then
    echo "restored row counts differ from source" >&2
    exit 1
fi
echo "cards | authorizations | outbox events | webhook endpoints: $restore_counts"

# Upgrade only the copy. This also checks that an older backup can reach the
# current schema. Use the configured storage key, which is backed up separately.
restore_url="postgresql+psycopg://authz:${POSTGRES_PASSWORD:-authz}@127.0.0.1:${POSTGRES_PORT:-5433}/$restore_db"
restore_redis_url="${REDIS_URL:-redis://127.0.0.1:6380/14}"
DATABASE_URL="$restore_url" REDIS_URL="$restore_redis_url" uv run alembic upgrade head
endpoint_count="${restore_counts##*|}"
if [[ "$endpoint_count" -gt 0 ]]; then
    DATABASE_URL="$restore_url" REDIS_URL="$restore_redis_url" \
        uv run authz-rekey-webhooks --verify
else
    echo "no webhook endpoints to verify"
fi

# The checker needs Git metadata, so run it on the host. Velocity windows are
# Redis state and are not part of pg_dump.
VELOCITY_ENABLED=false uv run authz-check-invariants \
    --database-url "$restore_url"
echo "restore drill passed; archive and restored database were kept for inspection"
