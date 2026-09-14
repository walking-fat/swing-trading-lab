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

from scripts.cloud_healthcheck import collect_health, sanitize_execution_diagnostic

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
    """Alert failures immediately; announce recovery only after sustained checks."""
    observed_at = _utc_text(now)
    status = report.get("status")
    if status not in {"healthy", "unhealthy"}:
        raise ValueError("Health report status is invalid.")
    failed = _failed_checks(report)
    if status == "healthy" and failed:
        raise ValueError("Healthy report cannot contain failed checks.")
    if status == "unhealthy" and not failed:
        raise ValueError("Unhealthy report must identify at least one failed check.")

    if status == "healthy":
        current = HealthAlertState(status="healthy", updated_at=observed_at)
        if previous.status != "unhealthy":
            return None, current
        started = _optional_timestamp(previous.recovery_started_at)
        last_checked = _optional_timestamp(previous.updated_at)
        if (
            started is None
            or last_checked is None
            or not started <= last_checked < now.astimezone(UTC)
            or now.astimezone(UTC) - last_checked > RECOVERY_MAX_CHECK_GAP
        ):
            started = now.astimezone(UTC)
        if now.astimezone(UTC) - started < RECOVERY_INTERVAL:
            # Retain the incident and its notification clock through brief good
            # samples. A following failure must not start a new alert cycle.
            return None, HealthAlertState(
                status="unhealthy",
                failed=previous.failed,
                last_failure_email_at=previous.last_failure_email_at,
                updated_at=observed_at,
                recovery_started_at=_utc_text(started),
            )
        return (
            AlertDecision(
                priority="P2",
                subject=f"{EMAIL_SUBJECT_PREFIX} P2 operational health restored",
                body=(
                    "Swing Trading Assistant operational health has recovered after "
                    "at least five minutes of consecutive successful checks.\n\n"
                    f"Observed at: {observed_at}\n"
                    f"Healthy checks since: {_utc_text(started)}\n"
                    f"Previously failed checks: {', '.join(previous.failed)}\n\n"
                    "Paper execution remains governed by reconciliation and circuit-breaker "
                    "gates. No real-account action was authorized."
                ),
            ),
            current,
        )

    last_sent = _optional_timestamp(previous.last_failure_email_at)
    changed = previous.status != "unhealthy" or failed != previous.failed
    repeat_due = last_sent is None or now.astimezone(UTC) - last_sent >= REPEAT_INTERVAL
    decision = None
    if changed or repeat_due:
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
    )
    return decision, current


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
    return (
        f"Worker process: {running}.\n"
        f"Worker heartbeat: {heartbeat}.\n"
        f"Paper execution/data checks: {execution}.\n"
        "A current heartbeat does not establish execution readiness or broker protection.\n\n"
    )


def _diagnostic_summary(report: Mapping[str, Any], *, now: datetime) -> str:
    records = report.get("execution_diagnostics", [])
    if not isinstance(records, list):
        return ""
    causes: list[str] = []
    for raw in reversed(records):
        record = sanitize_execution_diagnostic(raw)
        if record is None:
            continue
        if record["reason"] in {"COLLECTION_COMPLETE", "CYCLE_COMPLETE", "DEGRADATION_ACCEPTED"}:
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
    if status not in {"unknown", "healthy", "unhealthy"}:
        raise ValueError("Stored health-alert status is invalid.")
    if not isinstance(failed, list):
        raise ValueError("Stored health-alert failures are invalid.")
    normalized = _failed_checks({"failed": failed})
    for timestamp in (last_failure_email_at, updated_at, recovery_started_at):
        if timestamp is not None and not isinstance(timestamp, str):
            raise ValueError("Stored health-alert timestamp is invalid.")
        _optional_timestamp(timestamp)
    recovery_start = _optional_timestamp(recovery_started_at)
    last_checked = _optional_timestamp(updated_at)
    if recovery_start is not None and (
        status != "unhealthy"
        or last_checked is None
        or recovery_start > last_checked
    ):
        raise ValueError("Stored recovery window is invalid.")
    return HealthAlertState(
        status, normalized, last_failure_email_at, updated_at, recovery_started_at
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
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        report = _runtime_failure(error)
    # Timestamp the completed observation, not the start of a potentially slow
    # collection. Recovery gap checks must track when worker history was read.
    observed_at = (now or datetime.now(UTC)).astimezone(UTC)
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
        if report["status"] == "unhealthy" and previous.recovery_started_at is not None:
            # An observed failure ends recovery even if SMTP/config delivery
            # fails. Retain the last notified signature/clock so P1 can retry.
            save_state(state_file, replace(
                previous, recovery_started_at=None, updated_at=_utc_text(observed_at)
            ))
        action = "NONE"
        if decision is not None:
            config = read_email_config(env_file)
            deliver(config, decision)
            action = f"{decision.priority}_EMAIL_SENT"
        if decision is not None:
            append_event(event_file, report=report, action=action, now=observed_at)
        save_state(state_file, current)
        output = {
            "health": report,
            "incident_status": current.status,
            "recovery_pending": current.recovery_started_at is not None,
            "notification_action": action,
            "state_fingerprint": hashlib.sha256(
                json.dumps(asdict(current), sort_keys=True).encode()
            ).hexdigest(),
        }
        return output, 0 if current.status == "healthy" else 1
    except (OSError, ValueError, json.JSONDecodeError, smtplib.SMTPException) as error:
        output = {
            "health": report,
            "notification_action": "FAILED",
            "reason": f"health_alert_runtime:{type(error).__name__}",
        }
        return output, 1


def main() -> int:
    output, status = run()
    print(json.dumps(output, sort_keys=True))
    return status


if __name__ == "__main__":
    sys.exit(main())
