"""Independent, sanitized health check for the single-host cloud deployment."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.request import urlopen

CONTAINERS = {
    "postgres": "swing-trading-assistant-postgres-1",
    "api": "swing-trading-assistant-api-1",
    "planner": "swing-trading-assistant-planner-1",
    "advisor": "swing-trading-assistant-advisor-1",
    "worker": "swing-trading-assistant-worker-1",
    "notifier": "swing-trading-assistant-notifier-1",
}

EXPECTED_GATES = {
    "advisor": {
        "ADVISOR_ANALYSIS_ENABLED": "true",
        "OPENAI_RESEARCH_ENABLED": "true",
        "PROVIDER_CONNECTIVITY_ENABLED": "false",
        "PAPER_ORDER_SUBMISSION_ENABLED": "false",
        "LIVE_EXECUTION_ENABLED": "false",
    },
    "planner": {
        "PROVIDER_CONNECTIVITY_ENABLED": "true",
        "PAPER_ORDER_SUBMISSION_ENABLED": "false",
        "LIVE_EXECUTION_ENABLED": "false",
    },
    "worker": {
        "APP_ENV": "paper",
        "PROVIDER_CONNECTIVITY_ENABLED": "true",
        "PAPER_ORDER_SUBMISSION_ENABLED": "true",
        "LIVE_EXECUTION_ENABLED": "false",
    },
    "notifier": {
        "NOTIFICATION_EMAIL_ENABLED": "true",
        "PROVIDER_CONNECTIVITY_ENABLED": "false",
        "PAPER_ORDER_SUBMISSION_ENABLED": "false",
        "LIVE_EXECUTION_ENABLED": "false",
    },
}

BACKUP_DIRECTORY = Path("/opt/swing-trading-assistant/backups")


def _run(*args: str) -> str:
    completed = subprocess.run(
        args,
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return completed.stdout


def _container_running(name: str) -> bool:
    return _run("docker", "inspect", "--format", "{{.State.Running}}", name).strip() == "true"


def _container_environment(name: str) -> dict[str, str]:
    raw = _run(
        "docker",
        "inspect",
        "--format",
        "{{range .Config.Env}}{{println .}}{{end}}",
        name,
    )
    values: dict[str, str] = {}
    for line in raw.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            values[key] = value
    return values


def _gates_match(role: str, environment: Mapping[str, str]) -> bool:
    expected = EXPECTED_GATES[role]
    return all(environment.get(key, "").lower() == value for key, value in expected.items())


def _latest_report(name: str, *, since: str = "2m") -> dict[str, Any] | None:
    raw = _run("docker", "logs", "--since", since, name)
    for line in reversed(raw.splitlines()):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _api_ready() -> bool:
    try:
        with urlopen("http://127.0.0.1:8000/health/ready", timeout=5) as response:
            body = json.load(response)
    except (OSError, ValueError):
        return False
    return response.status == 200 and isinstance(body, dict) and body.get("status") == "ready"


def _recent_backup(*, maximum_age_seconds: float = 26 * 60 * 60) -> bool:
    if not BACKUP_DIRECTORY.is_dir():
        return False
    cutoff = time.time() - maximum_age_seconds
    return any(
        path.is_file()
        and path.name.startswith("swing-")
        and path.name.endswith(".dump")
        and path.stat().st_mtime >= cutoff
        for path in BACKUP_DIRECTORY.iterdir()
    )


def collect_health() -> dict[str, Any]:
    checks: dict[str, bool] = {}
    for role, name in CONTAINERS.items():
        checks[f"{role}_running"] = _container_running(name)

    postgres_health = _run(
        "docker",
        "inspect",
        "--format",
        "{{if .State.Health}}{{.State.Health.Status}}{{else}}missing{{end}}",
        CONTAINERS["postgres"],
    ).strip()
    checks["postgres_healthy"] = postgres_health == "healthy"
    checks["api_ready"] = _api_ready()
    checks["backup_fresh"] = _recent_backup()

    for role in ("advisor", "notifier", "planner", "worker"):
        environment = _container_environment(CONTAINERS[role])
        checks[f"{role}_gates"] = _gates_match(role, environment)
        report = _latest_report(
            CONTAINERS[role],
            since="7m" if role in {"advisor", "notifier"} else "2m",
        )
        if role == "advisor":
            checks[f"{role}_heartbeat"] = bool(
                report is not None
                and report.get("status") in {"IDLE", "COMPLETE"}
                and isinstance(report.get("report_created"), bool)
            )
        elif role == "notifier":
            checks[f"{role}_heartbeat"] = bool(
                report is not None
                and report.get("status") in {"IDLE", "COMPLETE"}
                and isinstance(report.get("enqueued"), int)
            )
        else:
            checks[f"{role}_heartbeat"] = bool(
                report is not None
                and report.get("mode") == ("PLAN_ONLY" if role == "planner" else "PAPER")
                and report.get("status") != "FAILED_CLOSED"
                and isinstance(report.get("submission_attempted"), bool)
                and (role == "worker" or report.get("submission_attempted") is False)
            )

    failed = sorted(name for name, passed in checks.items() if not passed)
    return {
        "status": "healthy" if not failed else "unhealthy",
        "checks": checks,
        "failed": failed,
    }


def main() -> int:
    try:
        report = collect_health()
    except (OSError, subprocess.SubprocessError) as error:
        report = {
            "status": "unhealthy",
            "checks": {},
            "failed": [f"healthcheck_runtime:{type(error).__name__}"],
        }
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] == "healthy" else 1


if __name__ == "__main__":
    sys.exit(main())
