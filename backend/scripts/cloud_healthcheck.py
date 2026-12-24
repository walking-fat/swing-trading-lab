"""Independent, sanitized health check for the single-host cloud deployment."""

from __future__ import annotations

import json
import math
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Any
from urllib.request import urlopen
from zoneinfo import ZoneInfo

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
        # Paused per the signed strategy plan (ledger A-07/N-05).
        "STRATEGY_HYPOTHESIS_ENABLED": "false",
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
            # Pending plans blocked only by capacity gates (slots, risk,
            # notional): a normal trading state. Healthy only as the sole code;
            # with any data/context failure the report stays unhealthy.
            ("EXPOSURE_INELIGIBLE",),
            # W-41: the Champion earnings/event gate blocks new entries only
            # (it never gates exits or protection). Healthy only as the sole
            # code, like the capacity gate above.
            ("EVENT_INELIGIBLE",),
        }
    ),
    "IDLE": frozenset({("NO_TRIGGERED_PLAN",)}),
    "PAPER_CYCLE_COMPLETE": frozenset({()}),
    "RECOVERY_COMPLETE": frozenset({("EXISTING_INTENTS_RECOVERED",)}),
}

BACKUP_DIRECTORY = Path("/opt/swing-trading-assistant/backups")
# swing-dividends.timer (W-01a) writes one report per run here (cloud_dividends.py).
DIVIDEND_REPORT_DIRECTORY = BACKUP_DIRECTORY / "dividends"
DIVIDEND_REPORT_PATTERN = re.compile(r"^dividends-\d{8}T\d{6}Z\.json$")
# The timer runs on days 25-31 and 1-7, so passing runs are at most 18 days apart.
DIVIDEND_REPORT_MAX_AGE = timedelta(days=21)

# W-47 Part B: the session before the newest evaluation cut has no qualifying maturation
# pass row (18.2 criterion), so it has no cut-completion evidence and cannot get one: a
# later refresh belongs to a later completed session. Degraded only, and cleared when the
# following cut starts. Facts come from the stored rows, so no copy of the Part B switch is
# needed here: a cut marker is written only for sessions on or after it, and without a
# marker (before the first Part B cut) the answer is NONE.
# "Required a pass" = a Part B setup-qualified evaluation of an earlier session still had a
# horizon without a state row when this session closed.
MATURATION_PASS_CRITERION = "w47b-post-refresh-maturation-v1"
MATURATION_PASS_STATUSES = ("ACCEPTED", "CAPACITY_SKIPPED", "ENTRY_AUTHORITY_DISABLED")
MATURATION_PASS_SESSION_OPTIONS = (
    "-c default_transaction_read_only=on -c statement_timeout=5000"
)
MATURATION_PASS_QUERY = f"""
    WITH cut AS (
      SELECT max(signal_session) AS newest, min(signal_session) AS effective
      FROM evaluation_cut_markers
    ), previous AS (
      SELECT market.session_date, market.close_at FROM market_sessions market, cut
      WHERE market.session_date < cut.newest AND market.session_date >= cut.effective
      ORDER BY market.session_date DESC LIMIT 1
    )
    SELECT coalesce((
      SELECT previous.session_date::text FROM previous, cut
      WHERE NOT EXISTS (
          SELECT 1 FROM shadow_maturation_passes pass
          WHERE pass.completed_session = previous.session_date
            AND pass.criterion_id = '{MATURATION_PASS_CRITERION}'
            AND pass.refresh_started_at >= previous.close_at)
        AND EXISTS (
          SELECT 1 FROM strategy_evaluations evaluation
          WHERE evaluation.status IN ({", ".join(f"'{s}'" for s in MATURATION_PASS_STATUSES)})
            AND evaluation.signal_session >= cut.effective
            AND evaluation.signal_session < previous.session_date
            AND (SELECT count(*) FROM shadow_candidate_outcome_states state
                 WHERE state.evaluation_id = evaluation.id
                   AND state.recorded_at < previous.close_at) < 4)
    ), 'NONE')
"""

# Planner reason codes on a COMPLETE task whose Champion output is durable but a
# post-publication part is degraded (wire contract with plan_only_state). Each
# maps to its own degraded health check; none is critical and none is mailed.
PLANNER_DEGRADED_REASONS = {
    "PLAN_ONLY_CHAMPION_INPUT_CONFLICT_AFTER_PUBLICATION": "planner_champion_conflict",
    "PLAN_ONLY_POST_PUBLICATION_STEP_FAILED": "planner_post_publication",
    # Repeated or session-closing Shadow planning failure (research only).
    "SHADOW_PLANNING_FAILED_CLOSED": "planner_shadow_planning",
    # The session's universe release is not this publisher's; nothing was published.
    "PLAN_ONLY_RELEASE_BINDING_REFUSED": "planner_release_binding",
}
# A first Shadow planning failure with a bounded retry pending: informational.
PLANNER_INFORMATIONAL_REASONS = frozenset({"SHADOW_PLANNING_RETRY_PENDING"})
# Planner idle because the Paper strategy is frozen (healthy; surfaced as info).
PLANNER_FROZEN_REASON = "PAPER_STRATEGY_FROZEN"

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
    "BAR_STAMP_TOLERANCE_MAPPED",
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
        or value["event_type"] not in {
            "execution_diagnostic", "worker_cycle_started", "worker_cycle_exception",
        }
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
            # A fail-closed Shadow step is its own degraded warning
            # (governor_shadow); trials and activation still decide the cycle.
            statuses = {"IDLE", "COMPLETE", "DEFERRED"} | (
                {"FAILED_CLOSED"} if _governor_shadow_failed(report) else set()
            )
            return bool(
                report.get("status") in statuses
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
        if task == "COMPLETE":
            # Degraded post-publication parts are separate warnings, not a failed cycle.
            reason_codes = _planner_core_reasons(reason_codes)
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
                     and reason_codes in ([], ["PLAN_ONLY_RETRY_DEFERRED"]))
                 # Governor froze the strategy: no new plans, upkeep only (green,
                 # like the governor's DEFERRED; the freeze was already mailed).
                 or (task == "FROZEN" and report.get("status") == "IDLE"
                     and reason_codes == [PLANNER_FROZEN_REASON]))
        )
    if _deferred_entry_with_exit_progress(report):
        return True
    allowed_reasons = HEALTHY_WORKER_STATUS_REASONS.get(str(report.get("status")))
    return bool(
        allowed_reasons is not None and tuple(reason_codes) in allowed_reasons
        and report.get("degraded_exit_symbols", []) == []
        and report.get("data_limited_exit_symbols", []) == []
        and report.get("protected_exit_assessment") is None
        and report.get("capability_assessment") is None
        and report.get("required_exit_actions", []) == []
        and isinstance(report.get("exit_application_statuses", []), list)
        and all(value == "APPLIED" for value in report.get("exit_application_statuses", []))
        and _exit_report_shape_valid(report)
    )


# PS-079: exit supervision advanced broker orders this cycle, so the entry
# preflight deferred (fail-closed transient). Healthy only when that is the sole
# non-exit reason and every exit result is APPLIED (stable or a pending phase).
ENTRY_DEFERRAL_REASON = "ENTRY_PREFLIGHT_DEFERRED_EXIT_ACTIONS"
EXIT_PROGRESS_REASONS = frozenset({
    "EXISTING_EXIT_ACTION_CHAIN_ADVANCED", "EXISTING_EXIT_REQUIRES_ATTENTION",
    "EXIT_IN_PROGRESS",  # PS-104
})
_PROGRESS_EXIT_STATES = frozenset({
    "AWAITING_ENTRY_TERMINAL", "ENTRY_CANCEL_PENDING", "INITIAL_PROTECTION",
    "FIRST_REDUCTION_PENDING", "RUNNER", "RUNNER_STOP_PENDING", "FULL_EXIT_PENDING",
    "PROTECTIVE_EXIT_PENDING", "PROTECTION_RESTORE_PENDING", "CLOSED",
})


def _deferred_entry_with_exit_progress(report: Mapping[str, Any]) -> bool:
    reasons = report.get("reason_codes")
    states = report.get("exit_states")
    statuses = report.get("exit_application_statuses")
    return bool(
        report.get("status") == "BLOCKED"
        and isinstance(reasons, list) and reasons[:1] == [ENTRY_DEFERRAL_REASON]
        and all(isinstance(code, str) for code in reasons)
        and set(reasons[1:]) <= EXIT_PROGRESS_REASONS
        and isinstance(states, list) and isinstance(statuses, list) and statuses
        and type(report.get("recovered_exits")) is int
        and len(states) == len(statuses) == report["recovered_exits"] <= 24
        and all(value == "APPLIED" for value in statuses)
        and all(state in _PROGRESS_EXIT_STATES for state in states)
        and report.get("degraded_exit_symbols", []) == []
        and report.get("data_limited_exit_symbols", []) == []
        and report.get("protected_exit_assessment") is None
        and report.get("capability_assessment") is None
        and report.get("required_exit_actions", []) == []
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


def _governor_shadow_failed(report: Mapping[str, Any] | None) -> bool:
    """The governor kept cycling; only its research-only Shadow step failed closed."""
    shadow = report.get("shadow") if report is not None else None
    return bool(
        isinstance(shadow, Mapping) and shadow.get("status") == "FAILED_CLOSED"
        and isinstance(shadow.get("failure_reason"), str)
        and shadow.get("nominated") is False and shadow.get("assessed") is False
    )


def _planner_core_reasons(reason_codes: list[str]) -> list[str]:
    return [code for code in reason_codes if code not in PLANNER_DEGRADED_REASONS
            and code not in PLANNER_INFORMATIONAL_REASONS]


def _planner_degraded_checks(report: Mapping[str, Any] | None) -> list[str]:
    """Degraded post-publication checks of a completed planner task, in wire order."""
    if (
        report is None or report.get("mode") != "PLAN_ONLY"
        or report.get("planner_task_status") != "COMPLETE"
        or report.get("status") not in {"PLAN_ONLY_COMPLETE", "IDLE"}
    ):
        return []
    codes = report.get("reason_codes")
    if not isinstance(codes, list):
        return []
    return [PLANNER_DEGRADED_REASONS[code] for code in codes
            if isinstance(code, str) and code in PLANNER_DEGRADED_REASONS]


def _planner_coverage_degraded(report: Mapping[str, Any] | None) -> bool:
    if report is None:
        return False
    codes = report.get("reason_codes")
    core = _planner_core_reasons(codes) if isinstance(codes, list) else codes
    return bool(
        report.get("mode") == "PLAN_ONLY"
        and report.get("submission_attempted") is False
        and report.get("planner_task_status") == "COMPLETE"
        and report.get("planner_nomination_coverage_complete") is False
        and ((report.get("status") == "PLAN_ONLY_COMPLETE"
              and core == ["PLAN_ONLY_NOMINATION_COVERAGE_UNAVAILABLE"])
             or (report.get("status") == "IDLE" and core == [
                 "SIGNAL_SESSION_ALREADY_PROCESSED", "PLAN_ONLY_NOMINATION_COVERAGE_UNAVAILABLE",
             ]))
    )


def _recent_reports(
    name: str, *, since: str = "2m", diagnostics: list[dict[str, Any]] | None = None,
    until: str | None = None,
) -> tuple[dict[str, Any], ...]:
    """Keep all cycles in the overlap window, not just the most recent sample."""
    bound = ("--until", until) if until is not None else ()
    raw = _run("docker", "logs", "--since", since, *bound, name)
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
            if value.get("event_type") in {
                "worker_cycle_started", "worker_cycle_exception",
            } and _diagnostic_envelope(value):
                # Markers, not cycles: the failed cycle still emits its own report.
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


API_READY_TIMEOUT_SECONDS = 10


def _api_ready() -> bool:
    try:
        with urlopen(
            "http://127.0.0.1:8000/health/ready", timeout=API_READY_TIMEOUT_SECONDS,
        ) as response:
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



def _benchmark_dividends_fresh(
    *, directory: Path | None = None, now: float | None = None,
    maximum_age: timedelta = DIVIDEND_REPORT_MAX_AGE,
) -> bool:
    """The newest dividend run passed and is recent; missing or unreadable is stale."""
    directory = directory or DIVIDEND_REPORT_DIRECTORY
    try:
        reports = sorted(
            path for path in directory.iterdir()
            if path.is_file() and DIVIDEND_REPORT_PATTERN.fullmatch(path.name)
        )
        if not reports:
            return False
        newest = reports[-1]
        if newest.stat().st_mtime < (now or time.time()) - maximum_age.total_seconds():
            return False
        body = json.loads(newest.read_text())
    except (OSError, ValueError):
        return False
    return isinstance(body, dict) and body.get("passed") is True


def _maturation_pass_missing() -> str:
    """``MATURATION_PASS_QUERY``'s answer: a session date, ``NONE`` or ``UNKNOWN``.

    Read-only by session default and bounded by a statement timeout. A failed or
    unreadable check is ``UNKNOWN`` (informational), never an error or a condition.
    """
    try:
        answer = _run(
            "docker", "exec", "-e",
            f"PGOPTIONS={MATURATION_PASS_SESSION_OPTIONS}",
            CONTAINERS["postgres"], "psql", "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1",
            "-U", "swing", "-d", "swing", "-c", MATURATION_PASS_QUERY,
        ).strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return "UNKNOWN"
    if answer == "NONE" or re.fullmatch(r"\d{4}-\d{2}-\d{2}", answer):
        return answer
    return "UNKNOWN"


# PS-100: the journal-side checkpoint codes (``persistence/paper_execution.py``
# ``record_pre_entry_checkpoint`` and the preflight in ``paper_worker_runtime``).
# Each means the broker checkpoint could not be matched to the journal, so it is
# the same root cause as RECONCILIATION_NOT_CLEAR: reconciliation_mismatch, critical
# only when sustained (RECONCILIATION_SUSTAIN). One cycle after an exit fill is the
# expected transient and must not page.
CHECKPOINT_MISMATCH_REASONS = frozenset({
    "KNOWN_TERMINAL_RECENT_ORDERS_INCOMPLETE", "KNOWN_OPEN_ORDERS_INCOMPLETE",
    "KNOWN_OPEN_ORDER_SNAPSHOT_MISMATCH", "KNOWN_RECENT_ORDER_WINDOW_MISMATCH",
    "KNOWN_RECENT_ORDER_SNAPSHOT_MISMATCH", "UNKNOWN_RECENT_ORDERS_PRESENT",
})

# W-41: PS-107/W-39 entry-recovery codes the worker reports (worker.py and
# paper_worker_runtime.run_recovery_preflight). Named in incident evidence only:
# each stays an abnormal (degraded) code, and none counts as proof that a cycle
# covered entry recovery (latest_protection_evidence), exactly as when it was
# reported as "UNKNOWN".
ENTRY_RECOVERY_REASONS = frozenset({
    "ENTRY_RECOVERY_CONTEXT_UNAVAILABLE", "ENTRY_RECOVERY_CLOCK_INVALID",
    "ENTRY_RECOVERY_INPUTS_MISSING", "ENTRY_RECOVERY_CANDIDATE_MISMATCH",
    "ENTRY_RECOVERY_INPUTS_INCOMPLETE", "ENTRY_RECOVERY_CONTEXT_EXCEPTION",
    "ENTRY_RECOVERY_JOURNAL_REFUSED", "OTHER_EXIT_REQUIRES_ATTENTION",
})

# PS-108 (W-42): closed-session restore outcomes that are warnings, not pages.
CLOSED_SESSION_RESTORE_WARNINGS = frozenset({
    "CLOSED_SESSION_PROTECTION_RESTORED", "CLOSED_SESSION_RESTORED_STOP_WORKING",
})

# Persist only known execution vocabulary; never arbitrary exception/provider text.
FAILURE_SUMMARY_REASONS = frozenset({
    "CLOSED_SESSION_FACTS_INVALID", "CLOSED_SESSION_LOCAL_STATE_CHANGED",
    "CLOSED_SESSION_EXIT_REQUIRES_ATTENTION", "CLOSED_SESSION_PROTECTION_MISMATCH",
    "WORKER_CYCLE_FAILED", "EXIT_FACTS_UNAVAILABLE", "EXIT_FACTS_INCOMPLETE_OR_STALE",
    "EXIT_BROKER_OBSERVATION_JOURNAL_FAILED", "EXISTING_EXIT_REQUIRES_ATTENTION",
    "PROTECTED_EXIT_DEGRADATION_INVALID", "PROTECTED_EXIT_DEGRADATION_EXPIRED",
    "PROTECTED_EXIT_TRADE_STALE", "ENTRY_PREFLIGHT_FAILED", "MARKET_SESSION_CLOSED",
    "RECONCILIATION_NOT_CLEAR", "BOOTSTRAP_NOT_CLEAR",
    # PS-100: broker-checkpoint mismatch codes (reconciliation_mismatch, 600 s sustain).
    *CHECKPOINT_MISMATCH_REASONS,
    "EXIT_REQUIRED_BLOCKED", "EXIT_REQUIRED_EVIDENCE_INVALID", "PROTECTED_DATA_LIMITED",
    "NO_PENDING_PLAN", "NO_TRIGGERED_PLAN", "EXISTING_INTENTS_RECOVERED",
    "SKIPPED_STALE_DATA", "EXIT_FACTS_INVALID", "INITIAL_PROTECTION_PENDING",
    "UNPROTECTED_POSITION", "UNPROTECTED_FILLED_QUANTITY", "PROTECTIVE_ORDER_MISMATCH",
    "TERMINAL_FILL_INCREASE_REQUIRES_PROTECTION", "EXIT_PROTECTION_RECOVERY_CRITICAL",
    "RECONCILIATION_MISMATCH", "EXISTING_EXIT_QUARANTINED", "EXISTING_INTENT_REQUIRES_ATTENTION",
    "PROVIDER_AUTH_FAILED", "EXIT_DISCREPANCY_NOT_RECORDED", "EXIT_DISCREPANCY_AUDIT_FAILED",
    "ENTRY_PREFLIGHT_DEFERRED_EXIT_ACTIONS",
    # An exit action chain made progress this cycle: healthy beside an entry
    # deferral (above); otherwise a degraded worker warning, never critical.
    "EXISTING_EXIT_ACTION_CHAIN_ADVANCED",
    # PS-087 runner-stop replace outcomes (degraded worker warnings; the prior
    # stop stays in place; a lookup mismatch quarantines as before).
    "EXIT_REPLACE_NOT_APPLIED_PRIOR_STOP_KEPT", "EXIT_REPLACE_PENDING",
    "EXIT_REPLACE_LOOKUP_UNKNOWN", "EXIT_REPLACE_UNSUPPORTED",
    # PS-088 bounded retry of a refused replace (2 refusals per exit, then
    # cancel-then-submit): degraded worker warnings that name the bound.
    "EXIT_REPLACE_REFUSED_1_OF_2", "EXIT_REPLACE_REFUSED_2_OF_2",
    "EXIT_REPLACE_RETRY_WAITING_FOR_NEW_STOP", "EXIT_REPLACE_FALLBACK_CANCEL_THEN_SUBMIT",
    # PS-096 (W-04): a trailing-dead-money-v2 raise is replace-only; when the
    # replace is unavailable the prior stop stays and the cycle is blocked.
    "EXIT_V2_RAISE_REPLACE_UNAVAILABLE_PRIOR_STOP_KEPT",
    "EXIT_V2_REPLACE_REFUSALS_EXHAUSTED_PRIOR_STOP_KEPT",
    # PS-102: entry-preflight checkpoint codes are named in incident evidence
    # (formerly "UNKNOWN"). Naming changes no classification: none of these is
    # a benign/allowed BLOCKED code, so such a cycle stays a degraded failure.
    # The two KNOWN_* codes are also PS-100 CHECKPOINT_MISMATCH_REASONS above,
    # so sustained they count as reconciliation_mismatch.
    "KNOWN_OPEN_ORDERS_INCOMPLETE", "KNOWN_TERMINAL_RECENT_ORDERS_INCOMPLETE",
    "PORTFOLIO_COMMITMENT_INCOMPLETE", "PREFLIGHT_INPUT_INCOMPLETE",
    # PS-104: a full exit's own market sell is working inside its 10-minute
    # window (exit progress, never critical); its terminal-with-shares outcome
    # restored the stop (degraded warning) or could not (reported together with
    # UNPROTECTED_POSITION, which stays critical).
    "EXIT_IN_PROGRESS", "FULL_EXIT_TERMINAL_PROTECTION_RESTORED",
    "FULL_EXIT_PROTECTION_RESTORE_UNAVAILABLE",
    # PS-108 (W-42): a closed-session cycle restored the released stop for shares
    # an ended exit sell left uncovered, or that restored stop is working over the
    # whole position overnight. Degraded warnings, never quarantine or
    # unprotected; a closed restore that fails is reported together with
    # UNPROTECTED_POSITION (critical). A protected partial mandatory exit stays
    # visible as a warning (owner Q3). A closed snapshot refusing any other
    # action is named here too (it also quarantines, which pages).
    *CLOSED_SESSION_RESTORE_WARNINGS, "MANDATORY_PARTIAL_REVIEW_REQUIRED",
    "EXIT_CLOSED_SESSION_ACTION_REFUSED",
    # W-41: PS-107/W-39 entry-recovery codes (formerly "UNKNOWN"); see
    # ENTRY_RECOVERY_REASONS. The event gate is a benign entry-only BLOCKED code.
    *ENTRY_RECOVERY_REASONS, "EVENT_INELIGIBLE",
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
                "APPLIED", "BLOCKED", "DEGRADED", "DATA_LIMITED", "QUARANTINED",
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


# ---------------------------------------------------------------------------
# T2 health classification (docs/18 owner decisions 2 and T2-B/C, 2026-09-27).
#
# Host ``unhealthy`` (P1-eligible after debounce) ONLY for: a role process down
# or its heartbeat missing beyond the role window; an open position without
# matching broker protection; a reconciliation mismatch sustained > 10 min;
# broker/provider auth failure; a required exit blocked > 15 min during the
# regular session; PostgreSQL down; a quarantined intent/exit or exit
# discrepancy (authority.md rule 6 safety incident); required exit data
# unavailable > 15 min during the regular session; an exit discrepancy the exit
# journal could not record > 15 min during the regular session (PS-086); worker
# cycles failing closed repeatedly during the regular session (W-09a, 2026-09-30).
# Everything else is ``degraded`` for the weekly digest, and stale market data is
# not a health signal at all.
# ---------------------------------------------------------------------------

# Liveness window = poll interval + worst-case cycle + margin, never below 10 min.
ROLE_HEARTBEAT_WINDOWS = {
    "worker": timedelta(minutes=10),    # 30s poll, ~2 min worst cycle
    # 30s poll. The 2026-12-22 end-of-day cycle took 538 s, and the W-47 Part B split
    # lookups can add up to about 265 s: about 800 s, past a 10-minute window.
    "planner": timedelta(minutes=20),
    "notifier": timedelta(minutes=10),  # 300s poll, <1 min cycle
    "advisor": timedelta(minutes=15),   # 300s poll, LLM analysis cycle
    "governor": timedelta(minutes=30),  # 900s poll, trial/activation cycle
}
WORKER_CLASSIFICATION_WINDOW = timedelta(minutes=2)
RECONCILIATION_SUSTAIN = timedelta(minutes=10)
REQUIRED_EXIT_SUSTAIN = timedelta(minutes=15)
API_UNREADY_SUSTAIN = timedelta(minutes=10)
RUNTIME_FAILURE_SUSTAIN = timedelta(minutes=10)
EXIT_DATA_UNAVAILABLE_SUSTAIN = timedelta(minutes=15)
EXIT_DISCREPANCY_SUSTAIN = timedelta(minutes=15)
# W-09a (PS-089): repeated failed-closed cycles page. A 10-minute window holds ~13
# in-session cycles (~44 s each). Either bound pages the 09-30 pattern (4-7 per
# window, runs of 3-4) within ~10 min; three isolated transients in 10 min do not.
WORKER_CYCLE_FAILED_WINDOW = timedelta(minutes=10)
WORKER_CYCLE_FAILED_PAGE_COUNT = 4
WORKER_CYCLE_FAILED_CONSECUTIVE = 3

UNPROTECTED_REASONS = frozenset({
    "UNPROTECTED_POSITION", "UNPROTECTED_FILLED_QUANTITY", "PROTECTIVE_ORDER_MISMATCH",
    "TERMINAL_FILL_INCREASE_REQUIRES_PROTECTION", "EXIT_PROTECTION_RECOVERY_CRITICAL",
    "CLOSED_SESSION_PROTECTION_MISMATCH", "INITIAL_PROTECTION_PENDING",
})
RECONCILIATION_REASONS = frozenset({
    "RECONCILIATION_NOT_CLEAR", "BOOTSTRAP_NOT_CLEAR", "RECONCILIATION_MISMATCH",
    *CHECKPOINT_MISMATCH_REASONS,
})
REQUIRED_EXIT_REASONS = frozenset({"EXIT_REQUIRED_BLOCKED", "EXIT_REQUIRED_EVIDENCE_INVALID"})
# An exit discrepancy the append-only exit journal could not record (PS-078/083,
# audited per PS-086). Sustained in session it is critical, like a required exit.
UNRECORDED_EXIT_DISCREPANCY_REASONS = frozenset({
    "EXIT_DISCREPANCY_NOT_RECORDED", "EXIT_DISCREPANCY_AUDIT_FAILED",
})
AUTH_FAILURE_REASONS = frozenset({"PROVIDER_AUTH_FAILED"})
# Quarantined intents/exits and exit discrepancies are safety incidents (rule 6).
QUARANTINE_REASONS = frozenset({
    "EXISTING_EXIT_QUARANTINED", "EXISTING_INTENT_REQUIRES_ATTENTION",
    "CLOSED_SESSION_EXIT_REQUIRES_ATTENTION",
})
QUARANTINE_STATUSES = frozenset({"QUARANTINED"})
# PS-105: worker statuses a reconciliation-only cycle may report (the
# checkpoint mismatch blocks the cycle; it never fails it closed).
RECONCILIATION_ONLY_STATUSES = frozenset({
    "IDLE", "BLOCKED", "PAPER_CYCLE_COMPLETE", "RECOVERY_COMPLETE",
})
# A cycle whose only abnormal codes are these is a stale-data skip: counted, not health.
STALE_CONSEQUENCE_REASONS = frozenset({
    "SKIPPED_STALE_DATA", "EXIT_FACTS_UNAVAILABLE", "EXIT_FACTS_INCOMPLETE_OR_STALE",
    "PROTECTED_DATA_LIMITED", "PROTECTED_EXIT_TRADE_STALE", "CLOSED_SESSION_FACTS_INVALID",
    "PROTECTED_EXIT_DEGRADATION_INVALID", "PROTECTED_EXIT_DEGRADATION_EXPIRED",
})
# The exit-side members: any cycle that carries one of these (stale-tagged or
# not) means a position's required exit facts were unavailable that cycle. One
# cycle is not health, but a sustained run is (``exit_data_unavailable``).
EXIT_DATA_REASONS = STALE_CONSEQUENCE_REASONS - {"SKIPPED_STALE_DATA"}
# PS-092: transient protection codes judged by the newest covering worker cycle.
# INITIAL_PROTECTION_PENDING (exit supervision) and EXISTING_INTENT_REQUIRES_
# ATTENTION (entry recovery) both appear in the one cycle that places a new
# entry's stop; every cycle covers every plan, so a newer cycle that ran both
# exit supervision with complete facts and entry recovery, and no longer carries
# the code, proves it cleared. Without such a cycle every report still counts.
TRANSIENT_PROTECTION_REASONS = frozenset({
    "INITIAL_PROTECTION_PENDING", "EXISTING_INTENT_REQUIRES_ATTENTION",
})
BENIGN_WORKER_REASONS = frozenset({
    "MARKET_SESSION_CLOSED", "NO_PENDING_PLAN", "NO_TRIGGERED_PLAN",
    "EXISTING_INTENTS_RECOVERED",
    # W-41: the event (earnings) gate blocks new entries only; never an
    # exposure or protection signal. Any other code in the cycle stays abnormal.
    "EVENT_INELIGIBLE",
})
AUTH_PROVIDERS = frozenset({"alpaca_paper", "alpaca_market_data", "massive", "alphavantage"})
SEVERITY_CRITICAL = "critical"
SEVERITY_DEGRADED = "degraded"
_NEW_YORK = ZoneInfo("America/New_York")
# NYSE full-day closures. The authoritative calendar is the broker's (worker
# reports MARKET_SESSION_CLOSED from it); this table is the host-side fallback.
NYSE_HOLIDAYS = frozenset(date.fromisoformat(value) for value in (
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19",
    "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18",
    "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
))


def regular_session_clock_open(now: datetime) -> bool:
    local = now.astimezone(_NEW_YORK)
    return bool(
        local.weekday() < 5 and local.date() not in NYSE_HOLIDAYS
        and dt_time(9, 30) <= local.time() < dt_time(16, 0)
    )


def condition(
    key: str, severity: str, *, sustain: timedelta = timedelta(0), detail: str = "",
    until_sustained: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "key": key, "severity": severity,
        "sustain_seconds": int(sustain.total_seconds()), "detail": detail[:200],
    }
    if until_sustained:
        # PS-105: critical for the incident debounce (unchanged), but the sample
        # counts it as a degraded warning until its incident has opened.
        result["until_sustained"] = True
    return result


def _heartbeat(role: str, report: Mapping[str, Any]) -> bool:
    """Liveness only: a well-formed completed-cycle report, whatever its outcome."""
    if role == "worker":
        return _worker_heartbeat_current(report)
    if role == "planner":
        return report.get("mode") == "PLAN_ONLY" and isinstance(report.get("status"), str)
    if role == "advisor":
        return isinstance(report.get("status"), str) or (
            isinstance(report.get("report"), Mapping)
            and isinstance(report.get("hypothesis"), Mapping)
        )
    return isinstance(report.get("status"), str)


def _notifier_auth_failed(report: Mapping[str, Any] | None) -> bool:
    diagnostic = report.get("delivery_diagnostic") if report is not None else None
    return bool(
        report is not None and report.get("status") == "FAILED_CLOSED"
        and isinstance(diagnostic, Mapping)
        and diagnostic.get("exception_class") == "SMTPAuthenticationError"
    )


def latest_protection_evidence(
    reports: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    """PS-092: what the newest classified worker cycle proves about protection.

    ``covering`` is true only for a PAPER cycle that is not failed closed, ran
    exit supervision over every exit with complete facts (no exit-data code,
    one status per recovered exit) and reached entry recovery (not the PS-079
    preflight deferral, no untyped code). ``reason_codes`` are the transient
    protection codes that cycle still carries.
    """
    latest = _latest_classified_report(reports)
    if latest is None:
        return None
    summary = _worker_failure_summary(latest)
    codes = set(_string_codes(summary.get("reason_codes")))
    raw = latest.get("reason_codes")
    statuses = latest.get("exit_application_statuses")
    exits = latest.get("recovered_exits")
    if _deferred_entry_with_exit_progress(latest):
        covering = False  # Entry recovery did not run in a PS-079 deferral.
    elif _runtime_report_healthy("worker", latest):
        covering = True  # A healthy cycle ran both with every exit APPLIED.
    else:
        covering = bool(
            summary.get("status") in {
                "IDLE", "BLOCKED", "PAPER_CYCLE_COMPLETE", "RECOVERY_COMPLETE",
            }
            and isinstance(raw, list) and len(raw) <= 20
            and not codes & (
                EXIT_DATA_REASONS | ENTRY_RECOVERY_REASONS | {ENTRY_DEFERRAL_REASON, "UNKNOWN"}
            )
            and isinstance(statuses, list) and type(exits) is int and len(statuses) == exits
        )
    return {"covering": covering, "reason_codes": sorted(codes & TRANSIENT_PROTECTION_REASONS)}


def _cleared_transient_reasons(evidence: object) -> frozenset[str]:
    """Transient codes the newest covering cycle no longer carries (else none)."""
    if not isinstance(evidence, Mapping) or set(evidence) != {"covering", "reason_codes"}:
        return frozenset()
    codes = evidence.get("reason_codes")
    if (
        evidence.get("covering") is not True
        or not isinstance(codes, list)
        or len(_string_codes(codes)) != len(codes)
        or not set(codes) <= TRANSIENT_PROTECTION_REASONS
    ):
        return frozenset()
    return TRANSIENT_PROTECTION_REASONS - set(codes)


def _worker_signals(
    failures: list[Mapping[str, Any]], diagnostics: list[Mapping[str, Any]],
    latest_protection: object = None,
) -> dict[str, Any]:
    """Derive root-cause signals from sanitized failure summaries only.

    Live collection and offline journal replay share this path, so the replay
    classifies exactly what the host classifies. ``latest_protection`` is the
    recorded PS-092 evidence; absent (older journal rows) it changes nothing.
    """
    codes: set[str] = set()
    unprotected: set[str] = set()
    required: list[str] = []
    quarantine: set[str] = set()
    other_failure = False
    # PS-105: a reconciliation code in a cycle with any other failure reason
    # (another abnormal code, a fail-closed status, a required exit action or a
    # quarantined exit) keeps the immediate unhealthy sample.
    reconciliation_mixed = False
    stale_only_cycles = 0
    cleared = _cleared_transient_reasons(latest_protection)
    for failure in failures:
        reasons = _string_codes(failure.get("reason_codes"))
        resolved = set(reasons) & cleared
        reasons = [code for code in reasons if code not in cleared]
        codes.update(reasons)
        actions = failure.get("required_exit_actions")
        for action in actions if isinstance(actions, list) else ():
            if isinstance(action, Mapping) and isinstance(action.get("symbol"), str):
                required.append(f"{action['symbol']}:{action.get('required_action')}")
        abnormal = set(reasons) - BENIGN_WORKER_REASONS
        quarantine.update(abnormal & QUARANTINE_REASONS)
        quarantine.update(
            set(_string_codes(failure.get("exit_application_statuses"))) & QUARANTINE_STATUSES
        )
        if resolved and not abnormal and failure.get("status") != "FAILED_CLOSED":
            # PS-092: this cycle failed only on protection that the newest
            # covering cycle shows resolved (the stop went in): no failure now.
            continue
        if abnormal & RECONCILIATION_REASONS and (
            not abnormal <= RECONCILIATION_REASONS
            or failure.get("status") not in RECONCILIATION_ONLY_STATUSES
            or failure.get("required_exit_actions")
            or set(_string_codes(failure.get("exit_application_statuses"))) & QUARANTINE_STATUSES
        ):
            reconciliation_mixed = True
        if failure.get("status") == "FAILED_CLOSED" or "UNKNOWN" in abnormal:
            other_failure = True
        elif abnormal and abnormal <= STALE_CONSEQUENCE_REASONS and (
            "SKIPPED_STALE_DATA" in abnormal
        ):
            stale_only_cycles += 1
        elif not abnormal or (
            abnormal - UNPROTECTED_REASONS - RECONCILIATION_REASONS - REQUIRED_EXIT_REASONS
            - QUARANTINE_REASONS - UNRECORDED_EXIT_DISCREPANCY_REASONS
        ):
            # A failed cycle with no typed cause (or an untyped one) is a warning.
            other_failure = True
    unprotected.update(codes & UNPROTECTED_REASONS)
    auth = sorted({
        str(item.get("provider")) for item in diagnostics
        if item.get("reason") == "HTTP_ERROR" and item.get("http_status") in (401, 403)
        and item.get("provider") in AUTH_PROVIDERS
    } | ({"alpaca_paper"} if codes & AUTH_FAILURE_REASONS else set()))
    return {
        "unprotected": sorted(unprotected),
        "reconciliation": sorted(codes & RECONCILIATION_REASONS),
        "reconciliation_only": bool(codes & RECONCILIATION_REASONS) and not reconciliation_mixed,
        "required_exit": sorted(set(required)) or sorted(codes & REQUIRED_EXIT_REASONS),
        "auth_providers": auth,
        "quarantine": sorted(quarantine),
        "exit_discrepancy": sorted(codes & UNRECORDED_EXIT_DISCREPANCY_REASONS),
        "other_failure": other_failure,
        "stale_only_cycles": stale_only_cycles,
    }


def _string_codes(value: object) -> list[str]:
    """String members of a report code list; anything else is not evidence.

    Reports come from container logs, so a malformed list must never raise
    (e.g. an unhashable member in a set) and crash the health collector.
    """
    return [code for code in value if isinstance(code, str)] if isinstance(value, list) else []


def _stale_skip_only(report: Mapping[str, Any]) -> bool:
    """A cycle that only skipped on stale data: counted by the worker, not health."""
    reasons = report.get("reason_codes")
    if not isinstance(reasons, list) or report.get("status") == "FAILED_CLOSED":
        return False
    if len(_string_codes(reasons)) != len(reasons):
        return False  # Malformed evidence is never a benign skip.
    abnormal = set(reasons) - BENIGN_WORKER_REASONS
    return "SKIPPED_STALE_DATA" in abnormal and abnormal <= STALE_CONSEQUENCE_REASONS and (
        report.get("required_exit_actions", []) == []
    )


def _exit_data_unavailable(report: Mapping[str, Any]) -> bool:
    """A cycle that lacked a position's required exit facts, whatever the cause.

    Stale-tagged or not, failed-closed or not: a non-stale loss of exit facts
    must count toward the page too, and must not reset the sustain window.
    """
    return bool(set(_string_codes(report.get("reason_codes"))) & EXIT_DATA_REASONS)


def _worker_cycle_failed(report: Mapping[str, Any]) -> bool:
    """A cycle the worker failed closed on an unhandled exception (WORKER_CYCLE_FAILED).

    Such a cycle reports mode DISABLED, so it is neither a heartbeat nor a classified
    cycle; it carries no exit, entry or reconciliation evidence at all.

    Only the exact untyped shape ``run_worker_cycle``'s catch-all emits counts:
    mode DISABLED, FAILED_CLOSED, no submission, reason codes exactly
    ``[WORKER_CYCLE_FAILED]``. Every typed outcome stays with its own rule: a
    claim-time portfolio block is ``BLOCKED [EXPOSURE_INELIGIBLE]`` (claimgate),
    an unrecordable exit discrepancy is ``BLOCKED [... EXIT_DISCREPANCY_NOT_RECORDED]``
    (PS-078/083/086), a deferred preflight is ``BLOCKED`` (PS-079), a refused stop
    replace is ``BLOCKED`` (PS-087/088), and a PAPER-mode ``FAILED_CLOSED`` such as
    ``ENTRY_PREFLIGHT_FAILED`` remains the degraded ``worker_execution`` warning.
    """
    return bool(
        report.get("mode") == "DISABLED"
        and report.get("status") == "FAILED_CLOSED"
        and report.get("submission_attempted") is False
        and report.get("reason_codes") == ["WORKER_CYCLE_FAILED"]
    )


def _worker_cycle_failed_counts(reports: Sequence[Mapping[str, Any]]) -> tuple[int, int]:
    """(failed cycles in the window, failed cycles in a row ending at the newest report).

    Any other report (healthy, blocked, malformed) ends the trailing run; the
    window count ignores ordering so interleaved failures still add up.
    """
    recent = sum(1 for value in reports if _worker_cycle_failed(value))
    consecutive = 0
    for value in reversed(reports):
        if not _worker_cycle_failed(value):
            break
        consecutive += 1
    return recent, consecutive


# A cycle whose exit-data loss cannot be fully attributed to named symbols
# (e.g. the whole exit read failed) is taken to affect every held symbol: it
# can never break a run, whatever other symbols it also names.
EXIT_DATA_ALL_SYMBOLS = "*"
# Only these reasons are per-holding (one DATA_LIMITED / DEGRADED exit status
# each); every other exit-data reason is a loss the cycle cannot attribute.
ATTRIBUTABLE_EXIT_DATA_REASONS = frozenset({"PROTECTED_DATA_LIMITED", "PROTECTED_EXIT_TRADE_STALE"})
# The worker names the holding behind each per-holding status, one symbol per
# status, in these report fields.
_PER_HOLDING_EXIT_SYMBOL_FIELDS = (
    ("DATA_LIMITED", "data_limited_exit_symbols"), ("DEGRADED", "degraded_exit_symbols"),
)
_SYMBOL_PATTERN = re.compile(r"[A-Z][A-Z0-9.\-]{0,14}")


def _exit_data_missing_symbols(report: Mapping[str, Any]) -> frozenset[str]:
    """Held symbols whose required exit data was unavailable in this cycle.

    Evidence is the worker's own per-symbol record for the cycle: EXIT stale
    skips, capability holdings with a missing observation, and the symbols of
    its DATA_LIMITED / DEGRADED exits. Empty when the cycle carries no
    exit-data reason. Includes the wildcard when any loss in the cycle is not
    attributed to a named symbol (reports from a worker that predates
    ``data_limited_exit_symbols`` therefore count for every symbol).
    """
    if not _exit_data_unavailable(report):
        return frozenset()
    candidates: list[object] = []
    stale = report.get("stale_data")
    skips = stale.get("cycle_skips") if isinstance(stale, Mapping) else None
    for item in skips if isinstance(skips, list) else ():
        if isinstance(item, Mapping) and item.get("kind") == "EXIT":
            candidates.append(item.get("symbol"))
    assessment = report.get("capability_assessment")
    holdings = assessment.get("holdings") if isinstance(assessment, Mapping) else None
    for item in holdings if isinstance(holdings, list) else ():
        if isinstance(item, Mapping) and item.get("missing_observation_since") is not None:
            candidates.append(item.get("symbol"))
    statuses = report.get("exit_application_statuses")
    # Identity, not a count: every DATA_LIMITED / DEGRADED holding must be named
    # by the worker for that status. A symbol named only elsewhere (e.g. an EXIT
    # stale skip) cannot stand in for an unnamed limited holding.
    attributed = isinstance(statuses, list) and len(_string_codes(statuses)) == len(statuses)
    per_holding = 0
    for status, field in _PER_HOLDING_EXIT_SYMBOL_FIELDS:
        named = report.get(field)
        expected = statuses.count(status) if attributed else 0
        per_holding += expected
        if named is None and expected == 0:
            continue  # Field absent and nothing to name.
        if not isinstance(named, list) or len(named) != expected or not all(
            isinstance(value, str) and _SYMBOL_PATTERN.fullmatch(value) for value in named
        ):
            attributed = False
            continue
        candidates.extend(named)
    symbols = frozenset(
        value for value in candidates
        if isinstance(value, str) and _SYMBOL_PATTERN.fullmatch(value)
    )
    reasons = set(_string_codes(report.get("reason_codes"))) & EXIT_DATA_REASONS
    if (not symbols or not attributed or reasons - ATTRIBUTABLE_EXIT_DATA_REASONS
            or (reasons & ATTRIBUTABLE_EXIT_DATA_REASONS and not per_holding)):
        return symbols | {EXIT_DATA_ALL_SYMBOLS}
    return symbols


def _latest_classified_report(
    reports: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Newest PAPER cycle; failed-closed cycles carry no exit-data evidence."""
    return next((value for value in reversed(reports) if _worker_heartbeat_current(value)), None)


def _exit_data_unavailable_sustained(name: str, at: datetime) -> list[str]:
    """Held symbols whose required exit data was unavailable for > 15 min.

    A symbol is sustained only if every classified (PAPER) worker cycle in the
    sustain window, plus one before it, lacked that same symbol's exit data.
    Brief staleness rotating across symbols therefore never pages.

    Failed-closed cycles (mode DISABLED, e.g. WORKER_CYCLE_FAILED) observed no
    exit data at all. They are neutral: they neither break a run (a failure
    cannot prove the data came back) nor extend one (the run must still be
    proven by classified cycles at both ends). An all-failed window is left to
    the worker liveness check, which pages on its own.
    """
    start = at - EXIT_DATA_UNAVAILABLE_SUSTAIN
    before = [value for value in _recent_reports(
        name, since=(start - WORKER_CLASSIFICATION_WINDOW).isoformat(), until=start.isoformat(),
    ) if _worker_heartbeat_current(value)]
    during = [value for value in _recent_reports(name, since=start.isoformat())
              if _worker_heartbeat_current(value)]
    if not before or not during:
        return []
    common: frozenset[str] | None = None
    for value in (*before, *during):
        missing = _exit_data_missing_symbols(value)
        if not missing:
            return []
        if EXIT_DATA_ALL_SYMBOLS in missing:
            continue
        common = missing if common is None else common & missing
        if not common:
            return []
    return sorted(common) if common is not None else [EXIT_DATA_ALL_SYMBOLS]


def classify(report: Mapping[str, Any], *, now: datetime) -> list[dict[str, Any]]:
    """Map one host observation to root-cause conditions (critical or degraded)."""
    checks = report.get("checks") if isinstance(report.get("checks"), Mapping) else {}
    assert isinstance(checks, Mapping)
    conditions: list[dict[str, Any]] = []
    runtime = [item for item in report.get("failed", []) if str(item).startswith(
        "healthcheck_runtime:")]
    if runtime:
        return [condition("healthcheck_runtime", SEVERITY_CRITICAL,
                          sustain=RUNTIME_FAILURE_SUSTAIN, detail=str(runtime[0]))]
    for role in ("postgres", "api", *ROLE_HEARTBEAT_WINDOWS):
        if checks.get(f"{role}_running") is False or (
            role in ROLE_HEARTBEAT_WINDOWS and checks.get(f"{role}_heartbeat") is False
        ):
            conditions.append(condition(f"liveness:{role}", SEVERITY_CRITICAL,
                                        detail="process down or heartbeat missing"))
    if checks.get("postgres_healthy") is False and checks.get("postgres_running") is not False:
        conditions.append(condition("postgres_down", SEVERITY_CRITICAL))
    if checks.get("api_ready") is False and checks.get("api_running") is not False:
        conditions.append(condition("api_unready", SEVERITY_CRITICAL, sustain=API_UNREADY_SUSTAIN,
                                    detail="/health/ready failing"))
    if checks.get("backup_fresh") is False:
        conditions.append(condition("backup_stale", SEVERITY_DEGRADED, detail="backup > 26h"))
    if checks.get("benchmark_dividends_fresh") is False:
        conditions.append(condition("benchmark_dividends_stale", SEVERITY_DEGRADED,
                                    detail="last dividend refresh failed or > 21d"))
    for role in EXPECTED_GATES:
        if checks.get(f"{role}_gates") is False:
            conditions.append(condition(f"gates:{role}", SEVERITY_DEGRADED))
    failures = [item for item in report.get("worker_failure_reports", []) or []
                if isinstance(item, Mapping)]
    diagnostics = [item for item in report.get("execution_diagnostics", []) or []
                   if isinstance(item, Mapping)]
    signals = _worker_signals(
        failures, diagnostics, report.get("worker_latest_protection_evidence"),
    )
    session_open = report.get("session_open")
    if not isinstance(session_open, bool):
        session_open = regular_session_clock_open(now) and not any(
            "MARKET_SESSION_CLOSED" in _string_codes(item.get("reason_codes"))
            for item in failures[-1:]
        )
    if signals["unprotected"]:
        conditions.append(condition("unprotected_position", SEVERITY_CRITICAL,
                                    detail=",".join(signals["unprotected"])))
    if signals["reconciliation"]:
        # PS-105: the incident debounce is unchanged (critical, 600 s, 3 checks);
        # reconciliation-only cycles make the sample degraded until it is met.
        conditions.append(condition("reconciliation_mismatch", SEVERITY_CRITICAL,
                                    sustain=RECONCILIATION_SUSTAIN,
                                    detail=",".join(signals["reconciliation"]),
                                    until_sustained=signals["reconciliation_only"]))
    if signals["required_exit"]:
        conditions.append(condition(
            "required_exit_blocked" if session_open else "required_exit_blocked_closed",
            SEVERITY_CRITICAL if session_open else SEVERITY_DEGRADED,
            sustain=REQUIRED_EXIT_SUSTAIN if session_open else timedelta(0),
            detail=",".join(signals["required_exit"][:6]),
        ))
    if signals["exit_discrepancy"]:
        conditions.append(condition(
            "exit_discrepancy_not_recorded" if session_open
            else "exit_discrepancy_not_recorded_closed",
            SEVERITY_CRITICAL if session_open else SEVERITY_DEGRADED,
            sustain=EXIT_DISCREPANCY_SUSTAIN if session_open else timedelta(0),
            detail=",".join(signals["exit_discrepancy"]),
        ))
    for provider in signals["auth_providers"]:
        conditions.append(condition(f"auth_failure:{provider}", SEVERITY_CRITICAL))
    if signals["quarantine"]:
        conditions.append(condition("quarantine", SEVERITY_CRITICAL,
                                    detail=",".join(signals["quarantine"])))
    if report.get("worker_exit_data_unavailable") is True:
        # Stale skips stay out of health, but required exit facts missing for
        # > 15 min (measured by the collector) is critical in session and then
        # debounced like every root cause; outside the session it only degrades.
        symbols = report.get("worker_exit_data_symbols")
        named = ",".join(
            "unattributed" if symbol == EXIT_DATA_ALL_SYMBOLS else symbol
            for symbol in (symbols if isinstance(symbols, list) else [])
            if isinstance(symbol, str)
        )[:120]
        conditions.append(condition(
            "exit_data_unavailable" if session_open else "exit_data_unavailable_closed",
            SEVERITY_CRITICAL if session_open else SEVERITY_DEGRADED,
            detail="required exit data unavailable or stale > 15 min"
            + (f": {named}" if named else ""),
        ))
    if report.get("notifier_auth_failed") is True:
        conditions.append(condition("auth_failure:smtp", SEVERITY_CRITICAL))
    failed_recent = report.get("worker_cycle_failed_recent")
    failed_consecutive = report.get("worker_cycle_failed_consecutive")
    if (
        type(failed_recent) is int and failed_recent >= WORKER_CYCLE_FAILED_PAGE_COUNT
    ) or (
        type(failed_consecutive) is int
        and failed_consecutive >= WORKER_CYCLE_FAILED_CONSECUTIVE
    ):
        # W-09a: a worker that keeps failing closed is not executing entries or
        # exits; in session that is critical, outside the session it only degrades.
        conditions.append(condition(
            "worker_cycle_failed" if session_open else "worker_cycle_failed_closed",
            SEVERITY_CRITICAL if session_open else SEVERITY_DEGRADED,
            detail=(
                f"{failed_recent} WORKER_CYCLE_FAILED cycles in "
                f"{int(WORKER_CYCLE_FAILED_WINDOW.total_seconds() // 60)} min, "
                f"{failed_consecutive} in a row"
            ),
        ))
    if signals["other_failure"] or (
        checks.get("worker_execution_health") is False and not failures
        and checks.get("worker_heartbeat") is not False
    ):
        conditions.append(condition("worker_execution", SEVERITY_DEGRADED))
    for role in ("planner", "advisor", "governor", "notifier"):
        if checks.get(f"{role}_cycle_healthy") is False:
            conditions.append(condition(f"cycle:{role}", SEVERITY_DEGRADED))
    if checks.get("planner_coverage") is False:
        conditions.append(condition("planner_coverage", SEVERITY_DEGRADED))
    for key in dict.fromkeys(PLANNER_DEGRADED_REASONS.values()):
        if checks.get(key) is False:
            conditions.append(condition(key, SEVERITY_DEGRADED))
    if checks.get("maturation_pass_recorded") is False:
        conditions.append(condition(
            "maturation_pass_missing", SEVERITY_DEGRADED,
            detail=f"no qualifying pass row for session {report.get('maturation_pass_missing')}",
        ))
    if checks.get("governor_shadow") is False:
        reason = report.get("governor_shadow_failure_reason")
        conditions.append(condition(
            "governor_shadow", SEVERITY_DEGRADED,
            detail=reason if isinstance(reason, str) else "",
        ))
    unique: dict[str, dict[str, Any]] = {}
    for item in conditions:
        unique.setdefault(item["key"], item)
    return list(unique.values())


def _sample_critical(item: Mapping[str, Any], sustained: Collection[str]) -> bool:
    """Critical for the sample: an ``until_sustained`` condition only once its
    incident is open (``sustained`` = root causes with an open incident)."""
    return item["severity"] == SEVERITY_CRITICAL and (
        item.get("until_sustained") is not True or item["key"] in sustained
    )


def health_status(
    conditions: Sequence[Mapping[str, Any]], *, sustained: Collection[str] = (),
) -> str:
    if any(_sample_critical(item, sustained) for item in conditions):
        return "unhealthy"
    return "degraded" if conditions else "healthy"


def health_warnings(
    conditions: Sequence[Mapping[str, Any]], *, sustained: Collection[str] = (),
) -> list[str]:
    """Degraded root causes, plus PS-105 critical ones not yet sustained."""
    return sorted(item["key"] for item in conditions if not _sample_critical(item, sustained))


def _sanitized_stale_data(report: Mapping[str, Any] | None) -> dict[str, Any] | None:
    value = report.get("stale_data") if report is not None else None
    if not isinstance(value, Mapping) or value.get("schema_version") != 1:
        return None
    result: dict[str, Any] = {}
    day = value.get("day")
    if isinstance(day, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        result["day"] = day
    for key in (
        "entries_deferred", "exits_deferred", "entry_skipped_cycles", "exit_skipped_cycles",
        "max_entry_deferral_seconds", "max_exit_deferral_seconds",
    ):
        number = value.get(key)
        if isinstance(number, (int, float)) and not isinstance(number, bool) and (
            math.isfinite(number) and 0 <= number <= 1e9
        ):
            result[key] = number
    reasons = value.get("by_reason")
    if isinstance(reasons, Mapping):
        result["by_reason"] = {
            key: count for key, count in reasons.items()
            if key in {"QUOTE_STALE", "BROKER_SNAPSHOT_STALE", "CLOSED_SESSION_FACTS_STALE"}
            and type(count) is int and 0 <= count <= 1e9
        }
    return result if "day" in result else None


def collect_health(*, now: datetime | None = None) -> dict[str, Any]:
    at = (now or datetime.now(UTC)).astimezone(UTC)
    checks: dict[str, bool] = {}
    diagnostics: list[dict[str, Any]] = []
    worker_failures: list[dict[str, Any]] = []
    worker_failure_count = 0
    planner_coverage_status = "UNKNOWN"
    planner_strategy_frozen = False
    governor_shadow_failure_reason: str | None = None
    notifier_auth_failed = False
    stale: dict[str, Any] | None = None
    session_open: bool | None = None
    worker_exit_data_symbols: list[str] = []
    worker_cycle_failed_recent = 0
    worker_cycle_failed_consecutive = 0
    latest_protection: dict[str, Any] | None = None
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
    checks["benchmark_dividends_fresh"] = _benchmark_dividends_fresh()
    maturation_pass_missing = (
        _maturation_pass_missing() if checks["postgres_healthy"] else "UNKNOWN"
    )
    if maturation_pass_missing not in {"NONE", "UNKNOWN"}:
        checks["maturation_pass_recorded"] = False

    for role in ("advisor", "governor", "notifier", "planner", "worker"):
        environment = _container_environment(CONTAINERS[role])
        checks[f"{role}_gates"] = _gates_match(role, environment)
        if role == "worker":
            # Classify every cycle in the overlap window (30s cycles, 1 min polls).
            floor = at - WORKER_CLASSIFICATION_WINDOW
            reports = _recent_reports(
                CONTAINERS[role], since=floor.isoformat(), diagnostics=diagnostics,
            )
            alive = bool(reports) and _worker_heartbeat_current(reports[-1])
            if not alive:
                liveness_floor = at - ROLE_HEARTBEAT_WINDOWS["worker"]
                older = _recent_reports(CONTAINERS[role], since=liveness_floor.isoformat())
                alive = any(_worker_heartbeat_current(value) for value in older)
            checks["worker_heartbeat"] = checks["worker_running"] and alive
            failures = [value for value in reports if not _runtime_report_healthy(role, value)
                        and not _stale_skip_only(value)]
            checks["worker_execution_health"] = checks["worker_heartbeat"] and not failures
            worker_failure_count = len(failures)
            worker_failures = [_worker_failure_summary(value) for value in failures[-8:]]
            # W-09a: repeated WORKER_CYCLE_FAILED cycles over a longer window than
            # the 2-minute classification overlap, so interleaved failures add up.
            worker_cycle_failed_recent, worker_cycle_failed_consecutive = (
                _worker_cycle_failed_counts(_recent_reports(
                    CONTAINERS[role], since=(at - WORKER_CYCLE_FAILED_WINDOW).isoformat(),
                ))
            )
            latest_protection = latest_protection_evidence(reports)
            latest_classified = _latest_classified_report(reports)
            if latest_classified is not None and _exit_data_unavailable(latest_classified):
                worker_exit_data_symbols = _exit_data_unavailable_sustained(
                    CONTAINERS[role], at)
            if reports:
                stale = _sanitized_stale_data(reports[-1])
                reasons = reports[-1].get("reason_codes")
                if isinstance(reasons, list):
                    session_open = regular_session_clock_open(at) and (
                        "MARKET_SESSION_CLOSED" not in reasons
                    )
            continue
        window = ROLE_HEARTBEAT_WINDOWS[role]
        reports = _recent_reports(CONTAINERS[role], since=(at - window).isoformat())
        latest = reports[-1] if reports else None
        checks[f"{role}_heartbeat"] = checks[f"{role}_running"] and any(
            _heartbeat(role, value) for value in reports
        )
        checks[f"{role}_cycle_healthy"] = latest is None or _runtime_report_healthy(role, latest)
        if role == "notifier":
            notifier_auth_failed = _notifier_auth_failed(latest)
        if role == "governor" and latest is not None and _governor_shadow_failed(latest):
            checks["governor_shadow"] = False
            shadow = latest["shadow"]
            governor_shadow_failure_reason = (
                shadow["failure_reason"]
                if re.fullmatch(r"[A-Z0-9_]{1,64}", shadow["failure_reason"]) else "INVALID"
            )
        if role == "planner":
            planner_strategy_frozen = (
                latest is not None and latest.get("planner_task_status") == "FROZEN"
            )
            if checks["planner_cycle_healthy"] or _planner_coverage_degraded(latest):
                for key in _planner_degraded_checks(latest):
                    checks[key] = False
            if _planner_coverage_degraded(latest):
                checks["planner_cycle_healthy"] = True
                checks["planner_coverage"] = False
                planner_coverage_status = "UNAVAILABLE_NOMINATIONS"
            elif checks["planner_cycle_healthy"] and latest is not None:
                planner_coverage_status = "COMPLETE" if (
                    latest.get("planner_task_status") == "COMPLETE"
                ) else "PROGRESS_OR_LEGACY"

    report: dict[str, Any] = {
        "checks": checks,
        "failed": sorted(name for name, passed in checks.items() if not passed),
        "planner_coverage_status": planner_coverage_status,
        # Informational only: never a condition (the governor already mailed it).
        "planner_strategy_frozen": planner_strategy_frozen,
        "governor_shadow_failure_reason": governor_shadow_failure_reason,
        # W-47 Part B: a session date, NONE, or UNKNOWN (the check itself could not run).
        "maturation_pass_missing": maturation_pass_missing,
        "execution_diagnostics": diagnostics,
        "worker_failure_reports": worker_failures,
        "worker_failure_report_count": worker_failure_count,
        "worker_latest_protection_evidence": latest_protection,
        "notifier_auth_failed": notifier_auth_failed,
        "session_open": session_open,
        "worker_exit_data_unavailable": bool(worker_exit_data_symbols),
        "worker_exit_data_symbols": worker_exit_data_symbols,
        "worker_cycle_failed_recent": worker_cycle_failed_recent,
        "worker_cycle_failed_consecutive": worker_cycle_failed_consecutive,
        "worker_cycle_failed_window_seconds": int(WORKER_CYCLE_FAILED_WINDOW.total_seconds()),
        "stale_data": stale,
        # Kept for the per-role deploy tooling's acceptance check.
        "worker_execution_status": (
            "FULL" if checks["worker_execution_health"]
            else "DEGRADED" if checks["worker_heartbeat"] else "FAILED"
        ),
    }
    conditions = classify(report, now=at)
    report["conditions"] = conditions
    report["warnings"] = health_warnings(conditions)
    report["status"] = health_status(conditions)
    return report


def main() -> int:
    try:
        report = collect_health()
    except (OSError, subprocess.SubprocessError) as error:
        failed = [f"healthcheck_runtime:{type(error).__name__}"]
        report = {"checks": {}, "failed": failed}
        report["conditions"] = classify(report, now=datetime.now(UTC))
        report["status"] = health_status(report["conditions"])
    print(json.dumps(report, sort_keys=True))
    return 1 if report["status"] == "unhealthy" else 0


if __name__ == "__main__":
    sys.exit(main())
