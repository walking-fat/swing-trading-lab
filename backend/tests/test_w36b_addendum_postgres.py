"""W-36 B addendum (section 14) on PostgreSQL: E1 reported only, E2 from the owner anchor.

Each test pins RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION itself (through `_research_release`,
then overridden where the switch must be off) and rolls everything back.
"""

from __future__ import annotations

import os
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text
from test_w36b_guard_pause_postgres import (
    EVENTS,
    T0,
    _count,
    _guard_event,
    _observe_equity,
    _research_release,
    _resume_not_before,
    _seed_plans,
    _trip,
)

from swing_trading_assistant.notifier import PostgresNotificationRepository
from swing_trading_assistant.strategy import paper_autopilot, promotion
from swing_trading_assistant.strategy.promotion import RESEARCH_PARAMETERS, RESEARCH_VERSION

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL",
)

TRIPPED_AT = datetime(2055, 2, 2, 19, tzinfo=UTC)
E2_AUDITS = (
    "SELECT count(*) FROM audit_events WHERE action IN "
    "('PAPER_RUNTIME_GUARD_PAUSED', 'PAPER_RUNTIME_GUARD_TRIP_FROZEN')"
)
# 20 closes, mean -0.0625 R, no five-loss run, cumulative fall 3 R: v1 runtime guards pass.
E1_WINDOW = [Decimal("1"), Decimal("-1"), Decimal("-1"), Decimal("0.75")] * 5


def _latest_metrics(connection: object) -> dict[str, object]:
    value = connection.execute(text(  # type: ignore[attr-defined]
        "SELECT metrics FROM paper_strategy_runtime_assessments "
        "ORDER BY created_at DESC LIMIT 1")).scalar_one()
    assert isinstance(value, dict)
    return value


def test_pg_a_trigger_and_e2_together_freeze_for_the_owner_not_a_trip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _research_release(monkeypatch) as (connection, factory, governor, version_id):
        _observe_equity(connection, T0 + timedelta(hours=1), equity=91000)
        result = _trip(connection, governor, version_id, signal_session=date(2055, 1, 28),
                       first_close=T0 + timedelta(hours=2), at=T0 + timedelta(days=1))
        assert (result.action, result.reason_codes) == (
            "FROZEN",
            (paper_autopilot.ROLLBACK_EQUITY_REASON, promotion.PAUSE_TRIGGER_REASON))
        assert _count(connection, E2_AUDITS) == 0
        with factory() as session:
            assert promotion._performance_trips_since_authorization(
                session, strategy_version_id=version_id) == 0
        later = governor.reconcile(now=T0 + timedelta(days=30))
        assert later.reason_codes == (promotion.FROZEN_AWAITING_OWNER_REACTIVATION,)


def test_pg_b_e2_breach_during_a_pause_with_recovery_needs_the_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _research_release(monkeypatch) as (connection, factory, governor, version_id):
        paused = _trip(connection, governor, version_id, signal_session=date(2055, 1, 28),
                       first_close=T0 + timedelta(hours=1), at=TRIPPED_AT)
        assert paused.reason_codes[0] == promotion.RUNTIME_GUARD_TIMED_PAUSE
        resume_at = _resume_not_before(connection)
        _observe_equity(connection, TRIPPED_AT + timedelta(days=1), equity=91000)
        _observe_equity(connection, TRIPPED_AT + timedelta(days=2), equity=100000)
        ended = governor.reconcile(now=TRIPPED_AT + timedelta(days=3))
        assert (ended.status, ended.action, ended.reason_codes) == (
            "COMPLETE", "FROZEN",
            (paper_autopilot.ROLLBACK_EQUITY_REASON,
             promotion.RUNTIME_GUARD_PAUSE_ENDED_OWNER_FREEZE))
        event = _guard_event(connection, promotion.GUARD_PAUSE_OWNER_FREEZE_AUDIT_ACTION)
        assert event["equity_drawdown_anchor"] == T0.isoformat()
        assert Decimal(event["equity_drawdown_since_anchor"]) == Decimal("0.09")
        events = _count(connection, EVENTS)
        for now in (resume_at, resume_at + timedelta(days=1)):
            held = governor.reconcile(now=now)
            assert held.reason_codes == (promotion.FROZEN_AWAITING_OWNER_REACTIVATION,)
        assert _count(connection, EVENTS) == events
        assert _count(connection, "SELECT count(*) FROM paper_strategy_activation_events "
                                  "WHERE reason_codes @> "
                                  "'[\"PAPER_RUNTIME_GUARD_AUTOMATIC_RESUME\"]'") == 0
        assert PostgresNotificationRepository(factory).enqueue_strategy_activation_events(
            recipient_hash="0" * 64, not_before=TRIPPED_AT - timedelta(seconds=1),
            now=resume_at,
        ) == 2
        subjects = [row[0] for row in connection.execute(text(
            "SELECT subject FROM notification_outbox "
            "WHERE source_type='PAPER_STRATEGY_ACTIVATION' ORDER BY created_at, id"))]
        assert any("account drawdown during pause" in subject for subject in subjects)
        # The owner can still re-activate it.
        request = {"approval_reference": "owner-w36b-e2",
                   "expected_version": RESEARCH_VERSION,
                   "expected_parameter_hash": RESEARCH_PARAMETERS.parameter_hash}
        assert governor.reactivate_frozen_release(
            now=resume_at + timedelta(days=2), **request).status == "READY"


def test_pg_c_unknown_e2_defers_the_resume_once_per_session_and_reasons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _research_release(monkeypatch, equity=False) as (
        connection, _factory, governor, version_id,
    ):
        # An observation before the anchor: the 15 % measure is known, E2 is not.
        _observe_equity(connection, T0 - timedelta(hours=1))
        _trip(connection, governor, version_id, signal_session=date(2055, 1, 28),
              first_close=T0 + timedelta(hours=1), at=TRIPPED_AT)
        resume_at = _resume_not_before(connection)
        for now in (resume_at, resume_at + timedelta(minutes=15)):
            deferred = governor.reconcile(now=now)
            assert deferred.status == "DEFERRED"
            assert promotion.RESUME_EQUITY_DRAWDOWN_UNKNOWN in deferred.reason_codes
            assert paper_autopilot.ACCOUNT_DRAWDOWN_UNKNOWN_REASON not in deferred.reason_codes
        assert _count(connection, "SELECT count(*) FROM audit_events WHERE action = "
                                  f"'{promotion.GUARD_RESUME_DEFERRED_AUDIT_ACTION}'") == 1
        _observe_equity(connection, resume_at + timedelta(minutes=20))
        resumed = governor.reconcile(now=resume_at + timedelta(minutes=30))
        assert (resumed.status, resumed.action) == ("COMPLETE", "EXPERIMENTAL")


def _seed_prior_version_mean(connection: object, factory: object, plans: int = 10) -> None:
    with factory() as session:  # type: ignore[operator]
        active = promotion._latest_activation(session)
    assert active is not None
    _seed_plans(connection, active["prior_strategy_version_id"],  # type: ignore[arg-type]
                signal_session=date(2054, 12, 1), first_close=T0 - timedelta(days=30),
                values=[Decimal("0.5")] * plans)


def test_pg_d_e1_level_is_reported_without_a_freeze(monkeypatch: pytest.MonkeyPatch) -> None:
    with _research_release(monkeypatch) as (connection, factory, governor, version_id):
        _seed_prior_version_mean(connection, factory)
        result = _trip(connection, governor, version_id, signal_session=date(2055, 1, 28),
                       first_close=T0 + timedelta(hours=1), at=T0 + timedelta(days=1),
                       values=E1_WINDOW)
        assert result.action is None and result.assessment_status == "INSUFFICIENT"
        metrics = _latest_metrics(connection)
        assert metrics["average_below_base_rule"] == promotion.E1_REPORT_ONLY_MARKER
        assert (metrics["window_closed_trades"], metrics["base_closed_trades"]) == (20, 10)
        assert Decimal(str(metrics["average_r_gap_to_base"])) == Decimal("-0.5625")
        assert metrics["average_below_base_level_reached"] is True
        assert metrics["equity_drawdown_anchor"] == T0.isoformat()


def test_pg_f_switch_off_e1_still_freezes_at_twenty_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _research_release(monkeypatch) as (connection, factory, governor, version_id):
        monkeypatch.setattr(promotion, "RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION", date.max)
        _seed_prior_version_mean(connection, factory)
        result = _trip(connection, governor, version_id, signal_session=date(2055, 1, 28),
                       first_close=T0 + timedelta(hours=1), at=T0 + timedelta(days=1),
                       values=E1_WINDOW)
        assert (result.action, result.reason_codes) == (
            "FROZEN", (paper_autopilot.ROLLBACK_AVERAGE_R_REASON,))
        metrics = _latest_metrics(connection)
        assert metrics["policy_version"] == "paper-runtime-rollback-v1"
        assert "average_below_base_rule" not in metrics


def test_pg_g_e2_anchor_survives_an_automatic_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    with _research_release(monkeypatch) as (connection, factory, governor, version_id):
        _trip(connection, governor, version_id, signal_session=date(2055, 1, 28),
              first_close=T0 + timedelta(hours=1), at=TRIPPED_AT)
        resume_at = _resume_not_before(connection)
        # 7.5 % before the pause ended: below the 8 % limit, the resume passes.
        _observe_equity(connection, TRIPPED_AT + timedelta(days=1), equity=92500)
        resumed = governor.reconcile(now=resume_at)
        assert resumed.status == "COMPLETE"
        # 8.5 % from the owner anchor after the resume; measured from the resume row
        # it would be 0 %, so the old drawdown must still count.
        _observe_equity(connection, resume_at + timedelta(hours=1), equity=91500)
        with factory() as session:
            assert promotion._account_drawdown(session, since=resume_at) == Decimal("0")
        frozen = governor.reconcile(now=resume_at + timedelta(hours=2))
        assert (frozen.action, frozen.reason_codes) == (
            "FROZEN", (paper_autopilot.ROLLBACK_EQUITY_REASON,))
        metrics = _latest_metrics(connection)
        assert metrics["equity_drawdown_anchor"] == T0.isoformat()
        assert Decimal(str(metrics["equity_drawdown_since_anchor"])) == Decimal("0.085")
