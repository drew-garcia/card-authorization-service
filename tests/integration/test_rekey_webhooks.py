"""Offline storage-key rotation against real PostgreSQL, including rollback."""

import os
import secrets
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import Engine, text
from sqlmodel import Session

from authz import rekey_webhooks
from authz.schemas import WebhookEndpointCreated
from authz.services.webhook_secrets import WebhookCipher, get_webhook_cipher
from authz.services.webhooks import finish_rotation, start_rotation

MakeEndpoint = Callable[[], WebhookEndpointCreated]


@pytest.fixture
def cli(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Callable[[list[str]], int]:
    # As for the API integration tests, point the command at authz_test.
    monkeypatch.setattr(rekey_webhooks, "get_engine", lambda: engine)
    return rekey_webhooks.main


@pytest.fixture
def key_file(tmp_path: Path) -> Path:
    path = tmp_path / "replacement"
    path.write_text(secrets.token_hex(32) + "\n")
    return path


def stored(engine: Engine) -> dict[UUID, tuple[str, str | None]]:
    with engine.connect() as conn:
        return {
            row.id: (row.secret, row.pending_secret)
            for row in conn.execute(
                text("SELECT id, secret, pending_secret FROM webhook_endpoints")
            )
        }


def test_dry_run_apply_verify_and_restore(
    engine: Engine,
    make_endpoint: MakeEndpoint,
    cli: Callable[[list[str]], int],
    key_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # One untouched endpoint and one with both an earlier promotion and a
    # pending signing-key rotation. All three secrets must survive unchanged.
    first, second = make_endpoint(), make_endpoint()
    with Session(engine) as session:
        active = start_rotation(session, second.id)
        finish_rotation(session, second.id, active.rotation_id, complete=True)
        pending = start_rotation(session, second.id)
    before = stored(engine)
    args = ["--key-file", str(key_file)]
    assert cli(["--verify"]) == 0
    assert cli(args) == 0
    assert stored(engine) == before
    assert cli([*args, "--apply"]) == 0
    after = stored(engine)
    assert all(after[eid] != before[eid] for eid in before)
    assert cli(["--verify"]) == 1
    assert cli([*args, "--verify"]) == 0
    assert cli([*args, "--apply"]) == 1
    assert stored(engine) == after

    key = key_file.read_text().strip()
    new = WebhookCipher(bytes.fromhex(key))
    assert new.decrypt(after[first.id][0], first.id, None) == first.secret
    assert after[first.id][1] is None
    current, staged = after[second.id]
    assert staged is not None
    assert new.decrypt(current, second.id, active.rotation_id) == active.secret
    assert new.decrypt(staged, second.id, pending.rotation_id) == pending.secret
    assert (
        rekey_webhooks.process_endpoints(engine, new, get_webhook_cipher(), apply=True)
        == 2
    )
    assert cli(["--verify"]) == 0
    with Session(engine) as session:
        finish_rotation(session, second.id, pending.rotation_id, complete=True)
    out, err = capsys.readouterr()
    for value in (
        first.secret,
        active.secret,
        pending.secret,
        key,
        os.environ["WEBHOOK_ENCRYPTION_KEY"],
    ):
        assert value not in out + err


def test_bad_last_row_rolls_back_earlier_writes(
    engine: Engine,
    make_endpoint: MakeEndpoint,
    cli: Callable[[list[str]], int],
    key_file: Path,
) -> None:
    first, last = sorted([make_endpoint().id, make_endpoint().id])
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE webhook_endpoints SET secret = 'enc:v1:broken' WHERE id = :id"
            ),
            {"id": last},
        )
    before = stored(engine)
    assert cli(["--key-file", str(key_file), "--apply"]) == 1
    assert first in before
    assert stored(engine) == before


def test_busy_endpoint_table_is_refused(
    engine: Engine,
    make_endpoint: MakeEndpoint,
    cli: Callable[[list[str]], int],
    key_file: Path,
) -> None:
    make_endpoint()
    before = stored(engine)
    with engine.begin() as writer:
        writer.execute(text("LOCK TABLE webhook_endpoints IN ROW EXCLUSIVE MODE"))
        assert cli(["--key-file", str(key_file), "--apply"]) == 1
    assert stored(engine) == before


def test_empty_table_reports_no_verification(
    cli: Callable[[list[str]], int], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli(["--verify"]) == 3
    assert "No endpoints" in capsys.readouterr().err


def test_command_accepts_a_key_on_stdin(
    test_database_url: str, make_endpoint: MakeEndpoint, engine: Engine
) -> None:
    endpoint = make_endpoint()
    before = stored(engine)
    replacement = secrets.token_hex(32)
    proc = subprocess.run(
        [sys.executable, "-m", "authz.rekey_webhooks", "--key-file", "-"],
        check=False,
        input=replacement + "\n",
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "DATABASE_URL": test_database_url},
    )
    assert proc.returncode == 0
    assert "Dry run passed" in proc.stdout
    assert replacement not in proc.stdout + proc.stderr
    assert endpoint.secret not in proc.stdout + proc.stderr
    assert stored(engine) == before


def test_rekeys_every_row_across_cursor_batches(
    engine: Engine,
    make_endpoint: MakeEndpoint,
    cli: Callable[[list[str]], int],
    key_file: Path,
) -> None:
    for _ in range(101):
        make_endpoint()
    before = stored(engine)
    args = ["--key-file", str(key_file)]
    assert cli([*args, "--apply"]) == 0
    after = stored(engine)
    assert before.keys() == after.keys()
    assert all(after[id_] != before[id_] for id_ in before)
    assert cli([*args, "--verify"]) == 0
