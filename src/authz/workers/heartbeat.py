"""Heartbeat files: how a worker with no HTTP port shows Docker it's alive.

A worker's main thread calls supervise(): while every worker thread is alive
it touches the heartbeat file (sets its modification time to now) every half
second. The container's health check runs

    python -m authz.workers.heartbeat /tmp/heartbeat 15

which exits 0 if the file was touched in the last 15 seconds and 1 if not.
A thread that died, or a main thread that hung, stops the touches, the file
goes stale and the container turns unhealthy.

It is a liveness signal, not progress: a thread waiting on a slow endpoint
or a busy database is alive. The file's mtime is the whole protocol, so it
works for any number of processes on any filesystem.
"""

import sys
import threading
import time
from pathlib import Path

# How often supervise() wakes up. Short, so the main thread also notices
# signals and finished threads promptly.
BEAT_INTERVAL_SECONDS = 0.5


def beat(path: Path) -> None:
    """Touch the heartbeat file, creating it if needed."""
    path.touch()


def is_fresh(path: Path, max_age_seconds: float, now: float | None = None) -> bool:
    """True if `path` exists and was touched at most max_age_seconds ago."""
    try:
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return False
    return (time.time() if now is None else now) - mtime <= max_age_seconds


def supervise(threads: list[threading.Thread], heartbeat_file: Path | None) -> None:
    """Wait for every thread to finish, beating while all of them are alive.

    Runs in the main thread, which signal handlers need: time.sleep returns
    to Python every BEAT_INTERVAL_SECONDS, so a SIGTERM handler runs promptly.
    With heartbeat_file None it only waits.
    """
    while any(t.is_alive() for t in threads):
        if heartbeat_file is not None and all(t.is_alive() for t in threads):
            beat(heartbeat_file)
        time.sleep(BEAT_INTERVAL_SECONDS)


def main(argv: list[str] | None = None) -> None:
    """Health check entry point: `python -m authz.workers.heartbeat PATH MAX_AGE`."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print(
            "usage: python -m authz.workers.heartbeat PATH MAX_AGE_SECONDS",
            file=sys.stderr,
        )
        sys.exit(2)
    sys.exit(0 if is_fresh(Path(args[0]), float(args[1])) else 1)


if __name__ == "__main__":
    main()
