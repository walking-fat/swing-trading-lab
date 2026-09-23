"""Independent host-health email alerts that do not depend on app containers.

The systemd service runs this module as root so it can read the root-owned SMTP
configuration even when PostgreSQL or the application notifier is unavailable.
Only sanitized health-check names are persisted or emailed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import smtplib
import ssl
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from scripts.cloud_healthcheck import (
    collect_health,
    sanitize_execution_diagnostic,
    sanitize_required_exit_action,
    validate_degraded_health_report,
)

EMAIL_SUBJECT_PREFIX = "[Swing Paper]"
DEFAULT_ENV_FILE = Path("/opt/swing-trading-assistant/.env.notification")
DEFAULT_STATE_FILE = Path("/var/lib/swing-trading-assistant/health-alert-state.json")
DEFAULT_EVENT_FILE = Path("/var/lib/swing-trading-assistant/health-alert-events.jsonl")
REPEAT_INTERVAL = timedelta(hours=1)
RECOVERY_INTERVAL = timedelta(minutes=5)
RECOVERY_MAX_CHECK_GAP = timedelta(minutes=2)
DIAGNOSTIC_RETENTION = timedelta(days=30)
DIAGNOSTIC_MAX_BYTES = 10 * 1024 * 1024
SAFE_CHECK = re.compile(r"^[A-Za-z0-9_:-]{1,128}$")
REQUIRED_EMAIL_VALUES = (
    "NOTIFICATION_EMAIL_ENABLED",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USERNAME",
    "SMTP_PASSWORD",
    "NOTIFICATION_EMAIL_FROM",
    "NOTIFICATION_EMAIL_TO",
)


@dataclass(frozen=True, slots=True)
class HealthAlertState:
    status: str = "unknown"
    failed: tuple[str, ...] = ()
    last_failure_email_at: str | None = None
    updated_at: str | None = None
    recovery_started_at: str | None = None
    noncritical_started_at: str | None = None
    critical_failed: tuple[str, ...] = ()
    notification_pending: bool = False
    delivery_retry_after: str | None = None


@dataclass(frozen=True, slots=True)
class AlertDecision:
    priority: str
    subject: str
    body: str


def _utc_text(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("Health-alert timestamps must be timezone-aware.")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _failed_checks(report: Mapping[str, Any]) -> tuple[str, ...]:
    value = report.get("failed")
    if not isinstance(value, list) or not all(
        isinstance(item, str) and SAFE_CHECK.fullmatch(item) for item in value
    ):
        raise ValueError("Health report contains invalid failure identifiers.")
    return tuple(sorted(set(value)))


def decide_alert(
    report: Mapping[str, Any],
    previous: HealthAlertState,
    *,
    now: datetime,
) -> tuple[AlertDecision | None, HealthAlertState]:
    """Keep incident severity separate from a completed cycle's capability."""
    observed_at = _utc_text(now)
    status = _validated_status(report, now=now)
    failed = _failed_checks(report)
    if status != "unhealthy":
        return _noncritical_alert(report, previous, status=status, now=now)

    last_sent = _optional_timestamp(previous.last_failure_email_at)
    changed = previous.status != "unhealthy" or failed != previous.failed
    repeat_due = last_sent is None or now.astimezone(UTC) - last_sent >= REPEAT_INTERVAL
    decision = None
    if changed or repeat_due or previous.notification_pending:
        execution_only = (
            failed == ("worker_execution_health",)
            and isinstance(report.get("checks"), Mapping)
            and report["checks"].get("worker_running") is True
            and report["checks"].get("worker_heartbeat") is True
        )
        decision = AlertDecision(
            priority="P1",
            subject=(
                f"{EMAIL_SUBJECT_PREFIX} P1 Paper execution/data degraded"
                if execution_only
                else f"{EMAIL_SUBJECT_PREFIX} P1 operational health failure"
            ),
            body=(
                "Swing Trading Assistant host health is UNHEALTHY.\n\n"
                f"Observed at: {observed_at}\n"
                f"Failed checks: {', '.join(failed)}\n\n"
                f"{_worker_health_summary(report)}"
                f"{_diagnostic_summary(report, now=now)}"
                f"{_required_exit_summary(report, now=now)}"
                "Safe default: new Paper entries remain blocked whenever required "
                "health, reconciliation, authority, or broker evidence is unavailable. "
                "Real-account execution remains manual only."
            ),
        )
    current = HealthAlertState(
        status="unhealthy",
        failed=failed,
        last_failure_email_at=(
            observed_at if decision is not None else previous.last_failure_email_at
        ),
        updated_at=observed_at,
        critical_failed=failed,
    )
    return decision, current


def _validated_status(report: Mapping[str, Any], *, now: datetime | None = None) -> str:
    status = report.get("status")
    if not isinstance(status, str) or status not in {"healthy", "degraded", "unhealthy"}:
        raise ValueError("Health report status is invalid.")
    failed = _failed_checks(report)
    checks = report.get("checks")
    if not isinstance(checks, Mapping) or any(type(value) is not bool for value in checks.values()):
        raise ValueError("Health report checks are invalid.")
    if status == "healthy" and (failed or any(not value for value in checks.values())):
        raise ValueError("Healthy report cannot contain failed checks.")
    if status == "healthy" and (
        report.get("worker_execution_status", "FULL") != "FULL"
        or report.get("warnings", []) != []
        or report.get("capability_assessment") is not None
    ):
        raise ValueError("Healthy report contradicts its execution classification.")
    if status == "unhealthy" and not failed:
        raise ValueError("Unhealthy report must identify at least one failed check.")
    if status == "degraded" and not validate_degraded_health_report(report, now=now):
        raise ValueError("Degraded report lacks validated bounded protection evidence.")
    return str(status)


def _continued_since(previous: HealthAlertState, start: str | None, now: datetime) -> str:
    started = _optional_timestamp(start)
    last_checked = _optional_timestamp(previous.updated_at)
    moment = now.astimezone(UTC)
    if (
        started is None or last_checked is None
        or not started <= last_checked < moment
        or moment - last_checked > RECOVERY_MAX_CHECK_GAP
    ):
        started = moment
    return _utc_text(started)


def _noncritical_progress(
    previous: HealthAlertState, *, status: str, now: datetime,
) -> HealthAlertState:
    return replace(
        previous,
        updated_at=_utc_text(now),
        recovery_started_at=(
            _continued_since(previous, previous.recovery_started_at, now)
            if status == "healthy" else None
        ),
        noncritical_started_at=(
            _continued_since(previous, previous.noncritical_started_at, now)
            if previous.status == "unhealthy" else None
        ),
    )


def _window_complete(start: str | None, now: datetime) -> bool:
    parsed = _optional_timestamp(start)
    return parsed is not None and now.astimezone(UTC) - parsed >= RECOVERY_INTERVAL


def _degraded_decision(
    report: Mapping[str, Any], *, now: datetime, cleared: bool = False,
    critical_failed: tuple[str, ...] = (),
) -> AlertDecision:
    if (cleared and report.get("status") == "healthy"
            and report.get("worker_execution_status") == "FULL"):
        return AlertDecision(
            priority="P2",
            subject=(f"{EMAIL_SUBJECT_PREFIX} P2 critical condition cleared; "
                     "recovery confirmation pending"),
            body=(
                "The critical condition cleared through at least five minutes of consecutive "
                "noncritical checks. The latest completed-cycle checks report FULL readiness.\n\n"
                f"Observed at: {_utc_text(now)}\n"
                f"Previously critical checks: {', '.join(critical_failed)}.\n"
                "Incident recovery confirmation is still pending five consecutive minutes "
                "of fully healthy checks. Current cycle readiness and incident recovery "
                "are separate observations. All execution evidence and safety gates are "
                "rechecked before action. Real-account execution remains manual only."
            ),
        )
    if (report.get("worker_execution_status") == "PROTECTED_DATA_LIMITED"
            and validate_degraded_health_report(report, now=now)):
        proof = report["capability_assessment"]
        details = []
        for holding in proof["holdings"]:
            actions = ", ".join(holding["unavailable_actions"]) or "none"
            verified = datetime.fromisoformat(
                holding["protection_verified_at"].replace("Z", "+00:00")
            )
            age = (now.astimezone(UTC) - verified).total_seconds()
            details.append(
                f"{holding['symbol']}: protection verified at {holding['protection_verified_at']} "
                f"({age:.1f}s before this host check); unavailable actions: {actions}."
            )
        transition = (
            "Critical checks cleared through five minutes of consecutive noncritical checks. "
            f"Previously critical checks: {', '.join(critical_failed)}.\n" if cleared else ""
        )
        return AlertDecision(
            priority="P2",
            subject=f"{EMAIL_SUBJECT_PREFIX} P2 protection observed; market data limited",
            body=(
                transition + "Paper protection was verified in the reported cycle; "
                "market-data-dependent actions remain unavailable.\n\n"
                f"Host observed at: {_utc_text(now)}\n"
                f"{_worker_health_summary(report)}"
                f"Cycle classified as of: {proof['classification_as_of']}\n"
                f"Reporting evidence expires: {proof['reporting_valid_until']}\n"
                "Reconciliation was CLEAR in that cycle.\n"
                + "\n".join(details) + "\n"
                + ("Planner nomination coverage is also incomplete.\n"
                   if report.get("planner_coverage_status") == "UNAVAILABLE_NOMINATIONS" else "")
                + "This is as-of protection evidence, not current execution authority. "
                "Order presence does not guarantee execution, sufficient liquidity, no price gap, "
                "or continuous protection after that observation. "
                "New Paper entries remain blocked under this reporting-only classification. "
                "Execution freshness and risk gates are unchanged. "
                "Real-account execution remains manual only."
            ),
        )
    planner_warning = report.get("planner_coverage_status") == "UNAVAILABLE_NOMINATIONS"
    if planner_warning and validate_degraded_health_report(report, now=now):
        execution_warning = report.get("worker_execution_status") in {
            "DEGRADED", "PROTECTED_DATA_LIMITED",
        }
        transition = (
            "The critical condition cleared after at least five minutes of consecutive "
            "noncritical checks. " if cleared else ""
        )
        return AlertDecision(
            priority="P2",
            subject=(f"{EMAIL_SUBJECT_PREFIX} P2 planner resumed; research coverage degraded"
                     if cleared else
                     f"{EMAIL_SUBJECT_PREFIX} P2 planner research coverage degraded"),
            body=(
                f"{transition}Planner output is usable, but nomination coverage is incomplete.\n\n"
                f"Observed at: {_utc_text(now)}\n"
                "Some nomination profiles were explicitly unavailable. Those nominations "
                "were not admitted; completed selected-member planning does not establish "
                "fully observed discovery or research/promotion qualification.\n"
                + ("Paper execution also remains under validated bounded protected-position "
                   "degradation; full execution readiness is not established.\n"
                   if execution_warning else
                   "Worker execution health passed the current host checks; this warning "
                   "concerns research coverage, not an execution-readiness authorization.\n")
                + (f"Previously critical checks: {', '.join(critical_failed)}.\n"
                   if cleared else "")
                + "All execution safeguards remain unchanged. "
                "Real-account execution remains manual only."
            ),
        )
    degradation = report.get("worker_degradation")
    detail = ""
    # The report validator establishes the bounded symbol/as-of contract. Never
    # infer acceptance from raw diagnostics or repeat arbitrary provider text.
    if validate_degraded_health_report(report, now=now) and isinstance(degradation, Mapping):
        detail = (
            f"Affected symbols: {', '.join(degradation['symbols'])}.\n"
            f"Assessment as of: {degradation['observed_at']}.\n"
        )
    transition = (
        "The critical condition cleared after at least five minutes of consecutive "
        "noncritical checks; execution is still degraded, not fully recovered.\n"
        f"Previously critical checks: {', '.join(critical_failed)}.\n"
        if cleared else
        "Swing Trading Assistant execution is DEGRADED, not fully current.\n"
    )
    return AlertDecision(
        priority="P2",
        subject=(
            f"{EMAIL_SUBJECT_PREFIX} P2 critical condition cleared; execution still degraded"
            if cleared else f"{EMAIL_SUBJECT_PREFIX} P2 bounded Paper execution degradation"
        ),
        body=(
            f"{transition}\nObserved at: {_utc_text(now)}\n{detail}"
            "Recent completed-cycle evidence includes only validated bounded ADR0027 "
            "protected-position degradation, with no remaining critical failure in the "
            "required observation window. This is not full execution readiness.\n\n"
            "Fresh quotes do not establish fresh trades. Price-trigger evaluation may be "
            "temporarily unavailable for affected protected holdings. These are as-of "
            "observations, not standing order permission: all execution deadlines, broker "
            "protection, reconciliation and safety gates are rechecked before action. "
            "Real-account execution remains manual only."
        ),
    )


def _noncritical_alert(
    report: Mapping[str, Any], previous: HealthAlertState, *, status: str, now: datetime,
) -> tuple[AlertDecision | None, HealthAlertState]:
    if previous.status not in {"unhealthy", "degraded"}:
        current = HealthAlertState(status=status, updated_at=_utc_text(now))
        return (_degraded_decision(report, now=now) if status == "degraded" else None), current

    pending = _noncritical_progress(previous, status=status, now=now)
    if _window_complete(pending.recovery_started_at, now):
        return AlertDecision(
            priority="P2",
            subject=f"{EMAIL_SUBJECT_PREFIX} P2 operational health restored",
            body=(
                "Swing Trading Assistant operational health has recovered after "
                "at least five minutes of consecutive fully current successful checks.\n\n"
                f"Observed at: {_utc_text(now)}\n"
                f"Healthy checks since: {pending.recovery_started_at}\n"
                "Previously failed checks: "
                f"{', '.join(previous.critical_failed or previous.failed)}"
                "\n\nPaper execution remains governed by reconciliation and circuit-breaker "
                "gates. No real-account action was authorized."
            ),
        ), HealthAlertState(status="healthy", updated_at=_utc_text(now))

    if previous.status == "unhealthy":
        if not _window_complete(pending.noncritical_started_at, now):
            return None, pending
        critical_failed = previous.critical_failed or previous.failed
        return _degraded_decision(
            report, now=now, cleared=True, critical_failed=critical_failed,
        ), replace(
            pending, status="degraded", failed=(), critical_failed=critical_failed,
            noncritical_started_at=None, notification_pending=False,
        )

    if previous.notification_pending and status == "degraded":
        return _degraded_decision(report, now=now), replace(pending, notification_pending=False)
    return None, pending


def _worker_health_summary(report: Mapping[str, Any]) -> str:
    """Describe only typed health flags, never raw runtime logs or provider errors."""
    checks = report.get("checks")
    if not isinstance(checks, Mapping) or "worker_execution_health" not in checks:
        return ""
    running = "running" if checks.get("worker_running") is True else "not confirmed running"
    heartbeat = "current" if checks.get("worker_heartbeat") is True else "missing or invalid"
    execution = (
        "healthy" if checks.get("worker_execution_health") is True else "degraded or blocked"
    )
    protection = (
        "broker orders verified at the reported observation only; no fill or safety guarantee"
        if report.get("worker_execution_status") == "PROTECTED_DATA_LIMITED"
        else "not separately established by this summary"
    )
    price_actions = (
        "limited; fresh action-time evidence is required"
        if report.get("worker_execution_status") in {"DEGRADED", "PROTECTED_DATA_LIMITED"}
        else "must pass the existing action-time evidence and risk checks"
    )
    notification = (
        "notifier heartbeat current; delivery is not guaranteed"
        if checks.get("notifier_heartbeat") is True else "notifier health not confirmed"
    )
    return (
        f"Worker process: {running}.\n"
        f"Worker heartbeat: {heartbeat}.\n"
        f"Paper execution/data checks: {execution}.\n"
        f"Broker protection: {protection}.\n"
        f"Price-action readiness: {price_actions}.\n"
        f"Notification: {notification}.\n"
        "A current heartbeat does not establish execution readiness or broker protection.\n\n"
    )


def _required_exit_summary(report: Mapping[str, Any], *, now: datetime) -> str:
    failures = report.get("worker_failure_reports")
    if not isinstance(failures, list):
        return ""
    details: list[str] = []
    for failure in failures[-8:]:
        if not isinstance(failure, dict):
            continue
        actions = failure.get("required_exit_actions")
        if not isinstance(actions, list):
            continue
        for value in actions[:24]:
            action = sanitize_required_exit_action(value)
            if action is None:
                continue
            at = _optional_timestamp(action["detected_at"])
            if at is None or not timedelta(0) <= now.astimezone(UTC) - at <= timedelta(minutes=2):
                continue
            detail = f"{action['symbol']} {action['required_action']} ({action['dispatch_status']})"
            if detail not in details:
                details.append(detail)
            if len(details) == 3:
                break
        if len(details) == 3:
            break
    return ("Required exit actions blocked: " + "; ".join(details) + ".\n\n") if details else ""


def _diagnostic_summary(report: Mapping[str, Any], *, now: datetime) -> str:
    records = report.get("execution_diagnostics", [])
    if not isinstance(records, list):
        return ""
    causes: list[str] = []
    for raw in reversed(records):
        record = sanitize_execution_diagnostic(raw)
        if record is None:
            continue
        if record["reason"] in {
            "COLLECTION_COMPLETE", "CYCLE_COMPLETE", "DEGRADATION_ACCEPTED", "PHASE_COMPLETE",
        }:
            continue
        at = _optional_timestamp(record["observed_at"])
        if at is None or not timedelta(0) <= now.astimezone(UTC) - at <= timedelta(minutes=2):
            continue
        # Stage/reason pass exact enumerations. The remaining fields are bounded
        # symbols/numbers; arbitrary external error text never enters this body.
        cause = (f"{record['symbol']} {record['stage']}/{record['reason']} "
                 f"({record['elapsed_ms']:g} ms)")
        if "provider" in record:
            cause += f", provider={record['provider']}"
        for key in (
            "http_status", "quote_age_ms", "trade_age_ms", "last_full_age_ms", "spread_bps",
        ):
            if key in record:
                cause += f", {key}={record[key]:g}"
        if cause not in causes:
            causes.append(cause)
        if len(causes) == 3:
            break
    return ("Recent diagnostic observations: " + "; ".join(causes) + ".\n\n") if causes else ""


def retain_execution_diagnostics(
    path: Path, records: object, *, now: datetime, maximum_bytes: int = DIAGNOSTIC_MAX_BYTES,
) -> list[dict[str, Any]]:
    """Keep sanitized observations across replacement; rotate only this diagnostic file.

    The application audit and alert-delivery journals are never pruned here.
    Docker overlap duplicates are removed by canonical record identity.
    """
    if maximum_bytes < 1:
        raise ValueError("Diagnostic storage cap must be positive.")
    candidates: list[object] = []
    if path.exists():
        with path.open("rb") as source:
            size = source.seek(0, os.SEEK_END)
            source.seek(max(0, size - maximum_bytes))
            if size > maximum_bytes:
                source.readline()  # Ignore a possibly partial leading record.
            for line in source:
                try:
                    candidates.append(json.loads(line))
                except (ValueError, UnicodeDecodeError):
                    continue
    if isinstance(records, list):
        candidates.extend(records)
    unique: dict[str, dict[str, Any]] = {}
    for raw in candidates:
        record = sanitize_execution_diagnostic(raw)
        if record is None:
            continue
        at = _optional_timestamp(record["observed_at"])
        if at is None or not now.astimezone(UTC) - DIAGNOSTIC_RETENTION <= at <= now:
            continue
        encoded = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
        unique[encoded] = record
    kept: list[tuple[str, dict[str, Any]]] = []
    total = 0
    for encoded, record in sorted(
        unique.items(), key=lambda item: (item[1]["observed_at"], item[0]), reverse=True,
    ):
        length = len(encoded.encode())
        if total + length > maximum_bytes:
            continue
        kept.append((encoded, record))
        total += length
    kept.reverse()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    descriptor, name = tempfile.mkstemp(prefix=".execution-diagnostics.", dir=path.parent)
    temporary = Path(name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w") as target:
            target.writelines(encoded for encoded, _ in kept)
            target.flush()
            os.fsync(target.fileno())
        temporary.replace(path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return [record for _, record in kept]


def _optional_timestamp(value: str | None) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Stored health-alert timestamp has no timezone.")
    return parsed.astimezone(UTC)


def load_state(path: Path) -> HealthAlertState:
    if not path.exists():
        return HealthAlertState()
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError("Health-alert state must be an object.")
    status = value.get("status")
    failed = value.get("failed")
    last_failure_email_at = value.get("last_failure_email_at")
    updated_at = value.get("updated_at")
    recovery_started_at = value.get("recovery_started_at")
    noncritical_started_at = value.get("noncritical_started_at")
    critical_failed = value.get("critical_failed", [])
    notification_pending = value.get("notification_pending", False)
    delivery_retry_after = value.get("delivery_retry_after")
    if not isinstance(status, str) or status not in {"unknown", "healthy", "degraded", "unhealthy"}:
        raise ValueError("Stored health-alert status is invalid.")
    if type(notification_pending) is not bool or (
        notification_pending and status not in {"unhealthy", "degraded"}
    ):
        raise ValueError("Stored notification retry state is invalid.")
    if not isinstance(failed, list):
        raise ValueError("Stored health-alert failures are invalid.")
    normalized = _failed_checks({"failed": failed})
    normalized_critical = _failed_checks({"failed": critical_failed})
    if (status == "unhealthy" and not normalized) or (
        status in {"unknown", "healthy"} and (normalized or normalized_critical)
    ):
        raise ValueError("Stored health-alert incident is inconsistent.")
    for timestamp in (
        last_failure_email_at, updated_at, recovery_started_at, noncritical_started_at,
        delivery_retry_after,
    ):
        if timestamp is not None and not isinstance(timestamp, str):
            raise ValueError("Stored health-alert timestamp is invalid.")
        _optional_timestamp(timestamp)
    recovery_start = _optional_timestamp(recovery_started_at)
    last_checked = _optional_timestamp(updated_at)
    retry_at = _optional_timestamp(delivery_retry_after)
    if retry_at is not None and (
        not isinstance(delivery_retry_after, str)
        or last_checked is None or retry_at > last_checked + timedelta(minutes=15)
        or datetime.fromisoformat(delivery_retry_after.replace("Z", "+00:00")).utcoffset()
        != timedelta(0)
    ):
        raise ValueError("Stored delivery retry deadline is invalid.")
    if recovery_start is not None and (
        status not in {"unhealthy", "degraded"}
        or last_checked is None
        or recovery_start > last_checked
    ):
        raise ValueError("Stored recovery window is invalid.")
    noncritical_start = _optional_timestamp(noncritical_started_at)
    if noncritical_start is not None and (
        status != "unhealthy" or last_checked is None or noncritical_start > last_checked
    ):
        raise ValueError("Stored noncritical window is invalid.")
    return HealthAlertState(
        status, normalized, last_failure_email_at, updated_at, recovery_started_at,
        noncritical_started_at, normalized_critical, notification_pending, delivery_retry_after,
    )


def save_state(path: Path, state: HealthAlertState) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".health-state.", dir=path.parent)
    temporary_path = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            json.dump(asdict(state), stream, sort_keys=True, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary_path.replace(path)
        path.chmod(0o600)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise


def append_event(
    path: Path,
    *,
    report: Mapping[str, Any],
    action: str,
    now: datetime,
) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    record = {
        "id": str(uuid.uuid4()),
        "health_status": report["status"],
        "failed": list(_failed_checks(report)),
        "action": action,
        "occurred_at": _utc_text(now),
    }
    if validate_degraded_health_report(report, now=now):
        record["worker_degradation"] = report["worker_degradation"]
        if report.get("capability_assessment") is not None:
            record["capability_assessment"] = report["capability_assessment"]
    descriptor = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        os.write(
            descriptor,
            (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode(),
        )
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    path.chmod(0o600)


def read_email_config(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in path.read_text().splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name, separator, value = stripped.partition("=")
        if not separator or not name:
            raise ValueError("Notification environment contains an invalid line.")
        if name in values:
            raise ValueError("Notification environment contains a duplicate key.")
        values[name] = value
    missing = [name for name in REQUIRED_EMAIL_VALUES if not values.get(name)]
    if missing:
        raise ValueError("Notification environment is incomplete.")
    if values["NOTIFICATION_EMAIL_ENABLED"].lower() != "true":
        raise ValueError("Notification email is disabled.")
    if values["SMTP_HOST"] != "smtp.gmail.com" or values["SMTP_PORT"] != "465":
        raise ValueError("Host alerts require the reviewed Gmail TLS endpoint.")
    identity = values["SMTP_USERNAME"]
    if (
        values["NOTIFICATION_EMAIL_FROM"] != identity
        or values["NOTIFICATION_EMAIL_TO"] != identity
        or "@" not in identity
        or any(character in identity for character in "\r\n")
    ):
        raise ValueError("Notification email identity is invalid.")
    return values


def send_email(config: Mapping[str, str], decision: AlertDecision) -> None:
    if not decision.subject.startswith(f"{EMAIL_SUBJECT_PREFIX} "):
        raise ValueError("Health-alert subject is missing the product prefix.")
    message = EmailMessage()
    message["Subject"] = decision.subject
    message["From"] = config["NOTIFICATION_EMAIL_FROM"]
    message["To"] = config["NOTIFICATION_EMAIL_TO"]
    message.set_content(decision.body)
    with smtplib.SMTP_SSL(
        config["SMTP_HOST"],
        int(config["SMTP_PORT"]),
        timeout=20,
        context=ssl.create_default_context(),
    ) as smtp:
        smtp.login(config["SMTP_USERNAME"], config["SMTP_PASSWORD"])
        smtp.send_message(message)


def smtp_failure_diagnostic(error: Exception) -> dict[str, str | int]:
    """Emit fixed protocol metadata only, never arbitrary exception/server text."""
    allowed = (
        smtplib.SMTPAuthenticationError, smtplib.SMTPServerDisconnected,
        smtplib.SMTPConnectError, smtplib.SMTPHeloError, smtplib.SMTPSenderRefused,
        smtplib.SMTPDataError, smtplib.SMTPRecipientsRefused, smtplib.SMTPNotSupportedError,
        smtplib.SMTPResponseException, smtplib.SMTPException, TimeoutError, OSError,
    )
    label = next((kind.__name__ for kind in allowed if type(error) is kind), "OTHER")
    result: dict[str, str | int] = {"exception_class": label}
    code = getattr(error, "smtp_code", None)
    if type(code) is int and 100 <= code <= 599:
        result["reply_code"] = code
    reply = getattr(error, "smtp_error", None)
    if isinstance(reply, bytes):
        reply = reply[:32].decode("ascii", errors="replace")
    if isinstance(reply, str):
        match = re.match(r"^([245]\.[0-9]{1,3}\.[0-9]{1,3})(?=[ \t\r\n]|$)", reply[:32])
        if match:
            result["enhanced_status"] = match.group(1)
    return result


def _pending_delivery_state(
    previous: HealthAlertState, current: HealthAlertState,
    report: Mapping[str, Any], now: datetime,
) -> HealthAlertState:
    if report["status"] == "unhealthy":
        return replace(current, last_failure_email_at=previous.last_failure_email_at,
                       notification_pending=True)
    if previous.status in {"unhealthy", "degraded"}:
        return _noncritical_progress(previous, status=str(report["status"]), now=now)
    return replace(current, notification_pending=True)


def _runtime_failure(error: Exception) -> dict[str, Any]:
    label = f"healthcheck_runtime:{type(error).__name__}"
    return {"status": "unhealthy", "checks": {}, "failed": [label]}


def run(
    *,
    env_file: Path = DEFAULT_ENV_FILE,
    state_file: Path = DEFAULT_STATE_FILE,
    event_file: Path = DEFAULT_EVENT_FILE,
    now: datetime | None = None,
    collect: Callable[[], dict[str, Any]] = collect_health,
    deliver: Callable[[Mapping[str, str], AlertDecision], None] = send_email,
) -> tuple[dict[str, Any], int]:
    try:
        report = collect()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        report = _runtime_failure(error)
    # Timestamp the completed observation, not the start of a potentially slow
    # collection. Recovery gap checks must track when worker history was read.
    observed_at = (now or datetime.now(UTC)).astimezone(UTC)
    try:
        if not isinstance(report, Mapping):
            raise ValueError("Health report must be an object.")
        _validated_status(report, now=observed_at)
    except ValueError as error:
        # A malformed sample must break recovery, not bridge two good samples.
        report = _runtime_failure(error)
    try:
        retained = retain_execution_diagnostics(
            state_file.parent / "execution-diagnostics.jsonl",
            report.get("execution_diagnostics", []), now=observed_at,
        )
        # Only the bounded recent tail accompanies health output/email. Older
        # incident observations remain on the host without implying current health.
        report = {**report, "execution_diagnostics": [
            item for item in retained
            if observed_at - datetime.fromisoformat(item["observed_at"].replace("Z", "+00:00"))
            <= timedelta(minutes=2)
        ][-128:]}
    except (OSError, ValueError):
        # A retention failure must not suppress the existing P1 delivery path or
        # change health thresholds. It remains explicit in the monitor output.
        report = {**report, "diagnostic_retention": "FAILED"}
    try:
        previous = load_state(state_file)
        decision, current = decide_alert(report, previous, now=observed_at)
        current = replace(current, delivery_retry_after=previous.delivery_retry_after)
        action = "NONE"
        retry_at = _optional_timestamp(previous.delivery_retry_after)
        if decision is not None and retry_at is not None and observed_at < retry_at:
            current = replace(
                _pending_delivery_state(previous, current, report, observed_at),
                delivery_retry_after=previous.delivery_retry_after,
            )
            decision = None
            action = "DEFERRED"
        if decision is not None:
            try:
                config = read_email_config(env_file)
                deliver(config, decision)
                action = f"{decision.priority}_EMAIL_SENT"
                current = replace(current, delivery_retry_after=None)
            except (OSError, ValueError, smtplib.SMTPException) as error:
                retry = _pending_delivery_state(previous, current, report, observed_at)
                deadline = previous.delivery_retry_after
                if isinstance(error, (smtplib.SMTPAuthenticationError,
                                      smtplib.SMTPServerDisconnected)):
                    deadline = _utc_text(observed_at + timedelta(minutes=15))
                retry = replace(retry, delivery_retry_after=deadline)
                save_state(state_file, retry)
                raise
        if decision is not None:
            append_event(event_file, report=report, action=action, now=observed_at)
        save_state(state_file, current)
        output = {
            "health": report,
            "incident_status": current.status,
            "recovery_pending": current.recovery_started_at is not None,
            "downgrade_pending": current.noncritical_started_at is not None,
            "notification_action": action,
            "delivery_retry_after": current.delivery_retry_after,
            "state_fingerprint": hashlib.sha256(
                json.dumps(asdict(current), sort_keys=True).encode()
            ).hexdigest(),
        }
        return output, 0 if current.status in {"healthy", "degraded"} else 1
    except (OSError, ValueError, json.JSONDecodeError, smtplib.SMTPException) as error:
        output = {
            "health": report,
            "notification_action": "FAILED",
            "delivery_diagnostic": smtp_failure_diagnostic(error),
            "reason": f"health_alert_runtime:{type(error).__name__}",
        }
        return output, 1


def main() -> int:
    output, status = run()
    print(json.dumps(output, sort_keys=True))
    return status


if __name__ == "__main__":
    sys.exit(main())
