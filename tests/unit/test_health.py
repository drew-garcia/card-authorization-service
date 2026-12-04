"""/readyz turns 503 when the database can't be reached; /healthz doesn't care.

No Postgres needed: the session points at a port nothing listens on, so the
first query fails to connect, as it would during a database outage.
"""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, create_engine

from authz.db import get_session
from authz.main import app

# Port 1 on localhost: the connection is refused at once. connect_timeout
# keeps the test quick on a machine where it would hang instead.
UNREACHABLE_URL = (
    "postgresql+psycopg://nobody:nothing@127.0.0.1:1/none?connect_timeout=2"
)


@pytest.fixture
def client_without_database() -> Iterator[TestClient]:
    engine = create_engine(UNREACHABLE_URL)

    def broken_session() -> Iterator[Session]:
        with Session(engine) as s:
            yield s

    app.dependency_overrides[get_session] = broken_session
    yield TestClient(app)
    app.dependency_overrides.clear()
    engine.dispose()


def test_readyz_is_503_without_a_database(client_without_database: TestClient) -> None:
    response = client_without_database.get("/readyz")
    assert response.status_code == 503
    assert response.json() == {"status": "database unavailable"}


def test_healthz_is_ok_without_a_database(client_without_database: TestClient) -> None:
    assert client_without_database.get("/healthz").status_code == 200
