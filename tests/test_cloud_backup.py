from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from scripts.cloud_backup import expired_backups


def test_retention_only_selects_expired_exact_backup_names(tmp_path: Path) -> None:
    directory = tmp_path
    now = datetime(2026, 9, 3, 20, 0, tzinfo=UTC)
    old = directory / "swing-20260801T083000Z.dump"
    recent = directory / "swing-20260903T083000Z.dump"
    unrelated = directory / "other.dump"
    partial = directory / ".swing-20260801T083000Z.dump.partial"
    for path in (old, recent, unrelated, partial):
        path.write_bytes(b"evidence")
    old_time = (now - timedelta(days=9)).timestamp()
    os.utime(old, (old_time, old_time))
    os.utime(unrelated, (old_time, old_time))
    os.utime(partial, (old_time, old_time))

    assert expired_backups(directory, now=now) == (old,)
