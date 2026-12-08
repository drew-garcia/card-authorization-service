"""Fixtures for concurrency tests, which run real servers and workers as processes."""

import functools
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

import httpx
import pytest
from sqlalchemy import Engine

from authz.services.signing import generate_secret

WORKERS = 4
STARTUP_TIMEOUT_SECONDS = 20
# The fake customer checks every delivery's signature with this secret, and
# the endpoints the tests register use it (see customer_endpoint).
CUSTOMER_SECRET = generate_secret()


@pytest.fixture(autouse=True)
def _clean_tables_before_each_test(clean_tables: None) -> None:
    """autouse=True applies this to every test in this folder, so each one
    starts with empty tables."""


@pytest.fixture(autouse=True)
def _flush_redis_before_each_test(flush_redis: None) -> None:
    """The same for the velocity windows in Redis."""


@pytest.fixture(scope="session")
def customer_secret() -> str:
    """The secret the fake customer verifies signatures with."""
    return CUSTOMER_SECRET


def _free_port() -> int:
    """Ask the OS for an unused port by binding to port 0, then release it."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def live_server(live_server_and_log: tuple[str, Path]) -> str:
    """The live server's base URL (see live_server_and_log)."""
    return live_server_and_log[0]


@pytest.fixture(scope="module")
def live_server_log(live_server_and_log: tuple[str, Path]) -> Path:
    """The live server's output file: one JSON log line per line."""
    return live_server_and_log[1]


@pytest.fixture(scope="module")
def live_server_and_log(
    engine: Engine,
    test_database_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    server_env_unreachable_limits: dict[str, str],
) -> Iterator[tuple[str, Path]]:
    """Run the app under `uvicorn --workers 4`; yield its base URL and log file.

    See run_server for how the server is started and stopped. Its velocity
    limits are out of reach (server_env_unreachable_limits), so the balance
    races keep asserting what they always did while every swipe still goes
    through Redis; tests/concurrency/test_velocity_race.py starts its own
    server with the real limits.
    """
    with run_server(
        test_database_url,
        tmp_path_factory,
        workers=WORKERS,
        base_env=server_env_unreachable_limits,
    ) as server:
        yield server


# start_server's type: call it with workers= (and env=) inside a `with`.
StartServer = Callable[..., AbstractContextManager[tuple[str, Path]]]


@pytest.fixture(scope="module")
def start_server(
    engine: Engine,
    test_database_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    server_env_unreachable_limits: dict[str, str],
) -> StartServer:
    """run_server with the test database filled in, for a module's own server.

    functools.partial fixes the first arguments, so a test module writes
    `with start_server(workers=1, env={...}) as (base_url, log_path):`.
    Depending on `engine` makes sure authz_test is migrated first.
    """
    return functools.partial(
        run_server,
        test_database_url,
        tmp_path_factory,
        base_env=server_env_unreachable_limits,
    )


@contextmanager
def run_server(
    database_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    *,
    workers: int,
    env: dict[str, str] | None = None,
    base_env: dict[str, str] | None = None,
) -> Iterator[tuple[str, Path]]:
    """Run the app under `uvicorn --workers N`; yield its base URL and log file.

    Each worker is a separate process with its own connection pool, like a real
    deployment, so requests really do run in parallel against Postgres.
    Callers depend on the `engine` fixture (start_server and
    live_server_and_log do), which makes sure authz_test is migrated before
    the server starts. DATABASE_URL in the environment takes priority over .env, so the workers
    use the test database.

    Server output goes to a file, not a pipe: uvicorn logs a line per request,
    and once an unread pipe's 64 KB buffer fills, every worker blocks on that
    write with its event loop frozen. start_new_session puts the server and
    its workers in their own process group, so they can all be killed at once.
    """
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    log_path = tmp_path_factory.mktemp("live_server") / "uvicorn.log"
    log_file = log_path.open("w")
    # sys.executable is the venv's Python, so this is the same uvicorn as
    # `uv run uvicorn`. Output goes to log_path so it can be shown on failure.
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "authz.main:app",
            "--workers",
            str(workers),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            # As in docker-compose.yml: uvicorn's own lines as JSON too.
            "--log-config",
            "src/authz/uvicorn_log_config.json",
        ],
        # env: extra settings for this server, such as a smaller DB_POOL_SIZE.
        # base_env: the fixture's defaults (Redis, velocity limits); env, a
        # test's own, wins over it.
        env={
            **os.environ,
            "DATABASE_URL": database_url,
            # Off by default here: the race tests fire hundreds of requests at
            # once on purpose, and shedding would turn some into 503s and so
            # lower the concurrency they exist to test. The load shedding
            # tests (test_load_shedding_flood.py) turn it on in `env`.
            "LOAD_SHEDDING_ENABLED": "false",
            **(base_env or {}),
            **(env or {}),
        },
        stdout=log_file,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        _wait_until_ready(proc, base_url, log_path)
        yield base_url, log_path
    finally:
        # SIGTERM: uvicorn shuts its workers down gracefully.
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            # Killing only the parent would orphan the workers, still holding
            # their database connections; kill the whole process group.
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        log_file.close()


def _wait_until_ready(
    proc: subprocess.Popen[bytes], base_url: str, log_path: Path
) -> None:
    """Poll until the server answers, failing fast if the process dies."""
    deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            output = log_path.read_text()
            pytest.fail(f"uvicorn exited with code {proc.returncode}:\n{output}")
        try:
            if httpx.get(f"{base_url}/openapi.json", timeout=1).status_code == 200:
                return
        except httpx.TransportError:
            pass  # not listening yet
        time.sleep(0.1)
    proc.kill()
    output = log_path.read_text()
    pytest.fail(f"uvicorn not ready after {STARTUP_TIMEOUT_SECONDS}s:\n{output}")


@pytest.fixture(scope="module")
def customer_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Run the fake customer as one uvicorn process; yield its base URL.

    One process on purpose: its counters live in memory. Output goes to a
    file for the same reason as live_server's (an unread pipe fills up).
    FAKE_CUSTOMER_SECRET makes it verify every signature, also after a
    POST /config that doesn't mention the secret.
    """
    with run_customer(tmp_path_factory) as base_url:
        yield base_url


# start_customer's type: call it (optionally with env=) inside a `with`.
StartCustomer = Callable[..., AbstractContextManager[str]]


@pytest.fixture
def start_customer(tmp_path_factory: pytest.TempPathFactory) -> StartCustomer:
    """run_customer for a test's own fake customer, with its own environment
    (test_trace_propagation.py points it at a span collector)."""
    return functools.partial(run_customer, tmp_path_factory)


@contextmanager
def run_customer(
    tmp_path_factory: pytest.TempPathFactory, *, env: dict[str, str] | None = None
) -> Iterator[str]:
    """Run the fake customer (see customer_url); yield its base URL."""
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    log_path = tmp_path_factory.mktemp("customer") / "customer.log"
    with log_path.open("w") as log_file:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "authz.simulator.customer:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                # A log line per request would only slow it down.
                "--no-access-log",
            ],
            env={**os.environ, "FAKE_CUSTOMER_SECRET": CUSTOMER_SECRET, **(env or {})},
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            _wait_until_ready(proc, base_url, log_path)
            yield base_url
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
