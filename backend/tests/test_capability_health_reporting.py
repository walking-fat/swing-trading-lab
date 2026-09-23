from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from scripts import cloud_healthcheck as health
from scripts.cloud_health_alert import HealthAlertState, decide_alert

NOW = datetime(2042, 1, 2, 3, tzinfo=UTC)


def worker_report():
    return {
        "mode": "PAPER",
        "status": "BLOCKED",
        "submission_attempted": False,
        "claimed_new_intent": False,
        "reason_codes": ["PROTECTED_DATA_LIMITED"],
        "recovered_exits": 2,
        "exit_states": ["INITIAL_PROTECTION", "RUNNER"],
        "exit_application_statuses": ["DATA_LIMITED", "APPLIED"],
        "required_exit_actions": [],
        "capability_assessment": {
            "schema_version": 1,
            "classification": "PROTECTED_DATA_LIMITED",
            "classification_as_of": NOW.isoformat(),
            "reporting_valid_until": (NOW + timedelta(seconds=112)).isoformat(),
            "exposure_symbols": ["JNJ", "MSFT"],
            "reconciliation_status": "CLEAR",
            "new_entry_authorized": False,
            "holdings": [
                {
                    "symbol": symbol,
                    "phase": phase,
                    "protection_verified_at": (NOW - timedelta(seconds=age)).isoformat(),
                    "protection_identity_hash": "a" * 64,
                    "last_full_observed_at": (NOW - timedelta(seconds=full_age)).isoformat(),
                    "missing_observation_since": (NOW - timedelta(seconds=full_age)).isoformat()
                    if limited
                    else None,
                    "unavailable_actions": ["TARGET_EVALUATION", "TRADE_THRESHOLD_HISTORY"]
                    if limited
                    else [],
                    "coverage": "VERIFIED_AT_OBSERVATION",
                }
                for symbol, phase, age, full_age, limited in [
                    ("JNJ", "INITIAL_PROTECTION", 8, 144, True),
                    ("MSFT", "RUNNER", 1, 1, False),
                ]
            ],
        },
    }


def collect(monkeypatch, reports, *, now=NOW):
    monkeypatch.setattr(health, "_container_running", lambda name: True)
    monkeypatch.setattr(health, "_run", lambda *args: "healthy")
    monkeypatch.setattr(health, "_api_ready", lambda: True)
    monkeypatch.setattr(health, "_recent_backup", lambda: True)
    monkeypatch.setattr(health, "_container_environment", lambda name: {})
    monkeypatch.setattr(health, "_gates_match", lambda role, env: True)
    monkeypatch.setattr(health, "_latest_report", lambda name, **kwargs: {})
    monkeypatch.setattr(health, "_recent_reports", lambda name, **kwargs: tuple(reports))
    original = health._runtime_report_healthy
    monkeypatch.setattr(
        health,
        "_runtime_report_healthy",
        lambda role, value: original(role, value) if role == "worker" else True,
    )
    return health.collect_health(now=now)


@pytest.mark.parametrize("failure", [None, "critical", "malformed", "expired", "future"])
def test_collection_delay_does_not_age_history_but_latest_must_be_current(monkeypatch, failure):
    old = worker_report()
    # Shift every original evidence timestamp together; preserve proof integrity.
    def shift(value, seconds):
        if isinstance(value, dict):
            return {key: shift(item, seconds) for key, item in value.items()}
        if isinstance(value, list):
            return [shift(item, seconds) for item in value]
        if isinstance(value, str) and value.startswith("2042-"):
            return (datetime.fromisoformat(value) + timedelta(seconds=seconds)).isoformat()
        return value

    old = shift(old, -119)
    latest = worker_report()
    if failure == "critical":
        old["reason_codes"] = ["EXIT_REQUIRED_BLOCKED"]
    elif failure == "malformed":
        old["capability_assessment"]["holdings"] = []
    elif failure == "expired":
        latest["capability_assessment"]["reporting_valid_until"] = (
            NOW + timedelta(seconds=3)
        ).isoformat()
    elif failure == "future":
        old = shift(worker_report(), 10)

    class CollectionClock(datetime):
        calls = 0

        @classmethod
        def now(cls, tz=None):
            cls.calls += 1
            return NOW + timedelta(seconds=0 if cls.calls == 1 else 5)

    monkeypatch.setattr(health, "datetime", CollectionClock)
    result = collect(monkeypatch, [old, latest], now=None)
    assert result["worker_execution_status"] == (
        "PROTECTED_DATA_LIMITED" if failure is None else "FAILED"
    )
    assert old["capability_assessment"]["classification_as_of"] == (
        NOW + timedelta(seconds=10 if failure == "future" else -119)
    ).isoformat()


def test_long_cycle_and_old_last_full_are_reporting_only(monkeypatch):
    worker = worker_report()
    original = deepcopy(worker)
    report = collect(monkeypatch, [worker])
    assert report["status"] == "degraded"
    assert report["worker_execution_status"] == "PROTECTED_DATA_LIMITED"
    assert health.validate_degraded_health_report(report, now=NOW)
    assert not health._runtime_report_healthy("worker", worker)
    assert health._worker_degradation(worker) is None
    assert worker == original
    decision, _ = decide_alert(report, HealthAlertState(), now=NOW)
    assert decision.priority == "P2"
    assert "New Paper entries remain blocked" in decision.body
    assert "144" not in decision.body  # Historical lastFULL is not protection age.
    assert "8.0s" in decision.body
    assert "TARGET_EVALUATION" in decision.body
    assert "Broker protection:" in decision.body
    assert "Price-action readiness:" in decision.body
    assert "Notification:" in decision.body
    assert "does not guarantee execution" in decision.body


def test_expiry_cannot_be_extended_from_cycle_completion():
    report = worker_report()
    report["capability_assessment"]["reporting_valid_until"] = (
        NOW + timedelta(seconds=120)
    ).isoformat()
    assert health._worker_capability(report, now=NOW) is None


def test_full_price_observation_can_follow_original_broker_observation():
    report = worker_report()
    holding = report["capability_assessment"]["holdings"][1]
    holding["last_full_observed_at"] = NOW.isoformat()
    assert health._worker_capability(report, now=NOW) is not None


@pytest.mark.parametrize(
    "case",
    [
        "schema_bool",
        "authority",
        "unknown",
        "future",
        "expired",
        "extended",
        "missing",
        "duplicate",
        "hash",
        "naive",
        "old_protection",
        "inverted",
        "action",
        "missing_since",
        "mandatory",
        "critical",
        "submission",
        "claim",
        "count",
        "phase",
        "status",
        "healthy_conflict",
    ],
)
def test_malformed_or_contradictory_proof_remains_critical(monkeypatch, case):
    worker = worker_report()
    proof = worker["capability_assessment"]
    holding = proof["holdings"][0]
    if case == "schema_bool":
        proof["schema_version"] = True
    elif case == "authority":
        proof["new_entry_authorized"] = True
    elif case == "unknown":
        proof["reconciliation_status"] = "UNKNOWN"
    elif case == "future":
        proof["classification_as_of"] = (NOW + timedelta(seconds=1)).isoformat()
    elif case == "expired":
        proof["reporting_valid_until"] = NOW.isoformat()
    elif case == "extended":
        proof["reporting_valid_until"] = (NOW + timedelta(seconds=121)).isoformat()
    elif case == "missing":
        proof["holdings"].pop()
    elif case == "duplicate":
        proof["holdings"][1]["symbol"] = "JNJ"
    elif case == "hash":
        holding["protection_identity_hash"] = "secret"
    elif case == "naive":
        holding["protection_verified_at"] = "2042-01-02T03:00:00"
    elif case == "old_protection":
        holding["protection_verified_at"] = (NOW - timedelta(seconds=121)).isoformat()
    elif case == "inverted":
        holding["last_full_observed_at"] = NOW.isoformat()
    elif case == "action":
        holding["unavailable_actions"] = ["EMERGENCY_EXIT"]
    elif case == "missing_since":
        holding["missing_observation_since"] = None
    elif case == "mandatory":
        worker["required_exit_actions"] = ["TIME_EXIT"]
    elif case == "critical":
        worker["reason_codes"].append("EXIT_REQUIRED_BLOCKED")
    elif case == "submission":
        worker["submission_attempted"] = True
    elif case == "claim":
        worker["claimed_new_intent"] = True
    elif case == "count":
        worker["recovered_exits"] = 1
    elif case == "phase":
        worker["exit_states"][0] = "RUNNER"
    elif case == "status":
        worker["exit_application_statuses"][0] = "APPLIED"
    elif case == "healthy_conflict":
        worker.update(
            reason_codes=["NO_PENDING_PLAN"], exit_application_statuses=["APPLIED", "APPLIED"]
        )
    assert health._worker_capability(worker, now=NOW) is None
    assert collect(monkeypatch, [worker])["status"] == "unhealthy"


def test_expiry_never_renews_on_poll_or_alert(monkeypatch):
    worker = worker_report()
    report = collect(monkeypatch, [worker])
    assert health.validate_degraded_health_report(report, now=NOW + timedelta(seconds=111))
    assert not health.validate_degraded_health_report(report, now=NOW + timedelta(seconds=120))
    with pytest.raises(ValueError):
        decide_alert(report, HealthAlertState(), now=NOW + timedelta(seconds=120))


def test_overlap_critical_wins_and_newer_failure_cannot_reuse_protection(monkeypatch):
    good = worker_report()
    failed = deepcopy(good)
    failed.update(reason_codes=["EXIT_REQUIRED_BLOCKED"], capability_assessment=None)
    for reports in ([failed, good], [good, failed]):
        result = collect(monkeypatch, reports)
        assert result["status"] == "unhealthy"
        assert result["capability_assessment"] is None


def full_worker_report():
    return {
        "mode": "PAPER",
        "status": "BLOCKED",
        "submission_attempted": False,
        "claimed_new_intent": False,
        "reason_codes": ["NO_PENDING_PLAN"],
        "recovered_exits": 2,
        "exit_states": ["INITIAL_PROTECTION", "RUNNER"],
        "exit_application_statuses": ["APPLIED", "APPLIED"],
        "required_exit_actions": [],
        "capability_assessment": None,
    }


def test_limited_to_full_uses_new_cycle_without_borrowing_old_protection(monkeypatch):
    limited = worker_report()
    proof = limited["capability_assessment"]
    proof["classification_as_of"] = (NOW - timedelta(seconds=1)).isoformat()
    proof["holdings"][1]["protection_verified_at"] = (NOW - timedelta(seconds=1)).isoformat()
    proof["reporting_valid_until"] = NOW.isoformat()  # Valid historically, expired now.
    result = collect(monkeypatch, [limited, full_worker_report()])
    assert result["status"] == "healthy"
    assert result["worker_execution_status"] == "FULL"
    assert result["capability_assessment"] is None
    assert result["worker_capability_history"] == [
        {
            "classification": "PROTECTED_DATA_LIMITED",
            "classification_as_of": proof["classification_as_of"],
        }
    ]
    previous = HealthAlertState(
        status="degraded", updated_at=(NOW - timedelta(seconds=30)).isoformat()
    )
    decision, state = decide_alert(result, previous, now=NOW)
    assert decision is None
    assert state.status == "degraded"
    assert state.recovery_started_at is not None
    for seconds in (60, 120, 180, 240):
        decision, state = decide_alert(result, state, now=NOW + timedelta(seconds=seconds))
        assert decision is None
    decision, state = decide_alert(result, state, now=NOW + timedelta(seconds=300))
    assert decision is not None
    assert state.status == "healthy"


def test_full_does_not_erase_critical_history_or_accept_conflicting_proof(monkeypatch):
    broken = worker_report()
    broken["reason_codes"] = ["EXIT_REQUIRED_BLOCKED"]
    assert collect(monkeypatch, [broken, full_worker_report()])["status"] == "unhealthy"
    full = full_worker_report()
    full["capability_assessment"] = worker_report()["capability_assessment"]
    assert collect(monkeypatch, [full])["status"] == "unhealthy"


def test_new_limitation_resets_full_recovery(monkeypatch):
    previous = HealthAlertState(
        status="degraded",
        updated_at=(NOW - timedelta(seconds=30)).isoformat(),
        recovery_started_at=(NOW - timedelta(seconds=240)).isoformat(),
    )
    decision, state = decide_alert(collect(monkeypatch, [worker_report()]), previous, now=NOW)
    assert decision is None
    assert state.recovery_started_at is None


def test_required_exit_detail_is_critical_bounded_and_sanitized(monkeypatch):
    worker = worker_report()
    worker.update(reason_codes=["EXIT_REQUIRED_BLOCKED"], capability_assessment=None)
    action = {
        "symbol": "JNJ",
        "required_action": "TIME_EXIT",
        "detected_at": NOW.isoformat(),
        "dispatch_status": "EXIT_REQUIRED_BLOCKED",
    }
    worker["required_exit_actions"] = [
        action,
        dict(action, required_action="PRIVATE PROVIDER ERROR"),
    ]
    result = collect(monkeypatch, [worker])
    assert result["status"] == "unhealthy"
    assert result["worker_failure_reports"][0]["required_exit_actions"] == [action]
    decision, _ = decide_alert(result, HealthAlertState(), now=NOW)
    assert decision.priority == "P1"
    assert "JNJ TIME_EXIT (EXIT_REQUIRED_BLOCKED)" in decision.body
    assert "PRIVATE" not in decision.body


@pytest.mark.parametrize("limited_last", [False, True])
@pytest.mark.parametrize("critical_history", [False, True])
def test_legacy_and_reporting_transitions_remain_noncritical_unless_real_failure(
    monkeypatch,
    limited_last,
    critical_history,
):
    from test_cloud_healthcheck import _accepted_degradation

    limited = worker_report()
    legacy = _accepted_degradation()
    reports = [legacy, limited] if limited_last else [limited, legacy]
    if critical_history:
        broken = dict(full_worker_report(), reason_codes=["EXIT_REQUIRED_BLOCKED"])
        reports.insert(0, broken)
    result = collect(monkeypatch, reports)
    if critical_history:
        assert result["status"] == "unhealthy"
        assert result["capability_assessment"] is None
        assert result["worker_degradation"] is None
        return
    assert result["status"] == "degraded"
    assert health.validate_degraded_health_report(result, now=NOW)
    if limited_last:
        assert result["worker_execution_status"] == "PROTECTED_DATA_LIMITED"
        assert result["worker_degradation"] is None
    else:
        assert result["worker_execution_status"] == "DEGRADED"
        assert result["worker_degradation"]["symbols"] == ["XOM"]
        assert result["capability_assessment"] is None


def test_current_full_is_not_mislabeled_when_noncritical_history_clears(monkeypatch):
    report = collect(monkeypatch, [full_worker_report()])
    previous = HealthAlertState(
        status="unhealthy", failed=("worker_execution_health",),
        critical_failed=("worker_execution_health",),
        updated_at=(NOW - timedelta(seconds=60)).isoformat(),
        noncritical_started_at=(NOW - timedelta(seconds=300)).isoformat(),
        recovery_started_at=(NOW - timedelta(seconds=120)).isoformat(),
    )
    decision, state = decide_alert(report, previous, now=NOW)
    assert decision.priority == "P2"
    assert "FULL readiness" in decision.body
    assert "recovery confirmation" in decision.body
    assert "ADR0027" not in decision.body
    assert "execution is still degraded" not in decision.body
    assert state.status == "degraded"
    assert datetime.fromisoformat(state.recovery_started_at.replace("Z", "+00:00")) == (
        NOW - timedelta(seconds=120)
    )
