"""The Postgres latency chaos script (failure test 4), without Docker.

The script itself needs Docker (run it by hand: chaos/pg_latency.sh);
these check what can go wrong without it.
"""

import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHAOS = ROOT / "chaos"
SCRIPT = CHAOS / "pg_latency.sh"


def _run(*args: str, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(SCRIPT), *args],
        check=False,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_the_script_is_executable() -> None:
    assert os.access(SCRIPT, os.X_OK)


def test_list_names_every_scenario_from_any_directory() -> None:
    result = _run("--list", cwd=CHAOS)
    assert result.returncode == 0
    names = [line.split()[0] for line in result.stdout.splitlines()]
    assert names == ["latency-300", "latency-300-up", "locked-cards"]


def test_an_unknown_scenario_is_refused_before_touching_docker() -> None:
    result = _run("latency-300", "unplug-the-datacenter")
    assert result.returncode == 2
    assert "unknown scenario: unplug-the-datacenter" in result.stderr


def test_help_works_from_the_chaos_directory() -> None:
    result = subprocess.run(
        ["./pg_latency.sh", "--help"],
        check=False,
        cwd=CHAOS,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    assert result.stdout.startswith("Failure test 4")
    assert result.stderr == ""


def test_only_the_api_goes_through_the_proxy() -> None:
    """The checker and the simulator's reset must see Postgres directly,
    however slow the API's path is."""
    overlay = (ROOT / "docker-compose.pg-faults.yml").read_text()
    assert "@postgres-proxy:5432/authz_stack" in overlay
    assert "ports:" not in overlay  # the control API stays inside the network
    services = [
        line.strip().rstrip(":")
        for line in overlay.splitlines()
        if line.startswith("  ")
        and not line.startswith("   ")
        and line.strip().endswith(":")
    ]
    assert services == ["postgres-proxy", "api"]


def test_the_proxy_forwards_to_postgres() -> None:
    [proxy] = json.loads((ROOT / "docker/toxiproxy/postgres-proxies.json").read_text())
    assert proxy == {
        "name": "postgres",
        "listen": "0.0.0.0:5432",
        "upstream": "postgres:5432",
        "enabled": True,
    }


def test_the_run_has_stand_in_on_and_leaves_the_stack_alone() -> None:
    text = SCRIPT.read_text()
    assert "compose run --rm --no-deps simulate" in text
    assert "SIM_STAND_IN_LIMIT_CENTS" in text
    assert "python -m authz.simulator.pg_latency verdict" in text
    assert "trap cleanup EXIT" in text
    compose = (ROOT / "docker-compose.yml").read_text()
    assert "--stand-in-limit-cents" in compose and "SIM_STAND_IN_LIMIT_CENTS" in compose


def test_the_api_runs_with_database_timeouts() -> None:
    compose = (ROOT / "docker-compose.yml").read_text()
    assert "DB_LOCK_TIMEOUT_MS: ${DB_LOCK_TIMEOUT_MS:-2000}" in compose
    assert "DB_STATEMENT_TIMEOUT_MS: ${DB_STATEMENT_TIMEOUT_MS:-5000}" in compose
    assert (
        "DB_IDLE_IN_TRANSACTION_TIMEOUT_MS: ${DB_IDLE_IN_TRANSACTION_TIMEOUT_MS:-10000}"
        in compose
    )
