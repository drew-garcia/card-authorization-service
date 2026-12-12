"""The database timeouts, on real Postgres (design-notes/bugs.md, "Failure test 4").

The API runs with lock_timeout and statement_timeout in Compose
(docker-compose.yml). These tests build the app's own engine
(db.get_engine) with short ones, and check that:

- a swipe stuck behind another transaction's row lock gets a 503 with
  Retry-After soon after lock_timeout, writes nothing, and is approved
  once when sent again after the lock is gone;
- statement_timeout cancels a long statement, and the connection stays
  usable (the pool keeps it);
- idle_in_transaction_session_timeout ends a session that sat in an open
  transaction, releasing its locks;
- connect_timeout gives up on a server that accepts and never answers.
"""

import socket
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlmodel import Session

from authz.api.errors import DATABASE_TIMEOUT_DETAIL
from authz.db import connect_args, dispose_engine, get_engine, get_session
from authz.main import app
from authz.settings import get_settings

MakeCard = Callable[[int], str]
JsonLogs = Callable[[], list[dict[str, Any]]]

LOCK_TIMEOUT_MS = 300
STATEMENT_TIMEOUT_MS = 500
# Must outlast delivery_timeout_seconds (5 s), or the settings refuse it.
IDLE_TIMEOUT_MS = 5_500


@pytest.fixture
def app_engine(
    monkeypatch: pytest.MonkeyPatch,
    test_database_url: str,
    engine: Engine,  # authz_test, migrated
) -> Iterator[Engine]:
    """The app's own engine, with short server-side timeouts."""
    monkeypatch.setenv("DATABASE_URL", test_database_url)
    monkeypatch.setenv("DB_LOCK_TIMEOUT_MS", str(LOCK_TIMEOUT_MS))
    monkeypatch.setenv("DB_STATEMENT_TIMEOUT_MS", str(STATEMENT_TIMEOUT_MS))
    monkeypatch.setenv("DB_IDLE_IN_TRANSACTION_TIMEOUT_MS", str(IDLE_TIMEOUT_MS))
    get_settings.cache_clear()
    dispose_engine()
    yield get_engine()
    dispose_engine()
    get_settings.cache_clear()


@pytest.fixture
def timed_client(client: TestClient, app_engine: Engine) -> TestClient:
    """`client`, but its requests use the engine with the timeouts."""

    def timed_session() -> Iterator[Session]:
        with Session(app_engine) as s:
            yield s

    app.dependency_overrides[get_session] = timed_session
    return client  # `client` clears the overrides when the test ends


def _swipe(card_id: str) -> dict[str, Any]:
    return {
        "network_request_id": "net-lock-timeout-1",
        "card_id": card_id,
        "amount_cents": 2_500,
        "currency": "USD",
        "merchant_name": "Corner Coffee",
        "merchant_category_code": "5814",
    }


def test_the_session_settings_reach_postgres(app_engine: Engine) -> None:
    with app_engine.connect() as c:
        assert c.execute(text("SHOW lock_timeout")).scalar_one() == "300ms"
        assert c.execute(text("SHOW statement_timeout")).scalar_one() == "500ms"
        assert (
            c.execute(text("SHOW idle_in_transaction_session_timeout")).scalar_one()
            == "5500ms"
        )


def test_a_swipe_behind_a_held_row_lock_is_a_quick_503_and_writes_nothing(
    timed_client: TestClient,
    make_card: MakeCard,
    engine: Engine,
    json_logs: JsonLogs,
) -> None:
    card_id = make_card(10_000)
    with engine.connect() as holder:
        # Another transaction holds the card's row, as a slow capture would.
        holder.execute(
            text("SELECT 1 FROM cards WHERE id = :id FOR UPDATE"), {"id": card_id}
        )
        started = time.monotonic()
        response = timed_client.post("/authorizations", json=_swipe(card_id))
        elapsed = time.monotonic() - started
        holder.rollback()

    assert response.status_code == 503
    assert response.json() == {"detail": DATABASE_TIMEOUT_DETAIL}
    assert response.headers["retry-after"] == "1"
    assert response.headers["x-request-id"]
    # Waited about lock_timeout, not until the holder let go.
    assert LOCK_TIMEOUT_MS / 1000 <= elapsed < 2.0
    timeouts = [line for line in json_logs() if line["msg"] == "database timeout"]
    assert len(timeouts) == 1
    assert timeouts[0]["sqlstate"] == "55P03"
    assert not [line for line in json_logs() if line["msg"] == "request failed"]

    # Nothing was written: no authorization, the balance untouched.
    with engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM authorizations")).scalar_one() == 0
        assert c.execute(text("SELECT count(*) FROM outbox_events")).scalar_one() == 0
        balance = c.execute(
            text("SELECT available_cents FROM cards WHERE id = :id"), {"id": card_id}
        ).scalar_one()
    assert balance == 10_000

    # The 503 promised a retry is safe: the same swipe is approved, once.
    again = timed_client.post("/authorizations", json=_swipe(card_id))
    assert again.status_code == 200
    assert again.json()["decision"] == "approved"
    with engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM authorizations")).scalar_one() == 1
        balance = c.execute(
            text("SELECT available_cents FROM cards WHERE id = :id"), {"id": card_id}
        ).scalar_one()
    assert balance == 7_500


def test_statement_timeout_cancels_and_the_connection_survives(
    app_engine: Engine,
) -> None:
    with app_engine.connect() as c:
        with pytest.raises(OperationalError) as caught:
            c.execute(text("SELECT pg_sleep(5)"))
        assert getattr(caught.value.orig, "sqlstate", None) == "57014"
        assert not caught.value.connection_invalidated
        c.rollback()
        assert c.execute(text("SELECT 1")).scalar_one() == 1


def test_an_idle_transaction_is_ended_and_its_locks_released(
    app_engine: Engine, make_card: MakeCard, engine: Engine
) -> None:
    card_id = make_card(10_000)
    stuck = app_engine.connect()
    try:
        # A client that took a row lock and then hung, sending nothing.
        stuck.execute(
            text("SELECT 1 FROM cards WHERE id = :id FOR UPDATE"), {"id": card_id}
        )
        time.sleep(IDLE_TIMEOUT_MS / 1000 + 1.0)
        with engine.connect() as other:
            # NOWAIT: fails at once if the row were still locked.
            other.execute(
                text("SELECT 1 FROM cards WHERE id = :id FOR UPDATE NOWAIT"),
                {"id": card_id},
            )
            other.rollback()
        # Postgres ended the session: idle_in_transaction_session_timeout
        # (25P03, which psycopg raises as an InternalError).
        with pytest.raises(DBAPIError) as caught:
            stuck.execute(text("SELECT 1"))
        assert getattr(caught.value.orig, "sqlstate", None) == "25P03"
    finally:
        stuck.invalidate()
        stuck.close()


@pytest.fixture
def silent_server() -> Iterator[int]:
    """A TCP port that accepts connections and never says a word."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    accepted: list[socket.socket] = []
    stop = threading.Event()

    def accept() -> None:
        listener.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
                accepted.append(conn)
            except TimeoutError:
                continue

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    yield listener.getsockname()[1]
    stop.set()
    thread.join()
    for conn in accepted:
        conn.close()
    listener.close()


def test_connect_timeout_gives_up_on_a_server_that_never_answers(
    silent_server: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql+psycopg://user:pass@127.0.0.1:1/none"
    )
    get_settings.cache_clear()
    try:
        args = connect_args(get_settings())
    finally:
        get_settings.cache_clear()
    assert args["connect_timeout"] == 3
    silent = create_engine(
        f"postgresql+psycopg://user:pass@127.0.0.1:{silent_server}/none",
        connect_args=args,
    )
    started = time.monotonic()
    with pytest.raises(OperationalError):
        silent.connect()
    elapsed = time.monotonic() - started
    silent.dispose()
    assert 2.5 <= elapsed < 8.0
