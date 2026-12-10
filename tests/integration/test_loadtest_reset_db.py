"""The load test's reset empties every app table and the velocity windows."""

from collections.abc import Callable

import redis
from sqlalchemy import Engine, text

from authz.loadtest.reset import empty_tables, empty_velocity_windows

# The fixtures' types, as in tests/conftest.py.
MakeCard = Callable[[int], str]
MakeHold = Callable[[str, int, int], str]


def test_empty_tables_leaves_no_rows_and_keeps_the_schema(
    engine: Engine, make_card: MakeCard, make_hold: MakeHold
) -> None:
    card = make_card(10_000)
    make_hold(card, 1_000, 0)

    assert empty_tables(engine) > 0

    with engine.connect() as conn:
        for table in ("cards", "authorizations", "holds", "outbox_events"):
            assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 0
        # alembic_version isn't an app table: the database stays migrated.
        assert conn.execute(text("SELECT count(*) FROM alembic_version")).scalar() == 1


def test_empty_velocity_windows(redis_client: redis.Redis, test_redis_url: str) -> None:
    redis_client.set("velocity:some-card", "1")
    assert empty_velocity_windows(test_redis_url) is True
    assert redis_client.dbsize() == 0


def test_empty_velocity_windows_when_redis_is_down() -> None:
    # Nothing listens on port 1: reported, not raised.
    assert empty_velocity_windows("redis://127.0.0.1:1/0") is False
