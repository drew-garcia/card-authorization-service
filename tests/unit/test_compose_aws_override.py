"""docker-compose.aws.yml: the stack with Postgres on RDS (design-notes/aws-deploy.md).

These render the merged configuration with `docker compose config` (no
container starts), so the override can't drift from docker-compose.yml
unnoticed: a renamed service or a new database user in the base file shows
up here, not on a paid EC2 instance.
"""

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
STACK_ENV = ROOT / "docker" / "aws" / "stack.env"

# Every service that connects to Postgres, in either profile.
DB_SERVICES = [
    "migrate",
    "api",
    "delivery",
    "hold-expiry",
    "simulate",
    "simulate-stand-in",
]

pytestmark = pytest.mark.skipif(
    shutil.which("docker") is None, reason="needs the docker compose CLI"
)


def _config(tmp_path: Path, secrets: str) -> subprocess.CompletedProcess[str]:
    env_file = tmp_path / "aws.env"
    env_file.write_text(STACK_ENV.read_text() + secrets)
    return subprocess.run(
        [
            "docker",
            "compose",
            # Only this file: a developer's own .env must not leak in.
            "--env-file",
            str(env_file),
            "-f",
            "docker-compose.yml",
            "-f",
            "docker-compose.aws.yml",
            "--profile",
            "sim",
            "config",
            "--format",
            "json",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.fixture
def services(tmp_path: Path) -> dict[str, Any]:
    result = _config(
        tmp_path,
        "POSTGRES_PASSWORD=pw\nGRAFANA_ADMIN_PASSWORD=x\n"
        "RDS_ENDPOINT=db.example.internal\n",
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)["services"]


def test_no_postgres_container_and_nothing_waits_for_one(
    services: dict[str, Any],
) -> None:
    assert "postgres" not in services
    assert "stack-db" not in services
    for name, service in services.items():
        assert "postgres" not in service.get("depends_on", {}), name
        assert "stack-db" not in service.get("depends_on", {}), name


@pytest.mark.parametrize("name", DB_SERVICES)
def test_every_database_client_uses_rds_with_a_verified_certificate(
    services: dict[str, Any], name: str
) -> None:
    service = services[name]
    url = service["environment"]["DATABASE_URL"]
    assert url.startswith(
        "postgresql+psycopg://authz:pw@db.example.internal:5432/authz_stack?"
    )
    assert "sslmode=verify-full" in url
    assert "sslrootcert=/etc/rds-ca/global-bundle.pem" in url
    targets = [v["target"] for v in service.get("volumes", [])]
    assert "/etc/rds-ca/global-bundle.pem" in targets


def test_connections_fit_a_db_t4g_micro(services: dict[str, Any]) -> None:
    # Worst case if every pool fills, against ~80 max_connections minus the
    # 3 RDS reserves. Each API worker: its pool plus 2 for /metrics
    # (authz/db.py). Delivery and hold-expiry: settings.py's pool of 10
    # unless the service sets one. Checker 15 (SQLAlchemy's default 5+10),
    # simulator and migrate 2.
    command = services["api"]["command"]
    workers = int(next(a for a in command if a.startswith("--workers=")).split("=")[1])
    api_pool = int(services["api"]["environment"]["DB_POOL_SIZE"])
    api_overflow = int(services["api"]["environment"]["DB_MAX_OVERFLOW"])

    def pool(name: str) -> int:
        return int(services[name]["environment"].get("DB_POOL_SIZE", 10))

    delivery = pool("delivery") * int(services["delivery"]["deploy"]["replicas"])
    total = (
        workers * (api_pool + api_overflow + 2)
        + delivery
        + pool("hold-expiry")
        + 15
        + 2
    )
    assert total <= 70, total


def test_a_missing_secret_stops_compose_instead_of_an_empty_password(
    tmp_path: Path,
) -> None:
    result = _config(tmp_path, "GRAFANA_ADMIN_PASSWORD=x\nRDS_ENDPOINT=db\n")
    assert result.returncode != 0
    assert "POSTGRES_PASSWORD" in result.stderr
