"""Signing secret storage and operator key validation."""

import secrets
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from authz.services.signing import generate_secret
from authz.services.webhook_secrets import UnreadableSecret, WebhookCipher
from authz.settings import WebhookKeySettings


def test_sealing_is_randomized_and_bound_to_endpoint_and_rotation() -> None:
    cipher = WebhookCipher(secrets.token_bytes(32))
    secret = generate_secret()
    endpoint, rotation = uuid4(), uuid4()
    sealed = cipher.encrypt(secret, endpoint, rotation)
    assert secret not in sealed
    assert cipher.decrypt(sealed, endpoint, rotation) == secret
    assert sealed != cipher.encrypt(secret, endpoint, rotation)
    for eid, rid in [(uuid4(), rotation), (endpoint, uuid4()), (endpoint, None)]:
        with pytest.raises(UnreadableSecret):
            cipher.decrypt(sealed, eid, rid)
    with pytest.raises(UnreadableSecret):
        WebhookCipher(secrets.token_bytes(32)).decrypt(sealed, endpoint, rotation)


def test_rejects_plaintext_malformed_and_corrupt_values_without_echoing_them() -> None:
    cipher = WebhookCipher(secrets.token_bytes(32))
    endpoint = uuid4()
    secret = generate_secret()
    sealed = cipher.encrypt(secret, endpoint, None)
    altered = sealed[:30] + ("A" if sealed[30] != "A" else "B") + sealed[31:]
    for value in [secret, "enc:v1:", "enc:v1:!", altered]:
        with pytest.raises(UnreadableSecret) as failure:
            cipher.decrypt(value, endpoint, None)
        assert value not in str(failure.value)
        assert secret not in str(failure.value)


def test_storage_key_is_required_and_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("WEBHOOK_ENCRYPTION_KEY")
    with pytest.raises(ValidationError):
        WebhookKeySettings.from_environment()
    for bad in [secrets.token_hex(31), "z" * 64, secrets.token_hex(33)]:
        monkeypatch.setenv("WEBHOOK_ENCRYPTION_KEY", bad)
        with pytest.raises(ValueError) as failure:
            WebhookKeySettings.from_environment().key_bytes()
        assert bad not in str(failure.value)
    key = secrets.token_hex(32)
    monkeypatch.setenv("WEBHOOK_ENCRYPTION_KEY", key)
    settings = WebhookKeySettings.from_environment()
    assert key not in repr(settings)
    assert settings.key_bytes() == bytes.fromhex(key)
