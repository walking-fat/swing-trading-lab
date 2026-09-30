"""Shared helpers for tools/release (stdlib only, py3.9+)."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
HOST = os.environ.get("SWING_HOST", "ubuntu@203.0.113.10")
SSH_KEY = os.environ.get("SWING_SSH_KEY", str(Path.home() / ".ssh/swing-host-key-us-west-2.pem"))
REMOTE_ROOT = "/opt/swing-trading-assistant"
HEALTH_UNIT = "swing-healthcheck.service"


def ssh(command: str, timeout: int = 60) -> str:
    """Run one command on the host (read-only except stage_release.py). Tests monkeypatch this."""
    result = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-i", SSH_KEY, HOST, command],
        capture_output=True, text=True, timeout=timeout, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ssh failed ({result.returncode}): {result.stderr.strip()[:500]}")
    return result.stdout


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True,
                          check=True).stdout


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, indent=2) + "\n"


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canonical(value))


def parse_health_line(line: str) -> dict | None:
    """Extract the JSON payload from one healthcheck journal line (any journalctl format)."""
    start = line.find("{")
    if start < 0:
        return None
    try:
        value = json.loads(line[start:])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def health_status(payload: dict) -> str:
    health = payload.get("health") if isinstance(payload.get("health"), dict) else {}
    return str(health.get("status") or payload.get("incident_status") or "unknown")


# Fields to request from `journalctl -o json`. --all is required: without it fields
# > 4096 bytes come back as null. _PID lets us rejoin payloads that journald split.
HEALTH_JOURNAL_ARGS = "--no-pager -o json --all --output-fields=MESSAGE,_PID"


def _message_bytes(message: Any) -> bytes | None:
    if isinstance(message, str):
        return message.encode()
    if isinstance(message, list):  # journald emits non-UTF-8 fields as a byte array
        try:
            return bytes(message)
        except (TypeError, ValueError):
            return None
    return None


def health_samples(journal_json: str) -> list[tuple[float, dict]]:
    """Parse `journalctl -o json` output into (timestamp, payload) samples.

    journald splits lines longer than LineMax (48 KB by default) into several entries,
    possibly mid UTF-8 sequence, so consecutive MESSAGE fragments from the same _PID are
    concatenated until they parse as JSON. The timestamp is the first fragment's.
    """
    samples: list[tuple[float, dict]] = []
    buffer = b""
    started = 0.0
    pid: Any = object()
    for line in journal_json.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        message = _message_bytes(entry.get("MESSAGE"))
        if message is None:
            continue
        if entry.get("_PID") != pid:
            pid, buffer = entry.get("_PID"), b""
        if not buffer:
            if b"{" not in message:
                continue
            try:
                started = int(entry["__REALTIME_TIMESTAMP"]) / 1e6
            except (KeyError, TypeError, ValueError):
                continue
        buffer += message
        payload = parse_health_line(buffer.decode(errors="replace"))
        if payload is not None:
            samples.append((started, payload))
            buffer = b""
    return samples
