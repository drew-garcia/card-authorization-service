"""Heartbeat files: fresh, stale and missing, and supervise()'s beating rule."""

import os
import threading
import time
from pathlib import Path

import pytest

from authz.workers import heartbeat
from authz.workers.heartbeat import beat, is_fresh, main, supervise


def test_a_file_just_touched_is_fresh(tmp_path: Path) -> None:
    path = tmp_path / "hb"
    beat(path)
    assert is_fresh(path, 15)


def test_a_file_touched_too_long_ago_is_stale(tmp_path: Path) -> None:
    path = tmp_path / "hb"
    beat(path)
    old = time.time() - 60
    os.utime(path, (old, old))  # set its access and modification times
    assert not is_fresh(path, 15)
    assert is_fresh(path, 120)


def test_a_missing_file_is_not_fresh(tmp_path: Path) -> None:
    assert not is_fresh(tmp_path / "never-written", 15)


@pytest.fixture
def fast_beats(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(heartbeat, "BEAT_INTERVAL_SECONDS", 0.01)


@pytest.mark.usefixtures("fast_beats")
def test_supervise_beats_while_every_thread_is_alive(tmp_path: Path) -> None:
    path = tmp_path / "hb"
    stop = threading.Event()
    worker = threading.Thread(target=stop.wait)
    worker.start()
    supervisor = threading.Thread(target=supervise, args=([worker], path))
    supervisor.start()
    try:
        deadline = time.monotonic() + 5
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert is_fresh(path, 1)
    finally:
        stop.set()
        supervisor.join(timeout=5)
    assert not supervisor.is_alive(), "supervise() returns once the threads finish"


@pytest.mark.usefixtures("fast_beats")
def test_supervise_stops_beating_when_one_thread_dies(tmp_path: Path) -> None:
    """One dead thread of two: the worker is degraded, so the file must go stale."""
    path = tmp_path / "hb"
    stop = threading.Event()
    alive = threading.Thread(target=stop.wait)
    dead = threading.Thread(target=lambda: None)  # finishes at once
    alive.start()
    dead.start()
    dead.join()
    supervisor = threading.Thread(target=supervise, args=([alive, dead], path))
    supervisor.start()
    try:
        time.sleep(0.2)  # many beat intervals
        assert not path.exists()
    finally:
        stop.set()
        supervisor.join(timeout=5)


def test_supervise_without_a_file_only_waits(tmp_path: Path) -> None:
    worker = threading.Thread(target=lambda: None)
    worker.start()
    supervise([worker], None)
    assert list(tmp_path.iterdir()) == []


def test_cli_exit_codes(tmp_path: Path) -> None:
    path = tmp_path / "hb"
    with pytest.raises(SystemExit) as missing:
        main([str(path), "15"])
    assert missing.value.code == 1
    beat(path)
    with pytest.raises(SystemExit) as fresh:
        main([str(path), "15"])
    assert fresh.value.code == 0
    with pytest.raises(SystemExit) as usage:
        main([str(path)])
    assert usage.value.code == 2
