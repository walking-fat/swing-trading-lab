import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from scripts import cloud_health_alert, cloud_healthcheck
from scripts.cloud_healthcheck import (
    _gates_match,
    _runtime_report_healthy,
    _worker_heartbeat_current,
)


def _diagnostic(**updates):
    return {
        "event_type": "execution_diagnostic", "schema_version": 1,
        "observed_at": "2042-01-02T03:00:00Z",
        "cycle_id": "c6d8aaf4-43f0-45c5-a2ef-eec3ae034a22", "revision": "abcdef1",
        "symbol": "XOM", "stage": "market_validation", "reason": "QUOTE_STALE",
        "elapsed_ms": 123.5, **updates,
    }


def _accepted_degradation():
    return {
        "mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
        "reason_codes": ["NO_PENDING_PLAN", "PROTECTED_EXIT_TRADE_STALE"],
        "recovered_exits": 2, "exit_states": ["INITIAL_PROTECTION", "RUNNER"],
        "exit_application_statuses": ["DEGRADED", "APPLIED"],
        "degraded_exit_symbols": ["XOM"],
        "protected_exit_assessment": {
            "schema_version": 1, "status": "ACCEPTED", "symbols": ["XOM"],
            "observed_at": "2042-01-02T03:00:00Z", "valid_until": "2042-01-02T03:00:03Z",
        },
    }


def _planner_report(*, coverage=True, task="COMPLETE", status="PLAN_ONLY_COMPLETE", reasons=None):
    return {
        "mode": "PLAN_ONLY", "status": status, "submission_attempted": False,
        "reason_codes": ([] if coverage else ["PLAN_ONLY_NOMINATION_COVERAGE_UNAVAILABLE"])
        if reasons is None else reasons,
        "planner_task_status": task, "planner_nomination_coverage_complete": coverage,
    }


_IDLE_ROLE = {"mode": "PLAN_ONLY", "status": "IDLE"}


_IN_SESSION = datetime(2042, 1, 3, 15, tzinfo=UTC)  # Friday 10:00 New York
_CLOSED = datetime(2042, 1, 2, 3, tzinfo=UTC)


def _route(worker_reports, **role_reports):
    """Fake per-container report history: worker cycles vs other role reports."""
    def recent(name, **kwargs):
        for role, reports in role_reports.items():
            if name == cloud_healthcheck.CONTAINERS[role]:
                return tuple(reports)
        if name == cloud_healthcheck.CONTAINERS["worker"]:
            return tuple(worker_reports)
        return (_IDLE_ROLE,)
    return recent


def test_planner_failed_backoff_is_not_healthy_or_coverage_warning():
    failed = _planner_report(
        task="FAILED", status="FAILED_CLOSED", reasons=["PLAN_ONLY_UNRESOLVED_FAILURE"],
    )
    assert not _runtime_report_healthy("planner", failed)
    assert not cloud_healthcheck._planner_coverage_degraded(failed)
    assert not _runtime_report_healthy("planner", {
        "mode": "PLAN_ONLY", "status": "IDLE", "submission_attempted": False,
        "reason_codes": ["PLAN_ONLY_RETRY_DEFERRED"],
    })


@pytest.mark.parametrize("changes", [
    {"planner_task_status": "FAILED"}, {"status": "FAILED_CLOSED"},
    {"planner_task_status": "PROGRESS"}, {"submission_attempted": True},
    {"reason_codes": ["WORKER_CYCLE_FAILED"]}, {"planner_nomination_coverage_complete": 0},
])
def test_planner_coverage_warning_requires_explicit_usable_completion(changes):
    report = {**_planner_report(coverage=False), **changes}
    assert not cloud_healthcheck._planner_coverage_degraded(report)
    assert not _runtime_report_healthy("planner", report)


def test_planner_degraded_completion_is_distinct_from_full_and_failure(monkeypatch):
    monkeypatch.setattr(cloud_healthcheck, "_container_running", lambda name: True)
    monkeypatch.setattr(cloud_healthcheck, "_run", lambda *args: "healthy")
    monkeypatch.setattr(cloud_healthcheck, "_api_ready", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_recent_backup", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_benchmark_dividends_fresh", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_container_environment", lambda name: {})
    monkeypatch.setattr(cloud_healthcheck, "_gates_match", lambda role, env: True)
    full_worker = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
                   "reason_codes": ["NO_PENDING_PLAN"]}
    monkeypatch.setattr(cloud_healthcheck, "_recent_reports", _route(
        [full_worker], planner=[_planner_report(coverage=False)],
    ))
    monkeypatch.setattr(cloud_healthcheck, "_runtime_report_healthy", lambda role, value: (
        _runtime_report_healthy(role, value) if role in {"worker", "planner"} else True
    ))
    report = cloud_healthcheck.collect_health(now=_CLOSED)
    assert report["status"] == "degraded"
    assert report["failed"] == ["planner_coverage"]
    assert report["warnings"] == ["planner_coverage"]
    assert report["checks"]["planner_heartbeat"] is True
    monkeypatch.setattr(cloud_healthcheck, "_api_ready", lambda: False)
    critical = cloud_healthcheck.collect_health(now=_CLOSED)
    assert critical["status"] == "unhealthy"
    # Readiness must stay down for its 10-minute sustain window before paging.
    assert [(c["key"], c["sustain_seconds"]) for c in critical["conditions"]
            if c["severity"] == "critical"] == [("api_unready", 600)]


@pytest.mark.parametrize("code, check", [
    ("PLAN_ONLY_CHAMPION_INPUT_CONFLICT_AFTER_PUBLICATION", "planner_champion_conflict"),
    ("PLAN_ONLY_POST_PUBLICATION_STEP_FAILED", "planner_post_publication"),
    ("SHADOW_PLANNING_FAILED_CLOSED", "planner_shadow_planning"),  # PS-075
    ("PLAN_ONLY_RELEASE_BINDING_REFUSED", "planner_release_binding"),  # W-47 Part B
])
def test_ps_073_post_publication_degradation_is_a_warning_not_a_failed_cycle(
    monkeypatch, code, check,
):
    for status, reasons in (
        ("PLAN_ONLY_COMPLETE", [code]),
        ("IDLE", ["SIGNAL_SESSION_ALREADY_PROCESSED", code]),
    ):
        report = _planner_report(status=status, reasons=reasons)
        assert _runtime_report_healthy("planner", report)
        assert cloud_healthcheck._planner_degraded_checks(report) == [check]
    # The code never excuses a failed task or an unknown extra reason.
    failed = _planner_report(task="FAILED", status="FAILED_CLOSED",
                             reasons=["PLAN_ONLY_UNRESOLVED_FAILURE", code])
    assert not _runtime_report_healthy("planner", failed)
    assert cloud_healthcheck._planner_degraded_checks(failed) == []
    assert not _runtime_report_healthy("planner", _planner_report(reasons=[code, "OTHER"]))
    assert cloud_healthcheck._planner_coverage_degraded(_planner_report(
        coverage=False, reasons=["PLAN_ONLY_NOMINATION_COVERAGE_UNAVAILABLE", code],
    ))

    monkeypatch.setattr(cloud_healthcheck, "_container_running", lambda name: True)
    monkeypatch.setattr(cloud_healthcheck, "_run", lambda *args: "healthy")
    monkeypatch.setattr(cloud_healthcheck, "_api_ready", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_recent_backup", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_benchmark_dividends_fresh", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_container_environment", lambda name: {})
    monkeypatch.setattr(cloud_healthcheck, "_gates_match", lambda role, env: True)
    full_worker = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
                   "reason_codes": ["NO_PENDING_PLAN"]}
    monkeypatch.setattr(cloud_healthcheck, "_recent_reports", _route(
        [full_worker], planner=[_planner_report(reasons=[code])],
    ))
    monkeypatch.setattr(cloud_healthcheck, "_runtime_report_healthy", lambda role, value: (
        _runtime_report_healthy(role, value) if role in {"worker", "planner"} else True
    ))
    health = cloud_healthcheck.collect_health(now=_IN_SESSION)
    assert health["status"] == "degraded"
    assert health["warnings"] == [check] and health["failed"] == [check]
    assert health["checks"]["planner_cycle_healthy"] is True
    assert health["checks"]["planner_heartbeat"] is True
    assert all(item["severity"] == "degraded" for item in health["conditions"])


def test_ps_075_first_shadow_planning_failure_with_retry_pending_is_not_a_warning():
    for status, reasons in (
        ("PLAN_ONLY_COMPLETE", ["SHADOW_PLANNING_RETRY_PENDING"]),
        ("IDLE", ["SIGNAL_SESSION_ALREADY_PROCESSED", "SHADOW_PLANNING_RETRY_PENDING"]),
    ):
        report = _planner_report(status=status, reasons=reasons)
        assert _runtime_report_healthy("planner", report)
        assert cloud_healthcheck._planner_degraded_checks(report) == []


def test_ps_074_governor_shadow_failure_is_degraded_and_heartbeat_stays_alive(monkeypatch):
    governor = {
        "status": "FAILED_CLOSED",
        "trial": {"status": "IDLE", "trial_created": False},
        "activation": {"status": "IDLE"},
        "shadow": {"status": "FAILED_CLOSED", "nominated": False, "expired_plans": 0,
                   "assessed": False, "nomination_skipped_reason": None,
                   "failure_reason": "SHADOW_GOVERNANCE_EXCEPTION"},
    }
    monkeypatch.setattr(cloud_healthcheck, "_container_running", lambda name: True)
    monkeypatch.setattr(cloud_healthcheck, "_run", lambda *args: "healthy")
    monkeypatch.setattr(cloud_healthcheck, "_api_ready", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_recent_backup", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_benchmark_dividends_fresh", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_container_environment", lambda name: {})
    monkeypatch.setattr(cloud_healthcheck, "_gates_match", lambda role, env: True)
    full_worker = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
                   "reason_codes": ["NO_PENDING_PLAN"]}
    monkeypatch.setattr(cloud_healthcheck, "_recent_reports", _route(
        [full_worker], planner=[_planner_report()], governor=[governor],
    ))
    monkeypatch.setattr(cloud_healthcheck, "_runtime_report_healthy", lambda role, value: (
        _runtime_report_healthy(role, value)
        if role in {"worker", "planner", "governor"} else True
    ))
    health = cloud_healthcheck.collect_health(now=_IN_SESSION)
    assert health["status"] == "degraded"
    assert health["warnings"] == ["governor_shadow"]
    assert health["checks"]["governor_heartbeat"] is True
    assert health["checks"]["governor_cycle_healthy"] is True
    assert [(c["key"], c["severity"], c["detail"]) for c in health["conditions"]] == [
        ("governor_shadow", "degraded", "SHADOW_GOVERNANCE_EXCEPTION"),
    ]
    # Trial or activation failure is still a failed governor cycle.
    broken = {**governor, "activation": {"status": "FAILED_CLOSED"}}
    monkeypatch.setattr(cloud_healthcheck, "_recent_reports", _route(
        [full_worker], planner=[_planner_report()], governor=[broken],
    ))
    assert "cycle:governor" in cloud_healthcheck.collect_health(now=_IN_SESSION)["warnings"]


def _frozen_planner(**updates):
    return {**_planner_report(task="FROZEN", status="IDLE",
                              reasons=["PAPER_STRATEGY_FROZEN"]), **updates}


def test_frozen_strategy_planner_idle_is_healthy_but_real_failures_are_not():
    assert _runtime_report_healthy("planner", _frozen_planner())
    assert cloud_healthcheck._heartbeat("planner", _frozen_planner())
    for broken in (
        _frozen_planner(status="FAILED_CLOSED"),
        _frozen_planner(mode="DISABLED"),
        _frozen_planner(reason_codes=["PAPER_STRATEGY_FROZEN", "OTHER"]),
        _frozen_planner(reason_codes=[]),
        _frozen_planner(planner_nomination_coverage_complete=False),
        _frozen_planner(submission_attempted=True),
        _planner_report(task="FROZEN", status="FAILED_CLOSED",
                        reasons=["PLAN_ONLY_UNRESOLVED_FAILURE"]),
    ):
        assert not _runtime_report_healthy("planner", broken)
    # Production 2026-11-20: the uncaught freeze produced this report.
    incident = {"mode": "DISABLED", "status": "FAILED_CLOSED",
                "submission_attempted": False, "reason_codes": ["WORKER_CYCLE_FAILED"]}
    assert not cloud_healthcheck._heartbeat("planner", incident)
    assert not _runtime_report_healthy("planner", incident)


def test_frozen_strategy_keeps_planner_liveness_green_and_is_informational(monkeypatch):
    monkeypatch.setattr(cloud_healthcheck, "_container_running", lambda name: True)
    monkeypatch.setattr(cloud_healthcheck, "_run", lambda *args: "healthy")
    monkeypatch.setattr(cloud_healthcheck, "_api_ready", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_recent_backup", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_benchmark_dividends_fresh", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_container_environment", lambda name: {})
    monkeypatch.setattr(cloud_healthcheck, "_gates_match", lambda role, env: True)
    monkeypatch.setattr(cloud_healthcheck, "_runtime_report_healthy", lambda role, value: (
        _runtime_report_healthy(role, value) if role in {"worker", "planner"} else True
    ))
    full_worker = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
                   "reason_codes": ["NO_PENDING_PLAN"]}
    monkeypatch.setattr(cloud_healthcheck, "_recent_reports", _route(
        [full_worker], planner=[_frozen_planner()],
    ))
    report = cloud_healthcheck.collect_health(now=_IN_SESSION)
    assert report["status"] == "healthy"
    assert report["failed"] == []
    assert report["checks"]["planner_heartbeat"] is True
    assert report["checks"]["planner_cycle_healthy"] is True
    assert report["planner_strategy_frozen"] is True
    assert not [c for c in report["conditions"] if c["key"].endswith("planner")]

    incident = {"mode": "DISABLED", "status": "FAILED_CLOSED",
                "submission_attempted": False, "reason_codes": ["WORKER_CYCLE_FAILED"]}
    monkeypatch.setattr(cloud_healthcheck, "_recent_reports", _route(
        [full_worker], planner=[incident],
    ))
    failed = cloud_healthcheck.collect_health(now=_IN_SESSION)
    assert failed["status"] == "unhealthy"
    assert failed["planner_strategy_frozen"] is False
    assert "liveness:planner" in [
        c["key"] for c in failed["conditions"] if c["severity"] == "critical"]


def test_planner_completed_idle_and_progress_are_not_unresolved_failure():
    assert _runtime_report_healthy("planner", _planner_report())
    assert _runtime_report_healthy("planner", _planner_report(
        status="IDLE", reasons=["SIGNAL_SESSION_ALREADY_PROCESSED"],
    ))
    assert _runtime_report_healthy("planner", _planner_report(
        task="PROGRESS", status="IDLE", reasons=["PLAN_ONLY_RETRY_DEFERRED"],
    ))
    assert cloud_healthcheck._planner_coverage_degraded(_planner_report(
        coverage=False, status="IDLE", reasons=[
            "SIGNAL_SESSION_ALREADY_PROCESSED", "PLAN_ONLY_NOMINATION_COVERAGE_UNAVAILABLE",
        ],
    ))


def test_accepted_protection_is_not_full_readiness():
    assert not _runtime_report_healthy("worker", _accepted_degradation())


def _collect_worker_reports(monkeypatch, reports, *, failed_gate=False):
    monkeypatch.setattr(cloud_healthcheck, "_container_running", lambda name: True)
    monkeypatch.setattr(cloud_healthcheck, "_run", lambda *args: "healthy")
    monkeypatch.setattr(cloud_healthcheck, "_api_ready", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_recent_backup", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_benchmark_dividends_fresh", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_container_environment", lambda name: {})
    monkeypatch.setattr(cloud_healthcheck, "_gates_match", lambda role, env: (
        not failed_gate or role != "worker"
    ))
    monkeypatch.setattr(cloud_healthcheck, "_recent_reports", _route(reports))
    original = _runtime_report_healthy
    monkeypatch.setattr(cloud_healthcheck, "_runtime_report_healthy", lambda role, value: (
        original(role, value) if role == "worker" else True
    ))
    return cloud_healthcheck.collect_health(now=datetime(2042, 1, 2, 3, tzinfo=UTC))


def test_mixed_full_degraded_overlap_never_fully_healthy(monkeypatch):
    full = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
            "reason_codes": ["NO_PENDING_PLAN"]}
    report = _collect_worker_reports(monkeypatch, [full, _accepted_degradation(), full])
    assert report["status"] == "degraded"
    assert report["checks"]["worker_execution_health"] is False
    assert report["warnings"] == ["worker_execution"]


@pytest.mark.parametrize("failure", ["cycle", "gate", "unknown"])
def test_worker_failures_and_gate_drift_are_warnings_not_pages(monkeypatch, failure):
    """T2-B: only typed safety/liveness root causes are critical."""
    reports = [_accepted_degradation()]
    if failure == "cycle":
        reports.insert(0, {"mode": "PAPER", "status": "FAILED_CLOSED",
                           "submission_attempted": False, "reason_codes": ["UNKNOWN"]})
    elif failure == "unknown":
        reports.insert(0, {"malformed": True})
    report = _collect_worker_reports(monkeypatch, reports, failed_gate=failure == "gate")
    assert report["status"] == "degraded"
    assert "worker_execution" in report["warnings"]
    assert ("gates:worker" in report["warnings"]) is (failure == "gate")


@pytest.mark.parametrize("reason,key", [
    ("RECONCILIATION_NOT_CLEAR", "reconciliation_mismatch"),
    ("UNPROTECTED_POSITION", "unprotected_position"),
    ("INITIAL_PROTECTION_PENDING", "unprotected_position"),
])
def test_safety_root_causes_are_critical(monkeypatch, reason, key):
    cycle = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
             "reason_codes": [reason]}
    report = _collect_worker_reports(monkeypatch, [cycle])
    # PS-105: a reconciliation-only cycle is a degraded sample until its
    # incident opens (cloud_health_alert.sample_status); still critical to page.
    assert report["status"] == ("degraded" if key == "reconciliation_mismatch" else "unhealthy")
    assert key in {c["key"] for c in report["conditions"] if c["severity"] == "critical"}


def test_provider_auth_failure_diagnostic_is_critical():
    report = {"checks": {}, "failed": [], "execution_diagnostics": [
        _diagnostic(reason="HTTP_ERROR", http_status=401, provider="alpaca_paper"),
        _diagnostic(reason="HTTP_ERROR", http_status=503, provider="alpaca_market_data"),
    ]}
    keys = {c["key"]: c["severity"] for c in cloud_healthcheck.classify(
        report, now=datetime(2042, 1, 2, 3, tzinfo=UTC))}
    assert keys == {"auth_failure:alpaca_paper": "critical"}


def test_notifier_smtp_auth_failure_is_critical_but_other_delivery_failure_is_not():
    failed = {"status": "FAILED_CLOSED", "reason_codes": ["SMTP_DELIVERY_FAILED"],
              "enqueued": 0, "delivery_diagnostic": {"exception_class": "SMTPAuthenticationError"}}
    assert cloud_healthcheck._notifier_auth_failed(failed)
    assert not cloud_healthcheck._notifier_auth_failed(
        {**failed, "delivery_diagnostic": {"exception_class": "TimeoutError"}})


def test_heartbeat_windows_cover_poll_plus_worst_cycle_and_are_at_least_ten_minutes():
    windows = cloud_healthcheck.ROLE_HEARTBEAT_WINDOWS
    assert min(windows.values()).total_seconds() >= 600
    assert windows["governor"].total_seconds() > 900 + 600  # 900s poll + cycle + margin
    assert windows["advisor"].total_seconds() > 300 + 300
    assert cloud_healthcheck.API_READY_TIMEOUT_SECONDS == 10


def test_regular_session_clock_uses_new_york_hours_and_holidays():
    session = cloud_healthcheck.regular_session_clock_open
    assert session(datetime(2026, 9, 29, 13, 30, tzinfo=UTC))       # Tue 09:30 NY
    assert not session(datetime(2026, 9, 29, 13, 29, tzinfo=UTC))
    assert not session(datetime(2026, 9, 29, 20, 0, tzinfo=UTC))     # 16:00 NY
    assert not session(datetime(2026, 9, 26, 15, 0, tzinfo=UTC))     # Saturday
    assert not session(datetime(2026, 11, 26, 15, 0, tzinfo=UTC))    # Thanksgiving


def test_warning_exit_code_is_success_and_unhealthy_is_failure(monkeypatch, capsys):
    report = _collect_worker_reports(monkeypatch, [_accepted_degradation()])
    monkeypatch.setattr(cloud_healthcheck, "collect_health", lambda: report)
    assert cloud_healthcheck.main() == 0
    assert '"worker_execution_health": false' in capsys.readouterr().out
    report["status"] = "unhealthy"
    assert cloud_healthcheck.main() == 1


@pytest.mark.parametrize("updates", [
    {"degraded_exit_symbols": False}, {"degraded_exit_symbols": ""},
    {"degraded_exit_symbols": {}}, {"exit_states": []}, {"recovered_exits": True},
    {"exit_application_statuses": ["BLOCKED"]},
    {"exit_states": ["QUARANTINED"], "exit_application_statuses": ["APPLIED"],
     "recovered_exits": 1},
])
def test_optional_full_report_fields_cannot_hide_malformed_exit_state(updates):
    full = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
            "reason_codes": ["NO_PENDING_PLAN"]}
    assert not _runtime_report_healthy("worker", {**full, **updates})


@pytest.mark.parametrize("observed,deadline", [
    ("2042-01-02T03:00:01Z", "2042-01-02T03:00:04Z"),
    ("2042-01-02T02:57:59Z", "2042-01-02T02:58:03Z"),
])
def test_future_or_replayed_old_proof_cannot_make_host_warning(monkeypatch, observed, deadline):
    cycle = _accepted_degradation()
    cycle["protected_exit_assessment"].update(observed_at=observed, valid_until=deadline)
    report = _collect_worker_reports(monkeypatch, [cycle])
    assert report["status"] == "degraded"
    # T12: sustained exit-data loss is surfaced whatever the cause (closed session: degraded).
    assert report["warnings"] == ["exit_data_unavailable_closed", "worker_execution"]


def test_diagnostic_wire_tokens_match_application():
    from swing_trading_assistant import execution_diagnostics

    assert cloud_healthcheck.DIAGNOSTIC_STAGES == execution_diagnostics.STAGES
    assert cloud_healthcheck.DIAGNOSTIC_REASONS == execution_diagnostics.REASONS
    assert cloud_healthcheck.DIAGNOSTIC_NUMBERS == execution_diagnostics.METRICS


def test_real_worker_diagnostic_emitter_reaches_host_parser(monkeypatch):
    from swing_trading_assistant import execution_diagnostics

    lines = []
    with execution_diagnostics.cycle(lines.append), execution_diagnostics.collection("XOM"):
        execution_diagnostics.stage("market_snapshot")
        execution_diagnostics.event("READ_TIMEOUT", elapsed_ms=1000)
    monkeypatch.setattr(cloud_healthcheck, "_run", lambda *args: "\n".join(lines))
    diagnostics = []
    assert cloud_healthcheck._recent_reports("worker", diagnostics=diagnostics) == ()
    assert [record["reason"] for record in diagnostics] == ["READ_TIMEOUT", "CYCLE_COMPLETE"]
    assert diagnostics[0]["symbol"] == "XOM"
    assert diagnostics[0]["cycle_id"] == diagnostics[1]["cycle_id"]


def test_diagnostics_and_started_events_never_count_as_completed_heartbeat(monkeypatch):
    import json

    diagnostic = _diagnostic()
    started = {key: diagnostic[key] for key in (
        "schema_version", "observed_at", "cycle_id", "revision",
    )}
    started["event_type"] = "worker_cycle_started"
    actual = {"mode": "PAPER", "status": "FAILED_CLOSED", "reason_codes": [],
              "submission_attempted": False}
    events = [started, diagnostic]
    monkeypatch.setattr(cloud_healthcheck, "_run", lambda *args: "\n".join(
        json.dumps(item) for item in events
    ))
    diagnostics = []
    assert cloud_healthcheck._recent_reports("worker", diagnostics=diagnostics) == ()
    assert diagnostics == [diagnostic]
    events.extend([actual, {**diagnostic, **actual}, {"unexpected": True}])
    assert cloud_healthcheck._recent_reports("worker") == (
        actual, {**diagnostic, **actual}, {"unexpected": True},
    )


@pytest.mark.parametrize("updates", [
    {"schema_version": True}, {"schema_version": 2}, {"cycle_id": "invalid"},
    {"revision": "secret\nvalue"}, {"observed_at": "2042-01-02T03:00:00"},
    {"observed_at": "2042-01-02T03:00:00+01:00"}, {"symbol": "Authorization: secret"},
    {"stage": "external_stage"}, {"stage": []}, {"reason": {"secret": "text"}},
    {"elapsed_ms": float("nan")}, {"elapsed_ms": float("inf")},
    {"elapsed_ms": True}, {"elapsed_ms": 10**400}, {"event_type": []},
])
def test_invalid_diagnostics_are_not_silently_accepted(updates):
    assert cloud_healthcheck.sanitize_execution_diagnostic(_diagnostic(**updates)) is None


def test_diagnostics_retain_only_safe_finite_allowlisted_fields():
    source = _diagnostic(
        provider="alpaca_market_data", quote_age_ms=9000, trade_age_ms=float("nan"),
        last_full_age_ms=True, spread_bps=10**400, http_status=403,
        error="SECRET", headers={"Authorization": "SECRET"}, raw_payload="SECRET",
    )
    result = cloud_healthcheck.sanitize_execution_diagnostic(source)
    assert result == _diagnostic(provider="alpaca_market_data", quote_age_ms=9000, http_status=403)
    assert "provider" not in cloud_healthcheck.sanitize_execution_diagnostic(
        _diagnostic(provider="untrusted text")
    )


@pytest.mark.parametrize("status,reason", (
    ("BLOCKED", "EXIT_FACTS_UNAVAILABLE"),
    ("BLOCKED", "EXISTING_EXIT_QUARANTINED"),
    ("FAILED_CLOSED", "ENTRY_PREFLIGHT_FAILED"),
))
def test_live_worker_can_have_unhealthy_execution(status, reason):
    report = {
        "mode": "PAPER", "status": status, "reason_codes": [reason],
        "submission_attempted": False,
    }
    assert _worker_heartbeat_current(report)
    assert not _runtime_report_healthy("worker", report)


@pytest.mark.parametrize("report", (
    None, {}, {"mode": "PAPER", "status": []},
    {"mode": "PAPER", "status": "UNKNOWN", "submission_attempted": False, "reason_codes": []},
    {"mode": "LIVE", "status": "IDLE", "submission_attempted": False, "reason_codes": []},
))
def test_missing_or_malformed_cycle_is_not_a_heartbeat(report):
    assert not _worker_heartbeat_current(report)


@pytest.mark.parametrize("running,report,expected_failed", (
    (True, {
        "mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
        "reason_codes": ["EXIT_FACTS_UNAVAILABLE"],
    }, ["worker_execution_health"]),
    (True, {
        "mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
        "reason_codes": ["NO_TRIGGERED_PLAN", "SKIPPED_STALE_DATA"],
    }, []),
    (True, None, ["worker_execution_health", "worker_heartbeat"]),
    (False, {
        "mode": "PAPER", "status": "IDLE", "submission_attempted": False,
        "reason_codes": ["NO_TRIGGERED_PLAN"],
    }, ["worker_execution_health", "worker_heartbeat", "worker_running"]),
    (True, {
        "mode": "PAPER", "status": "IDLE", "submission_attempted": False,
        "reason_codes": ["NO_TRIGGERED_PLAN"],
    }, []),
))
@pytest.mark.parametrize("at", (_CLOSED, _IN_SESSION), ids=("closed", "in_session"))
def test_collect_health_separates_liveness_without_clearing_data_failure(
    monkeypatch, running, report, expected_failed, at,
):
    worker = cloud_healthcheck.CONTAINERS["worker"]
    original_runtime_check = _runtime_report_healthy
    monkeypatch.setattr(
        cloud_healthcheck, "_container_running", lambda name: running or name != worker
    )
    monkeypatch.setattr(cloud_healthcheck, "_run", lambda *args: "healthy")
    monkeypatch.setattr(cloud_healthcheck, "_api_ready", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_recent_backup", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_benchmark_dividends_fresh", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_container_environment", lambda name: {})
    monkeypatch.setattr(cloud_healthcheck, "_gates_match", lambda role, env: True)
    monkeypatch.setattr(
        cloud_healthcheck, "_recent_reports", _route(() if report is None else (report,)),
    )
    monkeypatch.setattr(cloud_healthcheck, "_runtime_report_healthy", lambda role, value: (
        original_runtime_check(role, value) if role == "worker" else True
    ))
    result = cloud_healthcheck.collect_health(now=at)
    assert result["failed"] == expected_failed
    # A blocked required exit pages only while the regular session is open.
    exit_blocked_in_session = at == _IN_SESSION and report is not None and (
        "EXIT_FACTS_UNAVAILABLE" in report["reason_codes"]
    )
    assert result["status"] == (
        "unhealthy" if "worker_heartbeat" in expected_failed or exit_blocked_in_session
        else "degraded" if expected_failed else "healthy"
    )
    assert result["worker_execution_status"] == (
        "FAILED" if "worker_heartbeat" in expected_failed
        else "DEGRADED" if expected_failed else "FULL"
    )


@pytest.mark.parametrize("middle", (
    {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
     "reason_codes": ["EXIT_FACTS_UNAVAILABLE"]},
    {"mode": "PAPER", "status": "FAILED_CLOSED", "submission_attempted": False,
     "reason_codes": ["ENTRY_PREFLIGHT_FAILED"]},
    {"unexpected": "malformed worker report"},
))
def test_host_checks_do_not_skip_failed_cycles_between_healthy_samples(monkeypatch, middle):
    import json

    healthy = {"mode": "PAPER", "status": "IDLE", "submission_attempted": False,
               "reason_codes": ["NO_TRIGGERED_PLAN"]}
    worker = cloud_healthcheck.CONTAINERS["worker"]
    reports = [healthy, middle, healthy]
    calls = []

    def run(*args):
        calls.append(args)
        if args[:2] == ("docker", "logs") and args[-1] == worker:
            assert args in (
                ("docker", "logs", "--since", "2042-01-02T02:58:00+00:00", worker),
                ("docker", "logs", "--since", "2042-01-02T02:50:00+00:00", worker),
            )
            return "\n".join(json.dumps(report) for report in reports)
        if args[:2] == ("docker", "logs"):
            return json.dumps(_IDLE_ROLE)
        return "healthy"

    monkeypatch.setattr(cloud_healthcheck, "_run", run)
    monkeypatch.setattr(cloud_healthcheck, "_container_running", lambda name: True)
    monkeypatch.setattr(cloud_healthcheck, "_api_ready", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_recent_backup", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_benchmark_dividends_fresh", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_container_environment", lambda name: {})
    monkeypatch.setattr(cloud_healthcheck, "_gates_match", lambda role, env: True)
    original_check = _runtime_report_healthy
    monkeypatch.setattr(cloud_healthcheck, "_runtime_report_healthy", lambda role, value: (
        original_check(role, value) if role == "worker" else True
    ))
    at = datetime(2042, 1, 2, 3, tzinfo=UTC)
    result = cloud_healthcheck.collect_health(now=at)
    assert result["checks"]["worker_heartbeat"] is True
    assert result["failed"] == ["worker_execution_health"]
    assert result["status"] == "degraded"
    # One 2-minute classification read, then the W-09a 10-minute failure-count read.
    assert [args[3] for args in calls if args[:2] == ("docker", "logs")
            and args[-1] == worker] == [
        "2042-01-02T02:58:00+00:00", "2042-01-02T02:50:00+00:00",
    ]
    # Recovery is possible only after the failed cycle leaves the overlap window.
    reports[:] = [healthy, healthy]
    assert cloud_healthcheck.collect_health(now=at)["status"] == "healthy"
    reports.clear()
    assert cloud_healthcheck.collect_health(now=at)["failed"] == [
        "worker_execution_health", "worker_heartbeat",
    ]


def test_advisor_has_analysis_only_authority() -> None:
    expected = {
        "ADVISOR_ANALYSIS_ENABLED": "true",
        "STRATEGY_HYPOTHESIS_ENABLED": "false",
        "OPENAI_RESEARCH_ENABLED": "true",
        "PROVIDER_CONNECTIVITY_ENABLED": "false",
        "PAPER_ORDER_SUBMISSION_ENABLED": "false",
        "LIVE_EXECUTION_ENABLED": "false",
    }
    assert _gates_match("advisor", expected)
    assert not _gates_match("advisor", {**expected, "PAPER_ORDER_SUBMISSION_ENABLED": "true"})
    # Hypothesis generation is paused (ledger A-07/N-05): a silent re-enable is a gate drift.
    assert not _gates_match("advisor", {**expected, "STRATEGY_HYPOTHESIS_ENABLED": "true"})


def test_planner_cannot_hold_order_submission_authority() -> None:
    assert _gates_match(
        "planner",
        {
            "UNIVERSE_DISCOVERY_ENABLED": "true",
            "PROVIDER_CONNECTIVITY_ENABLED": "true",
            "PAPER_ORDER_SUBMISSION_ENABLED": "false",
            "LIVE_EXECUTION_ENABLED": "false",
        },
    )
    assert not _gates_match(
        "planner",
        {
            "UNIVERSE_DISCOVERY_ENABLED": "true",
            "PROVIDER_CONNECTIVITY_ENABLED": "true",
            "PAPER_ORDER_SUBMISSION_ENABLED": "true",
            "LIVE_EXECUTION_ENABLED": "false",
        },
    )


def test_governor_has_paper_activation_but_no_broker_authority() -> None:
    expected = {
        "STRATEGY_TRIAL_ENABLED": "true",
        "STRATEGY_ACTIVATION_ENABLED": "true",
        "PROVIDER_CONNECTIVITY_ENABLED": "false",
        "PAPER_ORDER_SUBMISSION_ENABLED": "false",
        "LIVE_EXECUTION_ENABLED": "false",
    }
    assert _gates_match("governor", expected)
    assert not _gates_match("governor", {**expected, "STRATEGY_ACTIVATION_ENABLED": "false"})
    assert not _gates_match("governor", {**expected, "LIVE_EXECUTION_ENABLED": "true"})
    assert not _gates_match("governor", {**expected, "PROVIDER_CONNECTIVITY_ENABLED": "true"})
    assert not _gates_match("governor", {**expected, "PAPER_ORDER_SUBMISSION_ENABLED": "true"})
    assert _runtime_report_healthy(
        "governor",
        {"status": "IDLE", "trial_created": False},
    )
    assert not _runtime_report_healthy(
        "governor",
        {"status": "FAILED_CLOSED", "trial_created": False},
    )
    assert _runtime_report_healthy(
        "governor",
        {
            "status": "DEFERRED",
            "trial": {"status": "IDLE", "trial_created": False},
            "activation": {"status": "DEFERRED"},
        },
    )
    assert not _runtime_report_healthy(
        "governor",
        {
            "status": "FAILED_CLOSED",
            "trial": {"status": "IDLE", "trial_created": False},
            "activation": {"status": "FAILED_CLOSED"},
        },
    )


def test_worker_requires_exact_paper_only_authority() -> None:
    expected = {
        "ALPACA_MARKET_DATA_FEED": "sip",
        "APP_ENV": "paper",
        "PROVIDER_CONNECTIVITY_ENABLED": "true",
        "PAPER_ORDER_SUBMISSION_ENABLED": "true",
        "LIVE_EXECUTION_ENABLED": "false",
    }
    assert _gates_match("worker", expected)
    assert not _gates_match("worker", {**expected, "ALPACA_MARKET_DATA_FEED": "iex"})
    assert not _gates_match("worker", {**expected, "ALPACA_MARKET_DATA_FEED": "delayed_sip"})
    assert not _gates_match("worker", {**expected, "LIVE_EXECUTION_ENABLED": "true"})


def test_notifier_has_no_market_data_or_execution_authority() -> None:
    expected = {
        "NOTIFICATION_EMAIL_ENABLED": "true",
        "PROVIDER_CONNECTIVITY_ENABLED": "false",
        "PAPER_ORDER_SUBMISSION_ENABLED": "false",
        "LIVE_EXECUTION_ENABLED": "false",
    }
    assert _gates_match("notifier", expected)
    assert not _gates_match("notifier", {**expected, "PAPER_ORDER_SUBMISSION_ENABLED": "true"})


def test_worker_health_distinguishes_expected_idle_from_p1_freeze() -> None:
    base = {
        "mode": "PAPER",
        "status": "BLOCKED",
        "submission_attempted": False,
    }
    assert _runtime_report_healthy("worker", {**base, "reason_codes": ["MARKET_SESSION_CLOSED"]})
    assert _runtime_report_healthy("worker", {**base, "reason_codes": ["NO_TRIGGERED_PLAN"]})
    assert _runtime_report_healthy("worker", {**base, "reason_codes": ["NO_PENDING_PLAN"]})
    assert not _runtime_report_healthy(
        "worker", {**base, "reason_codes": ["RECONCILIATION_NOT_CLEAR"]}
    )
    assert not _runtime_report_healthy("worker", {**base, "reason_codes": ["KILL_SWITCH_ENGAGED"]})


def test_worker_health_capacity_gate_is_healthy_only_as_sole_reason() -> None:
    base = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False}
    assert _runtime_report_healthy("worker", {**base, "reason_codes": ["EXPOSURE_INELIGIBLE"]})
    for combined in (
        ["EXPOSURE_INELIGIBLE", "PLAN_CONTEXT_UNAVAILABLE"],
        ["PLAN_CONTEXT_UNAVAILABLE", "EXPOSURE_INELIGIBLE"],
        ["EXPOSURE_INELIGIBLE", "DATA_INELIGIBLE"],
        ["EXPOSURE_INELIGIBLE", "SKIPPED_STALE_DATA"],
        ["EXPOSURE_INELIGIBLE", "PREFLIGHT_SNAPSHOT_NOT_FRESH"],
        ["EXPOSURE_INELIGIBLE", "PROTECTED_EXIT_TRADE_STALE"],
    ):
        assert not _runtime_report_healthy("worker", {**base, "reason_codes": combined})
    assert not _runtime_report_healthy(
        "worker", {**base, "reason_codes": ["PLAN_CONTEXT_UNAVAILABLE"]}
    )
    assert not _runtime_report_healthy(
        "worker", {**base, "status": "IDLE", "reason_codes": ["EXPOSURE_INELIGIBLE"]}
    )


def test_worker_health_allows_only_explicit_normal_and_recovery_states() -> None:
    common = {
        "mode": "PAPER",
        "submission_attempted": False,
    }
    assert _runtime_report_healthy(
        "worker",
        {
            **common,
            "status": "RECOVERY_COMPLETE",
            "reason_codes": ["EXISTING_INTENTS_RECOVERED"],
        },
    )
    assert _runtime_report_healthy(
        "worker",
        {
            **common,
            "status": "PAPER_CYCLE_COMPLETE",
            "reason_codes": [],
        },
    )
    assert not _runtime_report_healthy(
        "worker",
        {
            **common,
            "status": "BLOCKED",
            "reason_codes": ["UNKNOWN_FUTURE_BLOCK"],
        },
    )


def test_worker_exit_evidence_failures_are_unhealthy() -> None:
    base = {
        "mode": "PAPER",
        "status": "BLOCKED",
        "submission_attempted": False,
    }
    for reason in (
        "EXIT_FACTS_UNAVAILABLE",
        "EXIT_FACTS_INCOMPLETE_OR_STALE",
        "EXISTING_EXIT_QUARANTINED",
    ):
        assert not _runtime_report_healthy("worker", {**base, "reason_codes": [reason]})


def test_planner_and_analysis_fail_closed_reports_are_unhealthy() -> None:
    assert not _runtime_report_healthy(
        "planner",
        {
            "mode": "PLAN_ONLY",
            "status": "FAILED_CLOSED",
            "reason_codes": ["PROVIDER_FAILURE"],
            "submission_attempted": False,
        },
    )
    assert not _runtime_report_healthy(
        "advisor", {"status": "FAILED_CLOSED", "report_created": False}
    )
    assert not _runtime_report_healthy("notifier", {"status": "FAILED_CLOSED", "enqueued": 0})


def test_advisor_combined_report_and_hypothesis_heartbeat_is_healthy() -> None:
    assert _runtime_report_healthy(
        "advisor",
        {
            "report": {"status": "IDLE", "report_created": False},
            "hypothesis": {"status": "COMPLETE", "hypothesis_created": True},
        },
    )
    assert not _runtime_report_healthy(
        "advisor",
        {
            "report": {"status": "IDLE", "report_created": False},
            "hypothesis": {
                "status": "FAILED_CLOSED",
                "hypothesis_created": False,
            },
        },
    )


def test_advisor_in_progress_heartbeat_is_healthy() -> None:
    assert _runtime_report_healthy(
        "advisor",
        {
            "report": {"status": "RUNNING", "report_created": False},
            "hypothesis": {"status": "IDLE", "hypothesis_created": False},
        },
    )
    assert _runtime_report_healthy(
        "advisor", {"status": "RUNNING", "report_created": False}
    )


def test_failed_cycle_summary_survives_later_healthy_cycle(monkeypatch):
    failed = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
              "reason_codes": ["CLOSED_SESSION_FACTS_INVALID"],
              "exit_application_statuses": ["APPLIED", "BLOCKED"],
              "exit_states": ["INITIAL_PROTECTION", "INITIAL_PROTECTION"],
              "recovered_exits": 2, "revision": "abcdef1",
              "cycle_id": "c6d8aaf4-43f0-45c5-a2ef-eec3ae034a22"}
    healthy = {**failed, "reason_codes": ["MARKET_SESSION_CLOSED"],
               "exit_application_statuses": ["APPLIED", "APPLIED"]}
    result = _collect_worker_reports(monkeypatch, [failed]*10 + [healthy])
    assert result["status"] == "degraded"
    assert result["worker_failure_report_count"] == 10
    assert len(result["worker_failure_reports"]) == 8
    summary = result["worker_failure_reports"][-1]
    assert summary["cycle_id"] == failed["cycle_id"]
    assert summary["reason_codes"] == ["CLOSED_SESSION_FACTS_INVALID"]
    assert summary["exit_application_statuses"] == ["APPLIED", "BLOCKED"]
    assert summary["exit_report_shape_valid"] is True
    recovered = _collect_worker_reports(monkeypatch, [healthy])
    assert recovered["status"] == "healthy"
    assert recovered["worker_failure_reports"] == []
    assert recovered["worker_failure_report_count"] == 0


def test_worker_failure_summary_drops_arbitrary_fields_and_bounds_arrays():
    import json

    summary = cloud_healthcheck._worker_failure_summary({
        "status": "private-exception", "reason_codes": ["PRIVATE_TOKEN"]*100,
        "exit_application_statuses": [{"secret": "private"}]*100,
        "submission_attempted": "private", "revision": "private", "cycle_id": "private",
        "account_id": "private", "headers": "private", "exception": "private",
    })
    assert "private" not in json.dumps(summary).lower()
    assert len(summary["reason_codes"]) == 20
    assert len(summary["exit_application_statuses"]) == 24
    assert summary["exit_report_shape_valid"] is False
    assert summary["status"] == "UNKNOWN"


@pytest.mark.parametrize("malformed", [None, "private", {"private": "value"}, 123])
def test_worker_failure_summary_handles_malformed_report_fields(malformed):
    summary = cloud_healthcheck._worker_failure_summary({
        "status": malformed, "reason_codes": malformed,
        "exit_application_statuses": malformed, "cycle_id": malformed,
        "revision": malformed,
    })
    assert summary["reason_codes"] == []
    assert summary["exit_application_statuses"] == []
    assert summary["status"] == "UNKNOWN"
    assert "revision" not in summary and "cycle_id" not in summary


def _classify(report, now):
    return {c["key"]: c for c in cloud_healthcheck.classify(
        {"checks": {}, "failed": [], **report}, now=now)}


@pytest.mark.parametrize("reasons", [
    ["EXIT_FACTS_UNAVAILABLE", "SKIPPED_STALE_DATA"],
    ["NO_PENDING_PLAN", "PROTECTED_EXIT_DEGRADATION_EXPIRED", "SKIPPED_STALE_DATA"],
])
def test_nb2_stale_skip_masking_exit_facts_is_surfaced(monkeypatch, reasons):
    cycle = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
             "reason_codes": reasons}
    # Every cycle in the 15-minute window and before it lacked exit data.
    report = _collect_worker_reports(monkeypatch, [cycle])
    # The skip itself is still not a worker execution failure.
    assert report["checks"]["worker_execution_health"] is True
    assert report["worker_exit_data_unavailable"] is True
    assert report["status"] == "degraded"  # _collect_worker_reports is outside session.
    assert cloud_healthcheck._exit_data_unavailable(cycle)


def test_nb2_entry_only_stale_skip_is_not_exit_data_loss(monkeypatch):
    cycle = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
             "reason_codes": ["NO_TRIGGERED_PLAN", "SKIPPED_STALE_DATA"]}
    report = _collect_worker_reports(monkeypatch, [cycle])
    assert report["worker_exit_data_unavailable"] is False
    assert report["status"] == "healthy"


def test_nb2_sustained_exit_data_loss_is_critical_in_session_only():
    found = _classify({"worker_exit_data_unavailable": True, "session_open": True}, _IN_SESSION)
    item = found["exit_data_unavailable"]
    assert item["severity"] == "critical"
    closed = _classify({"worker_exit_data_unavailable": True, "session_open": False}, _CLOSED)
    assert set(closed) == {"exit_data_unavailable_closed"}
    assert closed["exit_data_unavailable_closed"]["severity"] == "degraded"
    assert _classify({"worker_exit_data_unavailable": False, "session_open": True},
                     _IN_SESSION) == {}


def test_nb2_nb3_root_causes_have_alert_text():
    from datetime import timedelta

    from scripts import cloud_health_alert

    assert "exit_data_unavailable" in cloud_health_alert.ROOT_CAUSE_TEXT
    assert "quarantine" in cloud_health_alert.ROOT_CAUSE_TEXT
    assert timedelta(minutes=15) == cloud_healthcheck.EXIT_DATA_UNAVAILABLE_SUSTAIN


@pytest.mark.parametrize("failure", [
    {"status": "BLOCKED", "reason_codes": ["EXISTING_EXIT_QUARANTINED"]},
    {"status": "BLOCKED", "reason_codes": ["EXISTING_INTENT_REQUIRES_ATTENTION"]},
    {"status": "BLOCKED", "reason_codes": ["CLOSED_SESSION_EXIT_REQUIRES_ATTENTION"]},
    {"status": "BLOCKED", "reason_codes": ["NO_PENDING_PLAN"],
     "exit_application_statuses": ["QUARANTINED"]},
])
def test_nb3_quarantine_and_exit_discrepancy_are_host_critical(failure):
    found = _classify({"worker_failure_reports": [failure], "session_open": False}, _CLOSED)
    assert found["quarantine"]["severity"] == "critical"
    assert found["quarantine"]["sustain_seconds"] == 0


def test_nb3_quarantined_status_survives_failure_summary(monkeypatch):
    cycle = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
             "reason_codes": ["EXISTING_EXIT_QUARANTINED"],
             "exit_application_statuses": ["QUARANTINED"]}
    report = _collect_worker_reports(monkeypatch, [cycle])
    assert report["status"] == "unhealthy"
    assert report["worker_failure_reports"][-1]["exit_application_statuses"] == ["QUARANTINED"]
    assert "quarantine" in {c["key"] for c in report["conditions"]
                            if c["severity"] == "critical"}


def test_nb2_single_or_recovering_exit_skip_is_not_sustained(monkeypatch):
    skip = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
            "reason_codes": ["EXIT_FACTS_UNAVAILABLE", "SKIPPED_STALE_DATA"]}
    fresh = {"mode": "PAPER", "status": "IDLE", "submission_attempted": False,
             "reason_codes": ["NO_TRIGGERED_PLAN"]}
    calls = []

    def recent(name, *, since="2m", diagnostics=None, until=None):
        calls.append((since, until))
        if name != cloud_healthcheck.CONTAINERS["worker"]:
            return (_IDLE_ROLE,)
        # Before the 15-minute window exit data was still available.
        return (fresh,) if until is not None else (skip,)

    _collect_worker_reports(monkeypatch, [skip])
    monkeypatch.setattr(cloud_healthcheck, "_recent_reports", recent)
    report = cloud_healthcheck.collect_health(now=_IN_SESSION)
    assert report["worker_exit_data_unavailable"] is False
    assert report["status"] == "healthy"
    assert any(until is not None for _, until in calls)


@pytest.mark.parametrize("cycle", [
    # T12: a non-stale loss of exit facts counts too.
    {"status": "BLOCKED", "reason_codes": ["EXIT_FACTS_UNAVAILABLE"]},
    {"status": "BLOCKED", "reason_codes": ["PROTECTED_DATA_LIMITED"]},
    {"status": "FAILED_CLOSED", "reason_codes": ["EXIT_FACTS_INCOMPLETE_OR_STALE"]},
    {"status": "BLOCKED", "reason_codes": ["EXISTING_EXIT_REQUIRES_ATTENTION",
                                           "PROTECTED_DATA_LIMITED", "SKIPPED_STALE_DATA"]},
])
def test_t12_any_exit_data_loss_counts_whatever_the_cause(cycle):
    assert cloud_healthcheck._exit_data_unavailable(cycle)


@pytest.mark.parametrize("reasons", [
    ["NO_TRIGGERED_PLAN"], ["NO_TRIGGERED_PLAN", "SKIPPED_STALE_DATA"],
    ["MARKET_SESSION_CLOSED"], [],
])
def test_t12_cycles_without_exit_data_codes_do_not_count(reasons):
    assert not cloud_healthcheck._exit_data_unavailable({"status": "BLOCKED",
                                                         "reason_codes": reasons})
    assert not cloud_healthcheck._exit_data_unavailable({"status": "BLOCKED"})


def test_t12_mixed_stale_and_non_stale_exit_loss_is_sustained(monkeypatch):
    stale = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
             "reason_codes": ["EXIT_FACTS_UNAVAILABLE", "SKIPPED_STALE_DATA"]}
    other = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
             "reason_codes": ["EXIT_FACTS_UNAVAILABLE"]}

    def recent(name, *, since="2m", diagnostics=None, until=None):
        if name != cloud_healthcheck.CONTAINERS["worker"]:
            return (_IDLE_ROLE,)
        return (other,) if until is not None else (other, stale, other, stale)

    _collect_worker_reports(monkeypatch, [stale])
    monkeypatch.setattr(cloud_healthcheck, "_recent_reports", recent)
    report = cloud_healthcheck.collect_health(now=_IN_SESSION)
    assert report["worker_exit_data_unavailable"] is True
    assert "exit_data_unavailable" in {c["key"] for c in report["conditions"]
                                       if c["severity"] == "critical"}


def _stale_cycle(*symbols, source="skips", failed=False):
    """A PAPER cycle whose listed holdings lacked required exit data.

    Like the worker, it names each DATA_LIMITED / DEGRADED holding (one symbol
    per status) next to one fully applied holding (IGV).
    """
    if failed:
        return {"mode": "DISABLED", "status": "FAILED_CLOSED", "submission_attempted": False,
                "reason_codes": ["WORKER_CYCLE_FAILED"]}
    degraded = source == "degraded"
    cycle = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
             "reason_codes": [
                 "PROTECTED_EXIT_TRADE_STALE" if degraded else "PROTECTED_DATA_LIMITED",
                 "SKIPPED_STALE_DATA",
             ] if symbols else ["NO_TRIGGERED_PLAN"],
             "exit_application_statuses": [
                 "DEGRADED" if degraded else "DATA_LIMITED"] * len(symbols) + ["APPLIED"],
             "degraded_exit_symbols": list(symbols) if degraded else [],
             "data_limited_exit_symbols": [] if degraded else list(symbols)}
    if source == "skips":
        cycle["stale_data"] = {"schema_version": 1, "day": "2042-01-03", "cycle_skips": [
            {"kind": "EXIT", "symbol": symbol, "reason": "QUOTE_STALE"} for symbol in symbols
        ] + [{"kind": "ENTRY", "symbol": "FTNT", "reason": "QUOTE_STALE"}]}
    elif source == "holdings":
        cycle["capability_assessment"] = {"holdings": [
            {"symbol": symbol, "missing_observation_since": "2042-01-03T14:40:00+00:00"}
            for symbol in symbols
        ] + [{"symbol": "IGV", "missing_observation_since": None}]}
    return cycle


def _sustain_run(monkeypatch, before, during):
    def recent(name, *, since="2m", diagnostics=None, until=None):
        if name != cloud_healthcheck.CONTAINERS["worker"]:
            return (_IDLE_ROLE,)
        if until is not None:
            return tuple(before)
        # The collector's own 2-minute window is the tail of the sustain window.
        return tuple(during)

    _collect_worker_reports(monkeypatch, [_stale_cycle("TMO")])
    monkeypatch.setattr(cloud_healthcheck, "_recent_reports", recent)
    return cloud_healthcheck.collect_health(now=_IN_SESSION)


def test_rotating_brief_staleness_across_symbols_does_not_page(monkeypatch):
    rotation = [_stale_cycle(symbol) for symbol in (
        "TMO", "ANET", "SNOW", "PANW", "TMO", "XOM", "ANET", "SNOW", "TMO")]
    report = _sustain_run(monkeypatch, [_stale_cycle("ANET")], rotation)
    assert report["worker_exit_data_unavailable"] is False
    assert report["worker_exit_data_symbols"] == []
    assert "exit_data_unavailable" not in {c["key"] for c in report["conditions"]}
    assert report["status"] == "healthy"


@pytest.mark.parametrize("source", ["skips", "holdings", "degraded"])
def test_one_symbol_stale_for_the_whole_window_pages(monkeypatch, source):
    during = [_stale_cycle("TMO", other, source=source)
              for other in ("ANET", "SNOW", "PANW", "XOM")] + [_stale_cycle("TMO", source=source)]
    report = _sustain_run(monkeypatch, [_stale_cycle("TMO", "SNOW", source=source)], during)
    assert report["worker_exit_data_unavailable"] is True
    assert report["worker_exit_data_symbols"] == ["TMO"]
    [item] = [c for c in report["conditions"] if c["key"] == "exit_data_unavailable"]
    assert item["severity"] == "critical"
    assert item["detail"] == "required exit data unavailable or stale > 15 min: TMO"
    from scripts import cloud_health_alert
    assert cloud_health_alert.SAFE_DETAIL.fullmatch(item["detail"])


def test_one_recovered_cycle_breaks_the_symbol_run(monkeypatch):
    during = [_stale_cycle("TMO"), _stale_cycle("TMO", "ANET"), _stale_cycle("ANET"),
              _stale_cycle("TMO")]
    report = _sustain_run(monkeypatch, [_stale_cycle("TMO")], during)
    assert report["worker_exit_data_unavailable"] is False


def test_failed_closed_cycles_neither_mask_nor_break_a_sustained_symbol(monkeypatch):
    failed = _stale_cycle(failed=True)
    during = [_stale_cycle("TMO"), failed, failed, _stale_cycle("TMO", "ANET"), failed,
              _stale_cycle("TMO"), failed]
    # The newest cycle failed closed: the page is still decided from the newest
    # classified cycle instead of being hidden by the failure.
    report = _sustain_run(monkeypatch, [failed, _stale_cycle("TMO")], during)
    assert report["worker_exit_data_symbols"] == ["TMO"]
    assert "exit_data_unavailable" in {c["key"] for c in report["conditions"]
                                       if c["severity"] == "critical"}


def test_failed_closed_cycles_cannot_extend_or_stand_in_for_a_run(monkeypatch):
    failed = _stale_cycle(failed=True)
    # Nothing classified before the window: the run is not proven > 15 min.
    report = _sustain_run(monkeypatch, [failed, failed], [failed, _stale_cycle("TMO"), failed])
    assert report["worker_exit_data_unavailable"] is False
    # Rotating staleness interleaved with failures (the 2026-09-30 pattern) never pages.
    during = [_stale_cycle("SNOW"), failed, _stale_cycle("TMO"), failed, failed,
              _stale_cycle("ANET"), failed, _stale_cycle("PANW")]
    report = _sustain_run(monkeypatch, [_stale_cycle("TMO"), failed], during)
    assert report["worker_exit_data_unavailable"] is False
    keys = {c["key"] for c in report["conditions"]}
    assert "exit_data_unavailable" not in keys
    # The same pattern (four WORKER_CYCLE_FAILED cycles in the window) now pages
    # through the W-09a rule instead, naming the failed cycles rather than exit data.
    assert "worker_cycle_failed" in keys


def test_unattributed_exit_data_loss_counts_for_every_held_symbol(monkeypatch):
    unattributed = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
                    "reason_codes": ["EXIT_FACTS_UNAVAILABLE"]}
    report = _sustain_run(monkeypatch, [unattributed],
                          [unattributed, _stale_cycle("TMO"), unattributed])
    assert report["worker_exit_data_symbols"] == ["TMO"]
    report = _sustain_run(monkeypatch, [unattributed], [unattributed, unattributed])
    assert report["worker_exit_data_symbols"] == ["*"]
    [item] = [c for c in report["conditions"] if c["key"] == "exit_data_unavailable"]
    assert item["detail"].endswith(": unattributed")


def test_worker_cycle_exception_marker_is_not_a_cycle_report(monkeypatch):
    marker = {"event_type": "worker_cycle_exception", "schema_version": 1,
              "observed_at": "2042-01-02T03:00:00Z",
              "cycle_id": "c6d8aaf4-43f0-45c5-a2ef-eec3ae034a22", "revision": "abcdef1",
              "phase": "cycle_entry_claim", "exception_type": "builtins.ValueError",
              "exception_chain": []}
    report = {"mode": "PAPER", "status": "IDLE", "submission_attempted": False,
              "reason_codes": ["NO_TRIGGERED_PLAN"]}
    import json as _json
    monkeypatch.setattr(cloud_healthcheck, "_run", lambda *args: "\n".join(
        _json.dumps(value) for value in (marker, report)))
    assert cloud_healthcheck._recent_reports("worker") == (report,)
    # A marker can never hide a real report that carries cycle fields.
    assert not cloud_healthcheck._diagnostic_envelope({**marker, "status": "FAILED_CLOSED"})


def test_unattributed_loss_is_not_hidden_by_a_named_symbol_in_the_same_cycle(monkeypatch):
    # Reviewer case: A's exit facts are missing without a symbol every cycle,
    # while other holdings go briefly stale in turn. A must still page.
    lost = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
            "reason_codes": ["EXIT_FACTS_UNAVAILABLE"]}

    def mixed(symbol):
        cycle = _stale_cycle(symbol)
        cycle["reason_codes"] = ["EXIT_FACTS_UNAVAILABLE", *cycle["reason_codes"]]
        return cycle

    report = _sustain_run(monkeypatch, [lost], [lost, mixed("SNOW"), lost, mixed("ANET"), lost])
    assert report["worker_exit_data_symbols"] == ["*"]
    report = _sustain_run(monkeypatch, [lost], [lost, mixed("SNOW"), lost, lost])
    assert report["worker_exit_data_symbols"] == ["*"]
    assert cloud_healthcheck._exit_data_missing_symbols(mixed("SNOW")) == {"SNOW", "*"}


def test_more_limited_holdings_than_named_symbols_is_partly_unattributed():
    cycle = _stale_cycle("TMO")
    cycle["exit_application_statuses"] = ["APPLIED", "DATA_LIMITED", "DATA_LIMITED"]
    assert cloud_healthcheck._exit_data_missing_symbols(cycle) == {"TMO", "*"}
    cycle["exit_application_statuses"] = ["APPLIED", "DATA_LIMITED"]
    assert cloud_healthcheck._exit_data_missing_symbols(cycle) == {"TMO"}


def _limited_elsewhere_cycle(**fields):
    """Review note 1: TMO is DATA_LIMITED; SNOW is only an EXIT stale skip."""
    return {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
            "reason_codes": ["PROTECTED_DATA_LIMITED", "SKIPPED_STALE_DATA"],
            "exit_application_statuses": ["DATA_LIMITED", "APPLIED"],
            "stale_data": {"schema_version": 1, "day": "2042-01-03", "cycle_skips": [
                {"kind": "EXIT", "symbol": "SNOW", "reason": "QUOTE_STALE"}]},
            **fields}


def test_a_symbol_named_elsewhere_cannot_stand_in_for_an_unnamed_limited_holding():
    # One named symbol, one DATA_LIMITED holding: equal counts, but the worker
    # never said which holding was limited, so the loss stays unattributed.
    legacy = _limited_elsewhere_cycle()
    assert cloud_healthcheck._exit_data_missing_symbols(legacy) == {"SNOW", "*"}
    named = _limited_elsewhere_cycle(data_limited_exit_symbols=["TMO"])
    assert cloud_healthcheck._exit_data_missing_symbols(named) == {"SNOW", "TMO"}


@pytest.mark.parametrize("fields", [
    {"data_limited_exit_symbols": []},                       # fewer names than statuses
    {"data_limited_exit_symbols": ["TMO", "ANET"]},          # more names than statuses
    {"data_limited_exit_symbols": ["tmo"]},                  # not a symbol
    {"data_limited_exit_symbols": "TMO"},                    # not a list
    {"data_limited_exit_symbols": ["TMO"], "degraded_exit_symbols": ["ANET"]},  # no DEGRADED
    {"data_limited_exit_symbols": ["TMO"],
     "exit_application_statuses": ["DATA_LIMITED", ["APPLIED"]]},  # malformed statuses
    {"data_limited_exit_symbols": ["TMO"], "exit_application_statuses": ["APPLIED"]},
])
def test_per_holding_names_must_match_the_limited_statuses_exactly(fields):
    cycle = _limited_elsewhere_cycle(**fields)
    assert cloud_healthcheck.EXIT_DATA_ALL_SYMBOLS in (
        cloud_healthcheck._exit_data_missing_symbols(cycle))


def test_unnamed_limited_holding_pages_for_every_symbol_while_a_named_one_rotates(monkeypatch):
    # Pre-fix0930 review note 1 end to end: TMO is limited every cycle but only
    # other holdings are named (stale skips). The run must not be broken.
    during = [_limited_elsewhere_cycle(stale_data={"schema_version": 1, "cycle_skips": [
        {"kind": "EXIT", "symbol": symbol, "reason": "QUOTE_STALE"}]})
        for symbol in ("SNOW", "ANET", "PANW", "SNOW")]
    report = _sustain_run(monkeypatch, [_limited_elsewhere_cycle()], during)
    assert report["worker_exit_data_symbols"] == ["*"]
    assert "exit_data_unavailable" in {c["key"] for c in report["conditions"]
                                       if c["severity"] == "critical"}
    # With the worker naming TMO, the page names it.
    during = [{**cycle, "data_limited_exit_symbols": ["TMO"]} for cycle in during]
    report = _sustain_run(monkeypatch, [{**_limited_elsewhere_cycle(),
                                         "data_limited_exit_symbols": ["TMO"]}], during)
    assert report["worker_exit_data_symbols"] == ["TMO"]


@pytest.mark.parametrize("reasons", [
    ["SKIPPED_STALE_DATA", ["EXIT_FACTS_UNAVAILABLE"]],
    ["SKIPPED_STALE_DATA", {"code": "x"}],
    [{"code": "x"}],
])
def test_unhashable_reason_codes_never_crash_the_collector(monkeypatch, reasons):
    # Review note 2: set(reason_codes) raised TypeError and main() only
    # catches OSError/SubprocessError, so the collector itself crashed.
    bad = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
           "reason_codes": reasons, "exit_application_statuses": [["QUARANTINED"]],
           "required_exit_actions": 5}
    assert not cloud_healthcheck._stale_skip_only(bad)
    assert not cloud_healthcheck._runtime_report_healthy("worker", bad)
    signals = cloud_healthcheck._worker_signals([bad], [])
    assert signals["quarantine"] == [] and signals["required_exit"] == []
    _collect_worker_reports(monkeypatch, [bad])
    report = cloud_healthcheck.collect_health(now=_IN_SESSION)
    assert report["checks"]["worker_execution_health"] is False
    assert "healthcheck_runtime" not in {c["key"] for c in report["conditions"]}
    found = cloud_healthcheck.classify(
        {"worker_failure_reports": [{"reason_codes": 7, "exit_application_statuses": 7}]},
        now=_IN_SESSION)
    assert [item["key"] for item in found] == ["worker_execution"]


@pytest.mark.parametrize("bad", [["TMO"], {"s": "TMO"}, 7, None, "tmo", "TOO-LONG-SYMBOL-X"])
def test_malformed_symbol_evidence_never_crashes_or_attributes(bad):
    cycle = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
             "reason_codes": ["PROTECTED_DATA_LIMITED", ["x"], {"y": 1}],
             "stale_data": {"cycle_skips": [{"kind": "EXIT", "symbol": bad}, "junk"]},
             "capability_assessment": {"holdings": [
                 {"symbol": bad, "missing_observation_since": "x"}, 3]},
             "degraded_exit_symbols": [bad],
             "exit_application_statuses": [["DATA_LIMITED"], "DATA_LIMITED"]}
    assert cloud_healthcheck._exit_data_missing_symbols(cycle) == {"*"}


# ---------------------------------------------------------------------------
# W-09a / PS-089 (2026-09-30): repeated WORKER_CYCLE_FAILED cycles page in session.
# ---------------------------------------------------------------------------

_FAILED_CYCLE = {"mode": "DISABLED", "status": "FAILED_CLOSED", "submission_attempted": False,
                 "reason_codes": ["WORKER_CYCLE_FAILED"]}
_HEALTHY_CYCLE = {"mode": "PAPER", "status": "IDLE", "submission_attempted": False,
                  "reason_codes": ["NO_TRIGGERED_PLAN"]}


def test_w09a_failed_cycle_detection_requires_the_exact_fail_closed_shape():
    assert cloud_healthcheck._worker_cycle_failed(_FAILED_CYCLE)
    assert not cloud_healthcheck._worker_cycle_failed(_HEALTHY_CYCLE)
    assert not cloud_healthcheck._worker_cycle_failed(
        {**_FAILED_CYCLE, "status": "BLOCKED"})
    assert not cloud_healthcheck._worker_cycle_failed(
        {**_FAILED_CYCLE, "reason_codes": ["ENTRY_PREFLIGHT_FAILED"]})
    assert not cloud_healthcheck._worker_cycle_failed(
        {**_FAILED_CYCLE, "submission_attempted": "no"})
    assert not cloud_healthcheck._worker_cycle_failed(
        {**_FAILED_CYCLE, "submission_attempted": True})
    assert not cloud_healthcheck._worker_cycle_failed({**_FAILED_CYCLE, "mode": "PAPER"})
    assert not cloud_healthcheck._worker_cycle_failed(
        {**_FAILED_CYCLE, "reason_codes": ["WORKER_CYCLE_FAILED", "EXPOSURE_INELIGIBLE"]})
    assert not cloud_healthcheck._worker_cycle_failed(
        {**_FAILED_CYCLE, "reason_codes": "WORKER_CYCLE_FAILED"})
    assert not cloud_healthcheck._worker_cycle_failed({"malformed": True})


# Typed outcomes main reports since claimgate and PS-078..088: none is the untyped
# catch-all, so a stream of them never pages through the W-09a rule.
_W09A_BENIGN_CYCLES = [
    {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
     "reason_codes": ["EXPOSURE_INELIGIBLE"]},
    {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
     "reason_codes": ["UNPROTECTED_POSITION", "EXIT_DISCREPANCY_NOT_RECORDED"]},
    {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
     "reason_codes": ["EXISTING_EXIT_QUARANTINED", "EXIT_DISCREPANCY_NOT_RECORDED",
                      "EXIT_DISCREPANCY_AUDIT_FAILED"]},
    {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
     "reason_codes": ["EXISTING_EXIT_ACTION_CHAIN_ADVANCED",
                      "ENTRY_PREFLIGHT_DEFERRED_EXIT_ACTIONS"]},
    {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
     "reason_codes": ["EXIT_REPLACE_NOT_APPLIED_PRIOR_STOP_KEPT"]},
    {"mode": "PAPER", "status": "PAPER_CYCLE_COMPLETE", "submission_attempted": False,
     "reason_codes": ["EXIT_REPLACE_REFUSED_1_OF_2"]},
    {"mode": "PAPER", "status": "FAILED_CLOSED", "submission_attempted": False,
     "reason_codes": ["ENTRY_PREFLIGHT_FAILED"]},
    {"mode": "PLAN_ONLY", "status": "FAILED_CLOSED", "submission_attempted": False,
     "reason_codes": ["PLAN_ONLY_UNRESOLVED_FAILURE"]},
]


@pytest.mark.parametrize("cycle", _W09A_BENIGN_CYCLES)
def test_w09a_typed_outcomes_never_count_as_failed_cycles(cycle):
    assert not cloud_healthcheck._worker_cycle_failed(cycle)
    assert cloud_healthcheck._worker_cycle_failed_counts([cycle] * 13) == (0, 0)
    # A typed outcome also ends a trailing run of genuine failures.
    assert cloud_healthcheck._worker_cycle_failed_counts(
        [_FAILED_CYCLE, _FAILED_CYCLE, cycle]) == (2, 0)


def test_w09a_counts_interleaved_failures_and_the_trailing_run():
    f, h = _FAILED_CYCLE, _HEALTHY_CYCLE
    assert cloud_healthcheck._worker_cycle_failed_counts([]) == (0, 0)
    assert cloud_healthcheck._worker_cycle_failed_counts([h, f, h, f, f]) == (3, 2)
    # A malformed line ends the trailing run but never counts as a failure.
    assert cloud_healthcheck._worker_cycle_failed_counts([f, f, {"x": 1}, f]) == (3, 1)
    assert cloud_healthcheck._worker_cycle_failed_counts([f, f, f, h]) == (3, 0)


@pytest.mark.parametrize("recent,consecutive,pages", [
    (0, 0, False), (1, 1, False), (3, 2, False),
    (cloud_healthcheck.WORKER_CYCLE_FAILED_PAGE_COUNT, 1, True),
    (3, cloud_healthcheck.WORKER_CYCLE_FAILED_CONSECUTIVE, True),
    (12, 12, True),
])
def test_w09a_repeated_failed_cycles_page_in_session_only(recent, consecutive, pages):
    in_session = _classify({
        "worker_cycle_failed_recent": recent, "worker_cycle_failed_consecutive": consecutive,
        "session_open": True,
    }, _IN_SESSION)
    closed = _classify({
        "worker_cycle_failed_recent": recent, "worker_cycle_failed_consecutive": consecutive,
        "session_open": False,
    }, _CLOSED)
    assert ("worker_cycle_failed" in in_session) is pages
    assert ("worker_cycle_failed_closed" in closed) is pages
    if pages:
        assert in_session["worker_cycle_failed"]["severity"] == "critical"
        assert in_session["worker_cycle_failed"]["sustain_seconds"] == 0
        assert closed["worker_cycle_failed_closed"]["severity"] == "degraded"
        assert f"{recent} WORKER_CYCLE_FAILED cycles in 10 min" in (
            in_session["worker_cycle_failed"]["detail"])
    # Malformed counts (journal replay of older rows, or a bad report) never page.
    assert "worker_cycle_failed" not in _classify({
        "worker_cycle_failed_recent": "12", "worker_cycle_failed_consecutive": None,
        "session_open": True,
    }, _IN_SESSION)


def test_w09a_thresholds_are_justified_by_the_0930_cadence():
    # ~44 s per in-session cycle: a 10-minute window holds about 13 cycles; the
    # 09-30 failures were 4-7 per 10 minutes, in runs of at most 3 or 4.
    assert timedelta(minutes=10) == cloud_healthcheck.WORKER_CYCLE_FAILED_WINDOW
    assert cloud_healthcheck.WORKER_CYCLE_FAILED_PAGE_COUNT == 4
    assert cloud_healthcheck.WORKER_CYCLE_FAILED_CONSECUTIVE == 3
    assert (cloud_healthcheck.WORKER_CYCLE_FAILED_WINDOW
            > cloud_healthcheck.WORKER_CLASSIFICATION_WINDOW)
    assert "worker_cycle_failed" in cloud_health_alert.ROOT_CAUSE_TEXT


def _collect_with_windows(monkeypatch, *, short, long, at):
    """Route the 2-minute classification window and the 10-minute failure window."""
    calls = []

    def recent(name, *, since="2m", diagnostics=None, until=None):
        calls.append(since)
        if name != cloud_healthcheck.CONTAINERS["worker"]:
            return (_IDLE_ROLE,)
        floor = datetime.fromisoformat(since)
        if at - floor >= cloud_healthcheck.WORKER_CYCLE_FAILED_WINDOW:
            return tuple(long)
        return tuple(short)

    monkeypatch.setattr(cloud_healthcheck, "_container_running", lambda name: True)
    monkeypatch.setattr(cloud_healthcheck, "_run", lambda *args: "healthy")
    monkeypatch.setattr(cloud_healthcheck, "_api_ready", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_recent_backup", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_benchmark_dividends_fresh", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_container_environment", lambda name: {})
    monkeypatch.setattr(cloud_healthcheck, "_gates_match", lambda role, env: True)
    monkeypatch.setattr(cloud_healthcheck, "_recent_reports", recent)
    original = _runtime_report_healthy
    monkeypatch.setattr(cloud_healthcheck, "_runtime_report_healthy", lambda role, value: (
        original(role, value) if role == "worker" else True
    ))
    report = cloud_healthcheck.collect_health(now=at)
    assert any(
        datetime.fromisoformat(since) == at - cloud_healthcheck.WORKER_CYCLE_FAILED_WINDOW
        for since in calls
    )
    return report


def test_w09a_0930_pattern_pages_from_the_ten_minute_window(monkeypatch):
    """13:51Z-14:01Z on 2026-09-30: 6 failed cycles interleaved with healthy ones."""
    f, h = _FAILED_CYCLE, _HEALTHY_CYCLE
    ten_minutes = [f, f, h, f, h, f, f, h, h, f, h, h, h]  # never 3 in a row
    report = _collect_with_windows(monkeypatch, short=ten_minutes[-3:], long=ten_minutes,
                                   at=_IN_SESSION)
    assert report["worker_cycle_failed_recent"] == 6
    assert report["worker_cycle_failed_consecutive"] == 0
    assert report["worker_cycle_failed_window_seconds"] == 600
    assert report["status"] == "unhealthy"
    critical = {c["key"]: c for c in report["conditions"] if c["severity"] == "critical"}
    assert critical["worker_cycle_failed"]["detail"] == (
        "6 WORKER_CYCLE_FAILED cycles in 10 min, 0 in a row")
    # The newest two-minute window happened to be healthy: the old rule saw nothing.
    assert report["checks"]["worker_execution_health"] is True


def test_w09a_single_or_sparse_failures_stay_a_warning(monkeypatch):
    f, h = _FAILED_CYCLE, _HEALTHY_CYCLE
    report = _collect_with_windows(monkeypatch, short=[h, f, h], long=[h, h, h, f, h, h, h, f, h],
                                   at=_IN_SESSION)
    assert report["worker_cycle_failed_recent"] == 2
    assert report["status"] == "degraded"
    assert report["warnings"] == ["worker_execution"]
    assert "worker_cycle_failed" not in {c["key"] for c in report["conditions"]}


def test_w09a_three_in_a_row_page_before_the_window_fills(monkeypatch):
    f, h = _FAILED_CYCLE, _HEALTHY_CYCLE
    report = _collect_with_windows(monkeypatch, short=[f, f, f], long=[h, h, h, f, f, f],
                                   at=_IN_SESSION)
    assert report["worker_cycle_failed_consecutive"] == 3
    assert report["status"] == "unhealthy"
    assert "worker_cycle_failed" in {c["key"] for c in report["conditions"]}
    closed = _collect_with_windows(monkeypatch, short=[f, f, f], long=[h, h, h, f, f, f],
                                   at=_CLOSED)
    assert closed["status"] == "degraded"
    assert "worker_cycle_failed_closed" in closed["warnings"]


def test_w09a_the_0930_shape_under_claimgate_never_pages(monkeypatch):
    """The same FTNT situation today: each claim attempt is BLOCKED [EXPOSURE_INELIGIBLE]."""
    blocked = _W09A_BENIGN_CYCLES[0]
    h = _HEALTHY_CYCLE
    ten_minutes = [blocked, blocked, h, blocked, blocked, blocked, h, blocked,
                   blocked, h, blocked, blocked, blocked]
    report = _collect_with_windows(monkeypatch, short=ten_minutes[-3:], long=ten_minutes,
                                   at=_IN_SESSION)
    assert report["worker_cycle_failed_recent"] == 0
    assert report["worker_cycle_failed_consecutive"] == 0
    assert not {c["key"] for c in report["conditions"]} & {
        "worker_cycle_failed", "worker_cycle_failed_closed"}


# W-41: PS-107/W-39 entry-recovery codes are named in incident evidence, and
# naming them changes no health outcome (they classify exactly like "UNKNOWN").
_ENTRY_RECOVERY_CODES = (
    "ENTRY_RECOVERY_JOURNAL_REFUSED", "ENTRY_RECOVERY_CONTEXT_UNAVAILABLE",
    "ENTRY_RECOVERY_CLOCK_INVALID", "ENTRY_RECOVERY_INPUTS_MISSING",
    "ENTRY_RECOVERY_CANDIDATE_MISMATCH", "ENTRY_RECOVERY_INPUTS_INCOMPLETE",
    "ENTRY_RECOVERY_CONTEXT_EXCEPTION", "OTHER_EXIT_REQUIRES_ATTENTION",
)


def test_w41_entry_recovery_codes_match_the_worker_vocabulary():
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "src" / "swing_trading_assistant"
    text = "".join(
        (source / name).read_text() for name in ("worker.py", "paper_worker_runtime.py")
    )
    for code in _ENTRY_RECOVERY_CODES:
        assert f'"{code}"' in text, code
    assert set(_ENTRY_RECOVERY_CODES) == cloud_healthcheck.ENTRY_RECOVERY_REASONS
    assert cloud_healthcheck.ENTRY_RECOVERY_REASONS <= cloud_healthcheck.FAILURE_SUMMARY_REASONS
    assert not cloud_healthcheck.ENTRY_RECOVERY_REASONS & cloud_healthcheck.BENIGN_WORKER_REASONS


@pytest.mark.parametrize("code", _ENTRY_RECOVERY_CODES)
@pytest.mark.parametrize("companion", [
    [], ["EXISTING_INTENT_REQUIRES_ATTENTION"], ["RECONCILIATION_NOT_CLEAR"],
])
def test_w41_entry_recovery_codes_are_labels_only(monkeypatch, code, companion):
    def cycle(reason):
        return {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
                "reason_codes": [*companion, reason], "recovered_exits": 0,
                "exit_states": [], "exit_application_statuses": []}

    named = _collect_worker_reports(monkeypatch, [cycle(code)])
    unnamed = _collect_worker_reports(monkeypatch, [cycle("W41_NOT_IN_VOCABULARY")])
    assert named["worker_failure_reports"][-1]["reason_codes"] == [*companion, code]
    assert unnamed["worker_failure_reports"][-1]["reason_codes"] == [*companion, "UNKNOWN"]
    for key in ("status", "warnings", "conditions", "checks",
                "worker_latest_protection_evidence"):
        assert named[key] == unnamed[key], key
    assert named["worker_latest_protection_evidence"]["covering"] is False


def test_w41_event_gate_is_benign_only_as_sole_entry_block(monkeypatch):
    base = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False}
    assert "EVENT_INELIGIBLE" in cloud_healthcheck.BENIGN_WORKER_REASONS
    assert _runtime_report_healthy("worker", {**base, "reason_codes": ["EVENT_INELIGIBLE"]})
    for combined in (
        ["EVENT_INELIGIBLE", "DATA_INELIGIBLE"],
        ["EVENT_INELIGIBLE", "PREFLIGHT_SNAPSHOT_NOT_FRESH"],
        ["EVENT_INELIGIBLE", "PROTECTED_EXIT_TRADE_STALE"],
        ["EVENT_INELIGIBLE", "KILL_SWITCH_ENGAGED"],
    ):
        assert not _runtime_report_healthy("worker", {**base, "reason_codes": combined})
    assert not _runtime_report_healthy(
        "worker", {**base, "status": "IDLE", "reason_codes": ["EVENT_INELIGIBLE"]}
    )
    # An exit/protection problem in the same cycle is never hidden.
    assert not _runtime_report_healthy("worker", {
        **base, "reason_codes": ["EVENT_INELIGIBLE"], "exit_application_statuses": ["BLOCKED"],
    })

    gated = {**base, "reason_codes": ["EVENT_INELIGIBLE"], "recovered_exits": 1,
             "exit_states": ["RUNNER"], "exit_application_statuses": ["APPLIED"]}
    report = _collect_worker_reports(monkeypatch, [gated] * 4)
    assert report["status"] == "healthy"
    assert report["checks"]["worker_execution_health"] is True
    assert report["warnings"] == []

    # Beside a real problem the problem still classifies as before.
    for reason, key in (("UNPROTECTED_POSITION", "unprotected_position"),
                        ("RECONCILIATION_NOT_CLEAR", "reconciliation_mismatch")):
        report = _collect_worker_reports(monkeypatch, [
            {**gated, "reason_codes": ["EVENT_INELIGIBLE", reason]},
        ])
        assert key in {c["key"] for c in report["conditions"] if c["severity"] == "critical"}
        assert report["worker_failure_reports"][-1]["reason_codes"] == [
            "EVENT_INELIGIBLE", reason,
        ]
    report = _collect_worker_reports(monkeypatch, [
        {**gated, "reason_codes": ["EVENT_INELIGIBLE", "DATA_INELIGIBLE"]},
    ])
    assert report["status"] == "degraded"
    assert "worker_execution" in report["warnings"]


def _collect_with_run(monkeypatch, run, *, at, planner=None):
    """collect_health with every docker call answered by ``run``; other roles healthy."""
    monkeypatch.setattr(cloud_healthcheck, "_run", run)
    monkeypatch.setattr(cloud_healthcheck, "_container_running", lambda name: True)
    monkeypatch.setattr(cloud_healthcheck, "_api_ready", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_recent_backup", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_benchmark_dividends_fresh", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_container_environment", lambda name: {})
    monkeypatch.setattr(cloud_healthcheck, "_gates_match", lambda role, env: True)
    monkeypatch.setattr(cloud_healthcheck, "_runtime_report_healthy", lambda role, value: True)
    healthy_worker = {"mode": "PAPER", "status": "IDLE", "submission_attempted": False,
                      "reason_codes": ["NO_TRIGGERED_PLAN"]}
    route = _route([healthy_worker], planner=[_planner_report()])

    def recent(name, **kwargs):
        if planner is not None and name == cloud_healthcheck.CONTAINERS["planner"]:
            return planner(datetime.fromisoformat(kwargs["since"]))
        return route(name, **kwargs)

    monkeypatch.setattr(cloud_healthcheck, "_recent_reports", recent)
    return cloud_healthcheck.collect_health(now=at)


@pytest.mark.parametrize("age,alive", [
    (timedelta(minutes=9), True), (timedelta(minutes=15), True),
    (timedelta(minutes=20), True), (timedelta(minutes=20, seconds=1), False),
    (timedelta(minutes=25), False),
])
def test_planner_liveness_window_is_twenty_minutes(monkeypatch, age, alive):
    """A 538 s cycle plus about 265 s of split lookups is alive; past 20 minutes is not."""
    written = _IN_SESSION - age
    report = _collect_with_run(
        monkeypatch, lambda *args: "healthy", at=_IN_SESSION,
        planner=lambda since: (_planner_report(),) if written >= since else (),
    )
    assert report["checks"]["planner_heartbeat"] is alive
    assert ("liveness:planner" in {c["key"] for c in report["conditions"]
                                   if c["severity"] == "critical"}) is not alive
    assert report["status"] == ("healthy" if alive else "unhealthy")


def test_only_the_planner_liveness_window_changed():
    assert {role: window.total_seconds() / 60
            for role, window in cloud_healthcheck.ROLE_HEARTBEAT_WINDOWS.items()} == {
        "worker": 10, "planner": 20, "notifier": 10, "advisor": 15, "governor": 30}


def _psql_answer(answer):
    def run(*args):
        if args[:2] != ("docker", "exec"):
            return "healthy"
        if isinstance(answer, Exception):
            raise answer
        return answer
    return run


def test_missing_maturation_pass_row_is_degraded_never_critical(monkeypatch):
    calls = []

    def run(*args):
        calls.append(args)
        return _psql_answer("2026-12-28\n")(*args)

    report = _collect_with_run(monkeypatch, run, at=_IN_SESSION)
    assert report["conditions"] == [{
        "key": "maturation_pass_missing", "severity": "degraded", "sustain_seconds": 0,
        "detail": "no qualifying pass row for session 2026-12-28",
    }]
    assert report["status"] == "degraded" and report["failed"] == ["maturation_pass_recorded"]
    # The alert accepts the condition (key and detail) and never pages it.
    state = cloud_health_alert.HealthAlertState()
    pages = ()
    for minute in range(6 * 60):
        state, _events, keys = cloud_health_alert.step(
            report, state, now=_IN_SESSION + timedelta(minutes=minute))
        pages += keys
    assert pages == () and state.status == "degraded"
    assert state.conditions["maturation_pass_missing"].detail.endswith("2026-12-28")
    # One read of the database, read-only and bounded.
    (call,) = [args for args in calls if args[:2] == ("docker", "exec")]
    options = call[call.index("-e") + 1]
    assert "default_transaction_read_only=on" in options and "statement_timeout=" in options
    assert call[-1] == cloud_healthcheck.MATURATION_PASS_QUERY


def test_recorded_or_dormant_maturation_pass_is_silent(monkeypatch):
    report = _collect_with_run(monkeypatch, _psql_answer("NONE\n"), at=_IN_SESSION)
    assert report["status"] == "healthy" and report["conditions"] == []
    assert "maturation_pass_recorded" not in report["checks"]
    assert report["maturation_pass_missing"] == "NONE"


@pytest.mark.parametrize("answer", [
    subprocess.CalledProcessError(1, "docker"), subprocess.TimeoutExpired("docker", 15),
    OSError("no docker"), UnicodeDecodeError("utf-8", b"x", 0, 1, "bad"),
    "", "ERROR: relation does not exist", "2026-12-28\n2026-12-29",
], ids=["exit", "timeout", "oserror", "decode", "empty", "text", "two_rows"])
def test_a_failed_maturation_pass_check_changes_nothing_else(monkeypatch, answer):
    baseline = _collect_with_run(monkeypatch, _psql_answer("NONE"), at=_IN_SESSION)
    report = _collect_with_run(monkeypatch, _psql_answer(answer), at=_IN_SESSION)
    assert report == {**baseline, "maturation_pass_missing": "UNKNOWN"}


def test_maturation_pass_check_is_skipped_when_postgres_is_unhealthy(monkeypatch):
    def run(*args):
        assert args[:2] != ("docker", "exec")
        return "unhealthy"

    report = _collect_with_run(monkeypatch, run, at=_IN_SESSION)
    assert report["maturation_pass_missing"] == "UNKNOWN"
    assert [c["key"] for c in report["conditions"]] == ["postgres_down"]


def test_maturation_pass_constants_match_the_application():
    from swing_trading_assistant.evaluation_only import SETUP_QUALIFIED_STATUSES
    from swing_trading_assistant.shadow_outcome_states import MATURATION_CRITERION

    assert cloud_healthcheck.MATURATION_PASS_CRITERION == MATURATION_CRITERION
    assert cloud_healthcheck.MATURATION_PASS_STATUSES == SETUP_QUALIFIED_STATUSES
