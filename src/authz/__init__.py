"""Card authorization service: approves or declines card swipes in real time."""

from importlib.metadata import PackageNotFoundError, version

DISTRIBUTION = "card-authorization-service"


def installed_version() -> str:
    """The version in pyproject.toml, read from the installed package's metadata.

    `uv sync` installs the project, so the metadata is there in every normal
    run (and in the Docker image). Reading it instead of repeating the number
    here keeps pyproject.toml the only place a release changes it.
    """
    try:
        return version(DISTRIBUTION)
    except PackageNotFoundError:  # run from a source tree that isn't installed
        return "0+unknown"


__version__ = installed_version()
