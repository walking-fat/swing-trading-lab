"""W-36 amendment B: the Paper runtime guard as a timed pause (unit tests, no database).

PROPOSED, not approved: the rule ships behind RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION.
Every test pins that switch itself, so the suite passes with the placeholder date
and with a real date.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest

from swing_trading_assistant import explain as ex
from swing_trading_assistant import notifier, plan_only_runtime
from swing_trading_assistant.notifier import render_strategy_activation_email
from swing_trading_assistant.strategy import paper_autopilot, promotion
from swing_trading_assistant.strategy.promotion import (
    PostgresPaperStrategyGovernor,
    RuntimeAssessment,
)

VERSION = "research-conditional-hold-v1"
PARAMETER_HASH = "c" * 64
VERSION_ID = uuid.UUID(int=7)
PRIOR_ID = uuid.UUID(int=3)
PAUSE_ID = uuid.UUID(int=0xF0F0)
NOW = datetime(2056, 3, 6, 16, tzinfo=UTC)


@pytest.fixture
def rule_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(promotion, "RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION", date(2000, 1, 3))


@pytest.fixture
def rule_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(promotion, "RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION", date.max)


# --- fakes ----------------------------------------------------------------------------


class _Mappings:
    def __init__(self, rows: tuple[dict[str, Any], ...]) -> None:
        self._rows = rows

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter(self._rows)

    def one_or_none(self) -> dict[str, Any] | None:
        assert len(self._rows) <= 1
        return self._rows[0] if self._rows else None


class _Result:
    def __init__(self, *, scalar: object = None, rows: tuple[dict[str, Any], ...] = ()) -> None:
        self._scalar, self._rows = scalar, rows

    def scalar_one(self) -> object:
        return self._scalar

    def mappings(self) -> _Mappings:
        return _Mappings(self._rows)


class _AssessmentSession:
    """Answers the window, resume and trade queries of `_assess_promoted_release`."""

    def __init__(
        self, rows: tuple[dict[str, Any], ...], *, window: datetime | None = None,
        resume: dict[str, Any] | None = None,
    ) -> None:
        self.rows, self.window, self.resume = rows, window, resume
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, statement: object, params: dict[str, Any]) -> _Result:
        sql = str(statement)
        self.calls.append((sql, params))
        if "max(occurred_at)" in sql:
            return _Result(scalar=self.window)
        if "resume_signal_session" in sql:
            return _Result(rows=() if self.resume is None else (self.resume,))
        return _Result(rows=self.rows)


def _plan_rows(
    values: list[Decimal], *, start: datetime = NOW - timedelta(days=40),
    partial_every: int = 0,
) -> tuple[dict[str, Any], ...]:
    """Closed plans entered at 100 with a stop at 95: realized R = (exit - 100) / 5.

    With `partial_every` > 0, every such plan fills its entry in two parts and
    exits in two parts; it is still one plan.
    """
    rows: list[dict[str, Any]] = []
    for number, r_value in enumerate(values):
        plan = uuid.UUID(int=1000 + number)
        closed = start + timedelta(hours=number)
        exit_price = Decimal("100") + Decimal("5") * r_value
        partial = partial_every > 0 and number % partial_every == 0
        fills = (
            [("ENTRY", "100", "6"), ("ENTRY", "100", "4"),
             ("EXIT_SUBMIT_MARKET_SELL", str(exit_price), "4"),
             ("EXIT_SUBMIT_STOP_SELL", str(exit_price), "6")]
            if partial else
            [("ENTRY", "100", "10"), ("EXIT_SUBMIT_MARKET_SELL", str(exit_price), "10")]
        )
        for index, (purpose, price, quantity) in enumerate(fills):
            rows.append({
                "trade_plan_id": plan, "initial_stop": Decimal("95"),
                "lifecycle_closed_at": closed,
                "fill_id": uuid.uuid5(plan, f"{purpose}:{index}"),
                "broker": "ALPACA_PAPER", "quantity": Decimal(quantity),
                "price": Decimal(price),
                "executed_at": (
                    closed - timedelta(days=2, minutes=-index) if purpose == "ENTRY"
                    else closed + timedelta(minutes=index)
                ),
                "purpose": purpose,
            })
    return tuple(rows)


def _active(**changes: object) -> dict[str, Any]:
    return {
        "activation_event_id": uuid.UUID(int=99), "action": "EXPERIMENTAL",
        "strategy_version_id": VERSION_ID, "prior_strategy_version_id": PRIOR_ID,
        "trial_id": None, "trial_hash": None, "paper_authority": True,
        "live_authority": False, "occurred_at": NOW - timedelta(days=60),
        "reason_codes": [promotion.OWNER_RESEARCH_REASON], "version": VERSION,
        "parameter_hash": PARAMETER_HASH, **changes,
    }


def _assess(session: _AssessmentSession) -> RuntimeAssessment:
    return promotion._assess_promoted_release(
        session, active=_active(), now=NOW,  # type: ignore[arg-type]
    )


def _hash(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# --- switch and constants -------------------------------------------------------------


def test_switch_keys_on_the_new_york_calendar_date(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(promotion, "RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION", date(2026, 12, 7))
    # 2026-12-07 04:59Z is still 2026-12-06 in New York; 05:00Z is 2026-12-07.
    assert not promotion.runtime_guard_pause_active(datetime(2026, 12, 7, 4, 59, tzinfo=UTC))
    assert promotion.runtime_guard_pause_active(datetime(2026, 12, 7, 5, 0, tzinfo=UTC))
    with pytest.raises(ValueError, match="timezone-aware"):
        promotion.runtime_guard_pause_active(datetime(2026, 12, 7, 5))


def test_rule_constants_match_the_agreed_text_and_the_planner_cut() -> None:
    agreed = (30, Decimal("-0.25"), 5, 2)
    assert agreed == (
        promotion.PAUSE_MINIMUM_CLOSED_PLANS, promotion.PAUSE_MAXIMUM_ACCEPTABLE_AVERAGE_R,
        promotion.PAUSE_SIGNAL_SESSIONS, promotion.AUTOMATIC_RESUME_TRIP_LIMIT,
    )
    assert promotion.RUNTIME_GUARD_V1_POLICY_VERSION == "paper-runtime-rollback-v1"
    assert promotion.RUNTIME_GUARD_PAUSE_POLICY_VERSION == "paper-runtime-pause-v2"
    # The scheduled cut of a signal session is the planner's own close delay.
    assert promotion.PLANNING_CUT_DELAY == plan_only_runtime._BAR_CLOSE_DELAY
    # The account hard freeze and the v1 thresholds are unchanged.
    hard_freeze = Decimal("0.15")
    assert hard_freeze == paper_autopilot.HARD_FREEZE_ACCOUNT_DRAWDOWN
    v1 = (8, 5, Decimal("-0.25"), Decimal("4.00"))
    assert v1 == (promotion.MINIMUM_RUNTIME_CLOSED_TRADES, promotion.MAXIMUM_CONSECUTIVE_LOSSES,
                  promotion.MAXIMUM_ACCEPTABLE_AVERAGE_R, promotion.MAXIMUM_ACCEPTABLE_DRAWDOWN_R)
    # The notifier mirrors the governor's codes.
    assert notifier.RUNTIME_GUARD_TIMED_PAUSE == promotion.RUNTIME_GUARD_TIMED_PAUSE
    assert notifier.RUNTIME_GUARD_THIRD_TRIP_FREEZE == promotion.RUNTIME_GUARD_THIRD_TRIP_FREEZE
    assert notifier.RUNTIME_GUARD_AUTOMATIC_RESUME == promotion.RUNTIME_GUARD_AUTOMATIC_RESUME


# --- switch off: today's guard, byte for byte -----------------------------------------


@pytest.mark.parametrize(
    ("values", "status", "reasons"),
    [
        ([Decimal("-0.6")] * 5, "DEGRADED", ("PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED",)),
        # 4 R peak-to-trough from 8 closes, mean above -0.25, no five-loss run.
        ([Decimal("2"), Decimal("2"), Decimal("-1"), Decimal("-1"), Decimal("-1"),
          Decimal("-1"), Decimal("1"), Decimal("-1")],
         "DEGRADED", ("PROMOTED_DRAWDOWN_LIMIT_BREACHED",)),
        # Mean -0.25 from 8 closes, no streak, drawdown below 4 R.
        ([Decimal("-1"), Decimal("1"), Decimal("-1"), Decimal("0"), Decimal("-1"),
          Decimal("1"), Decimal("-1"), Decimal("0")],
         "DEGRADED", ("PROMOTED_AVERAGE_R_DEGRADED",)),
        ([Decimal("-1")] * 4 + [Decimal("1")] * 3, "INSUFFICIENT",
         ("PROMOTED_RUNTIME_SAMPLE_INSUFFICIENT",)),
    ],
)
def test_switch_off_keeps_v1_classification_metrics_and_hash(
    rule_off: None, values: list[Decimal], status: str, reasons: tuple[str, ...],
) -> None:
    rows = _plan_rows(values)
    session = _AssessmentSession(rows)
    assessment = _assess(session)
    assert (assessment.status, assessment.reason_codes) == (status, reasons)
    assert assessment.metrics["policy_version"] == "paper-runtime-rollback-v1"
    assert assessment.metrics["minimum_closed_trades"] == 8
    assert set(assessment.metrics) == {
        "policy_version", "minimum_closed_trades", "closed_trades", "average_realized_r",
        "maximum_drawdown_r", "maximum_consecutive_losses", "incomplete_executed_trades",
    }
    # Two statements as before W-36 (window, trades); the trade SQL has no session bound.
    assert len(session.calls) == 2
    assert "signal_session" not in session.calls[1][0]
    assert session.calls[1][1] == {"strategy_version_id": VERSION_ID, "window_start": None}
    active = _active()
    assert assessment.evidence_hash == _hash({
        "activation_event_id": str(active["activation_event_id"]),
        "strategy_version_id": str(VERSION_ID),
        "fills": [
            {
                "trade_plan_id": str(row["trade_plan_id"]), "fill_id": str(row["fill_id"]),
                "purpose": row["purpose"], "quantity": str(row["quantity"]),
                "price": str(row["price"]),
                "executed_at": row["executed_at"].astimezone(UTC).isoformat(),
                "closed_at": row["lifecycle_closed_at"].astimezone(UTC).isoformat(),
            }
            for row in rows
        ],
    })


def test_switch_off_freeze_writes_exactly_todays_rows(
    rule_off: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _ReconcileHarness(monkeypatch, _assessment(
        "DEGRADED", ("PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED",), policy="v1"))
    result = harness.governor.reconcile(now=NOW)
    assert (result.status, result.action, result.reason_codes) == (
        "COMPLETE", "FROZEN", ("PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED",))
    assert harness.append.call_args.kwargs["reason_codes"] == (
        "PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED",)
    harness.audit.assert_not_called()
    harness.trips.assert_not_called()


def test_switch_off_a_frozen_pause_waits_for_the_owner(
    rule_off: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rolling the switch back turns a running pause into today's owner freeze."""
    harness = _ReconcileHarness(monkeypatch, None, active=_pause_row())
    result = harness.governor.reconcile(now=NOW)
    assert (result.status, result.reason_codes) == (
        "DEFERRED", (promotion.FROZEN_AWAITING_OWNER_REACTIVATION,))
    harness.append.assert_not_called()


# --- switch on: one trigger -----------------------------------------------------------


@pytest.mark.parametrize(
    ("closed", "average", "status"),
    [
        (29, Decimal("-1"), "INSUFFICIENT"),
        (30, Decimal("-0.25"), "DEGRADED"),
        (30, Decimal("-0.249"), "HEALTHY"),
        (200, Decimal("-0.26"), "DEGRADED"),
    ],
)
def test_v2_classification_boundaries(closed: int, average: Decimal, status: str) -> None:
    result = promotion._classify_runtime_evidence_v2(
        closed_trades=closed, average_r=average, incomplete_codes=[])
    assert result[0] == status
    if status == "DEGRADED":
        assert result[1] == (promotion.PAUSE_TRIGGER_REASON,)


def test_v2_invariant_failure_is_unchanged() -> None:
    assert promotion._classify_runtime_evidence_v2(
        closed_trades=40, average_r=Decimal("-2"),
        incomplete_codes=["PAPER_PERFORMANCE_NO_EXIT_FILLS"],
    ) == ("INVARIANT_FAILED", ("PAPER_PERFORMANCE_NO_EXIT_FILLS",))


@pytest.mark.parametrize(
    ("values", "status"),
    [
        ([Decimal("-1")] * 29, "INSUFFICIENT"),
        ([Decimal("-0.25")] * 30, "DEGRADED"),
        ([Decimal("-0.249")] * 30, "HEALTHY"),
        # A twelve-loss run with a mean above -0.25 does not trip (v1 would freeze).
        ([Decimal("-0.6")] * 12 + [Decimal("1")] * 18, "HEALTHY"),
    ],
)
def test_switch_on_assessment_uses_the_mean_of_closed_plans(
    rule_on: None, values: list[Decimal], status: str,
) -> None:
    assessment = _assess(_AssessmentSession(_plan_rows(values)))
    assert assessment.status == status
    assert assessment.metrics["policy_version"] == "paper-runtime-pause-v2"
    assert assessment.metrics["minimum_closed_trades"] == 30
    assert assessment.metrics["closed_trades"] == len(values)
    # Streak and drawdown are still reported.
    assert "maximum_consecutive_losses" in assessment.metrics
    assert "maximum_drawdown_r" in assessment.metrics


def test_twelve_loss_run_trips_v1_but_not_v2(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _plan_rows([Decimal("-0.6")] * 12 + [Decimal("1")] * 18)
    monkeypatch.setattr(promotion, "RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION", date.max)
    v1 = _assess(_AssessmentSession(rows))
    monkeypatch.setattr(promotion, "RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION", date(2000, 1, 3))
    v2 = _assess(_AssessmentSession(rows))
    assert v1.status == "DEGRADED" and v2.status == "HEALTHY"
    assert v2.metrics["maximum_consecutive_losses"] == 12
    # The v2 verdict on the same fills is a distinct persisted assessment.
    assert v1.evidence_hash != v2.evidence_hash


def test_partially_filled_plans_count_once(rule_on: None) -> None:
    rows = _plan_rows([Decimal("-0.25")] * 30, partial_every=3)
    assert len({row["trade_plan_id"] for row in rows}) == 30
    assert len(rows) > 60
    assessment = _assess(_AssessmentSession(rows))
    assert assessment.metrics["closed_trades"] == 30
    assert assessment.metrics["incomplete_executed_trades"] == 0
    assert assessment.status == "DEGRADED"


def test_resume_window_counts_by_signal_session(rule_on: None) -> None:
    resumed_at = NOW - timedelta(days=3)
    session = _AssessmentSession(
        (), window=NOW - timedelta(days=30),
        resume={"occurred_at": resumed_at, "resume_signal_session": "2056-03-03"},
    )
    assessment = _assess(session)
    trade_sql, trade_params = session.calls[-1]
    assert "signal.signal_session >= CAST(:window_session AS date)" in trade_sql
    assert trade_params == {
        "strategy_version_id": VERSION_ID, "window_start": None,
        "window_session": date(2056, 3, 3),
    }
    assert assessment.metrics["guard_window_signal_session"] == "2056-03-03"
    assert "guard_window_start" not in assessment.metrics


def test_owner_reactivation_after_a_resume_restores_the_close_time_window(
    rule_on: None,
) -> None:
    reactivated = NOW - timedelta(days=1)
    session = _AssessmentSession(
        (), window=reactivated,
        resume={"occurred_at": NOW - timedelta(days=3), "resume_signal_session": "2056-03-03"},
    )
    assessment = _assess(session)
    trade_sql, trade_params = session.calls[-1]
    assert "window_session" not in trade_sql
    assert trade_params["window_start"] == reactivated
    assert assessment.metrics["guard_window_start"] == reactivated.isoformat()


def test_resume_without_its_session_record_fails_closed(rule_on: None) -> None:
    session = _AssessmentSession(
        (), resume={"occurred_at": NOW, "resume_signal_session": None})
    with pytest.raises(RuntimeError, match="resume session"):
        _assess(session)


# --- pause schedule -------------------------------------------------------------------


def _close(day: date, hour: int = 21) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC)


# Real NYSE calendar around Thanksgiving 2026 (used only as a calendar shape):
# Thursday 2026-11-26 is a holiday, Friday 2026-11-27 closes early at 13:00 ET.
CALENDAR: tuple[tuple[date, datetime], ...] = tuple(
    (day, _close(day, 18) if day == date(2026, 11, 27) else _close(day))
    for day in (
        date(2026, 11, 23), date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 27),
        date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3),
        date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8),
    )
)


class _CalendarSession:
    def __init__(self, calendar: tuple[tuple[date, datetime], ...] = CALENDAR) -> None:
        self.calendar = calendar

    def execute(self, statement: object, params: dict[str, Any]) -> _Result:
        sql = str(statement)
        assert "market_sessions" in sql
        threshold = params["threshold"]
        if "max(session_date)" in sql:
            done = [day for day, close in self.calendar if close <= threshold]
            return _Result(scalar=max(done) if done else None)
        rows = tuple(
            {"session_date": day, "close_at": close}
            for day, close in self.calendar if close > threshold
        )[: params["limit"]]
        return _Result(rows=rows)


def _schedule(paused_at: datetime) -> promotion.PauseSchedule | None:
    return promotion._pause_schedule(_CalendarSession(), paused_at=paused_at)  # type: ignore[arg-type]


def test_trip_before_a_cut_pauses_that_session_across_weekend_and_holiday() -> None:
    schedule = _schedule(datetime(2026, 11, 24, 19, tzinfo=UTC))
    assert schedule is not None
    assert schedule.paused_sessions == (
        date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 27), date(2026, 11, 30),
        date(2026, 12, 1),
    )
    assert schedule.resume_session == date(2026, 12, 2)
    assert schedule.resume_not_before == datetime(2026, 12, 2, 21, 20, tzinfo=UTC)


def test_trip_after_a_cut_started_pauses_the_next_five() -> None:
    schedule = _schedule(datetime(2026, 11, 24, 21, 20, tzinfo=UTC))
    assert schedule is not None
    assert schedule.paused_sessions[0] == date(2026, 11, 25)
    assert schedule.resume_session == date(2026, 12, 3)


def test_early_close_moves_the_cut() -> None:
    before = _schedule(datetime(2026, 11, 27, 18, 19, tzinfo=UTC))
    after = _schedule(datetime(2026, 11, 27, 18, 20, tzinfo=UTC))
    assert before is not None and after is not None
    assert before.paused_sessions[0] == date(2026, 11, 27)
    assert after.paused_sessions[0] == date(2026, 11, 30)


def test_incomplete_calendar_has_no_schedule() -> None:
    short = _CalendarSession(CALENDAR[:6])
    assert promotion._pause_schedule(
        short, paused_at=datetime(2026, 11, 24, 19, tzinfo=UTC),  # type: ignore[arg-type]
    ) is None
    gap = _CalendarSession(CALENDAR[:3] + CALENDAR[6:])  # three sessions missing
    assert promotion._pause_schedule(
        gap, paused_at=datetime(2026, 11, 24, 19, tzinfo=UTC),  # type: ignore[arg-type]
    ) is None


# --- resume ---------------------------------------------------------------------------

PAUSED_AT = datetime(2026, 11, 24, 19, tzinfo=UTC)
RESUME_AT = datetime(2026, 12, 2, 21, 20, tzinfo=UTC)


def _pause_row(**changes: object) -> dict[str, Any]:
    return _active(**{
        "activation_event_id": PAUSE_ID, "action": "FROZEN", "paper_authority": False,
        "occurred_at": PAUSED_AT,
        "reason_codes": [promotion.RUNTIME_GUARD_TIMED_PAUSE, promotion.PAUSE_TRIGGER_REASON],
        **changes,
    })


def _record(**changes: object) -> dict[str, Any]:
    return {
        "trip_number": 1, "automatic_resume_possible": True,
        "strategy_version": VERSION, "parameter_hash": PARAMETER_HASH, **changes,
    }


def _authorizing(**changes: object) -> dict[str, Any]:
    return {
        "id": uuid.UUID(int=98), "action": "EXPERIMENTAL", "strategy_version_id": VERSION_ID,
        "prior_strategy_version_id": PRIOR_ID, "trial_id": None,
        "reason_codes": [promotion.OWNER_RESEARCH_REASON, promotion.OWNER_REACTIVATION_REASON],
        "occurred_at": PAUSED_AT - timedelta(days=8), **changes,
    }


class _ResumeHarness:
    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, *, trips: int = 1,
        record: dict[str, Any] | None = None, authorizing: dict[str, Any] | None = None,
        safety: tuple[str, ...] = (),
        equity_drawdown: Decimal | None = Decimal("0.01"),
    ) -> None:
        self.session = _CalendarSession()
        self.append = MagicMock(return_value=uuid.UUID(int=0xABC))
        self.audit = MagicMock()
        self.retire = MagicMock()
        self.equity = MagicMock(return_value=(PAUSED_AT - timedelta(days=8), equity_drawdown))
        monkeypatch.setattr(promotion, "_equity_drawdown_since_authorization", self.equity)
        monkeypatch.setattr(promotion, "_retire_unsubmitted_plans", self.retire)
        monkeypatch.setattr(promotion, "_performance_trips_since_authorization",
                            MagicMock(return_value=trips))
        monkeypatch.setattr(promotion, "_pause_record",
                            MagicMock(return_value=_record() if record is None else record))
        monkeypatch.setattr(
            promotion, "_last_authorizing_row",
            MagicMock(return_value=_authorizing() if authorizing is None else authorizing))
        monkeypatch.setattr(promotion, "_switch_safety_reasons", MagicMock(return_value=safety))
        monkeypatch.setattr(promotion, "_append_activation", self.append)
        monkeypatch.setattr(promotion, "_append_audit", self.audit)

    def run(
        self, now: datetime, *, active: dict[str, Any] | None = None,
        drawdown: Decimal | None = Decimal("0.02"),
    ) -> promotion.StrategyActivationCycleResult | None:
        return promotion._paused_release_cycle(
            self.session, active=_pause_row() if active is None else active,  # type: ignore[arg-type]
            now=now, account_drawdown=drawdown,
        )


def test_no_resume_one_cycle_too_early(rule_on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _ResumeHarness(monkeypatch)
    for now in (PAUSED_AT + timedelta(minutes=15), RESUME_AT - timedelta(minutes=15),
                RESUME_AT - timedelta(seconds=1)):
        result = harness.run(now)
        assert result is not None
        assert (result.status, result.reason_codes) == (
            "DEFERRED", (promotion.RUNTIME_GUARD_PAUSED_AWAITING_RESUME,))
    harness.append.assert_not_called()
    harness.audit.assert_not_called()


def test_resume_at_the_sixth_cut_appends_one_row(
    rule_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _ResumeHarness(monkeypatch)
    result = harness.run(RESUME_AT)
    assert result is not None
    assert (result.status, result.action, result.reason_codes) == (
        "COMPLETE", "EXPERIMENTAL",
        (promotion.OWNER_RESEARCH_REASON, promotion.RUNTIME_GUARD_AUTOMATIC_RESUME))
    kwargs = harness.append.call_args.kwargs
    assert kwargs["strategy_version_id"] == VERSION_ID
    assert kwargs["prior_strategy_version_id"] == PRIOR_ID
    assert kwargs["trial_id"] is None
    assert kwargs["paper_authority"] is True
    assert kwargs["identity_suffix"] == f"runtime-guard-resume:{PAUSE_ID}"
    audit = harness.audit.call_args.kwargs
    assert audit["action"] == promotion.GUARD_RESUMED_AUDIT_ACTION
    assert audit["event_data"]["resume_signal_session"] == "2026-12-02"
    assert audit["event_data"]["first_resume_signal_session"] == "2026-12-02"
    assert audit["event_data"]["paused_signal_sessions"][0] == "2026-11-24"


def test_late_resume_records_the_actual_session(
    rule_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _ResumeHarness(monkeypatch)
    harness.run(datetime(2026, 12, 4, 22, tzinfo=UTC))
    assert harness.audit.call_args.kwargs["event_data"]["resume_signal_session"] == "2026-12-04"


def test_a_promoted_release_resumes_as_promoted(
    rule_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    trial = uuid.UUID(int=55)
    harness = _ResumeHarness(
        monkeypatch, authorizing=_authorizing(action="PROMOTED", trial_id=trial))
    result = harness.run(RESUME_AT, active=_pause_row(trial_id=trial))
    assert result is not None
    assert (result.action, result.reason_codes) == (
        "PROMOTED", (promotion.RUNTIME_GUARD_AUTOMATIC_RESUME,))


@pytest.mark.parametrize(
    ("changes", "drawdown", "reason"),
    [
        ({"authorizing": _authorizing(strategy_version_id=uuid.UUID(int=8))},
         Decimal("0.02"), promotion.RESUME_IDENTITY_MISMATCH),
        ({"record": _record(parameter_hash="d" * 64)},
         Decimal("0.02"), promotion.RESUME_IDENTITY_MISMATCH),
        ({"record": _record(trip_number=3, automatic_resume_possible=False)},
         Decimal("0.02"), promotion.RESUME_PAUSE_RECORD_INVALID),
        ({"trips": 3}, Decimal("0.02"), promotion.RESUME_TRIP_LIMIT_REACHED),
        ({}, None, paper_autopilot.ACCOUNT_DRAWDOWN_UNKNOWN_REASON),
        ({}, Decimal("0.1501"), promotion.RESUME_DRAWDOWN_AT_HARD_FREEZE),
        ({"safety": ("PAPER_STRATEGY_SWITCH_DEFERRED_UNPROTECTED_POSITIONS",)},
         Decimal("0.02"), "PAPER_STRATEGY_SWITCH_DEFERRED_UNPROTECTED_POSITIONS"),
        ({"safety": ("PAPER_STRATEGY_SWITCH_REQUIRES_FRESH_CLEAR_CHECKPOINT",)},
         Decimal("0.02"), "PAPER_STRATEGY_SWITCH_REQUIRES_FRESH_CLEAR_CHECKPOINT"),
    ],
)
def test_each_failing_resume_check_keeps_it_paused_and_records_why(
    rule_on: None, monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any],
    drawdown: Decimal | None, reason: str,
) -> None:
    harness = _ResumeHarness(monkeypatch, **changes)
    result = harness.run(RESUME_AT, drawdown=drawdown)
    assert result is not None
    assert result.status == "DEFERRED" and result.action == "FROZEN"
    assert result.reason_codes[0] == promotion.RUNTIME_GUARD_PAUSED_AWAITING_RESUME
    assert reason in result.reason_codes
    harness.append.assert_not_called()
    deferral = harness.audit.call_args.kwargs
    assert deferral["action"] == promotion.GUARD_RESUME_DEFERRED_AUDIT_ACTION
    assert reason in deferral["event_data"]["reason_codes"]
    assert deferral["entity_id"] == PAUSE_ID
    # One audit row per pause, signal session and reason set (idempotent key).
    assert deferral["idempotency_key"].startswith(
        f"paper-runtime-guard-resume-deferred:{PAUSE_ID}:2026-12-02:")
    # Passing later resumes.
    passing = _ResumeHarness(monkeypatch)
    resumed = passing.run(RESUME_AT + timedelta(hours=20))
    assert resumed is not None and resumed.status == "COMPLETE"


def test_missing_calendar_keeps_it_paused(rule_on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _ResumeHarness(monkeypatch)
    harness.session = _CalendarSession(CALENDAR[:4])
    result = harness.run(RESUME_AT + timedelta(days=3))
    assert result is not None and promotion.RESUME_CALENDAR_UNKNOWN in result.reason_codes
    harness.append.assert_not_called()


@pytest.mark.parametrize(
    "codes",
    [
        ["PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED"],
        [paper_autopilot.HARD_FREEZE_REASON],
        ["PAPER_PERFORMANCE_NO_EXIT_FILLS"],
        [promotion.RUNTIME_GUARD_THIRD_TRIP_FREEZE, promotion.PAUSE_TRIGGER_REASON],
        [paper_autopilot.ROLLBACK_AVERAGE_R_REASON],
    ],
)
def test_only_a_timed_pause_can_resume_automatically(
    rule_on: None, monkeypatch: pytest.MonkeyPatch, codes: list[str],
) -> None:
    harness = _ResumeHarness(monkeypatch)
    assert harness.run(RESUME_AT + timedelta(days=1), active=_pause_row(reason_codes=codes)) is None
    harness.append.assert_not_called()


# --- reconcile: trip numbering --------------------------------------------------------


def _assessment(status: str, reasons: tuple[str, ...], *, policy: str) -> RuntimeAssessment:
    return RuntimeAssessment(
        status=status, reason_codes=reasons, evidence_cutoff=NOW, evidence_hash="e" * 64,
        metrics={
            "policy_version": (promotion.RUNTIME_GUARD_PAUSE_POLICY_VERSION if policy == "v2"
                               else promotion.RUNTIME_GUARD_V1_POLICY_VERSION),
            "closed_trades": 30, "average_realized_r": "-0.30",
        },
    )


class _ReconcileHarness:
    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, assessment: RuntimeAssessment | None, *,
        active: dict[str, Any] | None = None, prior_trips: int = 0,
    ) -> None:
        self.factory = MagicMock()
        self.append = MagicMock(return_value=uuid.UUID(int=0xFEED))
        self.audit = MagicMock()
        self.trips = MagicMock(return_value=prior_trips)
        self.retire = MagicMock()
        monkeypatch.setattr(promotion, "_latest_activation",
                            lambda _: _active() if active is None else active)
        monkeypatch.setattr(promotion, "_validate_active_identity", lambda _: None)
        monkeypatch.setattr(promotion, "_account_drawdown", lambda *_a, **_k: Decimal("0.01"))
        monkeypatch.setattr(promotion, "_assess_promoted_release",
                            lambda *_a, **_k: assessment)
        monkeypatch.setattr(promotion, "_apply_autopilot_rollback",
                            lambda _s, *, active, assessment, now: assessment)
        monkeypatch.setattr(promotion, "_persist_assessment", lambda *_a, **_k: None)
        monkeypatch.setattr(promotion, "_retire_unsubmitted_plans", self.retire)
        monkeypatch.setattr(promotion, "_append_activation", self.append)
        monkeypatch.setattr(promotion, "_append_audit", self.audit)
        monkeypatch.setattr(promotion, "_performance_trips_since_authorization", self.trips)
        monkeypatch.setattr(promotion, "_pause_schedule", lambda *_a, **_k: None)
        self.governor = PostgresPaperStrategyGovernor(self.factory)


@pytest.mark.parametrize(
    ("prior", "code", "audit_action"),
    [
        (0, promotion.RUNTIME_GUARD_TIMED_PAUSE, promotion.GUARD_PAUSED_AUDIT_ACTION),
        (1, promotion.RUNTIME_GUARD_TIMED_PAUSE, promotion.GUARD_PAUSED_AUDIT_ACTION),
        (2, promotion.RUNTIME_GUARD_THIRD_TRIP_FREEZE, promotion.GUARD_TRIP_FROZEN_AUDIT_ACTION),
    ],
)
def test_first_two_trips_pause_and_the_third_freezes(
    rule_on: None, monkeypatch: pytest.MonkeyPatch, prior: int, code: str, audit_action: str,
) -> None:
    harness = _ReconcileHarness(
        monkeypatch, _assessment("DEGRADED", (promotion.PAUSE_TRIGGER_REASON,), policy="v2"),
        prior_trips=prior)
    result = harness.governor.reconcile(now=NOW)
    assert (result.status, result.action, result.reason_codes) == (
        "COMPLETE", "FROZEN", (code, promotion.PAUSE_TRIGGER_REASON))
    assert harness.append.call_args.kwargs["action"] == "FROZEN"
    assert harness.retire.call_args.kwargs["reason_codes"] == (
        code, promotion.PAUSE_TRIGGER_REASON)
    audit = harness.audit.call_args.kwargs
    assert audit["action"] == audit_action
    assert audit["entity_id"] == uuid.UUID(int=0xFEED)
    assert audit["event_data"]["trip_number"] == prior + 1
    assert audit["event_data"]["automatic_resume_possible"] is (prior < 2)


@pytest.mark.parametrize(
    ("status", "reasons"),
    [
        ("INVARIANT_FAILED", ("PAPER_PERFORMANCE_NO_EXIT_FILLS",)),
        ("DEGRADED", (paper_autopilot.ROLLBACK_EQUITY_REASON,)),
        # E2 together with the performance trigger: owner freeze, not a trip.
        ("DEGRADED", (paper_autopilot.ROLLBACK_EQUITY_REASON, promotion.PAUSE_TRIGGER_REASON)),
    ],
)
def test_invariant_and_envelope_freezes_are_not_pauses(
    rule_on: None, monkeypatch: pytest.MonkeyPatch, status: str, reasons: tuple[str, ...],
) -> None:
    harness = _ReconcileHarness(monkeypatch, _assessment(status, reasons, policy="v2"))
    result = harness.governor.reconcile(now=NOW)
    assert (result.action, result.reason_codes) == ("FROZEN", reasons)
    harness.audit.assert_not_called()
    harness.trips.assert_not_called()


# --- explain and mail -----------------------------------------------------------------


def _explain_activation(codes: list[str]) -> dict[str, Any]:
    return {"action": "FROZEN", "version": VERSION, "strategy_id": "champion",
            "prior_version": "1.3.0", "reason_codes": json.dumps(codes),
            "paper_authority": False, "occurred_at": NOW}


def _explain(codes: list[str]) -> dict[str, Any]:
    rows = {ex.ACTIVATIONS_SQL: [_explain_activation(codes)]}

    def run(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        del params
        return rows.get(sql, [])

    return ex.strategy_status(run, {}, ex.ToolContext(now=NOW))


def test_explain_describes_a_pause_as_timed_not_awaiting_owner(rule_on: None) -> None:
    data = _explain([promotion.RUNTIME_GUARD_TIMED_PAUSE, promotion.PAUSE_TRIGGER_REASON])
    assert data["frozen"] is True and data["timed_pause"] is True
    assert data["frozen_note"] == ex.TIMED_PAUSE_NOTE
    assert data["governor_reason_while_frozen"] == promotion.RUNTIME_GUARD_PAUSED_AWAITING_RESUME
    assert data["runtime_guard_limits"]["policy_version"] == "paper-runtime-pause-v2"
    third = _explain([promotion.RUNTIME_GUARD_THIRD_TRIP_FREEZE, promotion.PAUSE_TRIGGER_REASON])
    assert third["frozen_note"] == ex.FROZEN_NOTE
    assert third["governor_reason_while_frozen"] == promotion.FROZEN_AWAITING_OWNER_REACTIVATION
    note = ex.TIMED_PAUSE_NOTE.lower()
    assert not any(char.isdigit() for char in note)
    assert not any(word in note for word in ("buy", "sell", "should", "recommend"))


def test_explain_with_the_rule_off_is_unchanged(rule_off: None) -> None:
    data = _explain([promotion.RUNTIME_GUARD_TIMED_PAUSE, promotion.PAUSE_TRIGGER_REASON])
    assert data["frozen_note"] == ex.FROZEN_NOTE
    assert "timed_pause" not in data
    assert data["runtime_guard_limits"] == {
        "minimum_closed_trades": 8,
        "freeze_if_average_r_at_or_below": Decimal("-0.25"),
        "freeze_if_drawdown_r_at_or_above": Decimal("4.00"),
        "freeze_after_consecutive_losses": 5,
    }


def _mail_row(action: str, codes: list[str], event: dict[str, Any] | None) -> dict[str, Any]:
    return {"action": action, "version": VERSION, "prior_version": "1.3.0",
            "reason_codes": codes, "occurred_at": NOW, "trial_hash": None,
            "paper_authority": action != "FROZEN", "live_authority": False,
            "runtime_guard_event": event}


def test_pause_mail_says_timed_trip_and_first_resume_session() -> None:
    subject, body, priority = render_strategy_activation_email(_mail_row(
        "FROZEN", [promotion.RUNTIME_GUARD_TIMED_PAUSE, promotion.PAUSE_TRIGGER_REASON],
        {"trip_number": 2, "paused_signal_sessions": ["2026-11-24", "2026-12-01"],
         "first_resume_signal_session": "2026-12-02",
         "metrics": {"closed_trades": 31, "average_realized_r": "-0.31"}}))
    assert subject == f"[Swing] Strategy paused (timed, trip 2): {VERSION}"
    assert priority == "P1"
    assert "timed pause" in body and "trip 2" in body
    assert "2026-11-24 to 2026-12-01" in body
    assert "First signal session it can resume: 2026-12-02" in body
    assert "-0.31 R" in body and "31 closed" in body
    assert "not a freeze that waits for the owner" in body
    assert len(body.splitlines()) <= notifier.ACTIVATION_MAX_LINES


def test_third_trip_and_resume_mails() -> None:
    subject, body, priority = render_strategy_activation_email(_mail_row(
        "FROZEN", [promotion.RUNTIME_GUARD_THIRD_TRIP_FREEZE, promotion.PAUSE_TRIGGER_REASON],
        {"trip_number": 3, "metrics": {}}))
    assert "third guard trip" in subject and priority == "P1"
    assert "until the owner re-activates" in body
    subject, body, priority = render_strategy_activation_email(_mail_row(
        "EXPERIMENTAL",
        [promotion.OWNER_RESEARCH_REASON, promotion.RUNTIME_GUARD_AUTOMATIC_RESUME],
        {"trip_number": 1, "resume_signal_session": "2026-12-02"}))
    assert subject == f"[Swing] Strategy resumed after timed pause: {VERSION}"
    assert priority == "P2"
    assert "plans signalled on or after 2026-12-02" in body
    assert "Owner-approved Paper research" not in body
    # A missing event still renders.
    _, fallback, _ = render_strategy_activation_email(_mail_row(
        "FROZEN", [promotion.RUNTIME_GUARD_TIMED_PAUSE], None))
    assert "not known yet" in fallback
