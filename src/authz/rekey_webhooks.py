"""Offline rotation of the storage key, leaving receiver signing secrets intact."""

import argparse
import sys
from pathlib import Path
from secrets import compare_digest
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

from authz.db import get_engine
from authz.services.webhook_secrets import UnreadableSecret, WebhookCipher
from authz.settings import WebhookKeySettings


def process_endpoints(
    engine: Engine,
    current: WebhookCipher,
    replacement: WebhookCipher | None = None,
    *,
    apply: bool = False,
) -> int:
    """Authenticate every value. Only an explicit apply may change the database."""
    if apply and replacement is None:
        raise ValueError("A replacement key is required")

    def transform(value: str, endpoint_id: UUID, rotation_id: UUID | None) -> str:
        secret = current.decrypt(value, endpoint_id, rotation_id)
        if replacement is None:
            return value
        return replacement.encrypt(secret, endpoint_id, rotation_id)

    count = 0
    with engine.begin() as conn:
        if apply:
            # Run with writers stopped. Refuse a competing write or rekey
            # immediately and keep the endpoint set stable until commit.
            conn.execute(
                text("LOCK TABLE webhook_endpoints IN SHARE ROW EXCLUSIVE MODE NOWAIT")
            )
        else:
            conn.execute(text("SET TRANSACTION READ ONLY"))

        query = text("""
            SELECT id, secret, active_rotation_id, pending_secret, pending_rotation_id
            FROM webhook_endpoints ORDER BY id
        """).execution_options(yield_per=100)
        with conn.execute(query) as rows:
            for row in rows:
                active = transform(row.secret, row.id, row.active_rotation_id)
                pending = (
                    transform(row.pending_secret, row.id, row.pending_rotation_id)
                    if row.pending_secret is not None
                    else None
                )
                if apply:
                    conn.execute(
                        text("""
                            UPDATE webhook_endpoints
                            SET secret = :active, pending_secret = :pending
                            WHERE id = :id RETURNING id
                        """),
                        {"id": row.id, "active": active, "pending": pending},
                    ).scalar_one()
                count += 1
    return count


def _read_key(path: Path) -> bytes:
    # Bound input and reject pasted lists of keys. Never put key material in argv.
    if path == Path("-"):
        if sys.stdin.isatty():
            raise ValueError("Redirect a key file instead of typing a key")
        raw = sys.stdin.buffer.read(67)
    else:
        with path.open("rb") as source:
            raw = source.read(67)
    value = raw.removesuffix(b"\n").removesuffix(b"\r").decode("ascii")
    return WebhookKeySettings(webhook_encryption_key=SecretStr(value)).key_bytes()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="authz-rekey-webhooks",
        description="Check webhook storage keys or re-encrypt every endpoint offline. Defaults to a dry run.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--key-file",
        type=Path,
        help="Replacement key file (use - for stdin). In verify mode, check this key instead of the configured key.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--verify",
        action="store_true",
        help="Only check the selected key against stored secrets.",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Commit the change. Stop API and delivery workers first.",
    )
    args = parser.parse_args(argv)
    if not args.verify and args.key_file is None:
        parser.error("provide --key-file for a dry run or --apply")

    try:
        supplied = _read_key(args.key_file) if args.key_file is not None else None
        if args.verify and supplied is not None:
            current = supplied
        else:
            current = WebhookKeySettings.from_environment().key_bytes()
        replacement = None
        if not args.verify and supplied is not None:
            if compare_digest(current, supplied):
                print(
                    "Replacement key must differ from the configured key.",
                    file=sys.stderr,
                )
                return 2
            replacement = WebhookCipher(supplied)
        count = process_endpoints(
            get_engine(), WebhookCipher(current), replacement, apply=args.apply
        )
    except UnreadableSecret:
        print(
            "Cannot authenticate a stored secret. Check the key and stored data. No changes committed.",
            file=sys.stderr,
        )
        return 1
    except (ValueError, OSError):
        print(
            "Check configuration and key files. Each key must be 64 hex characters.",
            file=sys.stderr,
        )
        return 2
    except SQLAlchemyError:
        # A disconnect during commit can leave the result unknown.
        print(
            "Database operation failed. Check for concurrent writers and verify which key works before restarting.",
            file=sys.stderr,
        )
        return 1

    if not count:
        print("No endpoints. No keys could be verified or changed.", file=sys.stderr)
        return 3
    total = f"{count} endpoint" if count == 1 else f"{count} endpoints"
    if args.apply:
        print(
            f"Re-encrypted {total}. Install and verify the replacement key before restarting."
        )
    elif args.verify:
        print(f"Verified {total}.")
    else:
        print(f"Dry run passed for {total}. No changes committed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
