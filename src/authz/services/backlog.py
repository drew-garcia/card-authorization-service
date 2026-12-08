"""The webhook backlog, read from the database: how far behind delivery is.

Read-only. The delivery worker's metrics collector calls it on each scrape
(workers/metrics.py). Counters in the worker only see what that process did
since it started; these numbers are the database's, so they survive worker
restarts, agree across replicas, and drop when a dead event is replayed.
"""

from dataclasses import dataclass

from sqlalchemy import text
from sqlmodel import Session

# Each subquery reads a partial index: ix_webhook_deliveries_pending,
# ix_webhook_deliveries_dead and ix_outbox_events_unpublished hold only the
# rows they count, so a scrape costs the same however many delivered rows
# pile up. Ages come from the database's own clock (now()), the same clock
# that wrote created_at, so a worker whose clock is off can't skew them.
_BACKLOG_SQL = text(
    """
    SELECT
        (SELECT count(*) FROM webhook_deliveries WHERE status = 'pending')
            AS pending,
        (SELECT count(*) FROM webhook_deliveries WHERE status = 'dead')
            AS dead,
        (SELECT count(*) FROM outbox_events WHERE published_at IS NULL)
            AS unpublished,
        (SELECT extract(epoch FROM now() - min(created_at))
           FROM outbox_events WHERE published_at IS NULL)
            AS oldest_unpublished_seconds,
        (SELECT extract(epoch FROM now() - min(event_created_at))
           FROM webhook_deliveries WHERE status = 'pending')
            AS oldest_pending_seconds
    """
)


@dataclass(frozen=True)
class Backlog:
    # Deliveries not yet accepted by their endpoint (due now or backing off).
    pending_deliveries: int
    # Deliveries that used up their attempts; only a replay sends them again.
    dead_deliveries: int
    # Events not yet fanned out to endpoints (with no endpoint registered at
    # all, events wait here, so this grows until one is).
    unpublished_events: int
    # Age of the oldest event still waiting for any endpoint, in seconds:
    # unfanned, or fanned out and still pending somewhere. 0 when none waits.
    oldest_waiting_seconds: float


def read_backlog(session: Session, *, statement_timeout_ms: int = 2000) -> Backlog:
    """Measure the backlog in one short read-only transaction.

    SET LOCAL statement_timeout: a scrape must never hang on a slow or locked
    database (Prometheus would time out and mark the target down, hiding
    every other metric too); LOCAL ends with the transaction, so the pooled
    connection goes back with its normal timeout.
    """
    try:
        # set_config(..., true) is SET LOCAL, with the value as a bind
        # parameter (SET itself can't take one).
        session.execute(
            text("SELECT set_config('statement_timeout', :ms, true)"),
            {"ms": str(statement_timeout_ms)},
        )
        row = session.execute(_BACKLOG_SQL).one()
    finally:
        session.rollback()
    oldest = max(
        float(row.oldest_unpublished_seconds or 0),
        float(row.oldest_pending_seconds or 0),
    )
    return Backlog(
        pending_deliveries=int(row.pending),
        dead_deliveries=int(row.dead),
        unpublished_events=int(row.unpublished),
        # Clamped: a row committed a moment after now() was taken can read
        # as a hair in the future.
        oldest_waiting_seconds=max(oldest, 0.0),
    )


__all__ = ["Backlog", "read_backlog"]
