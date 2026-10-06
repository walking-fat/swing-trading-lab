"""Read-only, bounded host inventory; never a trading or release GO verdict."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path("/opt/swing-trading-assistant")
ROLES = ("postgres", "api", "planner", "worker", "advisor", "governor", "notifier")
GATES = (
    "PROVIDER_CONNECTIVITY_ENABLED",
    "PAPER_ORDER_SUBMISSION_ENABLED",
    "LIVE_EXECUTION_ENABLED",
    "STRATEGY_ACTIVATION_ENABLED",
)
SHA = re.compile(r"[0-9a-f]{40}")
BACKUP = re.compile(r"swing-\d{8}T\d{6}Z\.dump")


def run(*args: str) -> str:
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=20).stdout


def container_summary(raw: str) -> dict[str, Any]:
    record = json.loads(raw)[0]
    environment = dict(
        item.split("=", 1) for item in record["Config"].get("Env", []) if "=" in item
    )
    # Never serialize arbitrary environment values, labels, command lines or error text.
    gates = {
        key: value if value in ("true", "false") else "unknown"
        for key in GATES
        if (value := environment.get(key, "").lower())
    }
    state = record["State"]
    image = record["Image"]
    return {
        "image_id": image if re.fullmatch(r"sha256:[0-9a-f]{64}", image) else "unknown",
        "running": state.get("Running") is True,
        "oom_killed": state.get("OOMKilled") is True,
        "restart_count": int(record.get("RestartCount", 0)),
        "authority_gates": gates,
    }


def snapshot(root: Path = ROOT) -> dict[str, Any]:
    result: dict[str, Any] = {
        "observed_at": datetime.now(UTC).isoformat(),
        "scope": "read_only_inventory_not_release_or_trading_verdict",
    }
    errors: list[str] = []

    def capture(key: str, action: Any) -> Any:
        try:
            return action()
        except (OSError, ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError):
            errors.append(key)
            return None

    revisions = {}
    for name in (".release-revision", ".worker-revision", ".host-monitor-revision"):
        value = capture(name, lambda name=name: (root / name).read_text().strip())
        revisions[name] = value if isinstance(value, str) and SHA.fullmatch(value) else "unknown"
    result["revisions"] = revisions
    result["roles"] = {
        role: capture(
            role,
            lambda role=role: container_summary(
                run("docker", "inspect", f"swing-trading-assistant-{role}-1")
            ),
        )
        for role in ROLES
    }
    schema = capture(
        "schema",
        lambda: run(
            "docker",
            "exec",
            "swing-trading-assistant-postgres-1",
            "psql",
            "-X",
            "-U",
            "swing",
            "-d",
            "swing",
            "-At",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            "BEGIN READ ONLY; SET LOCAL statement_timeout='5s'; "
            "SELECT version_num FROM alembic_version; COMMIT;",
        ),
    )
    heads = re.findall(r"^\d{4}_[a-z0-9_]+$", schema or "", re.MULTILINE)
    result["schema_heads"] = heads
    if not heads:
        errors.append("schema_head_unverified")
    result["script_sha256"] = {
        name: capture(
            name,
            lambda name=name: hashlib.sha256(
                (root / "backend/scripts" / name).read_bytes()
            ).hexdigest(),
        )
        for name in ("cloud_backup.py", "cloud_healthcheck.py", "cloud_health_alert.py")
    }
    result["secret_file_modes"] = {
        name: capture(name, lambda name=name: oct((root / name).stat().st_mode & 0o777))
        for name in (".env", ".env.notification")
    }
    usage = capture("disk", lambda: shutil.disk_usage(root))
    result["disk"] = {"total_bytes": usage.total, "free_bytes": usage.free} if usage else None
    backups = capture(
        "backups",
        lambda: sorted(
            (p for p in (root / "backups").iterdir() if BACKUP.fullmatch(p.name) and p.is_file()),
            key=lambda p: p.name,
        ),
    )
    latest = backups[-1] if backups else None
    result["backup"] = (
        capture(
            "backup_metadata",
            lambda: {
                "name": latest.name,
                "bytes": latest.stat().st_size,
                "mtime_utc": datetime.fromtimestamp(latest.stat().st_mtime, UTC).isoformat(),
                "validation": "not_assessed_by_snapshot",
            },
        )
        if latest
        else None
    )
    result["timers"] = {
        name: capture(
            name, lambda name=name: run("systemctl", "is-active", name).strip() == "active"
        )
        for name in ("swing-healthcheck.timer", "swing-backup.timer", "swing-dividends.timer")
    }
    result["collection_errors"] = sorted(set(errors))
    return result


def main() -> int:
    report = snapshot()
    print(json.dumps(report, sort_keys=True))
    return 1 if report["collection_errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
