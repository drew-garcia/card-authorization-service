"""Velocity limits: how often, and how much, one card may be approved.

At most `max_authorizations` approvals per card in any `window_ms`, and at
most `daily_limit_cents` approved per card in any `daily_window_ms`. Both are
sliding windows (design-notes/velocity-limits.md has the decisions).

Each card has two data keys and a readiness marker:

- velocity:{<card_id>}:times, a sorted set. Member: the swipe's
  network_request_id. Score: when it was admitted, in Redis milliseconds.
- velocity:{<card_id>}:amounts, a hash: network_request_id -> amount_cents.
- velocity:{<card_id>}:ready, the card revision at the last refresh.
  A stand-in or fail-open debit advances this value in Postgres. Only a
  full refresh under the card lock can make Redis current again.

The braces are a Redis Cluster hash tag: only the part inside them picks the
slot, so all keys of one card always live on the same node, which a Lua
script that touches both needs.

authorize() calls reserve() while holding the card lock. The check and
the add are one Lua script: Redis runs a script start to finish with nothing
else in between, so twenty simultaneous swipes on one card from four API
processes are admitted strictly one after another, with no read-then-write
gap (the same reason hard rule 3 bans that pattern in Python). If Postgres
then doesn't approve the swipe, authorize() calls release() to give the
slot back: only approvals count.

Redis trouble never fails an authorization: reserve() returns Unavailable
and authorize() decides on the balance alone, flagging an approval for
review (fail open, logged here). Every call gives up after
REDIS_TIMEOUT_SECONDS (50 ms), and a circuit breaker stops calling Redis at
all for a while after repeated failures, so an outage costs each swipe
nothing rather than a timeout (design-notes/redis-failure-policy.md).
"""

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal, cast
from uuid import UUID

import redis
from redis.backoff import NoBackoff
from redis.maint_notifications import MaintNotificationsConfig
from redis.retry import Retry

from authz import metrics
from authz.services.circuit_breaker import CircuitBreaker
from authz.services.idempotency import IdempotencyConflict
from authz.settings import Settings, get_settings

logger = logging.getLogger(__name__)

# KEYS[1] times (sorted set), KEYS[2] amounts (hash), KEYS[3] revision.
# ARGV: network_request_id, amount_cents, max_authorizations, window_ms,
#       daily_limit_cents, daily_window_ms, revision, mode, [id, cents, timestamp_ms]...
# Mode check returns 2 on a cold window. Restore merges the history and
# decides in the same script. A bare limiter without a database uses raw.
# Returns {1, new, timestamp_ms} when admitted (new = 0 if this network_request_id already
# held a slot: a retry, counted once), or {0, "count" | "amount"} when over a
# limit. Lua numbers are doubles: exact for integers up to 2^53, so
# millisecond timestamps and cents are safe.
_RESERVE = """
local times, amounts = KEYS[1], KEYS[2]
local id = ARGV[1]
local amount = tonumber(ARGV[2])
local max_count = tonumber(ARGV[3])
local window_ms = tonumber(ARGV[4])
local max_cents = tonumber(ARGV[5])
local day_ms = tonumber(ARGV[6])

-- One clock for every API process: Redis's own.
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)

local revision, mode = ARGV[7], ARGV[8]
if mode == 'check' and (redis.call('GET', KEYS[3]) ~= revision
    or redis.call('ZCARD', times) == 0
    or redis.call('ZCARD', times) ~= redis.call('HLEN', amounts)) then
  return {2, 0}
end
if mode == 'restore' then
  -- An override can supersede a stale reservation for an earlier decline.
  -- Never move a newer Redis admission backwards on a timed-out call.
  for i = 9, #ARGV, 3 do
    if tonumber(ARGV[i+2]) > now - day_ms then
      redis.call('ZADD', times, 'GT', ARGV[i+2], ARGV[i])
      redis.call('HSET', amounts, ARGV[i], ARGV[i+1])
    end
  end
  redis.call('PEXPIRE', times, day_ms)
  redis.call('PEXPIRE', amounts, day_ms)
  redis.call('SET', KEYS[3], revision, 'PX', day_ms)
end

-- Forget swipes that have slid out of the longest window.
local cutoff = string.format('%d', now - day_ms)
local old = redis.call('ZRANGEBYSCORE', times, '-inf', cutoff)
if #old > 0 then
  redis.call('ZREMRANGEBYSCORE', times, '-inf', cutoff)
  -- In chunks: unpack() of thousands of values overflows Lua's stack.
  for i = 1, #old, 500 do
    redis.call('HDEL', amounts, unpack(old, i, math.min(i + 499, #old)))
  end
end

-- A retry of a swipe that already holds a slot: admitted, not counted again.
local existing = redis.call('ZSCORE', times, id)
if existing then
  if redis.call('HGET', amounts, id) ~= ARGV[2] then
    return {3, 0}
  end
  return {1, 0, tonumber(existing)}
end

-- Swipes admitted in (now - window, now].
local recent = redis.call('ZCOUNT', times,
  '(' .. string.format('%d', now - window_ms), '+inf')
if recent >= max_count then
  return {0, 'count'}
end

local spent = 0
for _, cents in ipairs(redis.call('HVALS', amounts)) do
  spent = spent + tonumber(cents)
end
if spent + amount > max_cents then
  return {0, 'amount'}
end

redis.call('ZADD', times, now, id)
-- ARGV[2], the string as sent, so Redis stores the exact digits.
redis.call('HSET', amounts, id, ARGV[2])
-- Nothing in either key matters after the longest window, so an idle card
-- costs no memory after a day.
redis.call('PEXPIRE', times, day_ms)
redis.call('PEXPIRE', amounts, day_ms)
return {1, 1, now}
"""

_RELEASE = """
-- A late decline cleanup must not remove the same swipe after a
-- stand-in override has installed a newer window.
if ARGV[2] and redis.call('GET', KEYS[3]) ~= ARGV[2] then
  return 0
end
redis.call('ZREM', KEYS[1], ARGV[1])
redis.call('HDEL', KEYS[2], ARGV[1])
return 1
"""


@dataclass(frozen=True)
class Admitted:
    """Within both limits. new: this call took the slot (so it may give it back)."""

    new: bool
    at: datetime | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Exceeded:
    """Over a limit: decline with velocity_exceeded."""

    rule: Literal["count", "amount"]


# Why the check was skipped: Redis errored (refused, reset, OOM...), didn't
# answer within the timeout, or the breaker is open and it wasn't asked.
UnavailableReason = Literal["error", "timeout", "circuit_open"]


@dataclass(frozen=True)
class Unavailable:
    """Redis wasn't consulted or didn't answer: decide without the limits."""

    reason: UnavailableReason
    error: str


# A union of small classes rather than an enum: each outcome carries its own
# data, and `match` (or isinstance) narrows the type for pyright.
Reservation = Admitted | Exceeded | Unavailable


@dataclass(frozen=True)
class VelocityLimits:
    max_authorizations: int
    window_ms: int
    daily_limit_cents: int
    daily_window_ms: int

    @classmethod
    def from_settings(cls, settings: Settings) -> "VelocityLimits":
        return cls(
            max_authorizations=settings.velocity_max_authorizations,
            window_ms=settings.velocity_window_seconds * 1000,
            daily_limit_cents=settings.velocity_daily_limit_cents,
            daily_window_ms=settings.velocity_daily_window_seconds * 1000,
        )


def card_keys(card_id: UUID) -> list[str]:
    return [f"velocity:{{{card_id}}}:times", f"velocity:{{{card_id}}}:amounts"]


class VelocityLimiter:
    """The per-card sliding windows. Thread-safe: redis.Redis uses a pool."""

    def __init__(
        self,
        client: redis.Redis,
        limits: VelocityLimits,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        self.client = client
        self.limits = limits
        # Shared by reserve() and release(): both talk to the same Redis.
        self.breaker = breaker if breaker is not None else CircuitBreaker("redis")
        # register_script sends EVALSHA (just the script's hash) and falls
        # back to EVAL with the full source if Redis hasn't seen it yet, for
        # example after a restart.
        self._reserve = client.register_script(_RESERVE)
        self._release = client.register_script(_RELEASE)

    def reserve(
        self,
        card_id: UUID,
        network_request_id: str,
        amount_cents: int,
        *,
        revision: int = 0,
        history: Callable[[], list[tuple[str, int, int]]] | None = None,
    ) -> Reservation:
        """Take a slot for this swipe if it fits both windows."""
        limits = self.limits
        if not self.breaker.allow():
            # Redis failed repeatedly just now: don't make this swipe wait for
            # another timeout. Still one warning per swipe, so each fail-open
            # decision can be traced by its request_id.
            return self._skipped(
                card_id,
                network_request_id,
                Unavailable("circuit_open", "circuit breaker open"),
            )
        try:
            keys = [*card_keys(card_id), f"velocity:{{{card_id}}}:ready"]
            args: list[str | int] = [
                network_request_id,
                amount_cents,
                limits.max_authorizations,
                limits.window_ms,
                limits.daily_limit_cents,
                limits.daily_window_ms,
                f"v2:{revision}",
            ]
            status, detail, *timestamp = cast(
                list[int | bytes],
                self._reserve(keys=keys, args=[*args, "check" if history else "raw"]),
            )
            if status == 2:
                assert history is not None
                args.append("restore")
                for entry in history():
                    args.extend(entry)
                status, detail, *timestamp = cast(
                    list[int | bytes], self._reserve(keys=keys, args=args)
                )
        except redis.RedisError as exc:
            # Fail open (design-notes/redis-failure-policy.md). Every
            # RedisError counts against the breaker, including a
            # ResponseError such as OOM under noeviction: Redis can't do its
            # job either way. TimeoutError is a subclass of RedisError.
            self.breaker.record_failure()
            reason: UnavailableReason = (
                "timeout" if isinstance(exc, redis.TimeoutError) else "error"
            )
            return self._skipped(
                card_id, network_request_id, Unavailable(reason, repr(exc))
            )
        # Any answer, over a limit or not, means Redis is healthy.
        self.breaker.record_success()
        if status == 3:
            raise IdempotencyConflict(network_request_id)
        if status == 1:
            metrics.VELOCITY_CHECKS.labels(result="admitted", reason="").inc()
            return Admitted(
                new=detail == 1,
                at=datetime.fromtimestamp(int(timestamp[0]) / 1000, UTC),
            )
        metrics.VELOCITY_CHECKS.labels(result="exceeded", reason="").inc()
        rule = "count" if detail == b"count" else "amount"
        return Exceeded(rule)

    def release(
        self, card_id: UUID, network_request_id: str, *, revision: int | None = None
    ) -> None:
        """Give a reserved slot back. Best effort: never raises.

        If it fails, or the breaker is open so it isn't tried, the slot stays
        taken until it slides out of the window. That can only make the card
        decline sooner, never approve too much.
        """
        if not self.breaker.allow():
            logger.warning(
                "velocity slot not released",
                extra={
                    "card_id": card_id,
                    "network_request_id": network_request_id,
                    "error": "circuit breaker open",
                },
            )
            return
        try:
            args = [network_request_id]
            if revision is not None:
                args.append(f"v2:{revision}")
            self._release(
                keys=[*card_keys(card_id), f"velocity:{{{card_id}}}:ready"], args=args
            )
            self.breaker.record_success()
        except redis.RedisError as exc:
            self.breaker.record_failure()
            logger.warning(
                "velocity slot not released",
                extra={
                    "card_id": card_id,
                    "network_request_id": network_request_id,
                    "error": repr(exc),
                },
            )

    def _skipped(
        self, card_id: UUID, network_request_id: str, result: Unavailable
    ) -> Unavailable:
        metrics.VELOCITY_CHECKS.labels(result="skipped", reason=result.reason).inc()
        # The log line carries the request_id from the logging context.
        logger.warning(
            "velocity check skipped: redis unavailable",
            extra={
                "card_id": card_id,
                "network_request_id": network_request_id,
                "reason": result.reason,
                "error": result.error,
            },
        )
        return result


def make_client(url: str, timeout_seconds: float) -> redis.Redis:
    """A Redis client that gives up fast.

    redis-py retries a failed command 3 times with backoff by default, which
    would turn a 50 ms timeout into seconds on every swipe during an
    outage. Retry(NoBackoff(), 0) means one try. The pool reconnects on the
    next call, so recovery after an outage needs nothing from us.

    socket_connect_timeout bounds the TCP connect, socket_timeout each read
    and write. One script call is one round trip, so that is the whole call,
    with two exceptions: the first EVALSHA after a Redis restart gets
    NOSCRIPT and is sent again as EVAL (up to two timeouts), and resolving
    the host name isn't bounded by either (use an IP or a local resolver).
    """
    return redis.Redis.from_url(  # pyright: ignore[reportUnknownMemberType]  # redis-py: untyped **kwargs
        url,
        socket_timeout=timeout_seconds,
        socket_connect_timeout=timeout_seconds,
        retry=Retry(NoBackoff(), 0),
        # redis-py 8 asks every new connection to enable Redis 8's
        # maintenance notifications, which Redis 7.4 rejects with a warning
        # logged per connection. Not needed for a single node.
        maint_notifications_config=MaintNotificationsConfig(enabled=False),
    )


_limiter: VelocityLimiter | None = None
_limiter_lock = threading.Lock()


def get_velocity_limiter() -> VelocityLimiter | None:
    """FastAPI dependency: one limiter (and Redis pool) per process.

    None when velocity limits are turned off. Built lazily under a lock, for
    the same reason as get_engine() in authz/db.py.
    """
    global _limiter
    settings = get_settings()
    if not settings.velocity_enabled:
        return None
    if _limiter is None:
        with _limiter_lock:
            if _limiter is None:
                _limiter = VelocityLimiter(
                    make_client(settings.redis_url, settings.redis_timeout_seconds),
                    VelocityLimits.from_settings(settings),
                    CircuitBreaker(
                        "redis",
                        failure_threshold=settings.velocity_breaker_failure_threshold,
                        window_seconds=settings.velocity_breaker_window_seconds,
                        reset_seconds=settings.velocity_breaker_reset_seconds,
                    ),
                )
    return _limiter
