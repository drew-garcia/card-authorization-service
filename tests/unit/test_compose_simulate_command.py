"""The compose `simulate` service's command: which flags reach the script.

The command is a bash one-liner inside docker-compose.yml. These tests run
it for real, with bash, against a stub simulate_and_check.sh that prints its
arguments, so no Docker is needed.
"""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "docker-compose.yml"

# The variables compose sets for the service when the shell sets none.
DEFAULTS = {
    "SIM_SECONDS": "10",
    "SIM_SEED": "20261204",
    "SIM_RATE": "",
    "SIM_CARDS": "",
    "SIM_MIGRATIONS_BASE": "",
    "SIM_STAND_IN_LIMIT_CENTS": "",
    "SIM_RUN_NAME": "compose",
    "SIM_DELIVERY_TIMEOUT": "120",
    "SIM_EXTRA_ARGS": "",
    "HOST_UID": str(os.getuid()),
    "HOST_GID": str(os.getgid()),
}


def _command() -> str:
    service = yaml.safe_load(COMPOSE.read_text())["services"]["simulate"]
    shell, flag, script = service["command"]
    assert (shell, flag) == ("bash", "-c")
    # $$ is compose's escape for a literal $.
    return script.replace("$$", "$")


def _run(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    stub = tmp_path / "scripts" / "simulate_and_check.sh"
    stub.parent.mkdir(exist_ok=True)
    # One argument per line, so a flag split in two would show.
    stub.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$@"\n')
    stub.chmod(0o755)
    return subprocess.run(
        ["bash", "-c", _command()],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], **DEFAULTS, **env},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _after(args: list[str], flag: str) -> str:
    return args[args.index(flag) + 1]


def test_defaults_keep_the_folder_the_chaos_scripts_read(tmp_path: Path) -> None:
    result = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    args = result.stdout.splitlines()
    assert _after(args, "--out") == "simulator-runs/compose"
    assert _after(args, "--delivery-timeout") == "120"
    # Nothing after the --: the simulator runs with its own defaults.
    assert args[-1] == "--"
    assert "--rate" not in args


def test_a_long_run_gets_its_own_folder_timeout_and_flags(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        SIM_RUN_NAME="long/r100k",
        SIM_DELIVERY_TIMEOUT="900",
        SIM_RATE="25",
        SIM_CARDS="3500",
        SIM_EXTRA_ARGS="--final-check-seconds 120  --drain-seconds 30",
    )
    assert result.returncode == 0, result.stderr
    args = result.stdout.splitlines()
    assert _after(args, "--out") == "simulator-runs/long/r100k"
    assert _after(args, "--delivery-timeout") == "900"
    assert (_after(args, "--rate"), _after(args, "--cards")) == ("25", "3500")
    sim = args[args.index("--") + 1 :]
    assert sim == ["--final-check-seconds", "120", "--drain-seconds", "30"]


def test_stand_in_and_extra_flags_go_to_the_simulator_together(
    tmp_path: Path,
) -> None:
    result = _run(
        tmp_path,
        SIM_STAND_IN_LIMIT_CENTS="5000",
        SIM_EXTRA_ARGS="--final-check-seconds 60",
    )
    assert result.returncode == 0, result.stderr
    args = result.stdout.splitlines()
    sim = args[args.index("--") + 1 :]
    assert sim == [
        "--stand-in-limit-cents",
        "5000",
        "--final-check-seconds",
        "60",
    ]


@pytest.mark.parametrize(
    "name", ["../etc", "/abs", "a b", "a/b/c", "a/../b", "", "x;rm"]
)
def test_a_run_name_that_could_leave_simulator_runs_is_refused(
    tmp_path: Path, name: str
) -> None:
    """The container runs as root and chowns the folder afterwards."""
    result = _run(tmp_path, SIM_RUN_NAME=name)
    assert result.returncode == 2
    assert "SIM_RUN_NAME must be a plain folder name" in result.stderr
    assert result.stdout == ""  # the script never ran
