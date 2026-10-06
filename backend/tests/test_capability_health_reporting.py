from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from scripts import cloud_healthcheck as health
from scripts.cloud_health_alert import HealthAlertState, build_decision, step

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
    monkeypatch.setattr(health, "_benchmark_dividends_fresh", lambda: True)
    monkeypatch.setattr(health, "_container_environment", lambda name: {})
    monkeypatch.setattr(health, "_gates_match", lambda role, env: True)
    monkeypatch.setattr(health, "_latest_report", lambda name, **kwargs: {})
    monkeypatch.setattr(health, "_recent_reports", lambda name, **kwargs: (
        tuple(reports) if name == health.CONTAINERS["worker"]
        else ({"mode": "PLAN_ONLY", "status": "IDLE"},)
    ))
    original = health._runtime_report_healthy
    monkeypatch.setattr(
        health,
        "_runtime_report_healthy",
        lambda role, value: original(role, value) if role == "worker" else True,
    )
    return health.collect_health(now=now)



def _critical(result):
    return {c["key"]: c for c in result["conditions"] if c["severity"] == "critical"}


def test_protected_data_limited_is_a_warning_not_an_incident(monkeypatch):
    worker = worker_report()
    original = deepcopy(worker)
    report = collect(monkeypatch, [worker])
    assert report["status"] == "degraded"
    # T12: sustained exit-data loss counts whatever the cause; closed session => degraded.
    assert report["warnings"] == ["exit_data_unavailable_closed", "worker_execution"]
    assert not _critical(report)
    assert worker == original
    state, events, page = step(report, HealthAlertState(), now=NOW)
    for minute in range(1, 10):
        state, more, page = step(report, state, now=NOW + timedelta(minutes=minute))
        events.extend(more)
        assert page == ()
    assert [event["event"] for event in events] == ["INCIDENT_OPENED", "INCIDENT_OPENED"]
    assert {event["severity"] for event in events} == {"degraded"}


def test_stale_data_skip_is_removed_from_host_health(monkeypatch):
    worker = worker_report()
    worker.update(reason_codes=["PROTECTED_DATA_LIMITED", "SKIPPED_STALE_DATA"],
                  capability_assessment=None)
    worker["stale_data"] = {"schema_version": 1, "day": "2042-01-01", "entries_deferred": 1,
                            "exits_deferred": 2, "max_exit_deferral_seconds": 61.5,
                            "by_reason": {"QUOTE_STALE": 3, "PRIVATE": 9}}
    report = collect(monkeypatch, [worker, full_worker_report()])
    assert report["status"] == "healthy"
    assert report["stale_data"] is None  # Latest cycle carries no counters.
    report = collect(monkeypatch, [full_worker_report(), worker])
    assert report["status"] == "healthy"
    assert report["stale_data"]["by_reason"] == {"QUOTE_STALE": 3}


@pytest.mark.parametrize("session_open", [True, False])
def test_required_exit_is_critical_only_in_session_and_after_sustain(monkeypatch, session_open):
    worker = worker_report()
    worker.update(reason_codes=["EXIT_REQUIRED_BLOCKED"], capability_assessment=None)
    action = {
        "symbol": "JNJ",
        "required_action": "TIME_EXIT",
        "detected_at": NOW.isoformat(),
        "dispatch_status": "EXIT_REQUIRED_BLOCKED",
    }
    worker["required_exit_actions"] = [action, dict(action, required_action="PRIVATE ERROR")]
    at = datetime(2042, 1, 2, 15, tzinfo=UTC) if session_open else NOW  # Thu 10:00 NY
    result = collect(monkeypatch, [worker], now=at)
    assert result["worker_failure_reports"][0]["required_exit_actions"] == [action]
    if not session_open:
        assert result["status"] == "degraded"
        assert "required_exit_blocked_closed" in result["warnings"]
        return
    assert _critical(result)["required_exit_blocked"]["sustain_seconds"] == 900
    state, pages = HealthAlertState(), []
    for minute in range(0, 16):
        state, _events, page = step(result, state, now=at + timedelta(minutes=minute))
        pages.append(page)
    assert pages[:15] == [()] * 15
    assert pages[15] == ("required_exit_blocked",)
    decision = build_decision(result, state, pages[15], now=at + timedelta(minutes=15))
    assert decision is not None and decision.priority == "P1"
    assert "JNJ:TIME_EXIT" in decision.body
    assert "PRIVATE" not in decision.body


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
def test_malformed_or_contradictory_proof_is_rejected_but_not_paged(monkeypatch, case):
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
    # T2: an invalid reporting proof is a worker-execution warning, never a page;
    # only the typed root causes in cloud_healthcheck.classify are critical.
    result = collect(monkeypatch, [worker])
    assert result["status"] == "degraded"
    assert not [c for c in result["conditions"] if c["severity"] == "critical"]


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


