"""The stop-Redis chaos script (failure test 3), without Docker.

The script itself needs Docker (run it by hand: chaos/stop_redis.sh);
these check what can go wrong without it.
"""

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHAOS = ROOT / "chaos"
SCRIPT = CHAOS / "stop_redis.sh"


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
    assert names == ["stop", "kill", "flap", "flush"]


def test_an_unknown_scenario_is_refused_before_touching_docker() -> None:
    result = _run("stop", "unplug-the-datacenter")
    assert result.returncode == 2
    assert "unknown scenario: unplug-the-datacenter" in result.stderr


def test_help_works_from_the_chaos_directory() -> None:
    result = subprocess.run(
        ["./stop_redis.sh", "--help"],
        check=False,
        cwd=CHAOS,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    assert result.stdout.startswith("Failure test 3")
    assert result.stderr == ""


def test_the_simulate_run_leaves_redis_alone() -> None:
    """Without --no-deps, compose would start the stopped Redis again
    (api -> redis is service_healthy), and the outage would end early."""
    text = SCRIPT.read_text()
    assert "compose run --rm --no-deps simulate" in text
    assert "python -m authz.simulator.redis_policy verdict" in text
    # Whatever happens, Redis is left running.
    assert "trap redis_back EXIT" in text
