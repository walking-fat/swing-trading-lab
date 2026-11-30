"""Independent host-health alerts that do not depend on app containers.

T2 policy (docs/18, owner decisions 2/3, 2026-09-27):

* ``critical`` root causes from ``scripts.cloud_healthcheck.classify`` page. A
  root cause (not an exact failed-check set) must persist for
  ``DEBOUNCE_CHECKS`` consecutive checks, and for its own sustain window, before
  it opens an incident.
* The one degraded exception (owner decision 2026-11-30): a degraded
  ``cycle:<role>`` incident (governor, planner, advisor or notifier failing
  every cycle) that has stayed open ``CYCLE_PAGE_AFTER`` (4 h, from the
  incident's ``opened_at``) pages once with the same P1 mail. Every other
  degraded root cause stays digest-only. A paged cycle incident does not make
  the host ``unhealthy``: status, exit code and the dead-man heartbeat still
  follow critical incidents only.
* One P1 email per incident. No hourly repeat, no P2 mail, no restored mail.
* Every incident (critical or degraded) and its resolution is appended to the
  JSON-lines incident log under the health state dir for the weekly digest.
* Stale-data skip counters reported by the worker are rolled into the same log
  once per trading day.

The P1 email for a critical incident is always sent: HEALTH_INCIDENT is an
IMMEDIATE-only safety source (T12), so ``NOTIFICATION_POLICY_HEALTH_INCIDENT``
cannot defer it to the digest or turn it off. After each append the
incident log is mirrored, world-readable, to ``digest-share/`` so the
unprivileged notifier container can read it via a read-only bind mount.

The systemd service runs this module as root so it can read the root-owned SMTP
configuration even when PostgreSQL or the application notifier is unavailable.
Only sanitized root-cause keys and fixed vocabulary are persisted or emailed.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import smtplib
import ssl
import subprocess
import sys
import tempfile
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from scripts.cloud_healthcheck import (
    SEVERITY_CRITICAL,
    SEVERITY_DEGRADED,
    classify,
    collect_health,
    health_status,
    health_warnings,
    sanitize_execution_diagnostic,
)

EMAIL_SUBJECT_PREFIX = "[Swing]"
DEFAULT_ENV_FILE = Path("/opt/swing-trading-assistant/.env.notification")
DEFAULT_STATE_FILE = Path("/var/lib/swing-trading-assistant/health-alert-state.json")
DEFAULT_EVENT_FILE = Path("/var/lib/swing-trading-assistant/health-alert-events.jsonl")
INCIDENT_LOG_NAME = "health-incidents.jsonl"
DIGEST_SHARE_DIR = "digest-share"
DEADMAN_URL_KEY = "DEADMAN_PING_URL"
DEADMAN_INTERVAL = timedelta(hours=1)
DEADMAN_TIMEOUT_SECONDS = 5
HEALTH_ACTION_LINE = (
    "Open a new Claude Code session in the repo and run the swing-release skill (health)."
)
STATE_VERSION = 3
# Version 2 opened every degraded incident as already notified; version 3 keeps a
# degraded cycle:<role> incident unnotified until its single 4 h page.
MIGRATABLE_STATE_VERSIONS = frozenset({2, STATE_VERSION})
CYCLE_PAGE_PREFIX = "cycle:"
CYCLE_PAGE_AFTER = timedelta(hours=4)
DEBOUNCE_CHECKS = 3
CLEAR_CHECKS = 5
MAX_CHECK_GAP = timedelta(minutes=3)
DELIVERY_BACKOFF = timedelta(minutes=15)
DIAGNOSTIC_RETENTION = timedelta(days=30)
DIAGNOSTIC_MAX_BYTES = 10 * 1024 * 1024
# journald splits lines longer than LineMax (48 KiB), which breaks every reader of the
# health line; the full diagnostics stay in execution-diagnostics.jsonl.
JOURNAL_DIAGNOSTIC_LIMIT = 16
SAFE_KEY = re.compile(r"^[A-Za-z0-9_:.-]{1,128}$")
SAFE_DETAIL = re.compile(r"^[A-Za-z0-9_:.,/ >-]{0,200}$")
REQUIRED_EMAIL_VALUES = (
    "NOTIFICATION_EMAIL_ENABLED",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USERNAME",
    "SMTP_PASSWORD",
    "NOTIFICATION_EMAIL_FROM",
    "NOTIFICATION_EMAIL_TO",
)
ROOT_CAUSE_TEXT = {
    "liveness": "role process down or heartbeat missing beyond its window",
    "postgres_down": "PostgreSQL is not healthy",
    "api_unready": "API readiness failing for more than 10 minutes",
    "unprotected_position": "open Paper position without matching broker protection",
    "reconciliation_mismatch": "broker reconciliation mismatch for more than 10 minutes",
    "required_exit_blocked": "required exit blocked for more than 15 minutes in session",
    "auth_failure": "broker/provider authentication failure",
    "quarantine": "quarantined intent/exit or exit discrepancy (safety incident)",
    "exit_data_unavailable": "required exit data unavailable for more than 15 minutes in session",
    "exit_discrepancy_not_recorded": (
        "exit discrepancy not recordable in the exit journal for more than 15 minutes in session"
    ),
    "worker_cycle_failed": "worker cycles failing closed repeatedly in session (W-09a)",
    "healthcheck_runtime": "host health check itself failing for more than 10 minutes",
    "cycle": "role cycle failing every run for 4 hours or more",
}


@dataclass(frozen=True, slots=True)
class ConditionState:
    severity: str
    first_seen_at: str
    last_seen_at: str
    consecutive: int
    absent: int = 0
    incident_id: str | None = None
    opened_at: str | None = None
    notified: bool = False
    detail: str = ""


@dataclass(frozen=True, slots=True)
class HealthAlertState:
    version: int = STATE_VERSION
    updated_at: str | None = None
    conditions: dict[str, ConditionState] = field(default_factory=dict)
    delivery_retry_after: str | None = None
    stale_data: dict[str, Any] | None = None
    deadman_pinged_at: str | None = None

    @property
    def status(self) -> str:
        if any(item.incident_id and item.severity == SEVERITY_CRITICAL
               for item in self.conditions.values()):
            return "unhealthy"
        return "degraded" if any(
            item.absent == 0 for item in self.conditions.values()
        ) else "healthy"


@dataclass(frozen=True, slots=True)
class AlertDecision:
    priority: str
    subject: str
    body: str
    incident_keys: tuple[str, ...] = ()


def _utc_text(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("Health-alert timestamps must be timezone-aware.")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _conditions(report: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    raw = report.get("conditions")
    if not isinstance(raw, list):
        raise ValueError("Health report conditions are invalid.")
    result: dict[str, dict[str, Any]] = {}
    for item in raw:
        if (
            not isinstance(item, Mapping)
            or not isinstance(item.get("key"), str) or not SAFE_KEY.fullmatch(item["key"])
            or item.get("severity") not in {SEVERITY_CRITICAL, SEVERITY_DEGRADED}
            or type(item.get("sustain_seconds")) is not int or item["sustain_seconds"] < 0
        ):
            raise ValueError("Health report contains an invalid condition.")
        detail = item.get("detail", "")
        result[item["key"]] = {
            "severity": item["severity"],
            "sustain": timedelta(seconds=item["sustain_seconds"]),
            "detail": detail if isinstance(detail, str) and SAFE_DETAIL.fullmatch(detail) else "",
        }
    return result


def _pages_late(key: str, severity: str) -> bool:
    """A degraded cycle:<role> incident pages only after ``CYCLE_PAGE_AFTER``."""
    return severity == SEVERITY_DEGRADED and key.startswith(CYCLE_PAGE_PREFIX)


def _pageable(key: str, state: ConditionState, moment: datetime) -> bool:
    if not state.incident_id or state.notified or state.absent != 0:
        return False
    if state.severity == SEVERITY_CRITICAL:
        return True
    opened = _optional_timestamp(state.opened_at)
    return (_pages_late(key, state.severity) and opened is not None
            and moment - opened >= CYCLE_PAGE_AFTER)


def _incident_event(
    event: str, key: str, state: ConditionState, *, now: datetime, **extra: Any,
) -> dict[str, Any]:
    return {
        "event": event, "incident_id": state.incident_id, "root_cause": key,
        "severity": state.severity, "started_at": state.first_seen_at,
        "detail": state.detail, "recorded_at": _utc_text(now), **extra,
    }


def step(
    report: Mapping[str, Any], previous: HealthAlertState, *, now: datetime,
) -> tuple[HealthAlertState, list[dict[str, Any]], tuple[str, ...]]:
    """Advance per-root-cause debounce; return (state, incident events, keys to page).

    Pure: no I/O. The same function drives the host timer and the offline replay.
    """
    at = _utc_text(now)
    moment = now.astimezone(UTC)
    last = _optional_timestamp(previous.updated_at)
    continuous = last is not None and timedelta(0) < moment - last <= MAX_CHECK_GAP
    present = _conditions(report)
    events: list[dict[str, Any]] = []
    states: dict[str, ConditionState] = {}
    for key, current in present.items():
        before = previous.conditions.get(key)
        if before is not None and continuous and before.consecutive > 0:
            state = replace(before, last_seen_at=at, consecutive=before.consecutive + 1,
                            absent=0, detail=current["detail"] or before.detail)
        elif before is not None and before.incident_id is not None:
            # An open incident survives a short absence or a host-timer gap.
            state = replace(before, last_seen_at=at, consecutive=1, absent=0,
                            detail=current["detail"] or before.detail)
        else:
            state = ConditionState(current["severity"], at, at, 1, detail=current["detail"])
        first = _optional_timestamp(state.first_seen_at)
        assert first is not None
        if (
            state.incident_id is None and state.consecutive >= DEBOUNCE_CHECKS
            and moment - first >= current["sustain"]
        ):
            state = replace(state, incident_id=str(uuid.uuid4()), opened_at=at,
                            notified=state.severity != SEVERITY_CRITICAL
                            and not _pages_late(key, state.severity))
            events.append(_incident_event("INCIDENT_OPENED", key, state, now=now))
        states[key] = state
    for key, before in previous.conditions.items():
        if key in states:
            continue
        if before.incident_id is None:
            continue  # Never debounced into an incident; nothing to record.
        absent = before.absent + 1
        if absent >= CLEAR_CHECKS:
            events.append(_incident_event(
                "INCIDENT_RESOLVED", key, before, now=now, ended_at=before.last_seen_at,
                notified=before.notified,
            ))
            continue
        states[key] = replace(before, consecutive=0, absent=absent)
    page = tuple(sorted(key for key, state in states.items() if _pageable(key, state, moment)))
    return replace(previous, version=STATE_VERSION, updated_at=at, conditions=states), events, page


def sample_status(report: Mapping[str, Any], state: HealthAlertState) -> dict[str, Any]:
    """PS-105: the sample's status and warnings once the debounce has run.

    A critical condition marked ``until_sustained`` (a reconciliation-only
    mismatch) is a degraded warning until its incident opens under the unchanged
    sustain rule (``DEBOUNCE_CHECKS`` checks and its sustain window); from then on
    the sample is unhealthy exactly as before. Every other condition is unchanged.
    """
    conditions = report.get("conditions")
    if not isinstance(conditions, list):
        return dict(report)
    opened = {key for key, value in state.conditions.items() if value.incident_id}
    result = {**report, "status": health_status(conditions, sustained=opened)}
    if "warnings" in report:
        result["warnings"] = health_warnings(conditions, sustained=opened)
    return result


def build_decision(
    report: Mapping[str, Any], state: HealthAlertState, keys: tuple[str, ...], *, now: datetime,
) -> AlertDecision | None:
    if not keys:
        return None
    families = []
    for key in keys:
        text = ROOT_CAUSE_TEXT.get(key.split(":", 1)[0], "critical health condition")
        detail = state.conditions[key].detail
        families.append(f"{key} ({text})" + (f" {detail}" if detail else ""))
    since = min(
        (_optional_timestamp(state.conditions[key].first_seen_at) for key in keys),
        key=lambda value: value or now,
    ) or now
    pacific = since.astimezone(ZoneInfo("America/Los_Angeles"))
    return AlertDecision(
        priority="P1",
        subject=f"{EMAIL_SUBJECT_PREFIX} UNHEALTHY \u2014 {', '.join(keys)}"[:180],
        body=(
            "Status: UNHEALTHY\n"
            f"Root cause: {'; '.join(families)}\n"
            f"Since: {since.strftime('%Y-%m-%d %H:%M')} UTC "
            f"({pacific.strftime('%Y-%m-%d %H:%M %Z')})\n"
            f"{HEALTH_ACTION_LINE}"
        ),
        incident_keys=keys,
    )


def stale_data_rollover(
    report: Mapping[str, Any], previous: HealthAlertState, *, now: datetime,
) -> tuple[HealthAlertState, list[dict[str, Any]]]:
    """Keep the latest worker counters; log the finished day once it rolls over."""
    current = report.get("stale_data")
    if not isinstance(current, Mapping) or not isinstance(current.get("day"), str):
        return previous, []
    events: list[dict[str, Any]] = []
    earlier = previous.stale_data
    if isinstance(earlier, Mapping) and earlier.get("day") not in (None, current["day"]):
        events.append({"event": "STALE_DATA_DAILY", "recorded_at": _utc_text(now), **earlier})
    return replace(previous, stale_data=dict(current)), events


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




def read_env_value(path: Path, name: str) -> str | None:
    """One optional value: process environment first, then the notification env file."""
    value = os.environ.get(name, "").strip()
    if value:
        return value
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return None
    for raw_line in lines:
        key, separator, raw = raw_line.strip().partition("=")
        if separator and key == name and raw.strip():
            return raw.strip()
    return None


def http_ping(url: str) -> None:
    request = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(request, timeout=DEADMAN_TIMEOUT_SECONDS) as response:  # noqa: S310
        response.read(512)


def deadman_ping(
    state: HealthAlertState, *, url: str | None, now: datetime,
    ping: Callable[[str], None] = http_ping,
) -> tuple[HealthAlertState, str]:
    """External dead-man heartbeat: at most hourly, never during a critical incident.

    Failures are ignored (logged by the caller); the next hourly slot retries.
    """
    if not url or not url.startswith(("https://", "http://")):
        return state, "DISABLED"
    if state.status == "unhealthy":
        return state, "SUPPRESSED_INCIDENT"
    last = _optional_timestamp(state.deadman_pinged_at)
    if last is not None and now.astimezone(UTC) - last < DEADMAN_INTERVAL:
        return state, "NOT_DUE"
    try:
        ping(url)
    except Exception as error:  # noqa: BLE001 - the heartbeat must never break alerting
        print(json.dumps({"deadman_ping": "FAILED", "error_class": type(error).__name__}),
              file=sys.stderr)
        return replace(state, deadman_pinged_at=_utc_text(now)), "FAILED"
    return replace(state, deadman_pinged_at=_utc_text(now)), "SENT"


def mirror_incident_log(source: Path, share_dir: Path) -> None:
    """Atomically copy the sanitized incident log for the notifier's digest.

    Only fixed-vocabulary root-cause keys and timestamps are in this file, so it
    is published 0644 in a 0755 directory that compose bind-mounts read-only.
    """
    share_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    os.chmod(share_dir, 0o755)
    content = source.read_bytes() if source.exists() else b""
    descriptor, name = tempfile.mkstemp(prefix=".health-incidents.", dir=share_dir)
    temporary = Path(name)
    try:
        os.fchmod(descriptor, 0o644)
        with os.fdopen(descriptor, "wb") as target:
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        temporary.replace(share_dir / INCIDENT_LOG_NAME)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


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




def load_state(path: Path) -> HealthAlertState:
    if not path.exists():
        return HealthAlertState()
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError("Health-alert state must be an object.")
    version = value.get("version")
    if version not in MIGRATABLE_STATE_VERSIONS:
        # Pre-T2 state (hourly-repeat machine): start clean; incidents re-debounce.
        return HealthAlertState()
    updated_at = value.get("updated_at")
    retry = value.get("delivery_retry_after")
    for timestamp in (updated_at, retry):
        if timestamp is not None and not isinstance(timestamp, str):
            raise ValueError("Stored health-alert timestamp is invalid.")
        _optional_timestamp(timestamp)
    raw = value.get("conditions")
    if not isinstance(raw, dict):
        raise ValueError("Stored health-alert conditions are invalid.")
    conditions: dict[str, ConditionState] = {}
    for key, item in raw.items():
        if not isinstance(key, str) or not SAFE_KEY.fullmatch(key) or not isinstance(item, dict):
            raise ValueError("Stored health-alert condition is invalid.")
        try:
            state = ConditionState(**item)
        except TypeError as error:
            raise ValueError("Stored health-alert condition is invalid.") from error
        if (
            state.severity not in {SEVERITY_CRITICAL, SEVERITY_DEGRADED}
            or type(state.consecutive) is not int or type(state.absent) is not int
            or type(state.notified) is not bool
        ):
            raise ValueError("Stored health-alert condition is invalid.")
        for timestamp in (state.first_seen_at, state.last_seen_at, state.opened_at):
            _optional_timestamp(timestamp)
        if version == 2 and state.incident_id and _pages_late(key, state.severity):
            # v2 marked every degraded incident notified at open, though none was
            # mailed; an open cycle incident gets its one 4 h page (once, then v3).
            state = replace(state, notified=False)
        conditions[key] = state
    stale = value.get("stale_data")
    pinged = value.get("deadman_pinged_at")
    if pinged is not None and not isinstance(pinged, str):
        raise ValueError("Stored health-alert timestamp is invalid.")
    _optional_timestamp(pinged)
    return HealthAlertState(
        STATE_VERSION, updated_at, conditions, retry,
        dict(stale) if isinstance(stale, dict) else None, pinged,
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


def append_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    """Append-only; audit rows are never rewritten or pruned here."""
    if not records:
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    descriptor = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        os.write(descriptor, "".join(
            json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
            for record in records
        ).encode())
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    path.chmod(0o600)


def journal_report(report: Mapping[str, Any]) -> dict[str, Any]:
    """Return the report as printed: diagnostics reduced to counts plus the auth errors.

    Classification reads diagnostics only for HTTP 401/403 auth errors, so offline
    replay of the printed line still classifies what the host classified.
    """
    records = report.get("execution_diagnostics")
    if not isinstance(records, list):
        return dict(report)
    by_reason: dict[str, int] = {}
    kept: list[Any] = []
    for item in records:
        reason = item.get("reason") if isinstance(item, Mapping) else None
        key = reason if isinstance(reason, str) else "INVALID"
        by_reason[key] = by_reason.get(key, 0) + 1
        if reason == "HTTP_ERROR" and item.get("http_status") in (401, 403):
            kept.append(item)
    return {**report, "execution_diagnostics": kept[-JOURNAL_DIAGNOSTIC_LIMIT:],
            "execution_diagnostics_summary": {
                "count": len(records), "by_reason": dict(sorted(by_reason.items()))}}


def _runtime_failure(error: Exception) -> dict[str, Any]:
    report: dict[str, Any] = {
        "checks": {}, "failed": [f"healthcheck_runtime:{type(error).__name__}"],
    }
    report["conditions"] = classify(report, now=datetime.now(UTC))
    report["status"] = health_status(report["conditions"])
    return report


def run(
    *,
    env_file: Path = DEFAULT_ENV_FILE,
    state_file: Path = DEFAULT_STATE_FILE,
    event_file: Path = DEFAULT_EVENT_FILE,
    now: datetime | None = None,
    collect: Callable[[], dict[str, Any]] = collect_health,
    deliver: Callable[[Mapping[str, str], AlertDecision], None] = send_email,
    ping: Callable[[str], None] = http_ping,
) -> tuple[dict[str, Any], int]:
    try:
        report = collect()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        report = _runtime_failure(error)
    observed_at = (now or datetime.now(UTC)).astimezone(UTC)
    try:
        if not isinstance(report, Mapping):
            raise ValueError("Health report must be an object.")
        _conditions(report)
    except ValueError as error:
        report = _runtime_failure(error)
    try:
        retained = retain_execution_diagnostics(
            state_file.parent / "execution-diagnostics.jsonl",
            report.get("execution_diagnostics", []), now=observed_at,
        )
        report = {**report, "execution_diagnostics": [
            item for item in retained
            if observed_at - datetime.fromisoformat(item["observed_at"].replace("Z", "+00:00"))
            <= timedelta(minutes=2)
        ][-128:]}
    except (OSError, ValueError):
        report = {**report, "diagnostic_retention": "FAILED"}
    incident_log = state_file.parent / INCIDENT_LOG_NAME
    try:
        previous = load_state(state_file)
        current, events, page = step(report, previous, now=observed_at)
        report = sample_status(report, current)
        current, stale_events = stale_data_rollover(report, current, now=observed_at)
        events.extend(stale_events)
        append_jsonl(incident_log, events)
        share_dir = state_file.parent / DIGEST_SHARE_DIR
        if events or not (share_dir / INCIDENT_LOG_NAME).exists():
            # The digest reports UNKNOWN; alerting must not depend on the mirror.
            with contextlib.suppress(OSError):
                mirror_incident_log(incident_log, share_dir)
        action = "NONE"
        decision = build_decision(report, current, page, now=observed_at)
        retry_at = _optional_timestamp(previous.delivery_retry_after)
        if decision is not None and retry_at is not None and observed_at < retry_at:
            decision, action = None, "DEFERRED"
        if decision is not None:
            try:
                config = read_email_config(env_file)
                deliver(config, decision)
            except (OSError, ValueError, smtplib.SMTPException) as error:
                deadline = current.delivery_retry_after
                if isinstance(error, (smtplib.SMTPAuthenticationError,
                                      smtplib.SMTPServerDisconnected)):
                    deadline = _utc_text(observed_at + DELIVERY_BACKOFF)
                save_state(state_file, replace(current, delivery_retry_after=deadline))
                append_jsonl(incident_log, [{
                    "event": "NOTIFICATION_FAILED", "recorded_at": _utc_text(observed_at),
                    "root_causes": list(decision.incident_keys),
                    **smtp_failure_diagnostic(error),
                }])
                raise
            action = "P1_EMAIL_SENT"
            current = replace(current, delivery_retry_after=None, conditions={
                key: replace(value, notified=True) if key in decision.incident_keys else value
                for key, value in current.conditions.items()
            })
            append_jsonl(event_file, [{
                "id": str(uuid.uuid4()), "action": action, "occurred_at": _utc_text(observed_at),
                "health_status": report.get("status"),
                "root_causes": list(decision.incident_keys),
            }])
        current, deadman = deadman_ping(
            current, url=read_env_value(env_file, DEADMAN_URL_KEY), now=observed_at, ping=ping,
        )
        save_state(state_file, current)
        output = {
            "deadman_ping": deadman,
            "health": journal_report(report),
            "incident_status": current.status,
            "open_incidents": sorted(
                key for key, value in current.conditions.items() if value.incident_id
            ),
            "notification_action": action,
            "delivery_retry_after": current.delivery_retry_after,
            "state_fingerprint": hashlib.sha256(
                json.dumps(asdict(current), sort_keys=True).encode()
            ).hexdigest(),
        }
        return output, 1 if current.status == "unhealthy" else 0
    except (OSError, ValueError, json.JSONDecodeError, smtplib.SMTPException) as error:
        output = {
            "health": journal_report(report),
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
