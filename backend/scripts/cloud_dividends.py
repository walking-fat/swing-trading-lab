"""Host timer job: refresh and validate benchmark dividends (W-01a, owner 2026-10-05).

Runs on the host as ``swing-dividends.service`` (stdlib only, like
``cloud_backup.py``). It execs two commands in the worker container:

* ``refresh --source massive --through auto`` (live scorecard window, last
  completed session; idempotent, stores each symbol whose Yahoo cross-check passes);
* ``validate --source massive --start 2021-09-29`` (read-only, history up to the
  2026-09-25 research cap).

Each run writes one JSON file ``dividends-<UTC stamp>.json`` to
``REPORT_DIRECTORY`` holding both reports and exit codes; the newest
``KEEP_REPORTS`` files are kept. The process exits non-zero when either command
failed, so the unit shows ``failed``; ``cloud_healthcheck`` turns a failed or
missing recent run into the degraded ``benchmark_dividends_stale`` condition
(weekly digest only, no mail). Command stderr goes to the unit journal and is
never written to the report file.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPORT_DIRECTORY = Path("/opt/swing-trading-assistant/backups/dividends")
WORKER_CONTAINER = "swing-trading-assistant-worker-1"
REPORT_PATTERN = re.compile(r"^dividends-\d{8}T\d{6}Z\.json$")
KEEP_REPORTS = 90  # about six months at up to 15 scheduled runs a month
COMMAND_TIMEOUT_SECONDS = 900
BACKFILL_START = "2021-09-29"
COMMANDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("refresh", ("refresh", "--source", "massive", "--through", "auto")),
    ("validate", ("validate", "--source", "massive", "--start", BACKFILL_START)),
)

Runner = Callable[[Sequence[str]], tuple[int, str]]


def _docker_exec(arguments: Sequence[str]) -> tuple[int, str]:
    try:
        completed = subprocess.run(
            ["docker", "exec", WORKER_CONTAINER, "python", "-m", "scripts.benchmark_dividends",
             *arguments],
            check=False, stdout=subprocess.PIPE, stderr=None, text=True,
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return 124, ""
    except OSError:
        return 127, ""
    return completed.returncode, completed.stdout


def _parsed(stdout: str) -> Any:
    try:
        return json.loads(stdout)
    except ValueError:
        return None


def run_job(*, runner: Runner = _docker_exec, now: datetime | None = None) -> dict[str, Any]:
    started = (now or datetime.now(UTC)).astimezone(UTC)
    result: dict[str, Any] = {"started_at": started.isoformat(), "commands": {}}
    passed = True
    for name, arguments in COMMANDS:
        code, stdout = runner(arguments)
        report = _parsed(stdout)
        ok = code == 0 and isinstance(report, dict) and report.get("passed") is True
        result["commands"][name] = {"arguments": list(arguments), "exit_code": code,
                                    "passed": ok, "report": report}
        passed = passed and ok
    result["passed"] = passed
    return result


def write_report(result: dict[str, Any], *, directory: Path = REPORT_DIRECTORY,
                 keep: int = KEEP_REPORTS) -> Path:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    started = datetime.fromisoformat(result["started_at"])
    path = directory / started.strftime("dividends-%Y%m%dT%H%M%SZ.json")
    partial = directory / f".{path.name}.partial"
    partial.write_text(json.dumps(result, indent=1, sort_keys=True, default=str) + "\n")
    os.chmod(partial, 0o600)
    os.replace(partial, path)
    for old in sorted(p for p in directory.iterdir()
                      if p.is_file() and REPORT_PATTERN.fullmatch(p.name))[:-keep]:
        old.unlink()
    return path


def main() -> int:
    result = run_job()
    path = write_report(result)
    print(json.dumps({"report": str(path), "passed": result["passed"],
                      "exit_codes": {k: v["exit_code"] for k, v in result["commands"].items()}},
                     sort_keys=True))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
