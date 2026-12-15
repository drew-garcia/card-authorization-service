"""The release version: one number in pyproject.toml, shown everywhere else."""

import tomllib
from importlib.metadata import PackageNotFoundError
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.resources import SERVICE_VERSION

import authz
from authz.main import app
from authz.tracing import make_resource

PYPROJECT = Path(__file__).parents[2] / "pyproject.toml"


def pyproject_version() -> str:
    with PYPROJECT.open("rb") as f:
        return tomllib.load(f)["project"]["version"]


def test_the_package_version_is_the_one_in_pyproject() -> None:
    # Fails if the environment wasn't re-synced after a version bump, too.
    assert authz.__version__ == pyproject_version()


def test_an_uninstalled_source_tree_still_imports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def not_installed(_name: str) -> str:
        raise PackageNotFoundError(_name)

    monkeypatch.setattr(authz, "version", not_installed)
    assert authz.installed_version() == "0+unknown"


def test_openapi_reports_the_release_version() -> None:
    # No `with`: the lifespan (logging, tracing) isn't needed for /openapi.json.
    response = TestClient(app).get("/openapi.json")
    assert response.status_code == 200
    assert response.json()["info"]["version"] == pyproject_version()


def test_spans_carry_the_release_version() -> None:
    resource = make_resource("authz-api")
    assert resource.attributes[SERVICE_VERSION] == pyproject_version()
