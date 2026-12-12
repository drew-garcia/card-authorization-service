"""The Postgres restart chaos script, without Docker.

The script itself needs Docker (run it by hand: chaos/restart_postgres.sh);
these check what can go wrong without it.
"""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHAOS = ROOT / "chaos"
SCRIPT = CHAOS / "restart_postgres.sh"


def _run(
    script: Path, *args: str, cwd: Path = ROOT
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(script), *args],
        check=False,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_the_script_is_executable() -> None:
    assert os.access(SCRIPT, os.X_OK)


def test_list_names_every_scenario_from_any_directory() -> None:
    result = _run(SCRIPT, "--list", cwd=CHAOS)
    assert result.returncode == 0
    names = [line.split()[0] for line in result.stdout.splitlines()]
    assert names == [
        "restart",
        "stop",
        "kill",
        "pause",
        "restart-no-preping",
        "idle-restart",
        "idle-restart-no-preping",
    ]


def test_an_unknown_scenario_is_refused_before_touching_docker() -> None:
    result = _run(SCRIPT, "restart", "drop-the-database")
    assert result.returncode == 2
    assert "unknown scenario: drop-the-database" in result.stderr


@pytest.mark.parametrize("name", ["restart_postgres.sh", "kill_delivery_worker.sh"])
def test_help_works_from_the_chaos_directory(name: str) -> None:
    """--help reads the script's own header after it has cd'd to the repo;
    run as ./<script> from chaos/, a relative $0 used to point nowhere."""
    result = subprocess.run(
        [f"./{name}", "--help"],
        check=False,
        cwd=CHAOS,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    assert result.stdout.startswith("Failure test")
    assert result.stderr == ""


def test_the_api_pre_ping_can_be_switched_off_for_the_control() -> None:
    """The control scenario sets DB_POOL_PRE_PING=false on `compose up`;
    that only reaches the API if compose interpolates it."""
    compose = (ROOT / "docker-compose.yml").read_text()
    assert "DB_POOL_PRE_PING: ${DB_POOL_PRE_PING:-true}" in compose


def test_the_simulate_run_does_not_touch_the_stack() -> None:
    text = SCRIPT.read_text()
    assert "compose run --rm --no-deps simulate" in text
    assert "--mode restart" in text
