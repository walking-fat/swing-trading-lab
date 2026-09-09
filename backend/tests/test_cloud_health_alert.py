from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

from scripts.cloud_health_alert import (
    EMAIL_SUBJECT_PREFIX,
    AlertDecision,
    HealthAlertState,
    decide_alert,
    load_state,
    run,
)
from swing_trading_assistant.notifier import EMAIL_SUBJECT_PREFIX as NOTIFIER_PREFIX

NOW = datetime(2042, 1, 2, 3, tzinfo=UTC)


def _healthy() -> dict[str, object]:
    return {"status": "healthy", "checks": {"api_ready": True}, "failed": []}


def _unhealthy(*failed: str) -> dict[str, object]:
    return {
        "status": "unhealthy",
        "checks": {item: False for item in failed},
        "failed": list(failed),
    }


def _env(path: Path) -> None:
    path.write_text(
        "\n".join(
            (
                "NOTIFICATION_EMAIL_ENABLED=true",
                "SMTP_HOST=smtp.gmail.com",
                "SMTP_PORT=465",
                "SMTP_USERNAME=owner@example.com",
                "SMTP_PASSWORD=hidden-app-password",
                "NOTIFICATION_EMAIL_FROM=owner@example.com",
                "NOTIFICATION_EMAIL_TO=owner@example.com",
                "",
            )
        )
    )


def test_alert_decisions_cover_failure_change_repeat_and_recovery() -> None:
    none, initial = decide_alert(_healthy(), HealthAlertState(), now=NOW)
    assert none is None
    assert initial.status == "healthy"

    failure, failed = decide_alert(_unhealthy("api_ready"), initial, now=NOW)
    assert failure is not None
    assert failure.priority == "P1"
    assert failure.subject.startswith(f"{EMAIL_SUBJECT_PREFIX} ")
    assert "api_ready" in failure.body

    suppressed, unchanged = decide_alert(
        _unhealthy("api_ready"), failed, now=NOW + timedelta(minutes=30)
    )
    assert suppressed is None
    assert unchanged.last_failure_email_at == failed.last_failure_email_at

    changed, changed_state = decide_alert(
        _unhealthy("api_ready", "postgres_healthy"),
        unchanged,
        now=NOW + timedelta(minutes=31),
    )
    assert changed is not None
    assert changed.priority == "P1"

    repeated, repeated_state = decide_alert(
        _unhealthy("api_ready", "postgres_healthy"),
        changed_state,
        now=NOW + timedelta(minutes=92),
    )
    assert repeated is not None
    assert repeated.priority == "P1"

    recovery, healthy = decide_alert(
        _healthy(), repeated_state, now=NOW + timedelta(minutes=93)
    )
    assert recovery is not None
    assert recovery.priority == "P2"
    assert healthy.status == "healthy"


def test_host_and_application_email_prefix_contract_is_identical() -> None:
    assert EMAIL_SUBJECT_PREFIX == NOTIFIER_PREFIX == "[Swing Paper]"


def test_run_persists_sanitized_state_and_append_only_delivery_event(
    tmp_path: Path,
) -> None:
    env_file = tmp_path / ".env.notification"
    state_file = tmp_path / "state" / "health.json"
    event_file = tmp_path / "state" / "events.jsonl"
    _env(env_file)
    delivered: list[AlertDecision] = []

    def deliver(_: Mapping[str, str], decision: AlertDecision) -> None:
        delivered.append(decision)

    output, status = run(
        env_file=env_file,
        state_file=state_file,
        event_file=event_file,
        now=NOW,
        collect=lambda: _unhealthy("worker_heartbeat"),
        deliver=deliver,
    )
    assert status == 1
    assert output["notification_action"] == "P1_EMAIL_SENT"
    assert len(delivered) == 1
    assert load_state(state_file).failed == ("worker_heartbeat",)
    assert state_file.stat().st_mode & 0o777 == 0o600
    event = json.loads(event_file.read_text())
    assert event["action"] == "P1_EMAIL_SENT"
    assert event["failed"] == ["worker_heartbeat"]
    assert "hidden-app-password" not in event_file.read_text()

    second, second_status = run(
        env_file=env_file,
        state_file=state_file,
        event_file=event_file,
        now=NOW + timedelta(minutes=1),
        collect=lambda: _unhealthy("worker_heartbeat"),
        deliver=deliver,
    )
    assert second_status == 1
    assert second["notification_action"] == "NONE"
    assert len(delivered) == 1


def test_delivery_failure_does_not_advance_state(tmp_path: Path) -> None:
    env_file = tmp_path / ".env.notification"
    state_file = tmp_path / "state" / "health.json"
    event_file = tmp_path / "state" / "events.jsonl"
    _env(env_file)

    def fail(_: Mapping[str, str], __: AlertDecision) -> None:
        raise OSError("provider detail must remain bounded")

    output, status = run(
        env_file=env_file,
        state_file=state_file,
        event_file=event_file,
        now=NOW,
        collect=lambda: _unhealthy("postgres_running"),
        deliver=fail,
    )
    assert status == 1
    assert output["notification_action"] == "FAILED"
    assert output["reason"] == "health_alert_runtime:OSError"
    assert not state_file.exists()
    assert not event_file.exists()
