"""simulate_and_check.sh --reset refuses a database that isn't a throwaway.

The script TRUNCATEs every table on --reset. With the stack's database on
RDS (design-notes/aws-deploy.md) a wrong DATABASE_URL is a real risk, so the
script checks the name before it migrates or connects to anything.
"""

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "simulate_and_check.sh"


def _run(database: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        # Port 1: nothing listens there, so reaching the migrations would
        # fail with a connection error rather than pass by accident.
        "DATABASE_URL": f"postgresql+psycopg://authz:authz@127.0.0.1:1/{database}",
        "REDIS_URL": "redis://127.0.0.1:1/0",
    }
    return subprocess.run(
        [str(SCRIPT), "--reset", "--out", str(tmp_path / "out")],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_reset_refuses_the_dev_database_before_migrating(tmp_path: Path) -> None:
    result = _run("authz", tmp_path)

    assert result.returncode == 2
    assert "refusing to empty database 'authz'" in result.stdout
    assert "== migrating" not in result.stdout
    # Not even the output folder: nothing ran.
    assert not (tmp_path / "out").exists()


def test_reset_lets_a_throwaway_database_through_to_the_migrations(
    tmp_path: Path,
) -> None:
    # Past the guard it migrates, which fails here (nothing on port 1): the
    # point is only that the guard said yes.
    result = _run("authz_sim", tmp_path)

    assert "refusing" not in result.stdout
    assert "== migrating" in result.stdout
    assert result.returncode != 0
