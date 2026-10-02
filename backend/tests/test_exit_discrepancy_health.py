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
    assert cloud_health_alert.STATE_VERSION == 2
    assert cloud_health_alert.SAFE_KEY.fullmatch("exit_discrepancy_not_recorded_closed")
