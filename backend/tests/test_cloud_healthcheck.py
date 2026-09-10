import pytest

from scripts import cloud_healthcheck
from scripts.cloud_healthcheck import (
    _gates_match,
    _runtime_report_healthy,
    _worker_heartbeat_current,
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
def test_collect_health_separates_liveness_without_clearing_data_failure(
    monkeypatch, running, report, expected_failed,
):
    worker = cloud_healthcheck.CONTAINERS["worker"]
    original_runtime_check = _runtime_report_healthy
    monkeypatch.setattr(
        cloud_healthcheck, "_container_running", lambda name: running or name != worker
    )
    monkeypatch.setattr(cloud_healthcheck, "_run", lambda *args: "healthy")
    monkeypatch.setattr(cloud_healthcheck, "_api_ready", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_recent_backup", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_container_environment", lambda name: {})
    monkeypatch.setattr(cloud_healthcheck, "_gates_match", lambda role, env: True)
    monkeypatch.setattr(cloud_healthcheck, "_latest_report", lambda name, **kwargs: report)
    monkeypatch.setattr(
        cloud_healthcheck, "_recent_reports",
        lambda name, **kwargs: () if report is None else (report,),
    )
    monkeypatch.setattr(cloud_healthcheck, "_runtime_report_healthy", lambda role, value: (
        original_runtime_check(role, value) if role == "worker" else True
    ))
    result = cloud_healthcheck.collect_health()
    assert result["failed"] == expected_failed
    assert result["status"] == ("unhealthy" if expected_failed else "healthy")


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
        if args[:2] == ("docker", "logs"):
            assert args == ("docker", "logs", "--since", "2m", worker)
            return "\n".join(json.dumps(report) for report in reports)
        return "healthy"

    monkeypatch.setattr(cloud_healthcheck, "_run", run)
    monkeypatch.setattr(cloud_healthcheck, "_container_running", lambda name: True)
    monkeypatch.setattr(cloud_healthcheck, "_api_ready", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_recent_backup", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_container_environment", lambda name: {})
    monkeypatch.setattr(cloud_healthcheck, "_gates_match", lambda role, env: True)
    monkeypatch.setattr(cloud_healthcheck, "_latest_report", lambda name, **kwargs: healthy)
    original_check = _runtime_report_healthy
    monkeypatch.setattr(cloud_healthcheck, "_runtime_report_healthy", lambda role, value: (
        original_check(role, value) if role == "worker" else True
    ))
    result = cloud_healthcheck.collect_health()
    assert result["checks"]["worker_heartbeat"] is True
    assert result["failed"] == ["worker_execution_health"]
    assert result["status"] == "unhealthy"
    assert sum(args[:2] == ("docker", "logs") for args in calls) == 1
    # Recovery is possible only after the failed cycle leaves the overlap window.
    reports[:] = [healthy, healthy]
    assert cloud_healthcheck.collect_health()["status"] == "healthy"
    reports.clear()
    assert cloud_healthcheck.collect_health()["failed"] == [
        "worker_execution_health", "worker_heartbeat",
    ]


def test_advisor_has_analysis_only_authority() -> None:
    expected = {
        "ADVISOR_ANALYSIS_ENABLED": "true",
        "STRATEGY_HYPOTHESIS_ENABLED": "true",
        "OPENAI_RESEARCH_ENABLED": "true",
        "PROVIDER_CONNECTIVITY_ENABLED": "false",
        "PAPER_ORDER_SUBMISSION_ENABLED": "false",
        "LIVE_EXECUTION_ENABLED": "false",
    }
    assert _gates_match("advisor", expected)
    assert not _gates_match("advisor", {**expected, "PAPER_ORDER_SUBMISSION_ENABLED": "true"})
    assert not _gates_match("advisor", {**expected, "STRATEGY_HYPOTHESIS_ENABLED": "false"})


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
        "APP_ENV": "paper",
        "PROVIDER_CONNECTIVITY_ENABLED": "true",
        "PAPER_ORDER_SUBMISSION_ENABLED": "true",
        "LIVE_EXECUTION_ENABLED": "false",
    }
    assert _gates_match("worker", expected)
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
