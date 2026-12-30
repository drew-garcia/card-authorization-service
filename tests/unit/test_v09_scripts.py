"""The recovery and performance scripts refuse unsafe targets before using Docker."""

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_restore_drill_rejects_a_non_throwaway_target(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            "bash",
            "scripts/restore_drill.sh",
            "authz_stack",
            "authz",
            str(tmp_path / "backup.dump"),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "restore target must end" in result.stderr


def test_restore_drill_refuses_an_existing_archive(tmp_path: Path) -> None:
    archive = tmp_path / "backup.dump"
    archive.write_bytes(b"existing backup")
    result = subprocess.run(
        ["bash", "scripts/restore_drill.sh", "authz_stack", "fresh_sim", str(archive)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert archive.read_bytes() == b"existing backup"


def test_restore_drill_requires_a_storage_key(tmp_path: Path) -> None:
    env = os.environ.copy()
    env.pop("WEBHOOK_ENCRYPTION_KEY", None)
    env.pop("WEBHOOK_KEY_DIR", None)
    result = subprocess.run(
        [
            "bash",
            "scripts/restore_drill.sh",
            "authz_stack",
            "fresh_sim",
            str(tmp_path / "backup.dump"),
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "WEBHOOK_ENCRYPTION_KEY" in result.stderr


def test_isolated_load_test_requires_explicit_database_and_redis() -> None:
    env = os.environ.copy()
    env.pop("DATABASE_URL", None)
    env.pop("REDIS_URL", None)
    result = subprocess.run(
        ["bash", "scripts/isolated_load_test.sh", "12", "60", "test"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "isolated resources" in result.stderr


def test_isolated_load_test_rejects_the_stack_database() -> None:
    env = os.environ.copy()
    env["DATABASE_URL"] = "postgresql+psycopg://authz:authz@localhost:5433/authz_stack"
    env["REDIS_URL"] = "redis://localhost:6380/14"
    result = subprocess.run(
        ["bash", "scripts/isolated_load_test.sh", "12", "60", "test"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "*_sim" in result.stderr
