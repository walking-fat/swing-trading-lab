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
    "governor": "swing-trading-assistant-governor-1",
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
    "governor": {
        "STRATEGY_TRIAL_ENABLED": "true",
        "STRATEGY_ACTIVATION_ENABLED": "true",
        "PROVIDER_CONNECTIVITY_ENABLED": "false",
        "PAPER_ORDER_SUBMISSION_ENABLED": "false",
        "LIVE_EXECUTION_ENABLED": "false",
    },
    "planner": {
        "UNIVERSE_DISCOVERY_ENABLED": "true",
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

P1_WORKER_REASON_CODES = frozenset(
    {
        "ACCOUNT_POLICY_BLOCKED",
        "ACCOUNT_SNAPSHOT_INCOMPLETE",
        "ACCOUNT_SNAPSHOT_MISSING",
        "BOOTSTRAP_NOT_CLEAR",
        "BROKER_POLICY_INELIGIBLE",
        "CLAIMED_ACTIVATION_EVIDENCE_MISSING",
        "CLAIM_SOURCE_ACCOUNT_POLICY_VIOLATION",
        "CLAIM_SOURCE_EXIT_OWNERSHIP_VIOLATION",
        "DURABLE_EXIT_RECOVERY_NOT_INTEGRATED",
        "DURABLE_RECOVERY_NOT_INTEGRATED",
        "ENTRY_PREFLIGHT_FAILED",
        "ENTRY_WORKFLOW_REVIEW_REQUIRED",
        "EXISTING_EXIT_REQUIRES_ATTENTION",
        "EXISTING_INTENT_REQUIRES_ATTENTION",
        "EXIT_RECOVERY_RUNTIME_MISSING",
        "KILL_SWITCH_ENGAGED",
        "PAPER_PREFLIGHT_NOT_CLEAR",
        "POST_RECOVERY_ENTRY_PREFLIGHT_FAILED",
        "PREFLIGHT_INPUT_INCOMPLETE",
        "PREFLIGHT_SNAPSHOT_NOT_FRESH",
        "RECONCILIATION_INCOMPLETE",
        "RECONCILIATION_NOT_CLEAR",
        "SAFE_NEW_CLAIM_NOT_INTEGRATED",
        "UNSUPPORTED_OUTSTANDING_DISPATCH_BLOCKED",
    }
)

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


def _runtime_report_healthy(role: str, report: Mapping[str, Any] | None) -> bool:
    if report is None:
        return False
    if role == "advisor":
        nested_report = report.get("report")
        nested_hypothesis = report.get("hypothesis")
        if isinstance(nested_report, Mapping) and isinstance(
            nested_hypothesis, Mapping
        ):
            return bool(
                nested_report.get("status") in {"IDLE", "RUNNING", "COMPLETE"}
                and isinstance(nested_report.get("report_created"), bool)
                and nested_hypothesis.get("status") in {"IDLE", "COMPLETE"}
                and isinstance(nested_hypothesis.get("hypothesis_created"), bool)
            )
        return bool(
            report.get("status") in {"IDLE", "RUNNING", "COMPLETE"}
            and isinstance(report.get("report_created"), bool)
        )
    if role == "governor":
        nested_trial = report.get("trial")
        nested_activation = report.get("activation")
        if isinstance(nested_trial, Mapping) and isinstance(
            nested_activation, Mapping
        ):
            return bool(
                report.get("status") in {"IDLE", "COMPLETE", "DEFERRED"}
                and nested_trial.get("status") in {"IDLE", "COMPLETE"}
                and isinstance(nested_trial.get("trial_created"), bool)
                and nested_activation.get("status")
                in {"IDLE", "COMPLETE", "DEFERRED"}
            )
        return bool(
            report.get("status") in {"IDLE", "COMPLETE"}
            and isinstance(report.get("trial_created"), bool)
        )
    if role == "notifier":
        return bool(
            report.get("status") in {"IDLE", "COMPLETE"}
            and isinstance(report.get("enqueued"), int)
        )
    expected_mode = "PLAN_ONLY" if role == "planner" else "PAPER"
    if (
        report.get("mode") != expected_mode
        or report.get("status") == "FAILED_CLOSED"
        or not isinstance(report.get("submission_attempted"), bool)
        or (role == "planner" and report.get("submission_attempted") is not False)
    ):
        return False
    reason_codes = report.get("reason_codes")
    if not isinstance(reason_codes, list) or not all(
        isinstance(code, str) for code in reason_codes
    ):
        return False
    return role != "worker" or P1_WORKER_REASON_CODES.isdisjoint(reason_codes)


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

    for role in ("advisor", "governor", "notifier", "planner", "worker"):
        environment = _container_environment(CONTAINERS[role])
        checks[f"{role}_gates"] = _gates_match(role, environment)
        report = _latest_report(
            CONTAINERS[role],
            since=(
                "17m"
                if role == "governor"
                else "7m"
                if role in {"advisor", "notifier"}
                else "2m"
            ),
        )
        checks[f"{role}_heartbeat"] = _runtime_report_healthy(role, report)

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
