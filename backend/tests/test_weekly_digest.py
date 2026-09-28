"""T3 weekly digest: scheduling, dedupe, prod-shaped render, explicit UNKNOWN."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant import weekly_digest as wd
from swing_trading_assistant.notification_policy import NotificationPolicy
from swing_trading_assistant.notifier import PostgresNotificationRepository

SATURDAY_0800_PDT = datetime(2026, 9, 26, 15, 0, tzinfo=UTC)


def test_digest_is_due_saturday_0800_los_angeles_until_sunday_night() -> None:
    assert wd.due_slot(SATURDAY_0800_PDT - timedelta(seconds=1)) is None
    slot = wd.due_slot(SATURDAY_0800_PDT)
    assert slot is not None
    assert slot.iso_week == "2026-W39"
    assert slot.dedupe_key == "digest:2026-W39"
    assert slot.scheduled_at == SATURDAY_0800_PDT
    assert slot.window_start == SATURDAY_0800_PDT - timedelta(days=7)
    assert slot.monday == date(2026, 9, 21)
    sunday_night = datetime(2026, 9, 28, 6, 59, tzinfo=UTC)  # Sun 23:59 PDT
    assert wd.due_slot(sunday_night) == slot
    assert wd.due_slot(sunday_night + timedelta(minutes=2)) is None  # Monday: skipped
    assert wd.due_slot(datetime(2026, 9, 24, 18, tzinfo=UTC)) is None  # Thursday
    assert slot.source_id == wd.slot_for_week(2026, 39).source_id


def test_digest_schedule_follows_pacific_daylight_saving() -> None:
    winter = wd.slot_for_week(2026, 48)  # Sat 2026-11-28, PST
    assert winter.scheduled_at == datetime(2026, 11, 28, 16, 0, tzinfo=UTC)
    # Window spanning the Nov 1 change is still exactly Sat 08:00 -> Sat 08:00 local.
    fall = wd.slot_for_week(2026, 45)
    assert fall.window_start == datetime(2026, 10, 31, 15, 0, tzinfo=UTC)
    assert fall.scheduled_at == datetime(2026, 11, 7, 16, 0, tzinfo=UTC)


def _sessions() -> list[dict[str, Any]]:
    days = [date(2026, 9, 14) + timedelta(days=offset) for offset in range(12)]
    return [
        {"session_date": day.isoformat(), "close_at": f"{day.isoformat()}T20:00:00+00:00"}
        for day in days if day.weekday() < 5
    ]


def _prod_shaped_runner(**overrides: Any) -> Any:
    """Rows shaped exactly like psql JSON output from production (synthetic values)."""
    stop = "117.67"
    fills = [
        {"plan_id": "p-closed", "symbol": "MSFT", "purpose": "ENTRY", "broker_order_id": "o1",
         "broker_fill_id": "f1", "quantity": 20, "price": 120.00,
         "executed_at": "2026-09-15T14:00:00+00:00", "initial_stop": stop},
        {"plan_id": "p-closed", "symbol": "MSFT", "purpose": "EXIT_SUBMIT_MARKET_SELL",
         "broker_order_id": "o2", "broker_fill_id": "f2", "quantity": 10, "price": 123.50,
         "executed_at": "2026-09-22T15:00:00+00:00", "initial_stop": stop},
        {"plan_id": "p-closed", "symbol": "MSFT", "purpose": "ENSURE_PROTECTIVE_STOP",
         "broker_order_id": "o3", "broker_fill_id": "f3", "quantity": 10, "price": 121.00,
         "executed_at": "2026-09-24T16:00:00+00:00", "initial_stop": stop},
        # Duplicate observation of the same broker fill must not double count.
        {"plan_id": "p-closed", "symbol": "MSFT", "purpose": "ENSURE_PROTECTIVE_STOP",
         "broker_order_id": "o3", "broker_fill_id": "f3", "quantity": 10, "price": 121.00,
         "executed_at": "2026-09-24T16:00:00+00:00", "initial_stop": stop},
        {"plan_id": "p-nvda", "symbol": "NVDA", "purpose": "ENTRY", "broker_order_id": "o4",
         "broker_fill_id": "f4", "quantity": 29, "price": 224.990345,
         "executed_at": "2026-09-25T13:45:00+00:00", "initial_stop": "215.10"},
    ]
    tables: dict[str, Any] = {
        wd.SESSIONS_SQL: _sessions(),
        wd.BENCHMARK_SQL: [
            {"symbol": "SPY", "session_date": "2026-09-18", "close": 761.69,
             "ingested_at": "2026-09-18T23:56:27+00:00"},
            {"symbol": "SPY", "session_date": "2026-09-25", "close": 771.35,
             "ingested_at": "2026-09-25T21:02:07+00:00"},
            {"symbol": "QQQ", "session_date": "2026-09-18", "close": 721.45,
             "ingested_at": "2026-09-18T23:56:27+00:00"},
            {"symbol": "QQQ", "session_date": "2026-09-25", "close": 744.50,
             "ingested_at": "2026-09-25T21:02:07+00:00"},
        ],
        wd.FILLS_SQL: fills,
        wd.CLOSED_SQL: [{"plan_id": "p-closed", "closed_at": "2026-09-24T16:00:05+00:00"}],
        wd.INTENT_COUNTS_SQL: [
            {"state": "FILLED", "events": 2}, {"state": "PROTECTED", "events": 2},
        ],
        wd.EXIT_COUNTS_SQL: [
            {"phase": "CLOSED", "events": 1, "discrepancies": 0},
            {"phase": "INITIAL_PROTECTION", "events": 1, "discrepancies": 0},
        ],
        wd.POSITIONS_SQL: [
            {"broker_observed_at": "2026-09-26T14:59:00+00:00", "symbol": "NVDA",
             "quantity": 29, "average_entry": 224.990345, "current_price": 224.05,
             "market_value": 6497.45},
            {"broker_observed_at": "2026-09-26T14:59:00+00:00", "symbol": "JNJ",
             "quantity": 22, "average_entry": 268.30, "current_price": 271.22,
             "market_value": 5966.84},
        ],
        wd.ACTIVE_PLANS_SQL: [
            {"plan_id": "p-nvda", "symbol": "NVDA", "has_lifecycle": True,
             "exit_policy": "conditional-hold-v1", "exit_phase": "INITIAL_PROTECTION"},
        ],
        wd.HYPOTHESES_SQL: [{"total": 2, "executable": 0}],
        wd.TRIALS_SQL: [
            {"status": "INCOMPLETE", "promotable": False,
             "reason_codes": '["INSUFFICIENT_TRADES", "DIAGNOSTIC_NON_PROMOTABLE"]'},
            {"status": "INCOMPLETE", "promotable": False, "reason_codes": ["INSUFFICIENT_TRADES"]},
        ],
        wd.SHADOW_PROGRAMS_SQL: [],
        wd.SHADOW_ASSESSMENTS_SQL: [],
        wd.ACTIVATIONS_SQL: [
            {"action": "EXPERIMENTAL", "version": "research-conditional-hold-v1",
             "reason_codes": ["OWNER_AUTHORIZED_UNPROVEN_PAPER_RESEARCH"],
             "occurred_at": "2026-09-22T01:04:38+00:00"},
            {"action": "EXPERIMENTAL", "version": "research-shallow-pullback-v1",
             "reason_codes": ["OWNER_AUTHORIZED_UNPROVEN_PAPER_RESEARCH"],
             "occurred_at": "2026-09-08T17:27:44+00:00"},
        ],
        wd.LEARNING_HEALTH_SQL: [{
            "created_at": "2026-09-25T21:04:19+00:00", "signal_session": "2026-09-25",
            "learning_health": json.dumps({
                "status": "WAITING", "wait_reasons": ["RESEARCH_COHORT_WINDOW_INCOMPLETE"],
                "next_condition": "Five complete recent current-strategy cohorts.",
                "as_of": "2026-09-25T21:04:19+00:00",
                "stages": {
                    "last_analysis_at": "2026-09-25T21:04:19+00:00",
                    "last_hypothesis_at": "2026-09-24T21:05:00+00:00",
                    "last_trial_at": "2026-09-24T22:00:00+00:00",
                    "last_shadow_program_at": None,
                    "last_promotion_at": None,
                },
            }),
        }],
        wd.DIAGNOSTICS_SQL: [
            {"action": "EXECUTION_DIAGNOSTIC_FAILED_CLOSED", "events": 3, "distinct_codes": 1},
        ],
        wd.STARVATION_SQL: [{"status": "NOT_STARVED", "assessments": 5}],
        wd.EMAILS_SQL: [{"source_type": "PAPER_STRATEGY_ACTIVATION", "sent": 1}],
    }
    tables.update(overrides)
    equity = {
        datetime(2026, 9, 18, 20, tzinfo=UTC): "99785.86",
        datetime(2026, 9, 25, 20, tzinfo=UTC): "99909.41",
    }

    def run(sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        if sql == wd.EQUITY_SQL:
            if "equity" in overrides:
                return overrides["equity"]  # type: ignore[no-any-return]
            value = equity.get(params["at"])
            return [] if value is None else [{
                "equity": value,
                "broker_observed_at": (params["at"] - timedelta(minutes=1)).isoformat(),
            }]
        return list(tables.get(sql, []))

    return run


def _incident_log(tmp_path: Path) -> Path:
    path = tmp_path / "health-incidents.jsonl"
    records = [
        {"event": "INCIDENT_OPENED", "incident_id": "i1", "root_cause": "liveness:notifier",
         "severity": "critical", "started_at": "2026-09-22T13:38:00Z",
         "recorded_at": "2026-09-22T13:41:00Z"},
        {"event": "INCIDENT_RESOLVED", "incident_id": "i1", "root_cause": "liveness:notifier",
         "severity": "critical", "started_at": "2026-09-22T13:38:00Z",
         "ended_at": "2026-09-23T05:05:00Z", "recorded_at": "2026-09-23T05:10:00Z"},
        {"event": "INCIDENT_OPENED", "incident_id": "i2", "root_cause": "worker_execution",
         "severity": "degraded", "started_at": "2026-09-25T14:00:00Z",
         "recorded_at": "2026-09-25T14:03:00Z"},
        {"event": "STALE_DATA_DAILY", "day": "2026-09-24", "entries_deferred": 2,
         "exits_deferred": 1, "entry_skipped_cycles": 14, "exit_skipped_cycles": 3,
         "max_entry_deferral_seconds": 95.5, "max_exit_deferral_seconds": 31.0,
         "recorded_at": "2026-09-25T04:00:00Z"},
        {"event": "INCIDENT_OPENED", "incident_id": "old", "root_cause": "postgres_down",
         "severity": "critical", "recorded_at": "2026-09-10T00:00:00Z"},
        {"event": "INCIDENT_RESOLVED", "incident_id": "old", "root_cause": "postgres_down",
         "severity": "critical", "recorded_at": "2026-09-10T01:00:00Z"},
    ]
    path.write_text("\n".join(json.dumps(item) for item in records) + "\nnot-json\n")
    return path


# T3b made the digest and routine sources OFF by default; the digest is kept for
# re-enabling via config, with routine sources aggregated as under T3.
T3_DIGEST_KEYS = (
    "INTENT_ROUTINE", "EXIT_ROUTINE", "DIAGNOSTIC_EARLY_REPLAY",
    "DIAGNOSTIC_EVIDENCE_FAILURE", "DIAGNOSTIC_EXECUTION_STARVATION",
)
T3_POLICY = NotificationPolicy.from_overrides(
    [(key, "DIGEST") for key in T3_DIGEST_KEYS] + [("WEEKLY_DIGEST", "IMMEDIATE")]
)


def test_render_from_prod_shaped_fixture(tmp_path: Path) -> None:
    slot = wd.slot_for_week(2026, 39)
    facts = wd.collect_digest_facts(
        _prod_shaped_runner(), slot=slot, incident_log=_incident_log(tmp_path), policy=T3_POLICY,
    )
    subject, body = wd.render_weekly_digest(facts)
    assert subject == "[Swing Paper] Weekly digest — 2026-W39"
    expected = [
        "Window: close 2026-09-18 → close 2026-09-25 (5 sessions).",
        "Paper equity: 99,785.86 → 99,909.41 (+123.55, +0.12%).",
        "SPY: 761.69 → 771.35 (+1.27%); Paper vs SPY: -1.14 pp.",
        "QQQ: 721.45 → 744.50 (+3.19%); Paper vs QQQ: -3.07 pp.",
        # MSFT: 10 x (123.50 - 120) + 10 x (121 - 120) = +45.00, duplicate fill ignored.
        "Realized P&L (gross, 2 exit fills this window): +45.00.",
        "Unrealized P&L (snapshot 2026-09-26 14:59Z): +36.97 across 2 position(s).",
        "Opened: 1: NVDA 2026-09-25.",
        # R = 45 / (20 x (120 - 117.67)) = 0.9657
        "  MSFT closed 2026-09-24 16:00Z: +0.97R, +45.00",
        "Order-intent events: FILLED=2, PROTECTED=2.",
        "Exit phases (first occurrence): CLOSED=1, INITIAL_PROTECTION=1; with discrepancies: 0.",
        "  NVDA: qty 29 @ 224.99 → 224.05, unrealized -27.27; held 1 sessions; "
        "exit conditional-hold-v1 (INITIAL_PROTECTION)",
        "  JNJ: qty 22 @ 268.30 → 271.22, unrealized +64.24; held UNKNOWN; exit UNKNOWN",
        "Latest authority event: EXPERIMENTAL research-conditional-hold-v1 at 2026-09-22 01:04Z.",
        "Hypotheses: 2 new (0 executable).",
        "Trials: 2 (INCOMPLETE=2); promotable 0; top reasons INSUFFICIENT_TRADES×2, "
        "DIAGNOSTIC_NON_PROMOTABLE×1.",
        "Shadow programs: none; assessments this week: none.",
        "Learning status: WAITING as of 2026-09-25T21:04:19+00:00; "
        "waiting on: RESEARCH_COHORT_WINDOW_INCOMPLETE.",
        "Last stages: analysis 2026-09-25T21:04; hypothesis 2026-09-24T21:05; trial "
        "2026-09-24T22:00; shadow never; promotion never; rollback/freeze never.",
        "Incidents opened: 2 (critical/P1 1); resolved: 1.",
        "  resolved liveness:notifier [critical]: 2026-09-22T13:38:00Z → 2026-09-23T05:05:00Z",
        "Open at digest time: worker_execution.",
        "Stale-data skips (1 day roll-ups): entries deferred 2, exits deferred 1; skipped "
        "cycles entry 14 / exit 3; max deferral entry 96s / exit 31s.",
        "Evidence-collection failures: 3 (1 distinct codes).",
        "Execution-starvation assessments: NOT_STARVED=5.",
        "Emails sent this window: 1 (PAPER_STRATEGY_ACTIVATION=1).",
    ]
    for line in expected:
        assert line in body.splitlines(), line
    assert "Activations this week: 1:" in body
    assert "research-shallow-pullback-v1" not in body.split("Activations this week")[1]
    assert len(body) < 6000


def test_missing_inputs_render_explicit_unknown_never_zero_or_fabricated() -> None:
    slot = wd.slot_for_week(2026, 39)
    empty: Any = lambda sql, params: []  # noqa: E731
    facts = wd.collect_digest_facts(empty, slot=slot, incident_log=None)
    _, body = wd.render_weekly_digest(facts)
    assert "Equity / benchmarks: UNKNOWN (NO_COMPLETED_SESSION_PAIR)." in body
    assert "Unrealized P&L: UNKNOWN (NO_COMPLETE_POSITION_SNAPSHOT)." in body
    assert "Incidents: UNKNOWN (INCIDENT_LOG_NOT_CONFIGURED)." in body
    assert "Stale-data skips: UNKNOWN (INCIDENT_LOG_NOT_CONFIGURED)." in body
    assert "Latest authority event: UNKNOWN." in body
    assert "Waiting reason: UNKNOWN (no learning-health record)." in body

    runner = _prod_shaped_runner(**{wd.BENCHMARK_SQL: [], "equity": []})
    _, body = wd.render_weekly_digest(wd.collect_digest_facts(
        runner, slot=slot, incident_log=Path("/nonexistent/health-incidents.jsonl"),
    ))
    assert "Paper equity: UNKNOWN → UNKNOWN (UNKNOWN, UNKNOWN)." in body
    assert "SPY: UNKNOWN → UNKNOWN (UNKNOWN); Paper vs SPY: UNKNOWN." in body
    assert "Incidents: UNKNOWN (INCIDENT_LOG_MISSING)." in body


def test_digest_sections_honor_off_policy() -> None:
    policy = NotificationPolicy.from_overrides([
        *[(key, "DIGEST") for key in T3_DIGEST_KEYS],
        ("INTENT_ROUTINE", "OFF"), ("DIAGNOSTIC_EARLY_REPLAY", "OFF"),
    ])
    facts = wd.collect_digest_facts(
        _prod_shaped_runner(), slot=wd.slot_for_week(2026, 39), policy=policy,
    )
    _, body = wd.render_weekly_digest(facts)
    assert "Order-intent events: not tracked (policy OFF)." in body
    assert "Early-replay diagnostics: not tracked (policy OFF)." in body
    assert "Exit phases (first occurrence): CLOSED=1" in body


def test_closed_trade_with_incoherent_fills_reports_reason_not_a_number() -> None:
    runner = _prod_shaped_runner(**{wd.FILLS_SQL: [
        {"plan_id": "p-closed", "symbol": "MSFT", "purpose": "ENTRY", "broker_order_id": "o1",
         "broker_fill_id": "f1", "quantity": 20, "price": 120.0,
         "executed_at": "2026-09-15T14:00:00+00:00", "initial_stop": "117.67"},
    ]})
    facts = wd.collect_digest_facts(runner, slot=wd.slot_for_week(2026, 39))
    _, body = wd.render_weekly_digest(facts)
    assert "  MSFT closed 2026-09-24 16:00Z: R UNKNOWN (PAPER_PERFORMANCE_NO_EXIT_FILLS)" in body


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires migrated local PostgreSQL",
)
def test_pg_weekly_digest_enqueues_once_per_iso_week(tmp_path: Path) -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection:
            outer = connection.begin()
            try:
                factory = sessionmaker(
                    bind=connection, class_=Session, join_transaction_mode="create_savepoint",
                )
                # Every digest query must run against the real migrated schema.
                repository = PostgresNotificationRepository(
                    factory, health_incident_log=_incident_log(tmp_path), policy=T3_POLICY,
                )
                recipient = uuid.uuid4().hex * 2
                week = wd.slot_for_week(2031, 3)
                args = {"recipient_hash": recipient, "not_before": week.window_start}
                assert repository.enqueue_weekly_digest(
                    **args, now=week.scheduled_at - timedelta(minutes=1)) == 0
                assert repository.enqueue_weekly_digest(**args, now=week.scheduled_at) == 1
                assert repository.enqueue_weekly_digest(
                    **args, now=week.scheduled_at + timedelta(hours=3)) == 0
                row = connection.execute(text(
                    "SELECT source_type, priority, subject, body, state FROM notification_outbox"
                    " WHERE dedupe_key = :key"
                ), {"key": "digest:2031-W03"}).mappings().one()
                assert row["source_type"] == "WEEKLY_DIGEST"
                assert row["priority"] == "P2" and row["state"] == "PENDING"
                assert row["subject"] == "[Swing Paper] Weekly digest — 2031-W03"
                assert "一、业绩 PERFORMANCE" in row["body"]
                off = PostgresNotificationRepository(factory)  # T3b default: digest OFF
                later = wd.slot_for_week(2031, 4)
                assert off.enqueue_weekly_digest(
                    recipient_hash=recipient, not_before=week.window_start,
                    now=later.scheduled_at) == 0
            finally:
                outer.rollback()
    finally:
        engine.dispose()
