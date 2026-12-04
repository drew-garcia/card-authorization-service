"""Standard Webhooks signing, checked against the reference implementation.

`standardwebhooks` is the spec authors' own Python library (a dev dependency
only). If our sign() and its verify() agree, and the reverse, real receivers
using any Standard Webhooks library will accept our deliveries.
"""

import base64
import time
from datetime import UTC, datetime

import pytest
from standardwebhooks.webhooks import Webhook, WebhookVerificationError

from authz.services.signing import (
    InvalidSignature,
    generate_secret,
    sign,
    verify,
    webhook_headers,
)

BODY = b'{"id":"evt_1","payload":{"amount_cents":1234}}'
MSG_ID = "8a1f6a5e-6a3c-4f8e-9d6c-0d2b7f9c1e11"


def test_generated_secret_is_whsec_and_256_bits() -> None:
    secret = generate_secret()
    assert secret.startswith("whsec_")
    assert len(base64.b64decode(secret.removeprefix("whsec_"))) == 32
    assert generate_secret() != secret


def test_reference_library_verifies_our_signature() -> None:
    secret = generate_secret()
    headers = webhook_headers([secret], MSG_ID, BODY)
    # Raises WebhookVerificationError if it doesn't verify.
    assert Webhook(secret).verify(BODY, headers) == {
        "id": "evt_1",
        "payload": {"amount_cents": 1234},
    }


def test_we_verify_the_reference_librarys_signature() -> None:
    secret = generate_secret()
    now = int(time.time())
    signature = Webhook(secret).sign(MSG_ID, datetime.fromtimestamp(now, UTC), BODY)
    headers = {
        "webhook-id": MSG_ID,
        "webhook-timestamp": str(now),
        "webhook-signature": signature,
    }
    assert verify(secret, headers, BODY) == MSG_ID


def test_known_answer() -> None:
    """A fixed vector, so a change to the signing input can't slip through
    with both sides changing together."""
    # The Standard Webhooks spec's published example. secret-scan: allow
    secret = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
    assert (
        sign(
            secret, "msg_p5jXN8AQM9LWM0D4loKWxJek", 1614265330, b'{"test": 2432232314}'
        )
        == "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="
    )


def test_signature_is_v1_base64_hmac_sha256() -> None:
    version, digest = sign(generate_secret(), MSG_ID, 1, BODY).split(",")
    assert version == "v1"
    assert len(base64.b64decode(digest)) == 32  # SHA-256


@pytest.mark.parametrize("what", ["body", "id", "timestamp"])
def test_any_change_breaks_the_signature(what: str) -> None:
    secret = generate_secret()
    headers = webhook_headers([secret], MSG_ID, BODY)
    body = BODY
    if what == "body":
        body = BODY + b" "  # one extra byte
    elif what == "id":
        headers["webhook-id"] = "someone-elses-event"
    else:
        headers["webhook-timestamp"] = str(int(headers["webhook-timestamp"]) + 1)
    with pytest.raises(InvalidSignature, match="no matching signature"):
        verify(secret, headers, body)
    with pytest.raises(WebhookVerificationError):
        Webhook(secret).verify(body, headers)


def test_wrong_secret_fails() -> None:
    headers = webhook_headers([generate_secret()], MSG_ID, BODY)
    with pytest.raises(InvalidSignature):
        verify(generate_secret(), headers, BODY)


@pytest.mark.parametrize("skew", [-301, 301])
def test_stale_or_future_timestamp_fails(skew: int) -> None:
    """An attacker who captured a delivery can't replay it minutes later."""
    secret = generate_secret()
    now = 1_800_000_000
    headers = webhook_headers([secret], MSG_ID, BODY, timestamp=now + skew)
    with pytest.raises(InvalidSignature, match="tolerance"):
        verify(secret, headers, BODY, now=now)


def test_timestamp_inside_tolerance_passes() -> None:
    secret = generate_secret()
    now = 1_800_000_000
    headers = webhook_headers([secret], MSG_ID, BODY, timestamp=now - 299)
    assert verify(secret, headers, BODY, now=now) == MSG_ID


def test_rotation_signs_with_every_secret() -> None:
    """During a rotation both keys sign, so receivers on either one verify."""
    old, new = generate_secret(), generate_secret()
    headers = webhook_headers([old, new], MSG_ID, BODY)
    assert len(headers["webhook-signature"].split(" ")) == 2
    assert verify(old, headers, BODY) == MSG_ID
    assert verify(new, headers, BODY) == MSG_ID
    Webhook(new).verify(BODY, headers)


def test_unknown_signature_versions_are_skipped() -> None:
    secret = generate_secret()
    headers = webhook_headers([secret], MSG_ID, BODY)
    headers["webhook-signature"] = "v2,abc " + headers["webhook-signature"]
    assert verify(secret, headers, BODY) == MSG_ID


def test_header_names_are_case_insensitive() -> None:
    secret = generate_secret()
    headers = {k.upper(): v for k, v in webhook_headers([secret], MSG_ID, BODY).items()}
    assert verify(secret, headers, BODY) == MSG_ID


@pytest.mark.parametrize(
    "missing", ["webhook-id", "webhook-timestamp", "webhook-signature"]
)
def test_missing_header_fails(missing: str) -> None:
    secret = generate_secret()
    headers = webhook_headers([secret], MSG_ID, BODY)
    del headers[missing]
    with pytest.raises(InvalidSignature, match="missing"):
        verify(secret, headers, BODY)


def test_non_integer_timestamp_fails() -> None:
    secret = generate_secret()
    headers = {**webhook_headers([secret], MSG_ID, BODY), "webhook-timestamp": "soon"}
    with pytest.raises(InvalidSignature, match="integer"):
        verify(secret, headers, BODY)


@pytest.mark.parametrize("secret", ["whsec_", "whsec_not base64!"])
def test_bad_secret_is_refused(secret: str) -> None:
    with pytest.raises(ValueError, match="secret"):
        sign(secret, MSG_ID, 1, BODY)


def test_signing_needs_a_secret() -> None:
    with pytest.raises(ValueError, match="at least one"):
        webhook_headers([], MSG_ID, BODY)
