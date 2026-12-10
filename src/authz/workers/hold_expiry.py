"""The hold expiry worker: expires stale pending holds and releases their cents.

Run it with `uv run python -m authz.workers.hold_expiry` (or the
`authz-hold-expiry` script). Every hold_expiry_interval_seconds it expires
pending holds older than hold_expiry_seconds, hold_expiry_batch_size at a
time (see settings.py). The business logic, and why several copies can run at
once safely, is in services/holds.py: expire_holds().

It also runs the velocity backfill on a second thread, every
velocity_backfill_interval_seconds: approvals made while Redis was down go
back into the velocity windows (services/velocity_backfill.py). A periodic
job over Postgres and Redis, like expiry, so it lives here rather than in a
process of its own.

This module only schedules: it opens a session per batch, loops, logs, and
stops cleanly on SIGTERM or Ctrl-C.
"""

import logging
import signal
import threading
from types import FrameType

import redis
from sqlalchemy import Engine
from sqlmodel import Session

from authz.db import get_engine
from authz.logging import bind_request_id, configure_logging, new_request_id
from authz.services.holds import expire_holds
from authz.services.velocity import VelocityLimits
from authz.services.velocity_backfill import (
    backfill_unchecked,
    make_backfill_client,
)
from authz.settings import Settings, get_settings
from authz.tracing import configure_tracing_from, shutdown_tracing, tracer
from authz.workers.heartbeat import supervise

logger = logging.getLogger(__name__)


def run_once(engine: Engine, settings: Settings) -> int:
    """Expire every hold that is due right now, one batch per transaction.

    Keeps going while batches come back full, so a backlog bigger than one
    batch is cleared now rather than 100 holds a minute. Each batch gets its
    own short session, so its locks are released as soon as it commits.
    Returns the total number of holds expired.
    """
    total = 0
    while True:
        # No HTTP request here, so each batch gets its own ID: its expired
        # events store it, and the log line about the batch carries it.
        # The same for the trace: one root span per batch. The expired
        # events store its context, so their webhooks join this trace.
        request_id = f"expiry-{new_request_id()}"
        with (
            bind_request_id(request_id),
            tracer.start_as_current_span(
                "hold_expiry.batch", attributes={"authz.request_id": request_id}
            ) as span,
        ):
            with Session(engine) as session:
                count = expire_holds(
                    session,
                    older_than_seconds=settings.hold_expiry_seconds,
                    limit=settings.hold_expiry_batch_size,
                )
            span.set_attribute("authz.holds_expired", count)
            if count:
                logger.info("expired %d holds", count, extra={"expired": count})
        total += count
        if count < settings.hold_expiry_batch_size:
            return total


def run(engine: Engine, settings: Settings, stop: threading.Event) -> None:
    """Call run_once every interval until `stop` is set.

    stop.wait(timeout) sleeps like time.sleep, but returns straight away when
    another thread (here, the signal handler) sets the event, so shutdown
    doesn't wait out the interval. A failed run is logged and retried on the
    next tick: its transaction was rolled back, so nothing was half done.
    """
    while not stop.is_set():
        try:
            # run_once logs each batch, with that batch's ID.
            run_once(engine, settings)
        except Exception:
            logger.exception("hold expiry run failed; retrying next interval")
        stop.wait(settings.hold_expiry_interval_seconds)


def run_velocity_backfill(
    engine: Engine,
    client: redis.Redis,
    settings: Settings,
    stop: threading.Event,
) -> None:
    """Backfill flagged approvals into the velocity windows until `stop` is set.

    Keeps the watermark between passes, so each pass reads only what's new
    (plus a minute of overlap). Redis down: a warning, and the next pass
    tries again from the same watermark, so nothing is skipped. That is the
    usual case during an outage (the API is flagging approvals because
    Redis is down), and the pass right after Redis returns does the work.
    """
    limits = VelocityLimits.from_settings(settings)
    watermark = None
    while not stop.is_set():
        try:
            with Session(engine) as session:
                result = backfill_unchecked(session, client, limits, after=watermark)
            watermark = result.watermark
            if result.added:
                logger.info(
                    "velocity backfill: %d flagged approvals added to the windows",
                    result.added,
                    extra={"added": result.added},
                )
        except redis.RedisError as exc:
            logger.warning(
                "velocity backfill skipped: redis unavailable",
                extra={"error": repr(exc)},
            )
        except Exception:
            logger.exception("velocity backfill failed; retrying next interval")
        stop.wait(settings.velocity_backfill_interval_seconds)


def main() -> None:
    """Entry point: run the worker until SIGTERM or SIGINT."""
    settings = get_settings()
    configure_logging(settings.log_level)
    configure_tracing_from(settings, "authz-hold-expiry")
    stop = threading.Event()

    def _request_stop(signum: int, _frame: FrameType | None) -> None:
        logger.info("received %s, stopping", signal.Signals(signum).name)
        stop.set()

    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    logger.info(
        "hold expiry worker started: window %ds, every %gs, batches of %d",
        settings.hold_expiry_seconds,
        settings.hold_expiry_interval_seconds,
        settings.hold_expiry_batch_size,
    )
    # The loop runs on its own thread so the main thread is free to touch
    # the heartbeat file every half second: the loop itself sleeps for the
    # whole interval (60 s by default), longer than a health check waits.
    worker = threading.Thread(
        target=run, args=(get_engine(), settings, stop), name="hold-expiry"
    )
    threads = [worker]
    if settings.velocity_enabled:
        threads.append(
            threading.Thread(
                target=run_velocity_backfill,
                args=(
                    get_engine(),
                    make_backfill_client(settings.redis_url),
                    settings,
                    stop,
                ),
                name="velocity-backfill",
            )
        )
    for thread in threads:
        thread.start()
    # The heartbeat stops if either thread dies, so a crashed backfill
    # makes the container unhealthy instead of failing quietly.
    supervise(threads, settings.heartbeat_file)
    shutdown_tracing()


# `python -m authz.workers.hold_expiry` runs the module as __main__.
if __name__ == "__main__":
    main()
