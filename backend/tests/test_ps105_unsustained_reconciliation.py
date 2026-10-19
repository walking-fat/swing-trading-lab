"""PS-105: an unsustained reconciliation-only mismatch is a degraded sample.

PS-100 debounces ``reconciliation_mismatch`` (critical, 600 s, 3 consecutive
checks) before an incident or page, but the sample itself turned ``unhealthy``
on the first check. One fill-time MISMATCH checkpoint (2026-10-19 13:30:51Z and
17:56:24Z, CLEAR ~35 s later) therefore made next-session acceptance fail. Now
the sample is ``degraded`` (warning ``reconciliation_mismatch``) until the
incident opens under the unchanged sustain rule, then ``unhealthy`` as before.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts import cloud_healthcheck
from scripts.cloud_health_alert import (
    DEBOUNCE_CHECKS,
    HealthAlertState,
    run,
    sample_status,
    step,
)

NOW = datetime(2026, 10, 19, 13, 30, 10, tzinfo=UTC)  # In session (09:30 ET).
NOT_CLEAR = ["RECONCILIATION_NOT_CLEAR", "BOOTSTRAP_NOT_CLEAR"]
CLEAN = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
         "reason_codes": ["NO_PENDING_PLAN"]}
FILL_BLIP = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
             "reason_codes": ["NO_PENDING_PLAN", "KNOWN_TERMINAL_RECENT_ORDERS_INCOMPLETE",
                              *NOT_CLEAR]}
IDLE_MISMATCH = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
                 "reason_codes": ["NO_PENDING_PLAN", "UNKNOWN_RECENT_ORDERS_PRESENT",
                                  *NOT_CLEAR]}


def _health(*cycles: dict[str, object]) -> dict[str, object]:
    report: dict[str, object] = {
        "checks": {"worker_heartbeat": True, "worker_execution_health": not cycles},
        "failed": ["worker_execution_health"] if cycles else [],
        "session_open": True,
        "worker_failure_reports": [
            cloud_healthcheck._worker_failure_summary(item) for item in cycles
        ],
    }
    conditions = cloud_healthcheck.classify(report, now=NOW)
    report["conditions"] = conditions
    report["warnings"] = cloud_healthcheck.health_warnings(conditions)
    report["status"] = cloud_healthcheck.health_status(conditions)
    return report


def _drive(reports):
    """Per check: (sample status, warnings, page, incident events)."""
    state = HealthAlertState()
    out = []
    for index, report in enumerate(reports):
        state, events, page = step(report, state, now=NOW + timedelta(minutes=index))
        sample = sample_status(report, state)
        state = replace(state, conditions={  # As ``run`` does once the P1 is sent.
            key: replace(value, notified=True) if key in page else value
            for key, value in state.conditions.items()
        })
        out.append((sample["status"], sample["warnings"], page,
                    [(e["event"], e["root_cause"]) for e in events]))
    return out


def test_one_cycle_fill_blip_is_a_degraded_sample_without_incident() -> None:
    blip = _health(FILL_BLIP)
    condition = blip["conditions"][0]
    # Incident debounce input unchanged: critical, 600 s.
    assert (condition["key"], condition["severity"], condition["sustain_seconds"]) == (
        "reconciliation_mismatch", "critical", 600)
    assert condition["until_sustained"] is True
    assert blip["status"] == "degraded"
    assert blip["warnings"] == ["reconciliation_mismatch"]
    results = _drive([blip] * 2 + [_health()] * 10)
    assert [status for status, *_ in results] == ["degraded"] * 2 + ["healthy"] * 10
    assert all(page == () and events == [] for _, _, page, events in results)


@pytest.mark.parametrize("failure", [FILL_BLIP, IDLE_MISMATCH])
def test_sustained_mismatch_turns_unhealthy_and_pages_exactly_as_before(failure) -> None:
    results = _drive([_health(failure)] * 13)
    # The incident opens at the 11th check (>= 3 checks and 600 s since first seen).
    assert [status for status, *_ in results] == ["degraded"] * 10 + ["unhealthy"] * 3
    assert [page for _, _, page, _ in results] == [()] * 10 + [
        ("reconciliation_mismatch",), (), ()]
    assert results[10][3] == [("INCIDENT_OPENED", "reconciliation_mismatch")]
    assert results[10][1] == [] and results[9][1] == ["reconciliation_mismatch"]


def test_open_incident_keeps_the_sample_unhealthy_through_a_short_absence() -> None:
    results = _drive([_health(IDLE_MISMATCH)] * 11 + [_health()] + [_health(IDLE_MISMATCH)])
    assert [status for status, *_ in results][10:] == ["unhealthy", "healthy", "unhealthy"]
    assert results[12][2] == ()  # Same incident: no second page.


@pytest.mark.parametrize("cycles", [
    # Same cycle: a reconciliation code and another failure reason.
    ({**FILL_BLIP, "reason_codes": [*FILL_BLIP["reason_codes"], "EXIT_REPLACE_PENDING"]},),
    ({**FILL_BLIP, "status": "FAILED_CLOSED"},),
    ({**FILL_BLIP, "reason_codes": [*FILL_BLIP["reason_codes"], "UNPROTECTED_POSITION"]},),
    ({**FILL_BLIP, "exit_application_statuses": ["QUARANTINED"]},),
    # The window also holds a mixed cycle.
    (FILL_BLIP, {**IDLE_MISMATCH, "reason_codes": [
        *IDLE_MISMATCH["reason_codes"], "EXIT_REQUIRED_BLOCKED"]}),
])
def test_mixed_reasons_keep_todays_unhealthy_sample(cycles) -> None:
    report = _health(*cycles)
    condition = next(c for c in report["conditions"] if c["key"] == "reconciliation_mismatch")
    assert (condition["severity"], condition["sustain_seconds"]) == ("critical", 600)
    assert "until_sustained" not in condition
    assert report["status"] == "unhealthy"
    assert _drive([report])[0][0] == "unhealthy"


def test_reconciliation_only_beside_another_critical_stays_unhealthy() -> None:
    report = _health(FILL_BLIP)
    report["checks"] = {**report["checks"], "postgres_healthy": False}
    report["conditions"] = cloud_healthcheck.classify(report, now=NOW)
    assert cloud_healthcheck.health_status(report["conditions"]) == "unhealthy"


def test_other_sustained_criticals_are_unchanged() -> None:
    for key, sustain in (("api_unready", 600), ("required_exit_blocked", 900)):
        condition = cloud_healthcheck.condition(key, "critical",
                                                sustain=timedelta(seconds=sustain))
        assert "until_sustained" not in condition
        assert cloud_healthcheck.health_status([condition]) == "unhealthy"


# --- replay: 2026-10-19 13:30-13:32Z through collect_health and run ------------


CYCLES = [  # (worker cycle time, report): ~35 s cadence, one MISMATCH at 13:30:51Z.
    (datetime(2026, 10, 19, 13, 29, 41, tzinfo=UTC), CLEAN),
    (datetime(2026, 10, 19, 13, 30, 16, tzinfo=UTC), CLEAN),
    (datetime(2026, 10, 19, 13, 30, 51, tzinfo=UTC), FILL_BLIP),
    *[(datetime(2026, 10, 19, 13, 31, 26, tzinfo=UTC) + timedelta(seconds=35 * i), CLEAN)
      for i in range(12)],
]


def _collect(monkeypatch, at: datetime) -> dict[str, object]:
    def recent(name, *, since="2m", diagnostics=None, until=None):
        if name != cloud_healthcheck.CONTAINERS["worker"]:
            return ({"mode": "PLAN_ONLY", "status": "IDLE"},)
        floor = datetime.fromisoformat(since)
        ceiling = datetime.fromisoformat(until) if until else at
        return tuple(dict(report) for when, report in CYCLES if floor <= when <= ceiling)

    monkeypatch.setattr(cloud_healthcheck, "_container_running", lambda name: True)
    monkeypatch.setattr(cloud_healthcheck, "_run", lambda *args: "healthy")
    monkeypatch.setattr(cloud_healthcheck, "_api_ready", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_recent_backup", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_benchmark_dividends_fresh", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_container_environment", lambda name: {})
    monkeypatch.setattr(cloud_healthcheck, "_gates_match", lambda role, env: True)
    monkeypatch.setattr(cloud_healthcheck, "_recent_reports", recent)
    original = cloud_healthcheck._runtime_report_healthy
    monkeypatch.setattr(cloud_healthcheck, "_runtime_report_healthy", lambda role, value: (
        original(role, value) if role == "worker" else True
    ))
    return cloud_healthcheck.collect_health(now=at)


def test_replay_2026_10_19_fill_blip_passes_as_degraded(monkeypatch, tmp_path: Path) -> None:
    state_file = tmp_path / "state" / "health.json"
    delivered = []
    samples = []
    for minute in range(7):  # Checks 13:30:30Z .. 13:36:30Z.
        at = datetime(2026, 10, 19, 13, 30, 30, tzinfo=UTC) + timedelta(minutes=minute)
        output, code = run(
            env_file=tmp_path / ".env.notification", state_file=state_file,
            event_file=tmp_path / "state" / "events.jsonl", now=at,
            collect=lambda at=at: _collect(monkeypatch, at),
            deliver=lambda config, decision: delivered.append(decision),
            ping=lambda url: None,
        )
        samples.append((output["health"]["status"], output["health"]["warnings"],
                        output["health"]["failed"], output["incident_status"], code))
    blip = ("degraded", ["reconciliation_mismatch"], ["worker_execution_health"], "degraded", 0)
    clear = ("healthy", [], [], "healthy", 0)
    # 13:31:30Z and 13:32:30Z classify the 13:30:51Z cycle (2-minute window).
    assert samples == [clear, blip, blip] + [clear] * 4
    assert delivered == []
    log = state_file.parent / "health-incidents.jsonl"
    assert not log.exists() or [json.loads(line) for line in log.read_text().splitlines()] == []
    assert DEBOUNCE_CHECKS == 3
