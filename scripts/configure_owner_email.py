"""Interactively configure the cloud owner's Gmail notification secret.

The application password is read without echo and is never accepted as a
command-line argument. The existing ignored .env file is replaced atomically
and kept mode 600.
"""

from __future__ import annotations

import argparse
import getpass
import os
import tempfile
from datetime import datetime
from pathlib import Path

MANAGED_VALUES = (
    "NOTIFICATION_EMAIL_ENABLED",
    "NOTIFICATION_POLL_SECONDS",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USERNAME",
    "SMTP_PASSWORD",
    "NOTIFICATION_EMAIL_FROM",
    "NOTIFICATION_EMAIL_TO",
    "NOTIFICATION_EMAIL_NOT_BEFORE",
)


def update_env_text(original: str, values: dict[str, str]) -> str:
    seen: set[str] = set()
    output: list[str] = []
    for raw_line in original.splitlines():
        name, separator, _ = raw_line.partition("=")
        key = name.strip()
        if separator and key in values:
            if key in seen:
                raise ValueError(f"Duplicate managed setting: {key}")
            output.append(f"{key}={values[key]}")
            seen.add(key)
        else:
            output.append(raw_line)
    if output and output[-1]:
        output.append("")
    for key in MANAGED_VALUES:
        if key not in seen:
            output.append(f"{key}={values[key]}")
    return "\n".join(output) + "\n"


def validate_configuration(*, email: str, password: str, not_before: str) -> None:
    """Validate the few values this standalone secret bootstrap accepts."""
    if not email or "@" not in email or any(character in email for character in "\r\n"):
        raise ValueError("A single valid email address is required.")
    if not password or any(character in password for character in "\r\n"):
        raise ValueError("A non-empty Gmail app password is required.")
    parsed = datetime.fromisoformat(not_before.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("--not-before must include a timezone (for example, Z).")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", required=True)
    parser.add_argument("--not-before", required=True)
    parser.add_argument("--env-file", type=Path, default=Path(".env.notification"))
    args = parser.parse_args()
    password = getpass.getpass("Gmail app password (input hidden): ").replace(" ", "")
    validate_configuration(
        email=args.email,
        password=password,
        not_before=args.not_before,
    )
    values = {
        "NOTIFICATION_EMAIL_ENABLED": "true",
        "NOTIFICATION_POLL_SECONDS": "300",
        "SMTP_HOST": "smtp.gmail.com",
        "SMTP_PORT": "465",
        "SMTP_USERNAME": args.email,
        "SMTP_PASSWORD": password,
        "NOTIFICATION_EMAIL_FROM": args.email,
        "NOTIFICATION_EMAIL_TO": args.email,
        "NOTIFICATION_EMAIL_NOT_BEFORE": args.not_before,
    }
    path: Path = args.env_file
    original = path.read_text() if path.exists() else ""
    rendered = update_env_text(original, values)
    try:
        descriptor, temporary_name = tempfile.mkstemp(prefix=".env.", dir=path.parent)
    except PermissionError as error:
        raise SystemExit(
            f"Cannot write {path.parent}; rerun this command with sudo on the cloud host."
        ) from error
    temporary_path = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(rendered)
            stream.flush()
            os.fsync(stream.fileno())
        temporary_path.replace(path)
        path.chmod(0o600)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise
    print("Email notification configuration saved with mode 600; no secret was printed.")


if __name__ == "__main__":
    main()
