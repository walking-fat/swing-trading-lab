"""Offline replay of healthcheck journal output through the T2 classifier."""

import json
from datetime import UTC, datetime, timedelta

from scripts.replay_health_journal import replay

NOW = datetime(2042, 1, 2, 3, tzinfo=UTC)


def _legacy(*, worker_heartbeat=True, notifier_heartbeat=True, reasons=("NO_PENDING_PLAN",)):
    checks = {f"{role}_{kind}": True for role in (
        "worker", "planner", "advisor", "governor", "notifier",
    ) for kind in ("running", "heartbeat", "gates")}
    checks.update(postgres_running=True, api_running=True, postgres_healthy=True,
                  api_ready=True, backup_fresh=True, worker_execution_health=True,
                  worker_heartbeat=worker_heartbeat, notifier_heartbeat=notifier_heartbeat)
    failures = []
    if list(reasons) != ["NO_PENDING_PLAN"]:
        checks["worker_execution_health"] = False
        failures = [{"status": "BLOCKED", "reason_codes": list(reasons),
                     "exit_application_statuses": ["APPLIED"], "exit_report_shape_valid": True}]
    failed = sorted(key for key, value in checks.items() if not value)
    return {"status": "unhealthy" if failed else "healthy", "checks": checks, "failed": failed,
            "worker_failure_reports": failures, "execution_diagnostics": []}


def _write(path, samples):
    lines = []
    for index, (health, action) in enumerate(samples):
        message = json.dumps({"health": health, "notification_action": action})
        at = int((NOW + timedelta(minutes=index)).timestamp() * 1_000_000)
        # journald splits long lines; emulate a split record.
        for part in (message[:50], message[50:]):
            lines.append(json.dumps({"__REALTIME_TIMESTAMP": str(at), "MESSAGE": part}))
        lines.append(json.dumps({"__REALTIME_TIMESTAMP": str(at), "MESSAGE": "Finished ..."}))
    path.write_text("\n".join(lines) + "\n")


def test_replay_counts_old_emails_and_only_pages_real_liveness(tmp_path):
    samples = [(_legacy(reasons=("EXIT_FACTS_UNAVAILABLE",)), "P1_EMAIL_SENT")] * 30
    samples += [(_legacy(), "P2_EMAIL_SENT")] * 6
    # Old 2-minute worker heartbeat flaps for 4 minutes: alive under the 10-min window.
    samples += [(_legacy(worker_heartbeat=False), "NONE")] * 4 + [(_legacy(), "NONE")] * 2
    # Notifier missing for 20 minutes: a genuine liveness incident.
    samples += [(_legacy(notifier_heartbeat=False), "NONE")] * 20 + [(_legacy(), "NONE")] * 6
    path = tmp_path / "journal.json"
    _write(path, samples)
    result = replay(path)
    assert result["samples"] == len(samples)
    assert result["old"]["notification_actions"]["P1_EMAIL_SENT"] == 30
    assert result["new"]["p1_emails"] == 1
    incident = result["new"]["p1_incidents"][0]
    assert incident["root_cause"] == "liveness:notifier"
    assert incident["ended_at"] is not None
    assert result["new"]["degraded_incidents_by_root_cause"] == {"worker_execution": 1}
