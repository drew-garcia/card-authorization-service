"""The delivery chaos script and the compose settings it relies on.

The script itself needs Docker (run it by hand: chaos/kill_delivery_worker.sh);
these check what can go wrong without it. Text scans, like
test_compose_ports.py: the project has no YAML parser.
"""

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "chaos" / "kill_delivery_worker.sh"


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
    """--list needs no Docker, and the script finds the repo from chaos/."""
    result = _run("--list", cwd=SCRIPT.parent)
    assert result.returncode == 0
    names = [line.split()[0] for line in result.stdout.splitlines()]
    assert names == ["kill", "kill-all", "pause"]


def test_an_unknown_scenario_is_refused_before_touching_docker() -> None:
    result = _run("kill", "reboot-the-world")
    assert result.returncode == 2
    assert "unknown scenario: reboot-the-world" in result.stderr


def test_the_receiver_delay_defaults_to_none_in_the_stack() -> None:
    """Only the chaos run slows the receiver; every other run gets 0."""
    lines = [
        line.strip() for line in (ROOT / "docker-compose.yml").read_text().splitlines()
    ]
    assert "FAKE_CUSTOMER_DELAY_MS: ${FAKE_CUSTOMER_DELAY_MS:-0}" in lines


def test_the_simulate_run_does_not_restart_a_killed_worker() -> None:
    """Without --no-deps, compose would start the killed worker again itself
    (simulate depends on delivery being healthy), and the test would
    measure compose, not the restart."""
    text = SCRIPT.read_text()
    assert "compose run --rm --no-deps simulate" in text
    assert "--no-deps -T --entrypoint" in text
