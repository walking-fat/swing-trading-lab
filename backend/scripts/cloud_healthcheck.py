"""Independent, sanitized health check for the single-host cloud deployment."""

from __future__ import annotations

import json
import math
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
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
        "STRATEGY_HYPOTHESIS_ENABLED": "true",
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
        "ALPACA_MARKET_DATA_FEED": "sip",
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

HEALTHY_WORKER_STATUS_REASONS = {
    "BLOCKED": frozenset(
        {
            ("MARKET_SESSION_CLOSED",),
            ("NO_PENDING_PLAN",),
            ("NO_TRIGGERED_PLAN",),
        }
    ),
    "IDLE": frozenset({("NO_TRIGGERED_PLAN",)}),
    "PAPER_CYCLE_COMPLETE": frozenset({()}),
    "RECOVERY_COMPLETE": frozenset({("EXISTING_INTENTS_RECOVERED",)}),
}

BACKUP_DIRECTORY = Path("/opt/swing-trading-assistant/backups")

# This host parser intentionally has no application-package dependency. These
# tokens are a versioned wire contract, not strings copied from provider errors.
DIAGNOSTIC_STAGES = frozenset({
    "cycle", "identity", "emergency", "orders", "fills", "positions", "clock",
    "closed_session", "calendar", "broker_validation", "slow_facts", "history",
    "events", "market_snapshot", "market_validation", "assembly", "exit_validation",
    "degraded_exit", "account", "order_lookup", "other_read",
})
DIAGNOSTIC_REASONS = frozenset({
    "HTTP_ERROR", "CONNECT_TIMEOUT", "READ_TIMEOUT", "WRITE_TIMEOUT", "POOL_TIMEOUT",
    "TRANSPORT_ERROR", "INVALID_RESPONSE", "PROVIDER_ERROR", "VALIDATION_FAILED",
    "FACTS_UNAVAILABLE", "SLOW_OPERATION", "COLLECTION_COMPLETE", "CYCLE_COMPLETE",
    "IDENTITY_INVALID", "EMERGENCY_UNAVAILABLE", "FILL_HISTORY_INVALID",
    "ORDER_LIMIT_REACHED", "CLOCK_INVALID", "CLOSED_SESSION_INVALID",
    "BROKER_FACTS_INVALID", "CALENDAR_INVALID", "SLOW_FACTS_UNAVAILABLE",
    "MARKET_INVALID", "ASSEMBLY_EXPIRED", "HOLDING_DAY_UNAVAILABLE",
    "EXIT_FACTS_INVALID", "DEGRADATION_REJECTED", "DEGRADATION_ACCEPTED",
    "QUOTE_STALE", "TRADE_STALE", "LAST_FULL_STALE", "SPREAD_TOO_WIDE",
    "DEGRADATION_STATE_INVALID", "DEGRADATION_BOUNDARY_INVALID", "DEGRADATION_TIME_INVALID",
    "DEGRADATION_OBSERVATION_INVALID", "DEGRADATION_EXPIRED", "DEGRADATION_BROKER_INVALID",
})
DIAGNOSTIC_NUMBERS = frozenset({
    "http_status", "quote_age_ms", "trade_age_ms", "last_full_age_ms", "spread_bps", "limit_ms",
    "collection_ms", "cycle_age_ms", "assembly_limit_ms", "dropped_records",
})
DIAGNOSTIC_PROVIDERS = frozenset({
    "alpaca_paper", "alpaca_market_data", "massive", "alphavantage", "local",
})
_REVISION = re.compile(r"(?:[0-9a-f]{7,64}|unknown)\Z")
_SYMBOL = re.compile(r"(?:[A-Z][A-Z0-9.-]{0,14}|UNKNOWN)\Z")


def _diagnostic_envelope(value: Mapping[str, Any]) -> bool:
    if (
        not isinstance(value.get("event_type"), str)
        or value["event_type"] not in {"execution_diagnostic", "worker_cycle_started"}
        or type(value.get("schema_version")) is not int or value["schema_version"] != 1
        # Never allow an event marker to hide an actual (possibly failed) cycle.
        or any(key in value for key in ("mode", "status", "reason_codes", "submission_attempted"))
    ):
        return False
    try:
        observed = datetime.fromisoformat(str(value["observed_at"]).replace("Z", "+00:00"))
        cycle = uuid.UUID(str(value["cycle_id"]))
    except (KeyError, ValueError):
        return False
    return bool(
        observed.tzinfo is not None and observed.utcoffset() == UTC.utcoffset(observed)
        and cycle.int != 0 and str(cycle) == value["cycle_id"]
        and isinstance(value.get("revision"), str) and _REVISION.fullmatch(value["revision"])
    )


def sanitize_execution_diagnostic(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict) or not _diagnostic_envelope(value):
        return None
    if (
        value["event_type"] != "execution_diagnostic"
        or not isinstance(value.get("stage"), str) or value["stage"] not in DIAGNOSTIC_STAGES
        or not isinstance(value.get("reason"), str) or value["reason"] not in DIAGNOSTIC_REASONS
        or not isinstance(value.get("symbol"), str) or not _SYMBOL.fullmatch(value["symbol"])
    ):
        return None
    elapsed = value.get("elapsed_ms")
    if (
        not isinstance(elapsed, (int, float)) or isinstance(elapsed, bool)
        or not 0 <= elapsed <= 1e12 or not math.isfinite(elapsed)
    ):
        return None
    result = {key: value[key] for key in (
        "event_type", "schema_version", "cycle_id", "revision", "symbol", "stage", "reason",
        "elapsed_ms",
    )}
    result["observed_at"] = datetime.fromisoformat(value["observed_at"].replace("Z", "+00:00"))\
        .astimezone(UTC).isoformat().replace("+00:00", "Z")
    for key in DIAGNOSTIC_NUMBERS:
        number = value.get(key)
        if (
            isinstance(number, (int, float)) and not isinstance(number, bool)
            and abs(number) <= 1e12 and math.isfinite(number)
        ):
            result[key] = number
    provider = value.get("provider")
    if isinstance(provider, str) and provider in DIAGNOSTIC_PROVIDERS:
        result["provider"] = provider
    return result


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
    if role != "worker":
        return True
    allowed_reasons = HEALTHY_WORKER_STATUS_REASONS.get(str(report.get("status")))
    return allowed_reasons is not None and tuple(reason_codes) in allowed_reasons


def _latest_report(name: str, *, since: str = "2m") -> dict[str, Any] | None:
    reports = _recent_reports(name, since=since)
    return reports[-1] if reports else None


def _recent_reports(
    name: str, *, since: str = "2m", diagnostics: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], ...]:
    """Keep all cycles in the overlap window, not just the most recent sample."""
    raw = _run("docker", "logs", "--since", since, name)
    reports: list[dict[str, Any]] = []
    for line in raw.splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            diagnostic = sanitize_execution_diagnostic(value)
            if diagnostic is not None:
                if diagnostics is not None:
                    diagnostics.append(diagnostic)
                continue
            if value.get("event_type") == "worker_cycle_started" and _diagnostic_envelope(value):
                continue
            reports.append(value)
    return tuple(reports)


def _worker_heartbeat_current(report: Mapping[str, Any] | None) -> bool:
    """A recent valid cycle proves liveness, even when execution is fail-closed."""
    return bool(
        report is not None
        and report.get("mode") == "PAPER"
        and isinstance(report.get("status"), str)
        and report.get("status") in {
            "IDLE", "BLOCKED", "FAILED_CLOSED", "PAPER_CYCLE_COMPLETE", "RECOVERY_COMPLETE"
        }
        and isinstance(report.get("submission_attempted"), bool)
        and isinstance(report.get("reason_codes"), list)
        and all(isinstance(code, str) for code in report["reason_codes"])
    )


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
    diagnostics: list[dict[str, Any]] = []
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
        if role == "worker":
            # Polls may be up to two minutes apart during recovery. Overlapping
            # history must include failed 30-second cycles between host polls.
            reports = _recent_reports(CONTAINERS[role], since="2m", diagnostics=diagnostics)
            checks["worker_heartbeat"] = (
                checks["worker_running"]
                and bool(reports)
                and _worker_heartbeat_current(reports[-1])
            )
            checks["worker_execution_health"] = (
                checks["worker_heartbeat"]
                and all(_runtime_report_healthy(role, value) for value in reports)
            )
            continue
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
        "execution_diagnostics": diagnostics,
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
