"""T2 host alert policy: per-root-cause debounce, one P1 per incident, no P2/repeat."""

from __future__ import annotations

import json
import smtplib
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_cloud_healthcheck import _diagnostic

from scripts.cloud_health_alert import (
    CLEAR_CHECKS,
    CYCLE_PAGE_AFTER,
    DEBOUNCE_CHECKS,
    EMAIL_SUBJECT_PREFIX,
    AlertDecision,
    HealthAlertState,
    build_decision,
    deadman_ping,
    load_state,
    run,
    save_state,
    stale_data_rollover,
    step,
)
from scripts.cloud_healthcheck import condition
from swing_trading_assistant.notifier import EMAIL_SUBJECT_PREFIX as NOTIFIER_PREFIX

NOW = datetime(2042, 1, 2, 3, tzinfo=UTC)


def _report(*conditions: dict[str, object], **extra: object) -> dict[str, object]:
    status = ("unhealthy" if any(c["severity"] == "critical" for c in conditions)
              else "degraded" if conditions else "healthy")
    return {"status": status, "checks": {}, "failed": [], "conditions": list(conditions),
            **extra}


def _critical(key: str = "liveness:worker", sustain: int = 0) -> dict[str, object]:
    return condition(key, "critical", sustain=timedelta(seconds=sustain), detail="d")


def _degraded(key: str = "worker_execution") -> dict[str, object]:
    return condition(key, "degraded")


def _drive(reports, *, start=NOW, state=None, spacing=timedelta(minutes=1)):
    state = state or HealthAlertState()
    pages, events = [], []
    for index, report in enumerate(reports):
        state, more, page = step(report, state, now=start + spacing * index)
        pages.append(page)
        events.extend(more)
    return state, pages, events


def test_p1_only_after_three_consecutive_checks_and_only_once() -> None:
    state, pages, events = _drive([_report(_critical())] * 10)
    assert DEBOUNCE_CHECKS == 3
    assert pages[:2] == [(), ()]
    assert pages[2] == ("liveness:worker",)
    assert [e["event"] for e in events] == ["INCIDENT_OPENED"]
    assert events[0]["started_at"] == "2042-01-02T03:00:00Z"
    # Delivery marks the incident notified; no hourly repeat afterwards.
    state = replace(state, conditions={
        key: replace(value, notified=True) for key, value in state.conditions.items()
    })
    state, pages, _ = _drive([_report(_critical())] * 120, start=NOW + timedelta(minutes=10),
                             state=state)
    assert all(page == () for page in pages)


def test_flapping_condition_never_pages_and_gap_resets_debounce() -> None:
    flapping = [_report(_critical()), _report(_critical()), _report()] * 5
    _, pages, events = _drive(flapping)
    assert all(page == () for page in pages) and events == []
    # A host-timer gap (> 3 min) breaks consecutiveness before an incident opens.
    state, pages, _ = _drive([_report(_critical())] * 2)
    state, pages, _ = _drive([_report(_critical())], start=NOW + timedelta(minutes=10),
                             state=state)
    assert pages == [()]


def test_debounce_is_per_root_cause_not_per_failed_check_set() -> None:
    changing = [
        _report(_critical("liveness:worker")),
        _report(_critical("liveness:worker"), _critical("postgres_down")),
        _report(_critical("liveness:worker"), _degraded()),
    ]
    _, pages, events = _drive(changing)
    assert pages[2] == ("liveness:worker",)
    assert [e["root_cause"] for e in events] == ["liveness:worker"]


def test_sustain_window_delays_reconciliation_incident() -> None:
    rec = _critical("reconciliation_mismatch", sustain=600)
    _, pages, _ = _drive([_report(rec)] * 11)
    assert pages[:10] == [()] * 10
    assert pages[10] == ("reconciliation_mismatch",)


def test_resolution_is_recorded_not_emailed_after_five_clear_checks() -> None:
    reports = [_report(_critical())] * 3 + [_report()] * CLEAR_CHECKS
    state, pages, events = _drive(reports)
    assert [e["event"] for e in events] == ["INCIDENT_OPENED", "INCIDENT_RESOLVED"]
    resolved = events[1]
    assert resolved["ended_at"] == "2042-01-02T03:02:00Z"
    assert resolved["started_at"] == "2042-01-02T03:00:00Z"
    assert state.conditions == {} and state.status == "healthy"
    assert all(page == () for page in pages[3:])


def test_short_absence_keeps_incident_open_without_new_email() -> None:
    reports = [_report(_critical())] * 3 + [_report()] * 2 + [_report(_critical())] * 3
    state, pages, events = _drive(reports)
    assert [e["event"] for e in events] == ["INCIDENT_OPENED"]
    assert pages.count(("liveness:worker",)) >= 1
    assert state.status == "unhealthy"


def test_degraded_conditions_are_logged_for_digest_but_never_page() -> None:
    state, pages, events = _drive([_report(_degraded())] * 6 + [_report()] * CLEAR_CHECKS)
    assert all(page == () for page in pages)
    assert [(e["event"], e["severity"]) for e in events] == [
        ("INCIDENT_OPENED", "degraded"), ("INCIDENT_RESOLVED", "degraded"),
    ]


def test_decision_is_status_only_four_lines() -> None:
    report = _report(_critical("auth_failure:alpaca_paper"), execution_diagnostics=[
        _diagnostic(observed_at=(NOW - timedelta(minutes=3)).isoformat(), symbol="OLD"),
        _diagnostic(reason="UNTRUSTED_SECRET"), _diagnostic(error="SECRET", quote_age_ms=9000),
        _diagnostic(reason="CYCLE_COMPLETE"),
    ])
    state, pages, _ = _drive([report] * 3, start=NOW - timedelta(minutes=2))
    decision = build_decision(report, state, pages[-1], now=NOW)
    assert decision is not None and decision.priority == "P1"
    assert decision.subject == "[Swing] UNHEALTHY \u2014 auth_failure:alpaca_paper"
    lines = decision.body.splitlines()
    assert lines[0] == "Status: UNHEALTHY"
    assert lines[1].startswith("Root cause: auth_failure:alpaca_paper (")
    assert lines[2].startswith("Since: 2042-01-02 02:58 UTC (2042-01-01 18:58 PST)")
    assert lines[3] == (
        "Open a new Claude Code session in the repo and run the swing-release skill (health)."
    )
    assert len(lines) == 4
    assert "SECRET" not in decision.body and "XOM" not in decision.body
    assert build_decision(report, state, (), now=NOW) is None


def test_stale_data_counters_roll_into_the_incident_log_once_per_day() -> None:
    day1 = {"day": "2042-01-01", "entries_deferred": 2, "max_entry_deferral_seconds": 95.0}
    day2 = {"day": "2042-01-02", "entries_deferred": 0}
    state, events = stale_data_rollover(_report(stale_data=day1), HealthAlertState(), now=NOW)
    assert events == []
    state, events = stale_data_rollover(_report(stale_data=day1), state, now=NOW)
    assert events == []
    state, events = stale_data_rollover(_report(stale_data=day2), state, now=NOW)
    assert [e["event"] for e in events] == ["STALE_DATA_DAILY"]
    assert events[0]["entries_deferred"] == 2 and events[0]["day"] == "2042-01-01"


def test_run_sends_one_email_per_incident_and_writes_incident_log(tmp_path: Path) -> None:
    env_file = tmp_path / ".env.notification"
    state_file = tmp_path / "state" / "health.json"
    event_file = tmp_path / "state" / "events.jsonl"
    _env(env_file)
    delivered: list[AlertDecision] = []

    def deliver(_: Mapping[str, str], decision: AlertDecision) -> None:
        delivered.append(decision)

    actions, statuses = [], []
    for minute in range(10):
        output, status = run(
            env_file=env_file, state_file=state_file, event_file=event_file,
            now=NOW + timedelta(minutes=minute), collect=lambda: _report(_critical()),
            deliver=deliver,
        )
        actions.append(output["notification_action"])
        statuses.append(status)
    assert actions == ["NONE", "NONE", "P1_EMAIL_SENT"] + ["NONE"] * 7
    assert statuses[:2] == [0, 0] and statuses[2:] == [1] * 8
    assert len(delivered) == 1
    assert state_file.stat().st_mode & 0o777 == 0o600
    event = json.loads(event_file.read_text())
    assert event["action"] == "P1_EMAIL_SENT"
    assert event["root_causes"] == ["liveness:worker"]
    assert "hidden-app-password" not in event_file.read_text()
    for minute in range(10, 10 + CLEAR_CHECKS):
        output, status = run(
            env_file=env_file, state_file=state_file, event_file=event_file,
            now=NOW + timedelta(minutes=minute), collect=lambda: _report(), deliver=deliver,
        )
    assert status == 0 and output["incident_status"] == "healthy"
    assert len(delivered) == 1  # Resolution is recorded, never emailed.
    log = [json.loads(line) for line in (state_file.parent / "health-incidents.jsonl")
           .read_text().splitlines()]
    assert [(e["event"], e["root_cause"]) for e in log] == [
        ("INCIDENT_OPENED", "liveness:worker"), ("INCIDENT_RESOLVED", "liveness:worker"),
    ]


@pytest.mark.parametrize("failure", [
    smtplib.SMTPAuthenticationError(535, b"5.7.8 SECRET owner@example.com"),
    smtplib.SMTPServerDisconnected("SECRET"),
])
def test_delivery_failure_retries_after_cooldown_without_duplicate_email(tmp_path, failure):
    env_file = tmp_path / ".env.notification"
    _env(env_file)
    attempts: list[AlertDecision] = []
    fail = True

    def deliver(_config, decision):
        attempts.append(decision)
        if fail:
            raise failure

    def tick(minute):
        return run(env_file=env_file, state_file=tmp_path / "state.json",
                   event_file=tmp_path / "events.jsonl", now=NOW + timedelta(minutes=minute),
                   collect=lambda: _report(_critical()), deliver=deliver)

    for minute in range(3):
        output, _ = tick(minute)
    assert output["notification_action"] == "FAILED" and len(attempts) == 1
    assert "SECRET" not in json.dumps(output)
    assert load_state(tmp_path / "state.json").delivery_retry_after == "2042-01-02T03:17:00Z"
    for minute in range(3, 17):
        output, _ = tick(minute)
        assert output["notification_action"] == "DEFERRED"
    fail = False
    output, _ = tick(17)
    assert output["notification_action"] == "P1_EMAIL_SENT" and len(attempts) == 2
    output, _ = tick(18)
    assert output["notification_action"] == "NONE" and len(attempts) == 2
    log = (tmp_path / "health-incidents.jsonl").read_text()
    assert "NOTIFICATION_FAILED" in log and "SECRET" not in log


def test_malformed_report_or_collector_error_becomes_runtime_condition(tmp_path) -> None:
    env_file = tmp_path / ".env.notification"
    _env(env_file)

    def broken():
        raise OSError("SECRET")

    output, status = run(env_file=env_file, state_file=tmp_path / "s.json",
                         event_file=tmp_path / "e.jsonl", now=NOW, collect=broken,
                         deliver=lambda *_: None)
    assert status == 0  # Debounced; sustain window is 10 minutes.
    assert [c["key"] for c in output["health"]["conditions"]] == ["healthcheck_runtime"]
    assert output["health"]["conditions"][0]["sustain_seconds"] == 600
    assert "SECRET" not in json.dumps(output)
    output, _ = run(env_file=env_file, state_file=tmp_path / "s.json",
                    event_file=tmp_path / "e.jsonl", now=NOW + timedelta(minutes=1),
                    collect=lambda: {"status": "healthy", "conditions": [{"key": "x\ny"}]},
                    deliver=lambda *_: None)
    assert [c["key"] for c in output["health"]["conditions"]] == ["healthcheck_runtime"]


def test_state_round_trip_and_pre_t2_state_is_reset(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    state, _, _ = _drive([_report(_critical())] * 3)
    save_state(path, state)
    assert load_state(path) == state
    path.write_text(json.dumps({"status": "unhealthy", "failed": ["worker_heartbeat"],
                                "last_failure_email_at": "2042-01-02T03:00:00Z"}))
    assert load_state(path) == HealthAlertState()
    bad = json.loads(json.dumps({"version": 2, "updated_at": None, "conditions": {
        "x": {"severity": "fatal", "first_seen_at": "2042-01-02T03:00:00Z",
              "last_seen_at": "2042-01-02T03:00:00Z", "consecutive": 1}}}))
    path.write_text(json.dumps(bad))
    with pytest.raises(ValueError):
        load_state(path)


def test_host_alert_uses_the_short_owner_prefix() -> None:
    assert EMAIL_SUBJECT_PREFIX == "[Swing]"
    assert NOTIFIER_PREFIX == "[Swing Paper]"  # Paper lifecycle mail (OFF by default).


def test_deadman_ping_hourly_and_suppressed_during_critical_incident() -> None:
    calls: list[str] = []
    url = "https://hc-ping.com/abc"
    state = HealthAlertState()
    state, action = deadman_ping(state, url=None, now=NOW, ping=calls.append)
    assert action == "DISABLED" and calls == []
    state, action = deadman_ping(state, url=url, now=NOW, ping=calls.append)
    assert action == "SENT" and calls == [url]
    state, action = deadman_ping(state, url=url, now=NOW + timedelta(minutes=59),
                                 ping=calls.append)
    assert action == "NOT_DUE" and len(calls) == 1
    state, action = deadman_ping(state, url=url, now=NOW + timedelta(hours=1),
                                 ping=calls.append)
    assert action == "SENT" and len(calls) == 2

    def boom(_: str) -> None:
        raise TimeoutError("slow")

    state, action = deadman_ping(state, url=url, now=NOW + timedelta(hours=2), ping=boom)
    assert action == "FAILED"
    unhealthy, _, _ = _drive([_report(_critical())] * 3)
    assert unhealthy.status == "unhealthy"
    _, action = deadman_ping(unhealthy, url=url, now=NOW + timedelta(hours=5), ping=calls.append)
    assert action == "SUPPRESSED_INCIDENT" and len(calls) == 2


def test_run_pings_deadman_from_env_file_and_persists_timestamp(tmp_path: Path) -> None:
    env_file = tmp_path / "env"
    env_file.write_text("DEADMAN_PING_URL=https://hc-ping.com/xyz\n")
    calls: list[str] = []
    for minute in (0, 1):
        output, status = run(
            env_file=env_file, state_file=tmp_path / "state.json",
            event_file=tmp_path / "events.jsonl", now=NOW + timedelta(minutes=minute),
            collect=lambda: _report(), deliver=lambda *_: None, ping=calls.append,
        )
        assert status == 0
    assert calls == ["https://hc-ping.com/xyz"]
    assert output["deadman_ping"] == "NOT_DUE"
    assert load_state(tmp_path / "state.json").deadman_pinged_at == "2042-01-02T03:00:00Z"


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



@pytest.mark.parametrize("override", ["digest", "OFF"])
def test_health_policy_override_cannot_defer_a_critical_page_and_log_is_mirrored(
    tmp_path: Path, override: str,
) -> None:
    """T12: HEALTH_INCIDENT is IMMEDIATE-only; a stale DIGEST/OFF line is ignored."""
    env_file = tmp_path / ".env.notification"
    _env(env_file)
    env_file.write_text(
        env_file.read_text() + f"NOTIFICATION_POLICY_HEALTH_INCIDENT={override}\n")
    state_file = tmp_path / "state" / "health.json"
    delivered: list[AlertDecision] = []
    actions = []
    for minute in range(5):
        output, _ = run(
            env_file=env_file, state_file=state_file, event_file=tmp_path / "e.jsonl",
            now=NOW + timedelta(minutes=minute), collect=lambda: _report(_critical()),
            deliver=lambda _config, decision: delivered.append(decision),
        )
        actions.append(output["notification_action"])
    assert "POLICY_DIGEST" not in actions
    assert len(delivered) == 1
    mirror = state_file.parent / "digest-share" / "health-incidents.jsonl"
    assert mirror.read_text() == (state_file.parent / "health-incidents.jsonl").read_text()
    assert mirror.stat().st_mode & 0o777 == 0o644
    assert mirror.parent.stat().st_mode & 0o777 == 0o755
    assert json.loads(mirror.read_text().splitlines()[0])["event"] == "INCIDENT_OPENED"


# Owner decision 2026-11-30: a degraded cycle:<role> incident open 4 h pages once.

def _notify(state: HealthAlertState, keys: tuple[str, ...]) -> HealthAlertState:
    """What run() does after a delivered P1 mail."""
    return replace(state, conditions={
        key: replace(value, notified=True) if key in keys else value
        for key, value in state.conditions.items()
    })


def _drive_notifying(reports, *, start=NOW, state=None, spacing=timedelta(minutes=1)):
    state = state or HealthAlertState()
    pages = []
    for index, report in enumerate(reports):
        state, _, page = step(report, state, now=start + spacing * index)
        pages.append(page)
        state = _notify(state, page)
    return state, pages


def test_degraded_cycle_incident_pages_once_after_four_hours() -> None:
    assert timedelta(hours=4) == CYCLE_PAGE_AFTER
    cycle = _report(_degraded("cycle:governor"))
    # Opens at minute 2 (3-check debounce); 3h59m later it still has not paged.
    state, pages = _drive_notifying([cycle] * (2 + 239 + 1))
    assert state.conditions["cycle:governor"].opened_at == "2042-01-02T03:02:00Z"
    assert all(page == () for page in pages)
    assert state.status == "degraded"
    state, pages = _drive_notifying([cycle], start=NOW + timedelta(minutes=242), state=state)
    assert pages == [("cycle:governor",)]
    decision = build_decision(cycle, state, pages[0], now=NOW + timedelta(minutes=242))
    assert decision is not None
    assert decision.subject == "[Swing] UNHEALTHY \u2014 cycle:governor"
    assert "cycle:governor (role cycle failing every run for 4 hours or more)" in decision.body
    # No repeat while it stays open; the host is still only degraded.
    state, pages = _drive_notifying([cycle] * 600, start=NOW + timedelta(minutes=243),
                                    state=state)
    assert all(page == () for page in pages)
    assert state.status == "degraded"


def test_cycle_incident_reopened_after_resolution_pages_again_after_four_hours() -> None:
    cycle = _report(_degraded("cycle:planner"))
    state, pages = _drive_notifying([cycle] * 243)
    assert pages.count(("cycle:planner",)) == 1
    state, _, events = _drive([_report()] * CLEAR_CHECKS, start=NOW + timedelta(minutes=243),
                              state=state)
    assert [e["event"] for e in events] == ["INCIDENT_RESOLVED"]
    assert state.conditions == {}
    start = NOW + timedelta(minutes=243 + CLEAR_CHECKS)
    state, pages = _drive_notifying([cycle] * 243, start=start, state=state)
    assert pages[:242] == [()] * 242 and pages[242] == ("cycle:planner",)


def test_other_degraded_causes_never_page_even_after_ten_hours() -> None:
    reports = [_report(_degraded("worker_execution"), _degraded("benchmark_dividends_stale"),
                       _degraded("worker_cycle_failed_closed"))] * 600
    _, pages = _drive_notifying(reports)
    assert all(page == () for page in pages)


def test_critical_paging_is_unchanged_beside_a_cycle_incident() -> None:
    both = _report(_critical(), _degraded("cycle:advisor"))
    state, pages = _drive_notifying([both] * 10)
    assert pages[2] == ("liveness:worker",)
    assert all(page == () for index, page in enumerate(pages) if index != 2)
    assert state.status == "unhealthy"


def test_v2_state_with_an_old_open_cycle_incident_pages_once(tmp_path: Path) -> None:
    """v2 opened degraded incidents as notified; the first v3 run pages once."""
    state_file = tmp_path / "state" / "health.json"
    state_file.parent.mkdir()
    opened = "2042-01-01T07:00:00Z"  # 20 h before NOW.

    def incident(severity: str, notified: bool) -> dict[str, object]:
        return {"severity": severity, "first_seen_at": opened,
                "last_seen_at": "2042-01-02T02:59:00Z", "consecutive": 1000, "absent": 0,
                "incident_id": "11111111-1111-1111-1111-111111111111",
                "opened_at": opened, "notified": notified, "detail": ""}

    state_file.write_text(json.dumps({
        "version": 2, "updated_at": "2042-01-02T02:59:00Z", "delivery_retry_after": None,
        "stale_data": None, "deadman_pinged_at": None, "conditions": {
            "cycle:notifier": incident("degraded", True),
            "worker_execution": incident("degraded", True),
        },
    }))
    loaded = load_state(state_file)
    assert loaded.conditions["cycle:notifier"].notified is False
    assert loaded.conditions["worker_execution"].notified is True
    env_file = tmp_path / ".env.notification"
    _env(env_file)
    env_file.write_text(env_file.read_text() + "DEADMAN_PING_URL=https://hc-ping.com/xyz\n")
    delivered: list[AlertDecision] = []
    pings: list[str] = []
    report = _report(_degraded("cycle:notifier"), _degraded("worker_execution"))
    actions = []
    for minute in range(3):
        output, status = run(
            env_file=env_file, state_file=state_file, event_file=tmp_path / "e.jsonl",
            now=NOW + timedelta(minutes=minute), collect=lambda: report,
            deliver=lambda _config, decision: delivered.append(decision), ping=pings.append,
        )
        actions.append(output["notification_action"])
        # Degraded, not unhealthy: exit 0 and the dead-man heartbeat keeps running.
        assert status == 0 and output["incident_status"] == "degraded"
    assert actions == ["P1_EMAIL_SENT", "NONE", "NONE"]
    assert [d.incident_keys for d in delivered] == [("cycle:notifier",)]
    assert pings == ["https://hc-ping.com/xyz"]
    saved = json.loads(state_file.read_text())
    assert saved["version"] == 3
    assert saved["conditions"]["cycle:notifier"]["notified"] is True
    # The paged v3 state reloads as notified (no migration on v3).
    assert load_state(state_file).conditions["cycle:notifier"].notified is True
