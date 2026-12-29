"""Server provisioning and client credential isolation."""

import json
import os
import secrets
from pathlib import Path

import httpx
import pytest

from authz.settings import AccessSettings
from authz.simulator.stack import register_receiver


def test_invalid_configuration_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    for role in ("ADMIN", "NETWORK", "READER", "WEBHOOK"):
        monkeypatch.delenv(f"API_{role}_KEY")
    with pytest.raises(ValueError, match="at least one"):
        AccessSettings().credentials()
    for invalid in ("", "short", "x" * 129, "a b" * 15):
        monkeypatch.setenv("API_NETWORK_KEY", invalid)
        with pytest.raises(ValueError, match="Invalid API key"):
            AccessSettings().credentials()
    key = secrets.token_urlsafe(32)
    monkeypatch.setenv("API_NETWORK_KEY", key)
    assert set(AccessSettings().credentials()) == {"network"}
    assert key not in repr(AccessSettings())
    monkeypatch.setenv("API_READER_KEY", key)
    with pytest.raises(ValueError, match="distinct"):
        AccessSettings().credentials()


def test_registration_never_sends_api_key_to_receiver() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api":
            assert request.headers["authorization"] == "Bearer " + os.environ["API_KEY"]
            return httpx.Response(201, json={"id": "registered", "secret": "signing"})
        assert "authorization" not in request.headers
        return httpx.Response(204)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        assert (
            register_receiver(client, "http://api", "http://receiver") == "registered"
        )


def test_file_only_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    for role in ("ADMIN", "NETWORK", "READER", "WEBHOOK"):
        monkeypatch.delenv(f"API_{role}_KEY")
    path = tmp_path / "clients.json"
    monkeypatch.setenv("API_CLIENTS_FILE", str(path))
    key = secrets.token_urlsafe(32)
    path.write_text(json.dumps([{"id": "issuer-1", "role": "network", "key": key}]))
    clients = AccessSettings().credentials()
    assert set(clients) == {"issuer-1"}
    assert clients["issuer-1"].role == "network"
    assert key not in repr(clients)


def test_bad_clients_fail_even_with_legacy_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "clients.json"
    monkeypatch.setenv("API_CLIENTS_FILE", str(path))
    settings = AccessSettings()
    with pytest.raises(ValueError, match="API_CLIENTS_FILE"):
        settings.credentials()
    key = secrets.token_urlsafe(32)
    other = secrets.token_urlsafe(32)
    client = {"id": "acme", "role": "network", "key": key}
    for invalid in (
        key,
        "[]",
        "{}",
        json.dumps([client])[:-1],
        json.dumps([client]).replace('"role":', '"role":"admin","role":'),
        json.dumps([client, dict(client, key=other)]),
        json.dumps([client, dict(client, id="other", role="admin")]),
        *(
            json.dumps([client | override])
            for override in (
                {"key": os.environ["API_ADMIN_KEY"]},
                {"key": "short"},
                {"role": "root"},
                {"id": "reader"},
                {"id": "bad\nname"},
                {"id": "a" * 32},
                {"extra": key},
                {"key": 123},
            )
        ),
    ):
        path.write_text(invalid)
        with pytest.raises(ValueError) as error:
            settings.credentials()
        assert key not in str(error.value)
        assert os.environ["API_ADMIN_KEY"] not in str(error.value)
