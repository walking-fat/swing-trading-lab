from __future__ import annotations

import json
import smtplib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_cloud_healthcheck import _diagnostic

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


def test_diagnostic_retention_survives_replacement_deduplicates_and_bounds(tmp_path):
    from scripts.cloud_health_alert import retain_execution_diagnostics

    path = tmp_path / "host" / "execution-diagnostics.jsonl"
    old = _diagnostic(observed_at=(NOW - timedelta(days=31)).isoformat())
    future = _diagnostic(observed_at=(NOW + timedelta(days=1)).isoformat())
    current = _diagnostic(error="SECRET")
    later = _diagnostic(observed_at=(NOW + timedelta(seconds=1)).isoformat())
    saved = retain_execution_diagnostics(path, [old, current, current, future], now=NOW)
    assert saved == [_diagnostic()]
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert "SECRET" not in path.read_text()
    assert retain_execution_diagnostics(path, [], now=NOW + timedelta(seconds=1)) == saved
    cap = path.stat().st_size + 1
    retained = retain_execution_diagnostics(
        path, [later], now=NOW + timedelta(seconds=1), maximum_bytes=cap,
    )
    assert retained == [_diagnostic(observed_at="2042-01-02T03:00:01Z")]
    assert path.stat().st_size <= cap
    assert retain_execution_diagnostics(path, [], now=NOW + timedelta(days=32)) == []
    assert path.read_text() == ""


def test_retention_reads_only_bounded_tail_and_discards_corrupt_records(tmp_path):
    from scripts.cloud_health_alert import retain_execution_diagnostics

    path = tmp_path / "execution-diagnostics.jsonl"
    line = json.dumps(_diagnostic()) + "\n"
    path.write_text("SECRET" * 1000 + "\n{broken\n" + line)
    cap = len(line.encode()) + 20
    assert retain_execution_diagnostics(path, [], now=NOW, maximum_bytes=cap) == [_diagnostic()]
    assert path.stat().st_size <= cap
    assert "SECRET" not in path.read_text()


def test_diagnostic_email_uses_only_recent_sanitized_failure_evidence():
    report = _unhealthy("worker_execution_health")
    report["execution_diagnostics"] = [
        _diagnostic(observed_at=(NOW - timedelta(minutes=3)).isoformat(), symbol="OLD"),
        _diagnostic(reason="UNTRUSTED_SECRET"), _diagnostic(error="SECRET", quote_age_ms=9000),
        _diagnostic(reason="CYCLE_COMPLETE"),
    ]
    decision, state = decide_alert(report, HealthAlertState(), now=NOW)
    assert "XOM market_validation/QUOTE_STALE (123.5 ms)" in decision.body
    assert "OLD" not in decision.body and "SECRET" not in decision.body
    assert "CYCLE_COMPLETE" not in decision.body
    # Cause changes never create a new alert cadence or imply heartbeat success.
    report["execution_diagnostics"] = [_diagnostic(reason="TRADE_STALE")]
    assert decide_alert(report, state, now=NOW + timedelta(seconds=30))[0] is None


def test_phase_completions_do_not_hide_failure_or_disappear_from_retention(tmp_path):
    from scripts.cloud_health_alert import retain_execution_diagnostics

    records = [_diagnostic(reason="QUOTE_STALE")]
    records.extend(
        _diagnostic(reason="PHASE_COMPLETE", stage=stage, symbol="PORTFOLIO", provider="local")
        for stage in ("cycle_entry_recovery", "cycle_research_observation", "cycle_entry_claim")
    )
    report = _unhealthy("worker_execution_health")
    report["execution_diagnostics"] = records
    decision, _ = decide_alert(report, HealthAlertState(), now=NOW)
    assert decision is not None
    assert "XOM market_validation/QUOTE_STALE" in decision.body
    assert "PHASE_COMPLETE" not in decision.body
    retained = retain_execution_diagnostics(tmp_path / "diagnostics.jsonl", records, now=NOW)
    assert sorted(retained, key=lambda item: item["stage"]) == sorted(
        records, key=lambda item: item["stage"],
    )


def test_success_only_diagnostics_do_not_invent_failure_cause():
    report = _unhealthy("worker_execution_health")
    report["execution_diagnostics"] = [
        _diagnostic(reason=reason)
        for reason in (
            "PHASE_COMPLETE", "COLLECTION_COMPLETE", "CYCLE_COMPLETE", "DEGRADATION_ACCEPTED",
        )
    ]
    decision, _ = decide_alert(report, HealthAlertState(), now=NOW)
    assert decision is not None
    assert "Recent diagnostic observations" not in decision.body
    assert "PHASE_COMPLETE" not in decision.body
    assert "worker_execution_health" in decision.body


def test_monitor_retains_diagnostics_even_when_email_delivery_fails(tmp_path):
    env = tmp_path / ".env.notification"
    _env(env)
    report = _unhealthy("worker_execution_health")
    report["execution_diagnostics"] = [_diagnostic(headers="SECRET")]

    def fail(*args):
        raise OSError("SECRET")

    output, status = run(
        env_file=env, state_file=tmp_path / "state.json", event_file=tmp_path / "events.jsonl",
        now=NOW, collect=lambda: report, deliver=fail,
    )
    assert status == 1 and output["notification_action"] == "FAILED"
    assert json.loads((tmp_path / "execution-diagnostics.jsonl").read_text()) == _diagnostic()
    assert load_state(tmp_path / "state.json").notification_pending


def test_retention_failure_cannot_suppress_existing_health_alert(monkeypatch, tmp_path):
    from scripts import cloud_health_alert

    def fail(*args, **kwargs):
        raise OSError("SECRET")

    monkeypatch.setattr(cloud_health_alert, "retain_execution_diagnostics", fail)
    env = tmp_path / ".env.notification"
    _env(env)
    delivered = []
    output, status = run(
        env_file=env, state_file=tmp_path / "state.json", event_file=tmp_path / "events.jsonl",
        now=NOW, collect=lambda: _unhealthy("worker_execution_health"),
        deliver=lambda config, decision: delivered.append(decision),
    )
    assert status == 1 and len(delivered) == 1
    assert output["health"]["failed"] == ["worker_execution_health"]
    assert output["health"]["diagnostic_retention"] == "FAILED"
    assert "SECRET" not in str(output)


def _healthy() -> dict[str, object]:
    return {"status": "healthy", "checks": {"api_ready": True}, "failed": []}


def _unhealthy(*failed: str) -> dict[str, object]:
    return {
        "status": "unhealthy",
        "checks": {item: False for item in failed},
        "failed": list(failed),
    }


def _degraded() -> dict[str, object]:
    return {
        "status": "degraded",
        "checks": {"worker_running": True, "worker_heartbeat": True,
                   "worker_execution_health": False, "api_ready": True},
        "failed": ["worker_execution_health"],
        "warnings": ["worker_execution_health"],
        "worker_execution_status": "DEGRADED",
        "worker_degradation": {
            "symbols": ["XOM"], "observed_at": NOW.isoformat().replace("+00:00", "Z"),
            "basis": "ADR0027_AS_OF_CYCLE",
        },
    }


def _planner_degraded():
    return {
        "status": "degraded", "failed": ["planner_coverage"], "warnings": ["planner_coverage"],
        "checks": {"planner_running": True, "planner_heartbeat": True, "planner_coverage": False,
                   "worker_running": True, "worker_heartbeat": True,
                   "worker_execution_health": True},
        "worker_execution_status": "FULL", "worker_degradation": None,
        "planner_coverage_status": "UNAVAILABLE_NOMINATIONS",
    }


def test_planner_usable_completion_warns_without_claiming_full_coverage():
    decision, state = decide_alert(_planner_degraded(), HealthAlertState(), now=NOW)
    assert decision.priority == "P2" and state.status == "degraded"
    assert "research coverage degraded" in decision.subject
    assert "not admitted" in decision.body and "fully observed discovery" in decision.body
    assert "execution is DEGRADED" not in decision.body
    assert decide_alert(_planner_degraded(), state, now=NOW + timedelta(minutes=1))[0] is None


def test_planner_backoff_never_recovers_and_degraded_completion_downgrades_after_window(tmp_path):
    _, state = decide_alert(_unhealthy("planner_heartbeat"), HealthAlertState(), now=NOW)
    path = tmp_path / "health.json"
    for minute in range(1, 5):
        decision, state = decide_alert(
            _unhealthy("planner_heartbeat"), state, now=NOW + timedelta(minutes=minute),
        )
        assert decision is None and state.status == "unhealthy"
        assert state.recovery_started_at is None and state.noncritical_started_at is None
        save_state(path, state)
        state = load_state(path)
    for minute in range(5, 10):
        decision, state = decide_alert(
            _planner_degraded(), state, now=NOW + timedelta(minutes=minute),
        )
        assert decision is None and state.status == "unhealthy"
    decision, state = decide_alert(_planner_degraded(), state, now=NOW + timedelta(minutes=10))
    assert state.status == "degraded" and decision.priority == "P2"
    assert "planner resumed" in decision.subject and "restored" not in decision.subject
    assert "planner_heartbeat" in decision.body


def test_planner_warning_cannot_override_unrelated_critical_failure():
    report = _planner_degraded()
    report["checks"]["api_ready"] = False
    report.update(status="unhealthy", failed=["api_ready", "planner_coverage"], warnings=[])
    decision, state = decide_alert(report, HealthAlertState(), now=NOW)
    assert decision.priority == "P1" and state.status == "unhealthy"


def test_simultaneous_planner_and_execution_warning_keeps_both_limitations():
    report = _planner_degraded()
    report["checks"]["worker_execution_health"] = False
    report.update(
        worker_execution_status="DEGRADED", worker_degradation=_degraded()["worker_degradation"],
        failed=["planner_coverage", "worker_execution_health"],
        warnings=["planner_coverage", "worker_execution_health"],
    )
    decision, state = decide_alert(report, HealthAlertState(), now=NOW)
    assert decision.priority == "P2" and state.status == "degraded"
    assert "nomination coverage is incomplete" in decision.body
    assert "full execution readiness is not established" in decision.body
    report["worker_degradation"] = None
    with pytest.raises(ValueError):
        decide_alert(report, HealthAlertState(), now=NOW)


def test_validated_degradation_is_transition_warning_never_full_readiness():
    warning, state = decide_alert(_degraded(), HealthAlertState(), now=NOW)
    assert warning is not None and warning.priority == "P2"
    assert "restored" not in warning.subject
    assert "not fully current" in warning.body
    assert "XOM" in warning.body and "2042-01-02T03:00:00Z" in warning.body
    assert "not standing order permission" in warning.body
    assert state.status == "degraded"
    for minutes in (1, 2, 60, 120):
        decision, state = decide_alert(_degraded(), state, now=NOW + timedelta(minutes=minutes))
        assert decision is None and state.status == "degraded"
        assert state.recovery_started_at is None
    changed_symbols = _degraded()
    changed_symbols["worker_degradation"] = {
        "symbols": ["MSFT", "WFC"], "observed_at": NOW.isoformat(), "basis": "ADR0027_AS_OF_CYCLE",
    }
    assert decide_alert(changed_symbols, state, now=NOW + timedelta(minutes=121))[0] is None


@pytest.mark.parametrize("change", [
    {"worker_execution_status": "FULL"}, {"worker_execution_status": None},
    {"warnings": []}, {"worker_degradation": None},
    {"failed": ["worker_execution_health", "api_ready"]},
    {"checks": {"worker_running": True, "worker_heartbeat": True,
                "worker_execution_health": False, "api_ready": False}},
    {"checks": {"worker_running": 1, "worker_heartbeat": True,
                "worker_execution_health": False}},
    {"worker_degradation": {"symbols": ["SECRET\nINJECTED"],
                            "observed_at": NOW.isoformat(), "basis": "ADR0027_AS_OF_CYCLE"}},
    {"worker_degradation": {"symbols": ["XOM"], "observed_at": "invalid",
                            "basis": "ADR0027_AS_OF_CYCLE"}},
    {"status": "unknown"}, {"status": []},
])
def test_incomplete_or_contradictory_degraded_report_never_warns(change):
    with pytest.raises(ValueError):
        decide_alert({**_degraded(), **change}, HealthAlertState(), now=NOW)


def test_critical_status_wins_over_simultaneous_degradation():
    report = {**_degraded(), "status": "unhealthy", "failed": ["worker_execution_health"]}
    decision, state = decide_alert(report, HealthAlertState(status="degraded"), now=NOW)
    assert decision.priority == "P1" and state.status == "unhealthy"
    assert state.noncritical_started_at is None and state.recovery_started_at is None


def test_critical_downgrade_has_separate_gap_aware_noncritical_clock_and_history(tmp_path):
    _, state = decide_alert(_unhealthy("api_ready"), HealthAlertState(), now=NOW)
    path = tmp_path / "state.json"
    for minute in range(1, 6):
        report = _degraded() if minute % 2 else _healthy()
        decision, state = decide_alert(report, state, now=NOW + timedelta(minutes=minute))
        assert decision is None and state.status == "unhealthy"
        assert state.critical_failed == ("api_ready",)
        save_state(path, state)
        state = load_state(path)
    # Current FULL evidence cannot hide recently degraded history. Noncritical
    # history is long enough to downgrade, but not to announce full recovery.
    decision, state = decide_alert(_healthy(), state, now=NOW + timedelta(minutes=6))
    assert state.status == "degraded" and decision.priority == "P2"
    assert "critical condition cleared" in decision.subject and "restored" not in decision.subject
    assert state.critical_failed == ("api_ready",)
    assert state.last_failure_email_at == NOW.isoformat().replace("+00:00", "Z")
    assert state.recovery_started_at == (
        NOW + timedelta(minutes=6)
    ).isoformat().replace("+00:00", "Z")
    assert state.noncritical_started_at is None
    for minute in range(7, 11):
        decision, state = decide_alert(_healthy(), state, now=NOW + timedelta(minutes=minute))
        assert decision is None and state.status == "degraded"
    decision, state = decide_alert(_healthy(), state, now=NOW + timedelta(minutes=11))
    assert state.status == "healthy" and "restored" in decision.subject
    assert "api_ready" in decision.body


@pytest.mark.parametrize("seconds", [0, -1, 121, 600])
def test_noncritical_window_resets_on_duplicate_backward_and_gap(seconds):
    _, state = decide_alert(_unhealthy("api_ready"), HealthAlertState(), now=NOW)
    _, state = decide_alert(_degraded(), state, now=NOW + timedelta(minutes=1))
    moment = NOW + timedelta(minutes=1, seconds=seconds)
    decision, state = decide_alert(_degraded(), state, now=moment)
    assert decision is None and state.status == "unhealthy"
    assert state.noncritical_started_at == moment.isoformat().replace("+00:00", "Z")
    assert state.recovery_started_at is None


def test_degraded_interrupts_full_recovery_without_resetting_noncritical_evidence():
    _, state = decide_alert(_unhealthy("api_ready"), HealthAlertState(), now=NOW)
    for minute in range(1, 6):
        _, state = decide_alert(_healthy(), state, now=NOW + timedelta(minutes=minute))
    decision, state = decide_alert(_degraded(), state, now=NOW + timedelta(minutes=6))
    assert state.status == "degraded" and "still degraded" in decision.subject
    assert state.recovery_started_at is None
    for minute in range(7, 12):
        decision, state = decide_alert(_healthy(), state, now=NOW + timedelta(minutes=minute))
        assert decision is None and state.status == "degraded"
    decision, state = decide_alert(_healthy(), state, now=NOW + timedelta(minutes=12))
    assert state.status == "healthy" and "restored" in decision.subject


def test_warning_run_exits_zero_keeps_strict_check_false_and_deduplicates(tmp_path):
    env = tmp_path / ".env.notification"
    _env(env)
    delivered = []
    kwargs = dict(env_file=env, state_file=tmp_path / "state.json",
                  event_file=tmp_path / "events.jsonl", collect=_degraded,
                  deliver=lambda config, decision: delivered.append(decision))
    for minute in (0, 1, 60):
        output, code = run(**kwargs, now=NOW + timedelta(minutes=minute))
        assert code == 0 and output["incident_status"] == "degraded"
        assert output["health"]["checks"]["worker_execution_health"] is False
    assert len(delivered) == 1 and delivered[0].priority == "P2"
    event = json.loads((tmp_path / "events.jsonl").read_text())
    assert event["health_status"] == "degraded"
    assert event["worker_degradation"]["symbols"] == ["XOM"]


def test_critical_incident_exit_code_stays_failed_during_pending_downgrade(tmp_path):
    env = tmp_path / ".env.notification"
    _env(env)
    kwargs = dict(env_file=env, state_file=tmp_path / "state.json",
                  event_file=tmp_path / "events.jsonl", deliver=lambda config, decision: None)
    run(**kwargs, collect=lambda: _unhealthy("api_ready"), now=NOW)
    for minute in range(1, 6):
        output, code = run(**kwargs, collect=_degraded, now=NOW + timedelta(minutes=minute))
        assert code == 1 and output["downgrade_pending"]
        assert output["incident_status"] == "unhealthy"
    output, code = run(**kwargs, collect=_degraded, now=NOW + timedelta(minutes=6))
    assert code == 0 and output["incident_status"] == "degraded"
    assert output["notification_action"] == "P2_EMAIL_SENT"


@pytest.mark.parametrize("malformed", [{"status": "unknown", "checks": {}, "failed": []},
                                      {**_healthy(), "checks": {"worker_running": 1}}, None])
def test_malformed_cycle_breaks_recovery_and_is_p1(tmp_path, malformed):
    env = tmp_path / ".env.notification"
    _env(env)
    kwargs = dict(env_file=env, state_file=tmp_path / "state.json",
                  event_file=tmp_path / "events.jsonl", deliver=lambda config, decision: None)
    run(**kwargs, collect=lambda: _unhealthy("api_ready"), now=NOW)
    for minute in range(1, 6):
        run(**kwargs, collect=_healthy, now=NOW + timedelta(minutes=minute))
    output, code = run(**kwargs, collect=lambda: malformed, now=NOW + timedelta(minutes=6))
    assert code == 1 and output["notification_action"] == "P1_EMAIL_SENT"
    state = load_state(tmp_path / "state.json")
    assert state.recovery_started_at is None and state.noncritical_started_at is None


@pytest.mark.parametrize("update", [
    {"noncritical_started_at": NOW.isoformat(), "status": "degraded"},
    {"noncritical_started_at": (NOW + timedelta(seconds=1)).isoformat()},
    {"noncritical_started_at": "invalid"}, {"notification_pending": 1},
    {"critical_failed": ["invalid\ninjected"]}, {"status": []},
])
def test_new_state_invalid_fields_fail_closed(tmp_path, update):
    path = tmp_path / "state.json"
    state = {"status": "unhealthy", "failed": ["api_ready"], "updated_at": NOW.isoformat()}
    path.write_text(json.dumps({**state, **update}))
    with pytest.raises(ValueError):
        load_state(path)


def test_smtp_failed_warning_retries_and_cannot_bypass_full_recovery(tmp_path):
    env = tmp_path / ".env.notification"
    _env(env)
    kwargs = dict(env_file=env, state_file=tmp_path / "state.json",
                  event_file=tmp_path / "events.jsonl")

    def fail(*args):
        raise OSError("SMTP unavailable")

    output, code = run(**kwargs, collect=_degraded, now=NOW, deliver=fail)
    assert code == 1 and output["notification_action"] == "FAILED"
    stored = load_state(tmp_path / "state.json")
    assert stored.status == "degraded" and stored.notification_pending
    _, pending = decide_alert(_healthy(), stored, now=NOW + timedelta(minutes=1))
    assert pending.status == "degraded" and pending.recovery_started_at is not None
    retry, _ = decide_alert(_degraded(), stored, now=NOW + timedelta(minutes=1))
    assert retry.priority == "P2"
    output, code = run(**kwargs, collect=_degraded, now=NOW + timedelta(minutes=1),
                       deliver=lambda config, decision: None)
    assert code == 0 and output["notification_action"] == "P2_EMAIL_SENT"
    assert not load_state(tmp_path / "state.json").notification_pending


@pytest.mark.parametrize("last_report", [_healthy, _degraded])
def test_smtp_failed_recovery_or_downgrade_preserves_critical_state_and_retries(
    tmp_path, last_report,
):
    env = tmp_path / ".env.notification"
    _env(env)
    kwargs = dict(env_file=env, state_file=tmp_path / "state.json",
                  event_file=tmp_path / "events.jsonl")
    run(**kwargs, collect=lambda: _unhealthy("api_ready"), now=NOW,
        deliver=lambda config, decision: None)
    for minute in range(1, 6):
        run(**kwargs, collect=last_report, now=NOW + timedelta(minutes=minute))

    def fail(*args):
        raise OSError("SMTP unavailable")

    output, code = run(**kwargs, collect=last_report, now=NOW + timedelta(minutes=6), deliver=fail)
    assert code == 1 and output["notification_action"] == "FAILED"
    stored = load_state(tmp_path / "state.json")
    assert stored.status == "unhealthy" and stored.failed == ("api_ready",)
    assert stored.noncritical_started_at == (
        NOW + timedelta(minutes=1)
    ).isoformat().replace("+00:00", "Z")
    delivered = []
    output, code = run(**kwargs, collect=last_report, now=NOW + timedelta(minutes=7),
                       deliver=lambda config, decision: delivered.append(decision))
    assert code == 0 and output["notification_action"] == "P2_EMAIL_SENT"
    assert ("restored" in delivered[0].subject) is (last_report is _healthy)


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


@pytest.mark.parametrize("failure", [
    smtplib.SMTPAuthenticationError(535, b"5.7.8 SECRET owner@example.com"),
    smtplib.SMTPServerDisconnected("SECRET"),
])
@pytest.mark.parametrize("recover", [False, True])
def test_smtp_cooldown_samples_health_and_retries_latest_context(tmp_path, failure, recover):
    env_file = tmp_path / ".env.notification"
    _env(env_file)
    state_file, event_file = tmp_path / "state.json", tmp_path / "events.jsonl"
    attempts = []

    def deliver(config, decision):
        attempts.append(decision)
        if len(attempts) == 1:
            raise failure

    for minute in range(16):
        report = (_healthy() if recover and minute >= 2 else
                  _unhealthy("api_ready" if minute == 0 else "worker_running"))
        output, _ = run(
            env_file=env_file, state_file=state_file, event_file=event_file,
            now=NOW + timedelta(minutes=minute),
            collect=lambda report=report: report, deliver=deliver,
        )
        state = load_state(state_file)
        expected_at = (NOW + timedelta(minutes=minute)).isoformat().replace("+00:00", "Z")
        assert state.updated_at == expected_at
        if minute < 15:
            assert len(attempts) == 1
            assert state.status == "unhealthy"
            assert state.last_failure_email_at is None
            assert state.delivery_retry_after == (NOW + timedelta(minutes=15)).isoformat().replace(
                "+00:00", "Z",
            )
            assert not event_file.exists()
        if minute == 0:
            assert output["notification_action"] == "FAILED"
            assert "SECRET" not in json.dumps(output)
            diagnostic = output["delivery_diagnostic"]
            assert diagnostic["exception_class"] == type(failure).__name__
            if isinstance(failure, smtplib.SMTPAuthenticationError):
                assert diagnostic["reply_code"] == 535 and diagnostic["enhanced_status"] == "5.7.8"
        elif minute < 15 and (not recover or minute >= 7):
            assert output["notification_action"] == "DEFERRED"
    assert len(attempts) == 2
    assert load_state(state_file).delivery_retry_after is None
    assert output["notification_action"].endswith("EMAIL_SENT")
    if recover:
        assert load_state(state_file).status == "healthy"
    else:
        assert "worker_running" in attempts[-1].body
        assert load_state(state_file).last_failure_email_at == "2042-01-02T03:15:00Z"


@pytest.mark.parametrize("deadline", [42, "invalid", "2042-01-02T03:01:00",
                                         "2042-01-02T03:16:00Z", "2042-01-02T04:10:00+01:00"])
def test_invalid_delivery_deadline_is_rejected(tmp_path, deadline):
    path = tmp_path / "state.json"
    save_state(path, HealthAlertState(status="unhealthy", failed=("api_ready",),
                                    updated_at=NOW.isoformat()))
    data = json.loads(path.read_text())
    data["delivery_retry_after"] = deadline
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        load_state(path)


def test_smtp_diagnostics_are_identical_bounded_and_do_not_guess_reply_codes():
    from scripts.cloud_health_alert import smtp_failure_diagnostic as host_diagnostic
    from swing_trading_assistant.notifier import smtp_failure_diagnostic as notifier_diagnostic

    for reply, expected in [(b"5.7.8 secret", "5.7.8"), (b"SECRET 5.7.8", None),
                            (b"5.7.8SECRET", None), (b"5.7777.1 secret", None)]:
        error = smtplib.SMTPAuthenticationError(535, reply)
        result = host_diagnostic(error)
        assert result == notifier_diagnostic(error)
        assert result.get("enhanced_status") == expected
        assert set(result) <= {"exception_class", "reply_code", "enhanced_status"}
    disconnected = host_diagnostic(smtplib.SMTPServerDisconnected("535 SECRET"))
    assert disconnected == {"exception_class": "SMTPServerDisconnected"}
    for code in (True, "535", 999, -1):
        assert "reply_code" not in host_diagnostic(smtplib.SMTPResponseException(code, b"SECRET"))


def test_repeated_auth_failure_renews_only_delivery_cooldown(tmp_path):
    env_file = tmp_path / ".env.notification"
    _env(env_file)
    attempts = []

    def fail(config, decision):
        attempts.append(decision)
        raise smtplib.SMTPAuthenticationError(454, b"4.7.0 temporary SECRET")

    for minute in (0, 14, 15, 16, 29, 30):
        output, _ = run(
            env_file=env_file, state_file=tmp_path / "state.json",
            event_file=tmp_path / "events.jsonl", now=NOW + timedelta(minutes=minute),
            collect=lambda: _unhealthy("api_ready"), deliver=fail,
        )
        state = load_state(tmp_path / "state.json")
        assert state.last_failure_email_at is None and state.notification_pending
        assert not (tmp_path / "events.jsonl").exists()
    assert len(attempts) == 3
    assert state.delivery_retry_after == "2042-01-02T03:45:00Z"
    assert output["delivery_diagnostic"]["reply_code"] == 454


def test_delivery_failure_preserves_incident_without_acknowledging_email(tmp_path: Path) -> None:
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
    stored = load_state(state_file)
    assert stored.status == "unhealthy" and stored.notification_pending
    assert stored.last_failure_email_at is None
    retry, _ = decide_alert(_unhealthy("postgres_running"), stored, now=NOW)
    assert retry is not None and retry.priority == "P1"
    _, pending = decide_alert(_healthy(), stored, now=NOW + timedelta(minutes=1))
    assert pending.status == "unhealthy" and pending.recovery_started_at is not None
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
    assert reset.failed == ("worker_running",)
    assert reset.notification_pending
    assert reset.noncritical_started_at is None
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
