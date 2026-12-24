"""Input checks run before the command connects to a database."""

import os
import secrets
from pathlib import Path

import pytest

from authz.rekey_webhooks import main


@pytest.fixture(autouse=True)
def no_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected() -> None:
        pytest.fail("Invalid arguments reached the database")

    monkeypatch.setattr("authz.rekey_webhooks.get_engine", unexpected)


@pytest.mark.parametrize("args", [[], ["--apply"], ["--verify", "--apply"], ["--app"]])
def test_invalid_flags_exit_before_connecting(args: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(args)
    assert exc.value.code == 2


def test_bad_or_duplicate_key_never_echoed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "key"
    args = ["--apply", "--key-file", str(path)]
    assert main(args) == 2
    for value in [
        secrets.token_hex(31),
        secrets.token_hex(33),
        os.environ["WEBHOOK_ENCRYPTION_KEY"].upper(),
    ]:
        path.write_text(value + "\n")
        assert main(args) == 2
        out, err = capsys.readouterr()
        assert value not in out + err
