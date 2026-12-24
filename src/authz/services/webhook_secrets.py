"""Versioned storage for webhook signing keys. Migration 81ad38dce14f uses v1."""

import base64
import secrets
from functools import lru_cache
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from authz.settings import WebhookKeySettings

_PREFIX = "enc:v1:"
_NONCE_SIZE = 12


class UnreadableSecret(Exception):
    """No plaintext fallback. Keep key material out of logs and delivery errors."""


def _context(endpoint_id: UUID, rotation_id: UUID | None) -> bytes:
    # A pending secret keeps its rotation ID when promoted. Bind to that ID
    # rather than the column name so promotion is still a single SQL update.
    return (
        b"webhook:v1:" + endpoint_id.bytes + (rotation_id.bytes if rotation_id else b"")
    )


class WebhookCipher:
    def __init__(self, key: bytes) -> None:
        self._cipher = AESGCM(key)

    def encrypt(self, secret: str, endpoint_id: UUID, rotation_id: UUID | None) -> str:
        nonce = secrets.token_bytes(_NONCE_SIZE)
        sealed = self._cipher.encrypt(
            nonce, secret.encode(), _context(endpoint_id, rotation_id)
        )
        return _PREFIX + base64.b64encode(nonce + sealed).decode("ascii")

    def decrypt(self, value: str, endpoint_id: UUID, rotation_id: UUID | None) -> str:
        if value.startswith(_PREFIX):
            try:
                data = base64.b64decode(value[len(_PREFIX) :], validate=True)
                return self._cipher.decrypt(
                    data[:_NONCE_SIZE],
                    data[_NONCE_SIZE:],
                    _context(endpoint_id, rotation_id),
                ).decode()
            except (InvalidTag, ValueError):
                pass
        raise UnreadableSecret("Cannot decrypt webhook signing secret")


@lru_cache
def get_webhook_cipher() -> WebhookCipher:
    return WebhookCipher(WebhookKeySettings.from_environment().key_bytes())
