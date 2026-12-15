"""Put approvals made while Redis was down back into the velocity windows.

While Redis can't answer, authorize() fails open: it approves on the balance
alone and flags the approval velocity_unchecked (redis-failure-policy.md).
Those approvals never took a slot, so once Redis is back every card had a
fresh allowance: 5 more swipes on top of however many it got during the
outage (design-notes/bugs.md, bug 14). This module closes that gap: it reads
the flagged approvals from Postgres and adds each one to its card's windows,
with the time it was approved, as if Redis had admitted it then.

The hold expiry worker calls backfill_unchecked() every few seconds
(workers/hold_expiry.py). It is idempotent: a swipe already in the window
(added by an earlier pass, or by a reserve() whose answer timed out after
Redis had run it) is left alone, so running it twice, or from two workers,
adds each swipe once. It only ever adds slots, so it can only make a card
decline sooner, never approve more: the safe side, like everything else
about Redis failures here.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID

import redis
from sqlalchemy import text
from sqlmodel import Session

from authz.services.velocity import VelocityLimits, card_keys

# KEYS[1] times, KEYS[2] amounts (the same keys as velocity._RESERVE).
# ARGV: network_request_id, amount_cents, approved_at_ms, daily_window_ms.
# Returns 1 if it added the swipe, 0 if it was already there or has already
# slid out of the longest window.
_BACKFILL = """
local id = ARGV[1]
local at = tonumber(ARGV[3])
local day_ms = tonumber(ARGV[4])
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
if at <= now - day_ms then
  return 0
end
-- NX: only if this swipe holds no slot yet. Never moves an existing one.
if redis.call('ZADD', KEYS[1], 'NX', ARGV[3], id) == 0 then
  return 0
end
redis.call('HSET', KEYS[2], id, ARGV[2])
-- Keep both keys at least until this entry leaves the longest window.
-- PTTL is -1 for a key with no expiry, which is less than any ttl here.
local ttl = at + day_ms - now
for _, key in ipairs(KEYS) do
  if redis.call('PTTL', key) < ttl then
    redis.call('PEXPIRE', key, ttl)
  end
end
return 1
"""

# Rows read per query, and script calls sent per round trip (a pipeline).
DEFAULT_BATCH_SIZE = 500

# Each pass rereads this far back from the newest approval it has already
# backfilled. created_at is when a transaction *started* (Postgres now()), so
# a swipe can commit after a later-started one; the overlap catches it.
# Rereading costs only a no-op ZADD NX per swipe. Transactions here last
# milliseconds; 60 s is well past the 30 s pool timeout.
OVERLAP = timedelta(seconds=60)


@dataclass(frozen=True)
class BackfillResult:
    added: int
    # The newest created_at seen: pass it back in as `after` next time.
    watermark: datetime | None


def make_backfill_client(url: str) -> redis.Redis:
    """A client for the worker. Not velocity.make_client: no swipe waits on
    this, so a 2 s timeout instead of 50 ms (a pipeline of 500 script calls
    takes longer than one), and redis-py's default retries."""
    return redis.Redis.from_url(url, socket_timeout=2, socket_connect_timeout=2)  # pyright: ignore[reportUnknownMemberType]  # redis-py: untyped **kwargs


def backfill_unchecked(
    session: Session,
    client: redis.Redis,
    limits: VelocityLimits,
    *,
    after: datetime | None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> BackfillResult:
    """Add every flagged approval within the longest window to its card's windows.

    after: the watermark returned by the previous call (None the first
    time, or after a restart: then the whole daily window is read). Raises
    redis.RedisError if Redis can't be reached; the caller retries with
    the same watermark, so nothing is skipped.

    Reads use the partial index ix_authorizations_review_created_at, which
    holds only flagged rows, in keyset pages ordered by (created_at, id).
    """
    script = client.register_script(_BACKFILL)
    added = 0
    watermark = after
    cursor: tuple[datetime, UUID] | None = None
    while True:
        rows = session.execute(  # pyright: ignore[reportDeprecated]  # raw SQL
            text(
                """
                SELECT id, card_id, network_request_id, amount_cents, created_at
                FROM authorizations
                WHERE review_reason = 'velocity_unchecked'
                  AND decision = 'approved'
                  AND created_at > GREATEST(
                      now() - make_interval(secs => :day_seconds),
                      COALESCE(CAST(:after AS timestamptz) - make_interval(
                          secs => :overlap_seconds), '-infinity'))
                  AND (CAST(:cursor_at AS timestamptz) IS NULL
                       OR (created_at, id) > (:cursor_at, CAST(:cursor_id AS uuid)))
                ORDER BY created_at, id
                LIMIT :limit
                """
            ),
            {
                "day_seconds": limits.daily_window_ms / 1000,
                "after": after,
                "overlap_seconds": OVERLAP.total_seconds(),
                "cursor_at": cursor[0] if cursor else None,
                "cursor_id": cursor[1] if cursor else None,
                "limit": batch_size,
            },
        ).all()
        # The read is done: don't hold a transaction open while Redis works.
        session.rollback()
        if not rows:
            return BackfillResult(added, watermark)
        # transaction=False: a plain pipeline, every call in one round trip.
        # The script is atomic per swipe, which is all that matters.
        pipe = client.pipeline(transaction=False)  # pyright: ignore[reportUnknownMemberType]  # redis-py: untyped shard_hint
        for _id, card_id, network_request_id, amount_cents, created_at in rows:
            script(
                keys=card_keys(card_id),
                args=[
                    network_request_id,
                    amount_cents,
                    int(created_at.timestamp() * 1000),
                    limits.daily_window_ms,
                ],
                client=pipe,
            )
        added += sum(cast(list[int], pipe.execute()))
        last = rows[-1]
        cursor = (last.created_at, last.id)
        if watermark is None or last.created_at > watermark:
            watermark = last.created_at
        if len(rows) < batch_size:
            return BackfillResult(added, watermark)
