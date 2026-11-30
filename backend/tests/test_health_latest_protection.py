"""PS-092: health judges transient protection codes by the newest covering cycle.

ABBV, 2026-10-05: the 18:57:17Z worker cycle reported INITIAL_PROTECTION_PENDING
(exit supervision) and EXISTING_INTENT_REQUIRES_ATTENTION (entry recovery that
then placed the stop). The next cycle was healthy, yet the 2-minute health
window kept classifying the older report as critical unprotected_position and
quarantine for ~2 minutes after the stop was in place: a near-miss false page
on every entry.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from test_cloud_healthcheck import _collect_worker_reports

from scripts import cloud_health_alert, cloud_healthcheck

PENDING_CYCLE = {  # 18:57:17Z: the stop goes in during this cycle.
    "mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
    "reason_codes": ["EXISTING_INTENT_REQUIRES_ATTENTION", "INITIAL_PROTECTION_PENDING"],
    "recovered_exits": 1, "exit_states": ["AWAITING_ENTRY_TERMINAL"],
    "exit_application_statuses": ["BLOCKED"],
}
PROTECTED_CYCLE = {  # 18:57:47Z: the exit observes the stop (INITIAL_PROTECTION).
    "mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
    "reason_codes": ["NO_TRIGGERED_PLAN"],
    "recovered_exits": 1, "exit_states": ["INITIAL_PROTECTION"],
    "exit_application_statuses": ["APPLIED"],
}


def _keys(report, severity="critical"):
    return {c["key"] for c in report["conditions"] if c["severity"] == severity}


def test_ps_092_abbv_resolved_pending_protection_no_longer_pages(monkeypatch):
    report = _collect_worker_reports(monkeypatch, [PENDING_CYCLE, PROTECTED_CYCLE])

    assert report["worker_latest_protection_evidence"] == {
        "covering": True, "reason_codes": [],
    }
    assert not _keys(report) & {"unprotected_position", "quarantine"}
    assert report["status"] == "healthy"
    # The older cycle stays in the bounded incident evidence, unchanged.
    assert report["worker_failure_reports"][0]["reason_codes"] == PENDING_CYCLE["reason_codes"]


def test_ps_092_still_unprotected_in_the_newest_cycle_is_critical_immediately(monkeypatch):
    for reports in ([PENDING_CYCLE], [PROTECTED_CYCLE, PENDING_CYCLE],
                    [PENDING_CYCLE, PROTECTED_CYCLE, PENDING_CYCLE]):
        report = _collect_worker_reports(monkeypatch, reports)
        assert {"unprotected_position", "quarantine"} <= _keys(report)
        assert report["status"] == "unhealthy"
        assert next(
            c for c in report["conditions"] if c["key"] == "unprotected_position"
        )["sustain_seconds"] == 0  # No grace period.


@pytest.mark.parametrize("code,key", [
    ("INITIAL_PROTECTION_PENDING", "unprotected_position"),
    ("EXISTING_INTENT_REQUIRES_ATTENTION", "quarantine"),
])
def test_ps_092_each_code_is_judged_on_its_own(monkeypatch, code, key):
    newest = {**PENDING_CYCLE, "reason_codes": [code]}
    report = _collect_worker_reports(monkeypatch, [PENDING_CYCLE, newest])
    assert key in _keys(report)
    other = ({"unprotected_position", "quarantine"} - {key}).pop()
    assert other not in _keys(report)


@pytest.mark.parametrize("newest", [
    # Exit facts missing: the newest cycle cannot prove the position protected.
    {**PROTECTED_CYCLE, "reason_codes": ["EXIT_FACTS_UNAVAILABLE"],
     "exit_application_statuses": ["BLOCKED"]},
    # Failed before or during the cycle: no evidence at all.
    {**PROTECTED_CYCLE, "status": "FAILED_CLOSED", "reason_codes": ["ENTRY_PREFLIGHT_FAILED"]},
    {"mode": "DISABLED", "status": "FAILED_CLOSED", "submission_attempted": False,
     "reason_codes": ["WORKER_CYCLE_FAILED"]},
    # PS-079 deferral is healthy, but entry recovery did not run.
    {**PROTECTED_CYCLE, "reason_codes": ["ENTRY_PREFLIGHT_DEFERRED_EXIT_ACTIONS"]},
    # Untyped code or a status per exit missing.
    {**PROTECTED_CYCLE, "reason_codes": ["SOMETHING_NEW"]},
    {**PROTECTED_CYCLE, "recovered_exits": 2},
])
def test_ps_092_a_non_covering_newest_cycle_keeps_every_report_counting(monkeypatch, newest):
    report = _collect_worker_reports(monkeypatch, [PENDING_CYCLE, newest])
    assert {"unprotected_position", "quarantine"} <= _keys(report)


def test_ps_092_other_unprotected_and_quarantine_codes_keep_any_report_semantics(monkeypatch):
    for code, key in (
        ("UNPROTECTED_POSITION", "unprotected_position"),
        ("PROTECTIVE_ORDER_MISMATCH", "unprotected_position"),
        ("EXISTING_EXIT_QUARANTINED", "quarantine"),
    ):
        older = {**PENDING_CYCLE, "reason_codes": [code]}
        report = _collect_worker_reports(monkeypatch, [older, PROTECTED_CYCLE])
        assert key in _keys(report), code
    quarantined = {**PENDING_CYCLE, "reason_codes": ["INITIAL_PROTECTION_PENDING"],
                   "exit_application_statuses": ["QUARANTINED"]}
    report = _collect_worker_reports(monkeypatch, [quarantined, PROTECTED_CYCLE])
    assert "quarantine" in _keys(report)
    assert "unprotected_position" not in _keys(report)


def test_ps_092_replay_without_evidence_classifies_as_before():
    failure = cloud_healthcheck._worker_failure_summary(PENDING_CYCLE)
    legacy = {"checks": {}, "failed": [], "worker_failure_reports": [failure]}
    assert {"unprotected_position", "quarantine"} <= {
        c["key"] for c in cloud_healthcheck.classify(legacy, now=datetime.now(UTC))
    }
    for evidence in (
        None, {"covering": "yes", "reason_codes": []}, {"covering": True},
        {"covering": True, "reason_codes": ["UNPROTECTED_POSITION"]},
        {"covering": True, "reason_codes": [1]},
        {"covering": True, "reason_codes": [], "extra": 1},
    ):
        report = {**legacy, "worker_latest_protection_evidence": evidence}
        keys = {c["key"] for c in cloud_healthcheck.classify(
            report, now=datetime.now(UTC))}
        assert {"unprotected_position", "quarantine"} <= keys, evidence
    resolved = {**legacy, "worker_latest_protection_evidence": {
        "covering": True, "reason_codes": []}}
    assert not cloud_healthcheck.classify(
        resolved, now=datetime.now(UTC))


def test_ps_092_alert_state_contract_is_unchanged(monkeypatch):
    assert cloud_health_alert.STATE_VERSION == 3  # W-33: cycle page migration
    report = _collect_worker_reports(monkeypatch, [PROTECTED_CYCLE, PENDING_CYCLE])
    for item in report["conditions"]:
        assert cloud_health_alert.SAFE_KEY.fullmatch(item["key"])
    journaled = cloud_health_alert.journal_report(report)
    assert journaled["worker_latest_protection_evidence"] == {
        "covering": True,
        "reason_codes": ["EXISTING_INTENT_REQUIRES_ATTENTION", "INITIAL_PROTECTION_PENDING"],
    }
