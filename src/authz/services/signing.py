"""Standard Webhooks signatures (https://www.standardwebhooks.com).

Each delivery carries three headers:

- webhook-id: the event id. The same on every retry and replay, so it is the
  receiver's dedupe key.
- webhook-timestamp: Unix seconds when this attempt was signed. A fresh one on
  every attempt, so a retry an hour later still passes the receiver's
  freshness check.
- webhook-signature: "v1,<base64 HMAC-SHA256>" over "{id}.{timestamp}.{body}".
  Several space-separated signatures are allowed, which is how a secret is
  rotated without downtime: sign with the old and the new key for a while.

The body is signed as the exact bytes sent. Receivers must verify the raw
body, before parsing it: re-serialised JSON may differ by a single space and
then fail.

verify() is what a receiver does. The fake customer uses it, and the tests
check sign() and verify() against the reference `standardwebhooks` package.
"""

import base64
import binascii
import hashlib
import hmac
import secrets
import time
from collections.abc import Mapping, Sequence

SECRET_PREFIX = "whsec_"
SIGNATURE_VERSION = "v1"
# How far a timestamp may be from the receiver's clock, either way. Five
# minutes is the standard's suggestion: wide enough for clock drift, narrow
# enough that a captured request can't be replayed much later.
DEFAULT_TOLERANCE_SECONDS = 5 * 60


class InvalidSignature(Exception):
    """A delivery's headers are missing, stale, or no signature matches."""


def generate_secret() -> str:
    """A new endpoint secret: whsec_ + base64 of 32 random bytes (256 bits).

    `secrets` (not `random`) draws from the OS's cryptographic generator.
    """
    return SECRET_PREFIX + base64.b64encode(secrets.token_bytes(32)).decode()


def _key(secret: str) -> bytes:
    """The raw HMAC key inside a whsec_ secret."""
    encoded = secret.removeprefix(SECRET_PREFIX)
    try:
        # validate=True rejects stray characters instead of silently skipping them.
        key = base64.b64decode(encoded, validate=True)
    except binascii.Error as exc:
        raise ValueError("webhook secret is not valid base64") from exc
    if not key:
        raise ValueError("webhook secret is empty")
    return key


def sign(secret: str, msg_id: str, timestamp: int, body: bytes) -> str:
    """One versioned signature, e.g. "v1,K5oZ...=", for the given attempt."""
    signed = f"{msg_id}.{timestamp}.".encode() + body
    digest = hmac.new(_key(secret), signed, hashlib.sha256).digest()
    return f"{SIGNATURE_VERSION},{base64.b64encode(digest).decode()}"


def webhook_headers(
    secrets_: Sequence[str], msg_id: str, body: bytes, timestamp: int | None = None
) -> dict[str, str]:
    """The three Standard Webhooks headers for one attempt.

    `secrets_` is a list so a rotation can sign with old and new keys at once
    (the trailing underscore avoids shadowing the `secrets` module).
    """
    if not secrets_:
        raise ValueError("at least one secret is needed to sign")
    ts = int(time.time()) if timestamp is None else timestamp
    return {
        "webhook-id": msg_id,
        "webhook-timestamp": str(ts),
        "webhook-signature": " ".join(sign(s, msg_id, ts, body) for s in secrets_),
    }


def verify(
    secret: str,
    headers: Mapping[str, str],
    body: bytes,
    *,
    tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
    now: float | None = None,
) -> str:
    """Check a delivery the way a receiver should; return its webhook-id.

    Raises InvalidSignature if a header is missing, the timestamp is outside
    the tolerance (an old request being replayed by an attacker), or no v1
    signature matches. hmac.compare_digest takes the same time however many
    leading characters match, so response timing can't be used to guess a
    valid signature one byte at a time.
    """
    lowered = {k.lower(): v for k, v in headers.items()}
    msg_id = lowered.get("webhook-id")
    timestamp = lowered.get("webhook-timestamp")
    signatures = lowered.get("webhook-signature")
    if not (msg_id and timestamp and signatures):
        raise InvalidSignature("missing webhook-id, webhook-timestamp or signature")
    try:
        ts = int(timestamp)
    except ValueError:
        raise InvalidSignature("webhook-timestamp is not an integer") from None
    current = time.time() if now is None else now
    if abs(current - ts) > tolerance_seconds:
        raise InvalidSignature("webhook-timestamp is outside the tolerance")

    expected = sign(secret, msg_id, ts, body).encode()
    for candidate in signatures.split(" "):
        # Unknown versions (say a future "v2,...") are skipped, not errors.
        if candidate.startswith(f"{SIGNATURE_VERSION},") and hmac.compare_digest(
            expected, candidate.encode()
        ):
            return msg_id
    raise InvalidSignature("no matching signature")


__all__ = [
    "DEFAULT_TOLERANCE_SECONDS",
    "SECRET_PREFIX",
    "InvalidSignature",
    "generate_secret",
    "sign",
    "verify",
    "webhook_headers",
]
