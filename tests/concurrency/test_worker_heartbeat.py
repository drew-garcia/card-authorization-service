"""Real worker processes write a fresh heartbeat and still stop cleanly on SIGTERM.

Both workers now wait in heartbeat.supervise() instead of a join loop (the
hold expiry loop moved onto its own thread for it), so this also guards the
SIGTERM contract: the signal reaches the main thread, stops the loop, exit 0.
"""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from authz.workers.heartbeat import is_fresh

WORKERS = ["authz.workers.delivery", "authz.workers.hold_expiry"]


@pytest.mark.parametrize("module", WORKERS)
def test_worker_beats_then_exits_cleanly_on_sigterm(
    module: str, test_database_url: str, tmp_path: Path
) -> None:
    heartbeat = tmp_path / "heartbeat"
    log_path = tmp_path / "worker.log"
    with log_path.open("w") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", module],
            env={
                **os.environ,
                "DATABASE_URL": test_database_url,
                "HEARTBEAT_FILE": str(heartbeat),
                "DELIVERY_POLL_INTERVAL_SECONDS": "0.05",
            },
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    try:
        deadline = time.monotonic() + 30
        while not heartbeat.exists():
            if proc.poll() is not None or time.monotonic() > deadline:
                pytest.fail(f"no heartbeat from {module}:\n{log_path.read_text()}")
            time.sleep(0.05)
        # Still beating a few intervals later, not just once at startup.
        time.sleep(1.5)
        assert is_fresh(heartbeat, 1), log_path.read_text()

        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=30) == 0, log_path.read_text()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
