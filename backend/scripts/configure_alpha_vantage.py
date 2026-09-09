#!/usr/bin/env python3
"""Safely store an Alpha Vantage API key without exposing it in argv or output."""

from __future__ import annotations

import argparse
import getpass
import os
import tempfile
from contextlib import suppress
from pathlib import Path

_KEY = "ALPHA_VANTAGE_API_KEY"


def update_env_file(path: Path, api_key: str) -> None:
    if not api_key.strip() or any(character in api_key for character in "\r\n"):
        raise ValueError("API key must be non-empty and must not contain a newline.")
    existing = path.read_text() if path.exists() else ""
    lines = existing.splitlines()
    replacement = f"{_KEY}={api_key}"
    updated: list[str] = []
    replaced = False
    for line in lines:
        if line.startswith(f"{_KEY}="):
            if not replaced:
                updated.append(replacement)
                replaced = True
            continue
        updated.append(line)
    if not replaced:
        updated.append(replacement)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".env.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as handle:
            handle.write("\n".join(updated) + "\n")
        os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, path)
        os.chmod(path, 0o600)
    except BaseException:
        with suppress(FileNotFoundError):
            os.unlink(temporary_name)
        raise


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", type=Path, required=True)
    arguments = parser.parse_args()
    api_key = getpass.getpass("Alpha Vantage API key (input hidden): ")
    update_env_file(arguments.env_file, api_key)
    print("Alpha Vantage configuration saved with mode 600; no secret was printed.")


if __name__ == "__main__":
    main()
