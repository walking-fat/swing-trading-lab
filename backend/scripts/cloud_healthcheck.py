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
from datetime import UTC, datetime, timedelta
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
    "cycle_exit_supervision", "cycle_entry_preflight", "cycle_entry_recovery",
    "cycle_post_recovery_preflight", "cycle_research_observation",
    "cycle_entry_claim", "cycle_entry_execution",
        "capability_reporting",
        "closed_pre_journal",
        "closed_post_journal",
    "cycle", "identity", "emergency", "orders", "fills", "positions", "clock",
    "closed_session", "calendar", "broker_validation", "slow_facts", "history",
    "events", "market_snapshot", "market_validation", "assembly", "exit_validation",
    "degraded_exit", "account", "order_lookup", "other_read",
})
DIAGNOSTIC_REASONS = frozenset({
    "SLOW_CACHE_HIT", "SLOW_REFRESH_ATTEMPT", "SLOW_REFRESH_FAILED", "SLOW_REFRESH_SUCCESS",
    "BOUND_EVENT_CONTEXT", "BOUND_SESSION_CLOSE", "BOUND_DAY_TEN_CUTOFF",
    "BOUND_CHECKPOINT_AGE", "BOUND_BROKER_AGE",
    "BOUND_SLOW_TTL", "BOUND_EVENT_CUTOFF", "BOUND_POST_CLOSE",
    "PHASE_COMPLETE",
        "PROOF_TIME_INVALID",
        "PROOF_OBLIGATION_PRESENT",
        "PROOF_STATE_INVALID",
        "PROOF_ENTRY_INVALID",
        "PROOF_FILLS_INVALID",
        "PROOF_ORDERS_INVALID",
        "PROOF_PRICE_INVALID",
        "PROOF_OBSERVATION_INVALID",
        "PROOF_FULL_UNAVAILABLE",
        "CAPABILITY_COVERAGE_INCOMPLETE",
        "CAPABILITY_CONTEXT_INVALID",
        "CAPABILITY_PREFLIGHT_INVALID",
        "CAPABILITY_VERIFIER_REJECTED",
        "CAPABILITY_EXPIRED",
        "CAPABILITY_EXCEPTION",
        "VERIFY_INPUT_INVALID",
        "VERIFY_CHECKPOINT_INVALID",
        "VERIFY_POSITION_SHAPE_INVALID",
        "VERIFY_POSITION_VALUE_INVALID",
        "VERIFY_POSITION_HASH_INVALID",
        "VERIFY_EXPOSURE_MISMATCH",
        "VERIFY_SNAPSHOT_SUPERSEDED",
        "VERIFY_ORDERS_MISMATCH",
        "VERIFY_LIFECYCLE_CHANGED",
        "VERIFY_EMERGENCY_UNCLEAR",
        "CLOSED_TIMING_MISSING",
        "CLOSED_TIMEZONE_INVALID",
        "CLOSED_MONOTONIC_INVALID",
        "CLOSED_WALL_ORDER_INVALID",
        "CLOSED_COLLECTION_WALL_EXPIRED",
        "CLOSED_COLLECTION_MONOTONIC_EXPIRED",
        "CLOSED_CONSUME_MONOTONIC_EXPIRED",
        "CLOSED_COLLECTION_CLOCK_SKEW",
        "CLOSED_CONSUME_CLOCK_SKEW",
        "CLOSED_BROKER_CLOCK_AGE_INVALID",
        "CLOSED_CONSUME_WALL_EXPIRED",
        "CLOSED_CLOCK_DEADLINE_EXPIRED",
        "CLOSED_NEXT_OPEN_REACHED",
        "CLOSED_MONOTONIC_ORDER_INVALID",
        "CLOSED_LOCAL_STATE_CHANGED",
        "CLOSED_EMERGENCY_RECHECK_FAILED",
        "CLOSED_SETUP_MISMATCH",
        "CLOSED_PLAN_MISMATCH",
        "CLOSED_ENTRY_MISMATCH",
        "CLOSED_SYMBOL_MISMATCH",
        "CLOSED_SNAPSHOT_INCOMPLETE",
        "CLOSED_SESSION_REOPENED",
        "CLOSED_SNAPSHOT_CLOCK_INVALID",
        "CLOSED_NEXT_OPEN_INVALID",
        "CLOSED_OBSERVATION_NOT_NEW",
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
    "headroom_ms", "remaining_ms",
        "collection_wall_ms",
        "consume_age_ms",
        "after_collection_ms",
        "clock_age_ms",
        "clock_skew_ms",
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
    for key in ("source_refreshed_at", "source_expires_at", "source_checked_at"):
        parsed = _utc_timestamp(value.get(key))
        if parsed is not None:
            result[key] = parsed.isoformat()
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
    if role == "planner":
        task = report.get("planner_task_status")
        coverage = report.get("planner_nomination_coverage_complete")
        if task is None and coverage is None:
            # Legacy retry IDLE does not distinguish a failed task from progress.
            return bool(
                (report.get("status") == "PLAN_ONLY_COMPLETE" and reason_codes == [])
                or (report.get("status") == "IDLE"
                    and reason_codes == ["SIGNAL_SESSION_ALREADY_PROCESSED"])
            )
        return bool(
            coverage is True
            and ((task == "COMPLETE" and (
                (report.get("status") == "PLAN_ONLY_COMPLETE" and reason_codes == [])
                or (report.get("status") == "IDLE"
                    and reason_codes == ["SIGNAL_SESSION_ALREADY_PROCESSED"])))
                 or (task == "PROGRESS" and report.get("status") == "IDLE"
                     and reason_codes in ([], ["PLAN_ONLY_RETRY_DEFERRED"])))
        )
    allowed_reasons = HEALTHY_WORKER_STATUS_REASONS.get(str(report.get("status")))
    return bool(
        allowed_reasons is not None and tuple(reason_codes) in allowed_reasons
        and report.get("degraded_exit_symbols", []) == []
        and report.get("protected_exit_assessment") is None
        and report.get("capability_assessment") is None
        and report.get("required_exit_actions", []) == []
        and isinstance(report.get("exit_application_statuses", []), list)
        and all(value == "APPLIED" for value in report.get("exit_application_statuses", []))
        and _exit_report_shape_valid(report)
    )


def _exit_report_shape_valid(report: Mapping[str, Any]) -> bool:
    fields = {"exit_states", "exit_application_statuses", "recovered_exits"}
    if not fields.intersection(report):
        return True  # Pre-contract healthy worker; no degradation can be inferred.
    states = report.get("exit_states")
    statuses = report.get("exit_application_statuses")
    return bool(
        isinstance(states, list) and isinstance(statuses, list)
        and type(report.get("recovered_exits")) is int
        and 0 <= len(states) == len(statuses) == report["recovered_exits"] <= 24
        and all(state in ("INITIAL_PROTECTION", "RUNNER", "CLOSED", "AWAITING_ENTRY_TERMINAL")
                for state in states)
    )


def _utc_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return result if result.tzinfo is not None and result.utcoffset() == timedelta(0) else None


def _safe_symbols(value: object) -> bool:
    return bool(
        isinstance(value, list) and 0 < len(value) <= 24
        and all(isinstance(symbol, str) and _SYMBOL.fullmatch(symbol)
                and symbol != "UNKNOWN" for symbol in value)
        and len(set(value)) == len(value)
    )


def _worker_degradation(report: Mapping[str, Any]) -> dict[str, Any] | None:
    """Validate producer proof, never infer protection from a diagnostic warning.

    This describes a completed cycle only. Its deadline is not renewed by host
    polls, and nothing here grants current order or price-trigger authority.
    """
    proof = report.get("protected_exit_assessment")
    if not _worker_heartbeat_current(report) or not isinstance(proof, dict):
        return None
    if (
        set(proof) != {"schema_version", "status", "observed_at", "valid_until", "symbols"}
        or type(proof["schema_version"]) is not int or proof["schema_version"] != 1
        or proof["status"] != "ACCEPTED" or not _safe_symbols(proof["symbols"])
        or report.get("degraded_exit_symbols") != proof["symbols"]
    ):
        return None
    observed = _utc_timestamp(proof["observed_at"])
    deadline = _utc_timestamp(proof["valid_until"])
    if observed is None or deadline is None or not timedelta(0) < deadline - observed <= timedelta(
        seconds=60
    ):
        return None
    statuses = report.get("exit_application_statuses")
    states = report.get("exit_states")
    if (
        not isinstance(statuses, list) or not isinstance(states, list)
        or type(report.get("recovered_exits")) is not int
        or not 0 < len(statuses) == len(states) == report["recovered_exits"] <= 24
        or any(value not in ("APPLIED", "DEGRADED") for value in statuses)
        or statuses.count("DEGRADED") != len(proof["symbols"])
        or any(state not in ("INITIAL_PROTECTION", "RUNNER", "CLOSED") for state in states)
        or any(state != "INITIAL_PROTECTION" for state, status in zip(states, statuses, strict=True)
               if status == "DEGRADED")
    ):
        return None
    reasons = report["reason_codes"]
    if reasons.count("PROTECTED_EXIT_TRADE_STALE") != 1 or len(set(reasons)) != len(reasons):
        return None
    # Removing the ONE validated limitation must leave a previously healthy
    # terminal outcome. Any additional failed gate keeps the whole cycle critical.
    normal = dict(report)
    normal.update(
        reason_codes=[reason for reason in reasons if reason != "PROTECTED_EXIT_TRADE_STALE"],
        degraded_exit_symbols=[], protected_exit_assessment=None,
        exit_application_statuses=["APPLIED"] * len(statuses),
    )
    if not _runtime_report_healthy("worker", normal):
        return None
    return {"symbols": sorted(proof["symbols"]), "observed_at": proof["observed_at"],
            "basis": "ADR0027_AS_OF_CYCLE"}


def _capability_assessment(value: object, *, now: datetime) -> dict[str, Any] | None:
    """Validate completed-cycle reporting evidence; never executable authority."""
    if not isinstance(value, dict) or set(value) != {
        "schema_version", "classification", "classification_as_of", "reporting_valid_until",
        "exposure_symbols", "holdings", "reconciliation_status", "new_entry_authorized",
    }:
        return None
    if (type(value["schema_version"]) is not int or value["schema_version"] != 1
            or value["classification"] != "PROTECTED_DATA_LIMITED"
            or value["reconciliation_status"] != "CLEAR"
            or value["new_entry_authorized"] is not False
            or not _safe_symbols(value["exposure_symbols"])):
        return None
    completed = _utc_timestamp(value["classification_as_of"])
    deadline = _utc_timestamp(value["reporting_valid_until"])
    if (completed is None or deadline is None or now.tzinfo is None
            or not completed <= now < deadline
            or not timedelta(0) < deadline - completed <= timedelta(minutes=2)):
        return None
    holdings = value["holdings"]
    if not isinstance(holdings, list) or len(holdings) != len(value["exposure_symbols"]):
        return None
    symbols: list[str] = []
    limited = False
    for holding in holdings:
        if not isinstance(holding, dict) or set(holding) != {
            "symbol", "phase", "protection_verified_at", "protection_identity_hash",
            "last_full_observed_at", "missing_observation_since", "unavailable_actions", "coverage",
        }:
            return None
        symbol = holding["symbol"]
        if not _safe_symbols([symbol]) or symbol in symbols:
            return None
        symbols.append(symbol)
        phase = holding["phase"]
        identity = holding["protection_identity_hash"]
        if (phase not in ("INITIAL_PROTECTION", "RUNNER")
                or holding["coverage"] != "VERIFIED_AT_OBSERVATION"
                or not isinstance(identity, str)
                or re.fullmatch(r"[0-9a-f]{64}", identity) is None):
            return None
        verified = _utc_timestamp(holding["protection_verified_at"])
        full = _utc_timestamp(holding["last_full_observed_at"])
        if (verified is None or full is None or not verified <= completed or full > completed
                or completed - verified > timedelta(minutes=2)
                or deadline > verified + timedelta(minutes=2)):
            return None
        actions = holding["unavailable_actions"]
        expected = ["TARGET_EVALUATION" if phase == "INITIAL_PROTECTION"
                    else "RUNNER_STOP_EVALUATION", "TRADE_THRESHOLD_HISTORY"]
        if actions == expected:
            if full > verified or _utc_timestamp(holding["missing_observation_since"]) != full:
                return None
            limited = True
        elif (actions != [] or holding["missing_observation_since"] is not None
              or full < verified):
            return None
    return value if limited and set(symbols) == set(value["exposure_symbols"]) else None


def _worker_capability(report: Mapping[str, Any], *, now: datetime) -> dict[str, Any] | None:
    proof = _capability_assessment(report.get("capability_assessment"), now=now)
    if proof is None or not _worker_heartbeat_current(report):
        return None
    reasons = report["reason_codes"]
    statuses = report.get("exit_application_statuses")
    states = report.get("exit_states")
    if (report.get("status") != "BLOCKED" or report.get("submission_attempted") is not False
            or report.get("claimed_new_intent") is not False
            or report.get("required_exit_actions", []) != []
            or len(reasons) != len(set(reasons)) or "PROTECTED_DATA_LIMITED" not in reasons
            or not set(reasons) <= {"PROTECTED_DATA_LIMITED", "PROTECTED_EXIT_TRADE_STALE"}
            or not _exit_report_shape_valid(report)
            or not isinstance(statuses, list) or not isinstance(states, list)
            or len(statuses) != len(proof["holdings"])):
        return None
    for holding, state, status in zip(proof["holdings"], states, statuses, strict=True):
        if state != holding["phase"] or status not in ("APPLIED", "DEGRADED", "DATA_LIMITED"):
            return None
        if bool(holding["unavailable_actions"]) != (status in ("DEGRADED", "DATA_LIMITED")):
            return None
        if status == "DEGRADED" and state != "INITIAL_PROTECTION":
            return None
    return proof


def _planner_coverage_degraded(report: Mapping[str, Any] | None) -> bool:
    if report is None:
        return False
    return bool(
        report.get("mode") == "PLAN_ONLY"
        and report.get("submission_attempted") is False
        and report.get("planner_task_status") == "COMPLETE"
        and report.get("planner_nomination_coverage_complete") is False
        and ((report.get("status") == "PLAN_ONLY_COMPLETE"
              and report.get("reason_codes") == ["PLAN_ONLY_NOMINATION_COVERAGE_UNAVAILABLE"])
             or (report.get("status") == "IDLE" and report.get("reason_codes") == [
                 "SIGNAL_SESSION_ALREADY_PROCESSED", "PLAN_ONLY_NOMINATION_COVERAGE_UNAVAILABLE",
             ]))
    )


def validate_degraded_health_report(
    report: Mapping[str, Any], *, now: datetime | None = None,
) -> bool:
    """Only explicitly validated execution or completed-planner coverage warnings."""
    checks = report.get("checks")
    limitation = report.get("worker_degradation")
    if not isinstance(checks, dict) or any(type(value) is not bool for value in checks.values()):
        return False
    failed = sorted(name for name, passed in checks.items() if not passed)
    if (report.get("status") != "degraded" or not failed
            or report.get("failed") != failed or report.get("warnings") != failed
            or not set(failed).issubset({"worker_execution_health", "planner_coverage"})):
        return False
    if ((report.get("planner_coverage_status") == "UNAVAILABLE_NOMINATIONS")
            != ("planner_coverage" in failed)):
        return False
    if "planner_coverage" in failed and not (
        checks.get("planner_running") is True and checks.get("planner_heartbeat") is True
        and report.get("planner_coverage_status") == "UNAVAILABLE_NOMINATIONS"
    ):
        return False
    if "worker_execution_health" not in failed:
        return bool(report.get("worker_execution_status") == "FULL"
                    and checks.get("worker_execution_health") is True
                    and checks.get("worker_running") is True
                    and checks.get("worker_heartbeat") is True and limitation is None)
    if report.get("worker_execution_status") == "PROTECTED_DATA_LIMITED":
        return bool(
            checks.get("worker_running") is True and checks.get("worker_heartbeat") is True
            and limitation is None
            and _capability_assessment(report.get("capability_assessment"),
                                       now=now or datetime.now(UTC)) is not None
        )
    return bool(
        report.get("worker_execution_status") == "DEGRADED"
        and checks.get("worker_running") is True and checks.get("worker_heartbeat") is True
        and isinstance(limitation, dict)
        and set(limitation) == {"symbols", "observed_at", "basis"}
        and limitation.get("basis") == "ADR0027_AS_OF_CYCLE"
        and _safe_symbols(limitation.get("symbols"))
        and _utc_timestamp(limitation.get("observed_at")) is not None
    )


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



# Persist only known execution vocabulary; never arbitrary exception/provider text.
FAILURE_SUMMARY_REASONS = frozenset({
    "CLOSED_SESSION_FACTS_INVALID", "CLOSED_SESSION_LOCAL_STATE_CHANGED",
    "CLOSED_SESSION_EXIT_REQUIRES_ATTENTION", "CLOSED_SESSION_PROTECTION_MISMATCH",
    "WORKER_CYCLE_FAILED", "EXIT_FACTS_UNAVAILABLE", "EXIT_FACTS_INCOMPLETE_OR_STALE",
    "EXIT_BROKER_OBSERVATION_JOURNAL_FAILED", "EXISTING_EXIT_REQUIRES_ATTENTION",
    "PROTECTED_EXIT_DEGRADATION_INVALID", "PROTECTED_EXIT_DEGRADATION_EXPIRED",
    "PROTECTED_EXIT_TRADE_STALE", "ENTRY_PREFLIGHT_FAILED", "MARKET_SESSION_CLOSED",
    "RECONCILIATION_NOT_CLEAR", "BOOTSTRAP_NOT_CLEAR",
    "EXIT_REQUIRED_BLOCKED", "EXIT_REQUIRED_EVIDENCE_INVALID", "PROTECTED_DATA_LIMITED",
    "NO_PENDING_PLAN", "NO_TRIGGERED_PLAN", "EXISTING_INTENTS_RECOVERED",
})


def sanitize_required_exit_action(value: object) -> dict[str, str] | None:
    """Bounded incident detail only; this record never establishes permission."""
    if not isinstance(value, dict) or set(value) != {
        "symbol", "required_action", "detected_at", "dispatch_status",
    }:
        return None
    if (not _safe_symbols([value["symbol"]])
            or value["required_action"] not in (
                "EMERGENCY_EXIT", "EVENT_EXIT", "TIME_EXIT", "PROTECTIVE_TRIGGER_REVIEW",
            )
            or value["dispatch_status"] != "EXIT_REQUIRED_BLOCKED"
            or _utc_timestamp(value["detected_at"]) is None):
        return None
    return dict(value)


def _worker_failure_summary(report: Mapping[str, Any]) -> dict[str, Any]:
    """Bounded incident evidence, independent of the health classification."""
    status = report.get("status")
    reasons = report.get("reason_codes")
    statuses = report.get("exit_application_statuses")
    result: dict[str, Any] = {
        "status": status if isinstance(status, str) and status in {
            "IDLE", "BLOCKED", "FAILED_CLOSED", "PAPER_CYCLE_COMPLETE", "RECOVERY_COMPLETE"
        } else "UNKNOWN",
        "reason_codes": [
            code if isinstance(code, str) and code in FAILURE_SUMMARY_REASONS else "UNKNOWN"
            for code in reasons[:20]
        ] if isinstance(reasons, list) else [],
        "exit_application_statuses": [
            value if isinstance(value, str) and value in {
                "APPLIED", "BLOCKED", "DEGRADED", "DATA_LIMITED",
            }
            else "UNKNOWN" for value in statuses[:24]
        ] if isinstance(statuses, list) else [],
        "exit_report_shape_valid": _exit_report_shape_valid(report),
    }
    required = report.get("required_exit_actions")
    if isinstance(required, list):
        result["required_exit_actions"] = [
            action for value in required[:24]
            if (action := sanitize_required_exit_action(value)) is not None
        ]
    if isinstance(report.get("submission_attempted"), bool):
        result["submission_attempted"] = report["submission_attempted"]
    revision = report.get("revision")
    if isinstance(revision, str) and _REVISION.fullmatch(revision):
        result["revision"] = revision
    try:
        cycle = uuid.UUID(str(report.get("cycle_id")))
        if cycle.int and str(cycle) == report.get("cycle_id"):
            result["cycle_id"] = str(cycle)
    except ValueError:
        pass
    return result


def collect_health(*, now: datetime | None = None) -> dict[str, Any]:
    checks: dict[str, bool] = {}
    diagnostics: list[dict[str, Any]] = []
    execution_status = "FAILED"
    worker_failures: list[dict[str, Any]] = []
    worker_failure_count = 0
    degradation: dict[str, Any] | None = None
    capability: dict[str, Any] | None = None
    capability_history: list[dict[str, str]] = []
    planner_coverage_status = "UNKNOWN"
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
            history_started_at = now or datetime.now(UTC)
            history_floor = history_started_at - timedelta(minutes=2)
            reports = _recent_reports(
                CONTAINERS[role], since=history_floor.isoformat(), diagnostics=diagnostics,
            )
            checks["worker_heartbeat"] = (
                checks["worker_running"]
                and bool(reports)
                and _worker_heartbeat_current(reports[-1])
            )
            checks["worker_execution_health"] = (
                checks["worker_heartbeat"]
                and all(_runtime_report_healthy(role, value) for value in reports)
            )
            failures = [value for value in reports if not _runtime_report_healthy(role, value)]
            worker_failure_count = len(failures)
            worker_failures = [_worker_failure_summary(value) for value in failures[-8:]]
            if checks["worker_execution_health"]:
                execution_status = "FULL"
            elif checks["worker_heartbeat"]:
                limitations = [_worker_degradation(value) for value in reports]
                completed_at = now or datetime.now(UTC)
                limitations = [value if value is not None and history_floor <= (
                    datetime.fromisoformat(
                        value["observed_at"].replace("Z", "+00:00")
                    )
                ) <= completed_at else None for value in limitations]
                # Historical noncritical evidence is judged at its own cycle time.
                # Its expired display lifetime must not create a new critical incident.
                capabilities = []
                for value in reports:
                    raw = value.get("capability_assessment")
                    as_of = _utc_timestamp(raw.get("classification_as_of")) if isinstance(
                        raw, dict
                    ) else None
                    capabilities.append(_worker_capability(value, now=as_of) if (
                        as_of is not None and history_floor <= as_of <= completed_at
                    ) else None)
                noncritical_history = all(
                    _runtime_report_healthy(role, value)
                    or limitation is not None or proof is not None
                    for value, limitation, proof in zip(
                        reports, limitations, capabilities, strict=True
                    )
                )
                latest_capability = _worker_capability(reports[-1], now=completed_at)
                if noncritical_history and latest_capability is not None:
                    execution_status = "PROTECTED_DATA_LIMITED"
                    capability = latest_capability
                elif (noncritical_history and any(proof is not None for proof in capabilities)
                      and _runtime_report_healthy(role, reports[-1])):
                    # Current FULL stands on its own report; the alert state machine
                    # still requires five continuous healthy minutes for recovery.
                    execution_status = "FULL"
                    checks["worker_execution_health"] = True
                    capability_history = [{
                        "classification": proof["classification"],
                        "classification_as_of": proof["classification_as_of"],
                    } for proof in capabilities if proof is not None]
                elif (noncritical_history and limitations[-1] is not None
                      and any(proof is not None for proof in capabilities)):
                    execution_status = "DEGRADED"
                    degradation = limitations[-1]
                elif all(_runtime_report_healthy(role, value) or limitation is not None
                       for value, limitation in zip(reports, limitations, strict=True)):
                    accepted = [value for value in limitations if value is not None]
                    if accepted:
                        execution_status = "DEGRADED"
                        degradation = {
                            "symbols": sorted({symbol for value in accepted
                                               for symbol in value["symbols"]}),
                            "observed_at": max(value["observed_at"] for value in accepted),
                            "basis": "ADR0027_AS_OF_CYCLE",
                        }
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
        if role == "planner":
            if _planner_coverage_degraded(report):
                checks["planner_heartbeat"] = checks["planner_running"]
                checks["planner_coverage"] = False
                planner_coverage_status = "UNAVAILABLE_NOMINATIONS"
            elif checks["planner_heartbeat"]:
                planner_coverage_status = "COMPLETE" if (
                    report is not None and report.get("planner_task_status") == "COMPLETE"
                ) else "PROGRESS_OR_LEGACY"

    failed = sorted(name for name, passed in checks.items() if not passed)
    warning_checks = []
    if execution_status in {"DEGRADED", "PROTECTED_DATA_LIMITED"}:
        warning_checks.append("worker_execution_health")
    if planner_coverage_status == "UNAVAILABLE_NOMINATIONS":
        warning_checks.append("planner_coverage")
    warning = bool(failed) and failed == sorted(warning_checks)
    return {
        "status": "degraded" if warning else "healthy" if not failed else "unhealthy",
        "checks": checks,
        "failed": failed,
        "worker_execution_status": execution_status,
        "worker_degradation": degradation,
        "capability_assessment": capability,
        "worker_capability_history": capability_history,
        "warnings": sorted(warning_checks) if warning else [],
        "planner_coverage_status": planner_coverage_status,
        "execution_diagnostics": diagnostics,
        "worker_failure_reports": worker_failures,
        "worker_failure_report_count": worker_failure_count,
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
    return 0 if report["status"] == "healthy" or validate_degraded_health_report(report) else 1


if __name__ == "__main__":
    sys.exit(main())
