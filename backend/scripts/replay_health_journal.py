"""Replay exported healthcheck journal output through the T2 classifier offline.

Usage (read-only export on the host, then locally):

    sudo journalctl -u swing-healthcheck.service --since "7 days ago" --all -o json \
        > backups/<dir>/healthcheck-journal-7d.journal.json
    python -m scripts.replay_health_journal backups/<dir>/healthcheck-journal-7d.journal.json \
        [--events host-health-alert-events.jsonl] [--since 2026-09-21T05:28:00Z]

``-o json`` carries the journal timestamp; ``-o cat`` output is also accepted and
is timed from diagnostics (or 60s spacing). journald splits lines longer than
LINE_MAX, so fragments are reassembled before parsing.

Pre-T2 reports are adapted conservatively: an old non-worker ``*_heartbeat``
failure (which also meant "latest cycle unhealthy") is treated as a missing
heartbeat, so the replay can only over-count, never hide, liveness incidents.
No email is sent and nothing on the host is modified.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from scripts.cloud_health_alert import HealthAlertState, step
from scripts.cloud_healthcheck import (
    ROLE_HEARTBEAT_WINDOWS,
    SEVERITY_CRITICAL,
    classify,
    health_status,
)

LEGACY_ROLES = ("planner", "advisor", "governor", "notifier")
# Pre-T2 heartbeat look-back per role (docker logs --since); T2 windows are longer.
LEGACY_HEARTBEAT_WINDOWS = {
    "worker": timedelta(minutes=2), "planner": timedelta(minutes=2),
    "advisor": timedelta(minutes=7), "notifier": timedelta(minutes=7),
    "governor": timedelta(minutes=17),
}


def _journal_messages(path: Path) -> Iterator[tuple[datetime | None, str]]:
    for raw in path.read_text(errors="replace").splitlines():
        if not raw.strip():
            continue
        timestamp: datetime | None = None
        message = raw
        if raw.startswith("{") and "__REALTIME_TIMESTAMP" in raw:
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                entry = None
            if isinstance(entry, dict) and "__REALTIME_TIMESTAMP" in entry:
                value = entry.get("MESSAGE")
                if isinstance(value, list):
                    value = bytes(value).decode("utf-8", "replace")
                if not isinstance(value, str):
                    continue
                message = value
                timestamp = datetime.fromtimestamp(
                    int(entry["__REALTIME_TIMESTAMP"]) / 1_000_000, UTC
                )
        yield timestamp, message


def journal_records(path: Path) -> Iterator[tuple[datetime | None, dict[str, Any]]]:
    """Yield (journal time, alert output) pairs, reassembling split long lines."""
    buffer: str | None = None
    buffered_at: datetime | None = None
    for timestamp, message in _journal_messages(path):
        if buffer is not None:
            buffer += message
            try:
                value = json.loads(buffer)
            except json.JSONDecodeError:
                if len(buffer) > 5_000_000:
                    buffer = None
                continue
            buffer = None
            if isinstance(value, dict):
                yield buffered_at, value
            continue
        if not message.startswith("{"):
            continue
        try:
            value = json.loads(message)
        except json.JSONDecodeError:
            buffer, buffered_at = message, timestamp
            continue
        if isinstance(value, dict):
            yield timestamp, value


def _infer_time(health: Mapping[str, Any], previous: datetime | None) -> datetime | None:
    stamps = []
    for item in health.get("execution_diagnostics", []) or []:
        if isinstance(item, Mapping) and isinstance(item.get("observed_at"), str):
            try:
                stamps.append(datetime.fromisoformat(item["observed_at"].replace("Z", "+00:00")))
            except ValueError:
                continue
    if stamps:
        return max(stamps)
    return previous + timedelta(minutes=1) if previous is not None else None


class LegacyLiveness:
    """Translate pre-T2 heartbeat samples to the longer T2 liveness windows.

    A pre-T2 ``<role>_heartbeat`` was true when a (healthy) report appeared in
    the old look-back. Under T2 a heartbeat is missing only when no report was
    seen for the role's full window, i.e. the old check stayed false for at
    least ``T2 window - old window``. For non-worker roles the old check also
    failed on unhealthy-but-alive cycles, so this stays conservative.
    """

    def __init__(self) -> None:
        self._last_true: dict[str, datetime] = {}
        self._first_false: dict[str, datetime] = {}

    def apply(self, checks: dict[str, Any], *, now: datetime) -> None:
        for role, old in LEGACY_HEARTBEAT_WINDOWS.items():
            key = f"{role}_heartbeat"
            if key not in checks:
                continue
            if checks[key] is True or checks.get(f"{role}_running") is False:
                self._last_true[role] = now
                self._first_false.pop(role, None)
                continue
            since = self._last_true.get(role) or self._first_false.setdefault(role, now)
            checks[key] = now - since < ROLE_HEARTBEAT_WINDOWS[role] - old


def adapt_report(
    health: Mapping[str, Any], *, now: datetime, liveness: LegacyLiveness | None = None,
) -> dict[str, Any]:
    """Return a report carrying T2 conditions; adapt pre-T2 journal shapes."""
    if isinstance(health.get("conditions"), list):
        return dict(health)
    checks = dict(health.get("checks") or {})
    if liveness is not None:
        liveness.apply(checks, now=now)
    adapted = {
        "checks": checks,
        "failed": list(health.get("failed") or []),
        "worker_failure_reports": list(health.get("worker_failure_reports") or []),
        "execution_diagnostics": list(health.get("execution_diagnostics") or []),
        "planner_coverage_status": health.get("planner_coverage_status"),
        "legacy": True,
    }
    if health.get("planner_coverage_status") == "UNAVAILABLE_NOMINATIONS":
        checks["planner_coverage"] = False
    conditions = classify(adapted, now=now)
    adapted["conditions"] = conditions
    adapted["status"] = health_status(conditions)
    return adapted


def replay(
    path: Path, *, since: datetime | None = None, events_path: Path | None = None,
) -> dict[str, Any]:
    state = HealthAlertState()
    liveness = LegacyLiveness()
    old_status: Counter[str] = Counter()
    old_actions: Counter[str] = Counter()
    new_status: Counter[str] = Counter()
    incidents: dict[str, dict[str, Any]] = {}
    stale_daily: list[dict[str, Any]] = []
    first: datetime | None = None
    last: datetime | None = None
    samples = 0
    for timestamp, output in journal_records(path):
        health = output.get("health")
        if not isinstance(health, Mapping):
            continue
        at = timestamp or _infer_time(health, last)
        if at is None or (since is not None and at < since):
            continue
        if last is not None and at <= last:
            at = last + timedelta(microseconds=1)
        samples += 1
        first = first or at
        last = at
        old_status[str(health.get("status"))] += 1
        old_actions[str(output.get("notification_action"))] += 1
        report = adapt_report(health, now=at, liveness=liveness)
        new_status[str(report["status"])] += 1
        state, events, _page = step(report, state, now=at)
        for event in events:
            if event["event"] == "INCIDENT_OPENED":
                incidents[event["incident_id"]] = {
                    "root_cause": event["root_cause"], "severity": event["severity"],
                    "started_at": event["started_at"], "opened_at": event["recorded_at"],
                    "ended_at": None, "detail": event["detail"],
                }
            elif event["event"] == "INCIDENT_RESOLVED":
                incidents[event["incident_id"]]["ended_at"] = event["ended_at"]
            elif event["event"] == "STALE_DATA_DAILY":
                stale_daily.append(event)
    critical = [item for item in incidents.values() if item["severity"] == SEVERITY_CRITICAL]
    degraded = Counter(
        item["root_cause"] for item in incidents.values() if item["severity"] != SEVERITY_CRITICAL
    )
    result: dict[str, Any] = {
        "samples": samples,
        "window": {"from": first.isoformat() if first else None,
                   "to": last.isoformat() if last else None},
        "old": {"health_status": dict(old_status), "notification_actions": dict(old_actions)},
        "new": {
            "health_status": dict(new_status),
            "p1_emails": len(critical),
            "p1_incidents": sorted(critical, key=lambda item: item["started_at"]),
            "degraded_incidents_by_root_cause": dict(degraded),
            "stale_data_daily": stale_daily,
        },
    }
    if events_path is not None and events_path.exists():
        sent: Counter[str] = Counter()
        for line in events_path.read_text().splitlines():
            try:
                event = json.loads(line)
                at = datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00"))
            except (ValueError, KeyError, TypeError):
                continue
            if (first is None or at >= first) and (last is None or at <= last):
                sent[str(event.get("action"))] += 1
        result["old"]["host_alert_events_in_window"] = dict(sent)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("journal", type=Path)
    parser.add_argument("--events", type=Path, default=None)
    parser.add_argument("--since", default=None)
    args = parser.parse_args(argv)
    since = datetime.fromisoformat(args.since.replace("Z", "+00:00")) if args.since else None
    print(json.dumps(replay(args.journal, since=since, events_path=args.events), indent=2,
                     sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
