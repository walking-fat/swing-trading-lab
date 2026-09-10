from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts.cloud_health_alert import (
    EMAIL_SUBJECT_PREFIX,
    AlertDecision,
    HealthAlertState,
    decide_alert,
    load_state,
    run,
    save_state,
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


def test_observation_timestamp_is_taken_after_collection(monkeypatch, tmp_path):
    from scripts import cloud_health_alert

    current = [NOW]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current[0]

    def collect():
        current[0] = NOW + timedelta(minutes=3)
        return _healthy()

    monkeypatch.setattr(cloud_health_alert, "datetime", Clock)
    state_file = tmp_path / "state.json"
    output, status = run(
        state_file=state_file, event_file=tmp_path / "events.jsonl", collect=collect,
    )
    assert status == 0
    assert output["notification_action"] == "NONE"
    assert load_state(state_file).updated_at == "2042-01-02T03:03:00Z"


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

    healthy = repeated_state
    for minute in range(93, 98):
        recovery, healthy = decide_alert(_healthy(), healthy, now=NOW + timedelta(minutes=minute))
        assert recovery is None
        assert healthy.status == "unhealthy"
    recovery, healthy = decide_alert(_healthy(), healthy, now=NOW + timedelta(minutes=98))
    assert recovery is not None
    assert recovery.priority == "P2"
    assert healthy.status == "healthy"
    assert "five minutes" in recovery.body
    again, _ = decide_alert(_healthy(), healthy, now=NOW + timedelta(minutes=99))
    assert again is None


def test_brief_good_cycle_does_not_announce_recovery_or_realert_same_incident() -> None:
    _, failure = decide_alert(_unhealthy("worker_execution_health"), HealthAlertState(), now=NOW)
    decision, pending = decide_alert(_healthy(), failure, now=NOW + timedelta(minutes=1))
    assert decision is None and pending.status == "unhealthy"
    assert pending.failed == failure.failed
    assert pending.last_failure_email_at == failure.last_failure_email_at
    decision, failed_again = decide_alert(
        _unhealthy("worker_execution_health"), pending, now=NOW + timedelta(minutes=2)
    )
    assert decision is None
    assert failed_again.recovery_started_at is None
    changed, _ = decide_alert(
        _unhealthy("worker_running", "worker_heartbeat", "worker_execution_health"),
        failed_again, now=NOW + timedelta(minutes=3),
    )
    assert changed is not None and changed.priority == "P1"
    repeat, _ = decide_alert(
        _unhealthy("worker_execution_health"), failed_again, now=NOW + timedelta(hours=1)
    )
    assert repeat is not None and repeat.priority == "P1"


@pytest.mark.parametrize("seconds", (0, -1, 121, 600))
def test_duplicate_backward_or_missing_check_restarts_recovery_window(seconds: int) -> None:
    _, failure = decide_alert(_unhealthy("worker_execution_health"), HealthAlertState(), now=NOW)
    _, pending = decide_alert(_healthy(), failure, now=NOW + timedelta(minutes=1))
    moment = NOW + timedelta(minutes=1, seconds=seconds)
    decision, reset = decide_alert(_healthy(), pending, now=moment)
    assert decision is None
    assert reset.recovery_started_at == moment.isoformat().replace("+00:00", "Z")
    assert reset.status == "unhealthy"


def test_recovery_boundary_and_restart_preserve_pending_incident(tmp_path: Path) -> None:
    _, state = decide_alert(_unhealthy("worker_execution_health"), HealthAlertState(), now=NOW)
    for minute in range(1, 6):
        decision, state = decide_alert(_healthy(), state, now=NOW + timedelta(minutes=minute))
        assert decision is None
        path = tmp_path / "state.json"
        save_state(path, state)
        state = load_state(path)
    decision, state = decide_alert(
        _healthy(), state, now=NOW + timedelta(minutes=6, microseconds=-1)
    )
    assert decision is None
    decision, state = decide_alert(_healthy(), state, now=NOW + timedelta(minutes=6))
    assert decision is not None and decision.priority == "P2"
    assert state.recovery_started_at is None


def test_legacy_state_loads_and_invalid_recovery_state_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    legacy = {
        "status": "unhealthy", "failed": ["worker_heartbeat"],
        "last_failure_email_at": NOW.isoformat(), "updated_at": NOW.isoformat(),
    }
    path.write_text(json.dumps(legacy))
    assert load_state(path).recovery_started_at is None
    for update in (
        {"recovery_started_at": (NOW + timedelta(seconds=1)).isoformat()},
        {"recovery_started_at": NOW.isoformat(), "status": "healthy"},
        {"recovery_started_at": NOW.isoformat(), "updated_at": None},
        {"recovery_started_at": "not-a-time"},
    ):
        path.write_text(json.dumps({**legacy, **update}))
        with pytest.raises(ValueError):
            load_state(path)


def test_failure_email_distinguishes_running_worker_from_execution_degradation() -> None:
    report = _unhealthy("worker_execution_health")
    report["checks"] = {
        "worker_running": True, "worker_heartbeat": True, "worker_execution_health": False,
    }
    decision, _ = decide_alert(report, HealthAlertState(), now=NOW)
    assert decision is not None and decision.priority == "P1"
    assert "execution/data degraded" in decision.subject
    assert "Worker process: running" in decision.body
    assert "Worker heartbeat: current" in decision.body
    assert "degraded or blocked" in decision.body
    assert "new Paper entries remain blocked" in decision.body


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


def test_run_replays_flapping_incident_without_false_restored_email(tmp_path: Path) -> None:
    env = tmp_path / ".env.notification"
    _env(env)
    delivered = []
    kwargs = {
        "env_file": env, "state_file": tmp_path / "state.json",
        "event_file": tmp_path / "events.jsonl",
        "deliver": lambda config, decision: delivered.append(decision),
    }
    for minute, healthy in ((0, False), (1, True), (2, False), (3, True), (4, True),
                            (5, True), (6, True), (7, True)):
        output, status = run(
            **kwargs, now=NOW + timedelta(minutes=minute),
            collect=_healthy if healthy else lambda: _unhealthy("worker_execution_health"),
        )
        assert status == 1
        assert output["incident_status"] == "unhealthy"
        assert output["recovery_pending"] is healthy
    assert len(delivered) == 1 and delivered[0].priority == "P1"
    output, status = run(**kwargs, now=NOW + timedelta(minutes=8), collect=_healthy)
    assert status == 0 and not output["recovery_pending"]
    assert [item.priority for item in delivered] == ["P1", "P2"]
    assert len((tmp_path / "events.jsonl").read_text().splitlines()) == 2
    _, status = run(
        **kwargs, now=NOW + timedelta(minutes=9),
        collect=lambda: _unhealthy("worker_execution_health"),
    )
    assert status == 1 and [item.priority for item in delivered] == ["P1", "P2", "P1"]


def test_changed_failure_resets_recovery_even_when_email_delivery_fails(tmp_path: Path) -> None:
    env = tmp_path / ".env.notification"
    state_file = tmp_path / "state.json"
    _env(env)
    kwargs = {
        "env_file": env, "state_file": state_file, "event_file": tmp_path / "events.jsonl",
        "deliver": lambda config, decision: None,
    }
    run(**kwargs, now=NOW, collect=lambda: _unhealthy("worker_execution_health"))
    for minute in range(1, 6):
        run(**kwargs, now=NOW + timedelta(minutes=minute), collect=_healthy)
    before = load_state(state_file)
    assert before.recovery_started_at is not None

    def fail(config, decision):
        raise OSError("SMTP unavailable")

    output, status = run(
        **{**kwargs, "deliver": fail}, now=NOW + timedelta(minutes=5, seconds=30),
        collect=lambda: _unhealthy("worker_running"),
    )
    assert status == 1 and output["notification_action"] == "FAILED"
    reset = load_state(state_file)
    assert reset.recovery_started_at is None
    assert reset.failed == before.failed
    assert reset.last_failure_email_at == before.last_failure_email_at
    retry, _ = decide_alert(_unhealthy("worker_running"), reset, now=NOW + timedelta(minutes=6))
    assert retry is not None and retry.priority == "P1"
    output, status = run(**kwargs, now=NOW + timedelta(minutes=6), collect=_healthy)
    assert status == 1 and output["notification_action"] == "NONE"
    assert output["recovery_pending"]
    for minute in range(7, 11):
        output, status = run(**kwargs, now=NOW + timedelta(minutes=minute), collect=_healthy)
        assert status == 1 and output["notification_action"] == "NONE"
    output, status = run(**kwargs, now=NOW + timedelta(minutes=11), collect=_healthy)
    assert status == 0 and output["notification_action"] == "P2_EMAIL_SENT"
