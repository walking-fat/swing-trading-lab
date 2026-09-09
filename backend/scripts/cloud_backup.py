"""Create and validate a bounded local PostgreSQL dump for cloud snapshots."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

BACKUP_DIRECTORY = Path("/opt/swing-trading-assistant/backups")
POSTGRES_CONTAINER = "swing-trading-assistant-postgres-1"
BACKUP_PATTERN = re.compile(r"^swing-\d{8}T\d{6}Z\.dump$")
RETENTION = timedelta(days=8)


def expired_backups(
    directory: Path, *, now: datetime, retention: timedelta = RETENTION
) -> tuple[Path, ...]:
    cutoff = now.timestamp() - retention.total_seconds()
    return tuple(
        path
        for path in directory.iterdir()
        if path.is_file()
        and BACKUP_PATTERN.fullmatch(path.name)
        and path.stat().st_mtime < cutoff
    )


def create_backup(
    *, directory: Path = BACKUP_DIRECTORY, now: datetime | None = None
) -> dict[str, object]:
    observed_at = (now or datetime.now(UTC)).astimezone(UTC)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    stem = observed_at.strftime("swing-%Y%m%dT%H%M%SZ.dump")
    final_path = directory / stem
    partial_path = directory / f".{stem}.partial"
    if final_path.exists():
        return {"status": "already_exists", "backup": final_path.name}
    try:
        with partial_path.open("xb") as output:
            subprocess.run(
                [
                    "docker",
                    "exec",
                    POSTGRES_CONTAINER,
                    "pg_dump",
                    "-U",
                    "swing",
                    "-d",
                    "swing",
                    "--format=custom",
                    "--no-owner",
                    "--no-privileges",
                ],
                check=True,
                stdout=output,
                stderr=subprocess.PIPE,
                timeout=900,
            )
            output.flush()
            os.fsync(output.fileno())
        os.chmod(partial_path, 0o600)
        if partial_path.stat().st_size <= 0:
            raise RuntimeError("Database backup is empty.")
        with partial_path.open("rb") as source:
            subprocess.run(
                [
                    "docker",
                    "exec",
                    "-i",
                    POSTGRES_CONTAINER,
                    "pg_restore",
                    "--list",
                ],
                check=True,
                stdin=source,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=300,
            )
        os.replace(partial_path, final_path)
        removed = expired_backups(directory, now=observed_at)
        for path in removed:
            path.unlink()
        return {
            "status": "complete",
            "backup": final_path.name,
            "bytes": final_path.stat().st_size,
            "expired_removed": len(removed),
        }
    except Exception:
        if partial_path.exists():
            partial_path.unlink()
        raise


def main() -> int:
    try:
        report = create_backup()
    except (OSError, subprocess.SubprocessError, RuntimeError) as error:
        report = {
            "status": "failed",
            "reason": f"backup_runtime:{type(error).__name__}",
        }
        print(json.dumps(report, sort_keys=True))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
