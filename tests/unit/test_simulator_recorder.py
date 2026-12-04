"""The simulator's JSONL log and command line."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from simulator.cli import config_from_args, main
from simulator.recorder import Recorder


def test_every_line_is_one_json_object(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "run.jsonl"  # the folder is created
    with Recorder(path) as r:
        r.run_started(run_id="abcd1234", seed=1)
        r.attempt(
            kind="capture",
            network_id="sim-abcd1234-cap-1",
            attempt=1,
            method="POST",
            path="/captures",
            request={"amount_cents": 5},
            status=200,
            response={"released_cents": 0},
            error=None,
            latency_ms=12.345,
            queued_ms=0.0,
        )
        r.summary({"violations": []})
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert [line["type"] for line in lines] == ["run", "attempt", "summary"]
    attempt = lines[1]
    assert set(attempt) == {
        "type",
        "ts",
        "elapsed_ms",
        "kind",
        "network_id",
        "attempt",
        "method",
        "path",
        "request",
        "status",
        "response",
        "error",
        "latency_ms",
        "queued_ms",
    }
    assert attempt["latency_ms"] == 12.3
    assert attempt["request"] == {"amount_cents": 5}


def test_flags_reach_the_config() -> None:
    config = config_from_args(
        [
            "--cards",
            "100",
            "--rate",
            "50",
            "--seconds",
            "60",
            "--settle-delay",
            "1",
            "3",
        ]
    )
    assert (config.cards, config.rate, config.seconds) == (100, 50, 60)
    assert (config.settle_delay_min, config.settle_delay_max) == (1, 3)
    assert config.timeout == 1.0


def test_bad_flags_exit_2(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--rate", "0"])
    assert exc.value.code == 2
    assert "--rate must be positive" in capsys.readouterr().err


def test_an_unreachable_api_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Port 9 (discard) on localhost: nothing listens there, so it's refused.
    with pytest.raises(SystemExit) as exc:
        main(["--base-url", "http://127.0.0.1:9", "--out", str(tmp_path / "x.jsonl")])
    assert exc.value.code == 2
    assert "isn't answering" in capsys.readouterr().err


def test_the_simulator_script_is_installed() -> None:
    """`uv run simulator` runs this script from the venv's bin folder."""
    script = Path(sys.executable).parent / "simulator"
    result = subprocess.run(
        [str(script), "--help"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert "--rate" in result.stdout
