"""PS-086: a sustained unrecordable exit discrepancy pages like a blocked required exit."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from scripts import cloud_health_alert, cloud_healthcheck
from scripts.cloud_health_alert import DEBOUNCE_CHECKS, HealthAlertState, build_decision, step

NOW = datetime(2042, 1, 2, 3, tzinfo=UTC)


def _worker(*codes: str, status: str = "BLOCKED") -> dict[str, object]:
    return {
        "mode": "PAPER",
        "status": status,
        "submission_attempted": False,
        "reason_codes": list(codes),
        "exit_application_statuses": ["BLOCKED"],
    }


def _classify(summary: dict[str, object], *, session_open: bool) -> dict[str, dict]:
    report = {
        "checks": {},
        "failed": [],
        "worker_failure_reports": [summary],
        "session_open": session_open,
    }
    return {item["key"]: item for item in cloud_healthcheck.classify(report, now=NOW)}


def test_ps_086_codes_are_known_vocabulary_not_unknown():
    summary = cloud_healthcheck._worker_failure_summary(
        _worker(
            "UNPROTECTED_POSITION",
            "EXIT_DISCREPANCY_NOT_RECORDED",
            "EXIT_DISCREPANCY_AUDIT_FAILED",
            "ENTRY_PREFLIGHT_DEFERRED_EXIT_ACTIONS",
        )
    )
    assert summary["reason_codes"] == [
        "UNPROTECTED_POSITION",
        "EXIT_DISCREPANCY_NOT_RECORDED",
        "EXIT_DISCREPANCY_AUDIT_FAILED",
        "ENTRY_PREFLIGHT_DEFERRED_EXIT_ACTIONS",
    ]


def test_ps_086_unrecorded_discrepancy_is_critical_after_15_minutes_in_session():
    summary = cloud_healthcheck._worker_failure_summary(
        _worker("EXIT_DISCREPANCY_NOT_RECORDED")
    )
    conditions = _classify(summary, session_open=True)
    condition = conditions["exit_discrepancy_not_recorded"]
    assert condition["severity"] == "critical"
    assert condition["sustain_seconds"] == 15 * 60
    assert condition["detail"] == "EXIT_DISCREPANCY_NOT_RECORDED"
    # Typed cause: not an untyped worker failure as well.
    assert "worker_execution" not in conditions


def test_ps_086_outside_the_session_it_only_degrades():
    summary = cloud_healthcheck._worker_failure_summary(
        _worker("EXIT_DISCREPANCY_NOT_RECORDED")
    )
    conditions = _classify(summary, session_open=False)
    assert conditions["exit_discrepancy_not_recorded_closed"]["severity"] == "degraded"
    assert "exit_discrepancy_not_recorded" not in conditions


def test_ps_086_companion_unprotected_position_stays_immediately_critical():
    summary = cloud_healthcheck._worker_failure_summary(
        _worker("UNPROTECTED_POSITION", "EXIT_DISCREPANCY_NOT_RECORDED")
    )
    conditions = _classify(summary, session_open=True)
    assert conditions["unprotected_position"]["sustain_seconds"] == 0
    assert conditions["exit_discrepancy_not_recorded"]["severity"] == "critical"


@pytest.mark.parametrize("minutes,paged", [(14, False), (15, True)])
def test_ps_086_host_alert_pages_only_after_the_sustain_window(minutes, paged):
    summary = cloud_healthcheck._worker_failure_summary(
        _worker("EXIT_DISCREPANCY_NOT_RECORDED")
    )
    report = {
        "checks": {},
        "failed": [],
        "worker_failure_reports": [summary],
        "session_open": True,
    }
    report["conditions"] = cloud_healthcheck.classify(report, now=NOW)
    state = HealthAlertState()
    pages: list[tuple[str, ...]] = []
    for index in range(minutes + 1):
        state, _, page = step(report, state, now=NOW + timedelta(minutes=index))
        pages.append(page)
    assert minutes + 1 >= DEBOUNCE_CHECKS
    assert (pages[-1] == ("exit_discrepancy_not_recorded",)) is paged
    assert all(page == () for page in pages[:-1])
    if paged:
        decision = build_decision(
            report, state, pages[-1], now=NOW + timedelta(minutes=minutes)
        )
        assert decision is not None
        assert "exit journal" in decision.body
    # Host-script compatibility: unchanged state format, key passes SAFE_KEY.
    assert cloud_health_alert.STATE_VERSION == 3  # W-33: cycle page migration
    assert cloud_health_alert.SAFE_KEY.fullmatch("exit_discrepancy_not_recorded_closed")


def _deferral(*exit_codes: str, statuses=("APPLIED",), states=("RUNNER_STOP_PENDING",)):
    return {
        "mode": "PAPER",
        "status": "BLOCKED",
        "submission_attempted": False,
        "reason_codes": ["ENTRY_PREFLIGHT_DEFERRED_EXIT_ACTIONS", *exit_codes],
        "exit_states": list(states),
        "exit_application_statuses": list(statuses),
        "recovered_exits": len(states),
    }


@pytest.mark.parametrize(
    "report",
    [
        _deferral("EXISTING_EXIT_ACTION_CHAIN_ADVANCED"),
        _deferral("EXISTING_EXIT_REQUIRES_ATTENTION", states=("FIRST_REDUCTION_PENDING",)),
        _deferral(
            "EXISTING_EXIT_ACTION_CHAIN_ADVANCED",
            statuses=("APPLIED", "APPLIED"),
            states=("RUNNER", "PROTECTION_RESTORE_PENDING"),
        ),
    ],
)
def test_ps_079_deferral_beside_applied_exit_progress_is_healthy(report):
    assert cloud_healthcheck._runtime_report_healthy("worker", report)


@pytest.mark.parametrize(
    "report",
    [
        _deferral("EXISTING_EXIT_ACTION_CHAIN_ADVANCED", statuses=("BLOCKED",)),
        _deferral("EXISTING_EXIT_ACTION_CHAIN_ADVANCED", states=("QUARANTINED",)),
        _deferral("EXIT_PROTECTION_RECOVERY_CRITICAL"),
        _deferral("NO_TRIGGERED_PLAN"),
        {**_deferral(), "required_exit_actions": [{"symbol": "AAPL"}]},
        {**_deferral(), "reason_codes": ["EXISTING_EXIT_ACTION_CHAIN_ADVANCED",
                                         "ENTRY_PREFLIGHT_DEFERRED_EXIT_ACTIONS"]},
    ],
)
def test_ps_079_deferral_with_any_other_cause_is_not_healthy(report):
    assert not cloud_healthcheck._runtime_report_healthy("worker", report)


def test_existing_exit_chain_advanced_is_known_and_only_degraded():
    report = _deferral("EXISTING_EXIT_ACTION_CHAIN_ADVANCED", statuses=("BLOCKED",))
    summary = cloud_healthcheck._worker_failure_summary(report)
    assert "UNKNOWN" not in summary["reason_codes"]
    conditions = _classify(summary, session_open=True)
    assert set(conditions) == {"worker_execution"}
    assert conditions["worker_execution"]["severity"] == "degraded"
