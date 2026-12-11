"""The API freezes its startup objects out of the garbage collector.

design-notes/optimization-pass.md, change 5: a full collection walked every
startup object and paused a worker for ~100 ms under load.
"""

import asyncio
import gc
import weakref
from collections.abc import Iterator

import pytest

import authz.main as app_main  # the module; `from authz import main` is a function
from authz.settings import get_settings

DUMMY_URL = "postgresql+psycopg://user:pass@localhost:1/none"


@pytest.fixture(autouse=True)
def _unfrozen() -> Iterator[None]:
    """Leave the test process's collector as it was found.

    Frozen objects are never collected, so a test that froze the pytest
    process's objects and left them frozen would leak them for the rest of
    the run.
    """
    gc.unfreeze()
    yield
    gc.unfreeze()


def test_freeze_moves_live_objects_out_of_collection() -> None:
    assert gc.get_freeze_count() == 0
    app_main.freeze_startup_objects()
    # Every object alive at startup: thousands in any Python process.
    assert gc.get_freeze_count() > 1_000


def test_garbage_from_startup_is_collected_not_frozen() -> None:
    class Node:
        other: "Node | None" = None

    # A reference cycle with nothing else pointing at it: garbage only the
    # cycle collector can free. A weakref watches it without keeping it alive.
    a, b = Node(), Node()
    a.other, b.other = b, a
    watcher = weakref.ref(a)
    del a, b
    assert watcher() is not None  # not freed yet: a cycle needs the collector

    app_main.freeze_startup_objects()

    # Freed by the collect() before the freeze, not frozen forever.
    assert watcher() is None


def _run_lifespan() -> None:
    """Enter and leave the app's lifespan once, as one worker's startup would."""

    async def once() -> None:
        async with app_main.lifespan(app_main.app):
            pass

    asyncio.run(once())


@pytest.mark.parametrize(("setting", "frozen"), [("true", True), ("false", False)])
def test_the_lifespan_freezes_only_when_the_setting_is_on(
    monkeypatch: pytest.MonkeyPatch, setting: str, frozen: bool
) -> None:
    calls: list[None] = []
    monkeypatch.setattr(app_main, "freeze_startup_objects", lambda: calls.append(None))
    # The lifespan's other work would reconfigure this pytest process.
    monkeypatch.setattr(app_main, "configure_logging", lambda _level: None)
    monkeypatch.setattr(app_main, "configure_tracing_from", lambda *_args: None)
    monkeypatch.setattr(app_main, "shutdown_tracing", lambda: None)
    monkeypatch.setattr(app_main.metrics, "mark_process_dead", lambda _pid: None)
    monkeypatch.setenv("DATABASE_URL", DUMMY_URL)
    monkeypatch.setenv("GC_FREEZE_AT_STARTUP", setting)
    get_settings.cache_clear()
    try:
        _run_lifespan()
    finally:
        get_settings.cache_clear()
    assert calls == ([None] if frozen else [])


def test_freezing_is_on_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GC_FREEZE_AT_STARTUP", raising=False)
    monkeypatch.setenv("DATABASE_URL", DUMMY_URL)
    get_settings.cache_clear()
    try:
        assert get_settings().gc_freeze_at_startup is True
    finally:
        get_settings.cache_clear()
