"""The guard that keeps the load test's reset away from the dev database."""

import pytest

from authz.loadtest.reset import is_throwaway_database, main


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("postgresql+psycopg://authz:pw@postgres:5432/authz_stack", True),
        ("postgresql+psycopg://authz:pw@localhost:5433/authz_test", True),
        # The dev database, and names that only contain the suffix.
        ("postgresql+psycopg://authz:pw@localhost:5433/authz", False),
        ("postgresql+psycopg://authz:pw@localhost:5433/authz_stack_backup", False),
        ("postgresql+psycopg://authz:pw@localhost:5433/", False),
    ],
)
def test_is_throwaway_database(url: str, expected: bool) -> None:
    assert is_throwaway_database(url) is expected


def test_main_refuses_the_dev_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from authz.settings import get_settings

    monkeypatch.setenv(
        "DATABASE_URL", "postgresql+psycopg://authz:authz@localhost:5433/authz"
    )
    get_settings.cache_clear()
    try:
        # Returns before connecting to anything.
        assert main([]) == 2
    finally:
        get_settings.cache_clear()
    assert "refusing to empty database 'authz'" in capsys.readouterr().out
