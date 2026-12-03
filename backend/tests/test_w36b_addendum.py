"""W-36 B addendum (section 14): E1 reported only, E2 first, resume timing on plan dates.

Unit tests, no database. Every test pins RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION itself.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from test_w36b_guard_pause import (
    _active,
    _assessment,
    _authorizing,
    _CalendarSession,
    _pause_row,
    _ResumeHarness,
)

from swing_trading_assistant import explain as ex
from swing_trading_assistant import notifier, plan_only_runtime
from swing_trading_assistant.ingestion import normalize_market_calendar
from swing_trading_assistant.notifier import render_strategy_activation_email
from swing_trading_assistant.strategy import paper_autopilot, promotion
from swing_trading_assistant.strategy.activation import (
    PaperStrategyAuthorityFrozen,
    _release_from_authority_row,
)
from swing_trading_assistant.strategy.promotion import RuntimeAssessment

NOW = datetime(2056, 3, 6, 16, tzinfo=UTC)
ANCHOR = datetime(2056, 1, 5, 22, tzinfo=UTC)


@pytest.fixture
def rule_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(promotion, "RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION", date(2000, 1, 3))


@pytest.fixture
def rule_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(promotion, "RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION", date.max)


def _runtime(
    status: str, reasons: tuple[str, ...], *, policy: str, closed: int, average: str,
) -> RuntimeAssessment:
    return RuntimeAssessment(
        status=status, reason_codes=reasons, evidence_cutoff=NOW, evidence_hash="e" * 64,
        metrics={
            "policy_version": (promotion.RUNTIME_GUARD_PAUSE_POLICY_VERSION if policy == "v2"
                               else promotion.RUNTIME_GUARD_V1_POLICY_VERSION),
            "closed_trades": closed, "average_realized_r": average,
        },
    )


class _Envelope:
    """Stubs the prior-version read and both drawdown reads of the envelope step."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, *, base_average: str | None = "0.012",
        base_closed: int = 120, drawdown: Decimal | None = Decimal("0.01"),
        anchor: datetime | None = ANCHOR,
    ) -> None:
        base = RuntimeAssessment(
            status="HEALTHY", reason_codes=(), evidence_cutoff=NOW, evidence_hash="b" * 64,
            metrics={"average_realized_r": base_average, "closed_trades": base_closed})
        self.base_calls: list[dict[str, Any]] = []

        def base_read(_session: object, **kwargs: Any) -> RuntimeAssessment:
            self.base_calls.append(kwargs)
            return base

        self.account = MagicMock(return_value=drawdown)
        self.anchored = MagicMock(return_value=(anchor, drawdown))
        monkeypatch.setattr(promotion, "_assess_promoted_release", base_read)
        monkeypatch.setattr(promotion, "_account_drawdown", self.account)
        monkeypatch.setattr(promotion, "_equity_drawdown_since_authorization", self.anchored)

    def apply(self, assessment: RuntimeAssessment, **active: object) -> RuntimeAssessment:
        return promotion._apply_autopilot_rollback(
            MagicMock(), active=_active(**active), assessment=assessment, now=NOW)


# --- E1 report-only (case d) and E2 precedence (case a) -------------------------------


def test_d_e1_level_reached_is_reported_not_a_freeze(
    rule_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    envelope = _Envelope(monkeypatch)
    result = envelope.apply(_runtime(
        "INSUFFICIENT", ("PROMOTED_RUNTIME_SAMPLE_INSUFFICIENT",), policy="v2",
        closed=25, average="-0.20"))
    assert result.status == "INSUFFICIENT"
    assert paper_autopilot.ROLLBACK_AVERAGE_R_REASON not in result.reason_codes
    metrics = result.metrics
    assert metrics["average_below_base_rule"] == promotion.E1_REPORT_ONLY_MARKER
    assert metrics["base_average_realized_r"] == "0.012"
    assert metrics["average_r_gap_to_base"] == "-0.212"
    assert (metrics["window_closed_trades"], metrics["base_closed_trades"]) == (25, 120)
    assert metrics["average_below_base_level_reached"] is True
    assert metrics["equity_drawdown_anchor"] == ANCHOR.isoformat()
    assert metrics["equity_drawdown_limit"] == "0.08"
    # The same numbers under v1 freeze (E1 at 20 closes), as on main.
    monkeypatch.setattr(promotion, "RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION", date.max)
    v1 = envelope.apply(_runtime(
        "HEALTHY", ("PROMOTED_RUNTIME_EVIDENCE_HEALTHY",), policy="v1",
        closed=25, average="-0.20"))
    assert (v1.status, v1.reason_codes) == (
        "DEGRADED", (paper_autopilot.ROLLBACK_AVERAGE_R_REASON,))


def test_a_performance_trigger_and_e2_in_one_assessment_is_an_owner_freeze(
    rule_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    trip = _runtime("DEGRADED", (promotion.PAUSE_TRIGGER_REASON,), policy="v2",
                    closed=30, average="-0.40")
    result = _Envelope(monkeypatch, drawdown=Decimal("0.0801")).apply(trip)
    assert result.status == "DEGRADED"
    assert result.reason_codes == (
        paper_autopilot.ROLLBACK_EQUITY_REASON, promotion.PAUSE_TRIGGER_REASON)
    assert not promotion._is_performance_trip(result)
    assert result.evidence_hash != trip.evidence_hash
    # Without the E2 breach the same assessment stays a performance trip.
    kept = _Envelope(monkeypatch, drawdown=Decimal("0.08")).apply(trip)
    assert kept.reason_codes == (promotion.PAUSE_TRIGGER_REASON,)
    assert promotion._is_performance_trip(kept)


def test_a_reconcile_turns_both_into_an_owner_freeze_without_a_trip(
    rule_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_w36b_guard_pause import _ReconcileHarness

    combined = _assessment("DEGRADED", (
        paper_autopilot.ROLLBACK_EQUITY_REASON, promotion.PAUSE_TRIGGER_REASON), policy="v2")
    harness = _ReconcileHarness(monkeypatch, combined)
    result = harness.governor.reconcile(now=NOW)
    assert (result.action, result.reason_codes) == ("FROZEN", combined.reason_codes)
    assert promotion.RUNTIME_GUARD_TIMED_PAUSE not in result.reason_codes
    harness.trips.assert_not_called()
    harness.audit.assert_not_called()


def test_v2_e2_is_measured_from_the_owner_authorization_not_the_active_row(
    rule_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    envelope = _Envelope(monkeypatch)
    envelope.apply(_runtime("INSUFFICIENT", (), policy="v2", closed=0, average="0"),
                   occurred_at=NOW - timedelta(days=1))
    envelope.anchored.assert_called_once()
    assert envelope.anchored.call_args.kwargs == {"strategy_version_id": uuid.UUID(int=7)}
    envelope.account.assert_not_called()


def test_v2_unknown_e2_in_an_assessment_does_not_freeze(
    rule_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _Envelope(monkeypatch, drawdown=None, anchor=None).apply(
        _runtime("HEALTHY", (), policy="v2", closed=40, average="0.1"))
    assert result.status == "HEALTHY"
    assert result.metrics["equity_drawdown_since_anchor"] is None


def test_v2_invariant_failure_keeps_its_early_return(
    rule_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    envelope = _Envelope(monkeypatch, drawdown=Decimal("0.5"))
    failed = _runtime("INVARIANT_FAILED", ("PAPER_PERFORMANCE_NO_EXIT_FILLS",), policy="v2",
                      closed=3, average="-1")
    assert envelope.apply(failed) is failed
    envelope.anchored.assert_not_called()


# --- case f: switch off, E1 and E2 exactly as on main ---------------------------------


def test_f_switch_off_envelope_is_unchanged(
    rule_off: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    active_at = NOW - timedelta(days=2)
    envelope = _Envelope(monkeypatch, base_average="0.5", drawdown=Decimal("0.081"))
    result = envelope.apply(
        _runtime("HEALTHY", (), policy="v1", closed=20, average="0.2"), occurred_at=active_at)
    # E1 freezes at 20 closes and E2 is measured from the active row.
    assert result.reason_codes == (
        paper_autopilot.ROLLBACK_AVERAGE_R_REASON, paper_autopilot.ROLLBACK_EQUITY_REASON)
    envelope.account.assert_called_once()
    assert envelope.account.call_args.kwargs == {"since": active_at}
    envelope.anchored.assert_not_called()
    assert set(result.metrics) == {
        "policy_version", "closed_trades", "average_realized_r",
        "autopilot_policy_version", "base_average_realized_r",
    }
    # Early return on DEGRADED: nothing read, the same object back.
    degraded = _runtime("DEGRADED", ("PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED",),
                        policy="v1", closed=5, average="-0.6")
    fresh = _Envelope(monkeypatch, drawdown=Decimal("0.5"))
    assert fresh.apply(degraded) is degraded
    fresh.account.assert_not_called()


def test_rollback_reasons_default_is_unchanged() -> None:
    inputs = {"closed_trades": 20, "average_r": Decimal("-0.3"),
              "base_average_r": Decimal("0"), "equity_drawdown_since_promotion": Decimal("0.09")}
    assert paper_autopilot.rollback_reasons(**inputs) == (
        paper_autopilot.ROLLBACK_AVERAGE_R_REASON, paper_autopilot.ROLLBACK_EQUITY_REASON)
    assert paper_autopilot.rollback_reasons(**inputs, average_rule_enforced=False) == (
        paper_autopilot.ROLLBACK_EQUITY_REASON,)


# --- case b and c: E2 during a pause and before a resume ------------------------------

PAUSED_AT = datetime(2026, 11, 24, 19, tzinfo=UTC)
RESUME_AT = datetime(2026, 12, 2, 21, 20, tzinfo=UTC)


def test_b_e2_breach_during_a_pause_ends_it_as_an_owner_freeze(
    rule_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _ResumeHarness(monkeypatch, equity_drawdown=Decimal("0.0801"))
    # Days before the sixth session: no "not yet time" hold first.
    result = harness.run(PAUSED_AT + timedelta(days=2))
    assert result is not None
    assert (result.status, result.action, result.reason_codes) == (
        "COMPLETE", "FROZEN",
        (paper_autopilot.ROLLBACK_EQUITY_REASON, promotion.RUNTIME_GUARD_PAUSE_ENDED_OWNER_FREEZE))
    kwargs = harness.append.call_args.kwargs
    assert kwargs["action"] == "FROZEN" and kwargs["paper_authority"] is False
    assert promotion.RUNTIME_GUARD_TIMED_PAUSE not in kwargs["reason_codes"]
    assert kwargs["identity_suffix"] == (
        f"runtime-guard-pause-owner-freeze:{_pause_row()['activation_event_id']}")
    audit = harness.audit.call_args.kwargs
    assert audit["action"] == promotion.GUARD_PAUSE_OWNER_FREEZE_AUDIT_ACTION
    assert audit["event_data"]["equity_drawdown_since_anchor"] == "0.0801"
    harness.retire.assert_called_once()


def test_b_the_owner_freeze_is_not_resumed_later(rule_on: None) -> None:
    """The new latest row has no pause code, so the automatic resume never acts on it."""
    replaced = _pause_row(
        reason_codes=[paper_autopilot.ROLLBACK_EQUITY_REASON,
                      promotion.RUNTIME_GUARD_PAUSE_ENDED_OWNER_FREEZE],
        occurred_at=PAUSED_AT + timedelta(days=2))
    assert promotion._paused_release_cycle(
        MagicMock(), active=replaced, now=RESUME_AT + timedelta(days=1),
        account_drawdown=Decimal("0"),
    ) is None


def test_e2_at_the_limit_does_not_end_the_pause(
    rule_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _ResumeHarness(monkeypatch, equity_drawdown=Decimal("0.08"))
    result = harness.run(RESUME_AT)
    assert result is not None and result.status == "COMPLETE"
    assert promotion.RUNTIME_GUARD_AUTOMATIC_RESUME in result.reason_codes


def test_c_unknown_e2_defers_the_resume_and_records_why(
    rule_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _ResumeHarness(monkeypatch, equity_drawdown=None)
    early = harness.run(RESUME_AT - timedelta(hours=1))
    assert early is not None and early.reason_codes == (
        promotion.RUNTIME_GUARD_PAUSED_AWAITING_RESUME,)
    harness.audit.assert_not_called()
    due = harness.run(RESUME_AT)
    assert due is not None and due.status == "DEFERRED"
    assert promotion.RESUME_EQUITY_DRAWDOWN_UNKNOWN in due.reason_codes
    harness.append.assert_not_called()
    record = harness.audit.call_args.kwargs
    assert record["action"] == promotion.GUARD_RESUME_DEFERRED_AUDIT_ACTION
    assert promotion.RESUME_EQUITY_DRAWDOWN_UNKNOWN in record["event_data"]["reason_codes"]
    # Same session and reasons later: the same idempotency key (one row in the journal).
    harness.run(RESUME_AT + timedelta(minutes=15))
    keys = {call.kwargs["idempotency_key"] for call in harness.audit.call_args_list}
    assert len(keys) == 1


# --- mail and explain after an E2 freeze replaced a pause -----------------------------


def test_mail_and_explain_after_e2_replaced_a_pause(rule_on: None) -> None:
    assert (notifier.RUNTIME_GUARD_PAUSE_ENDED_OWNER_FREEZE
            == promotion.RUNTIME_GUARD_PAUSE_ENDED_OWNER_FREEZE)
    codes = [paper_autopilot.ROLLBACK_EQUITY_REASON,
             promotion.RUNTIME_GUARD_PAUSE_ENDED_OWNER_FREEZE]
    subject, body, priority = render_strategy_activation_email({
        "action": "FROZEN", "version": "v", "prior_version": "p", "reason_codes": codes,
        "occurred_at": NOW, "trial_hash": None, "paper_authority": False,
        "live_authority": False,
        "runtime_guard_event": {"equity_drawdown_since_anchor": "0.0815",
                                "equity_drawdown_anchor": "2026-11-26T22:45:32+00:00"}})
    assert subject == "[Swing] Strategy FROZEN (account drawdown during pause): v"
    assert priority == "P1"
    assert "frozen until the owner acts" in body and "8.15 %" in body
    assert "timed pause" in body and "does not lift" in body
    assert "First signal session it can resume" not in body

    def run(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        del params
        return [{"action": "FROZEN", "version": "v", "strategy_id": "champion",
                 "prior_version": "p", "reason_codes": codes, "paper_authority": False,
                 "occurred_at": NOW}] if sql == ex.ACTIVATIONS_SQL else []

    data = ex.strategy_status(run, {}, ex.ToolContext(now=NOW))
    assert data["frozen_note"] == ex.FROZEN_NOTE
    assert "timed_pause" not in data
    assert data["governor_reason_while_frozen"] == promotion.FROZEN_AWAITING_OWNER_REACTIVATION


# --- case e: plan signal-session dates around a pause ---------------------------------

_NY = ZoneInfo("America/New_York")
TRIP = datetime(2055, 2, 2, 19, tzinfo=UTC)  # Tuesday, before that session's cut
HOLIDAY = date(2055, 2, 9)
EARLY_CLOSE = date(2055, 2, 10)  # the sixth session closes at 13:00 New York time


def _provider_rows() -> list[dict[str, str]]:
    rows, day = [], date(2053, 9, 1)
    while day <= date(2055, 6, 30):
        if day.weekday() < 5 and day != HOLIDAY:
            rows.append({"date": day.isoformat(), "open": "09:30",
                         "close": "13:00" if day == EARLY_CLOSE else "16:00"})
        day += timedelta(days=1)
    return rows


class _ProviderCalendar:
    def __init__(self) -> None:
        self.rows = _provider_rows()

    def calendar(self, start: date, end: date) -> list[dict[str, str]]:
        return [row for row in self.rows
                if start <= date.fromisoformat(row["date"]) <= end]


def _governor_calendar() -> _CalendarSession:
    return _CalendarSession(tuple(
        (session.session_date, session.close_at)
        for session in normalize_market_calendar(_provider_rows())
    ))


def _planner_session(at: datetime) -> date:
    history, _activation = plan_only_runtime._calendar_windows(_ProviderCalendar(), at)
    return history[-1].session_date


def _simulate(
    monkeypatch: pytest.MonkeyPatch, *, checks_pass_from: datetime | None = None,
    until: datetime = datetime(2055, 2, 16, 22, tzinfo=UTC),
    poll: timedelta = timedelta(minutes=15),
) -> tuple[set[date], datetime, dict[str, Any]]:
    """Governor polls from the trip; after its resume, the planner cuts its latest session.

    Returns the signal-session dates the planner could publish, the resume time and
    the resume audit facts.
    """
    harness = _ResumeHarness(
        monkeypatch, authorizing=_authorizing(occurred_at=TRIP - timedelta(days=8)))
    harness.session = _governor_calendar()
    if checks_pass_from is not None:
        monkeypatch.setattr(
            promotion, "_switch_safety_reasons",
            lambda session, now: () if now >= checks_pass_from
            else ("PAPER_STRATEGY_SWITCH_REQUIRES_FRESH_CLEAR_CHECKPOINT",))
    pause = _pause_row(occurred_at=TRIP)
    # While the latest row is the pause, the planner's authority is frozen: no plans.
    with pytest.raises(PaperStrategyAuthorityFrozen):
        _release_from_authority_row(pause)
    published: set[date] = set()
    resumed_at: datetime | None = None
    at = TRIP
    while at <= until:
        if resumed_at is None:
            result = harness.run(at, active=pause)
            assert result is not None
            if result.status == "COMPLETE":
                resumed_at = at
        if resumed_at is not None:
            published.add(_planner_session(at))
        at += poll
    assert resumed_at is not None
    resume = next(call.kwargs["event_data"] for call in harness.audit.call_args_list
                  if call.kwargs["action"] == promotion.GUARD_RESUMED_AUDIT_ACTION)
    return published, resumed_at, resume


def test_e_no_plan_carries_a_paused_session_date_and_the_first_is_the_sixth(
    rule_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    schedule = promotion._pause_schedule(_governor_calendar(), paused_at=TRIP)  # type: ignore[arg-type]
    assert schedule is not None
    paused = set(schedule.paused_sessions)
    assert schedule.paused_sessions == (
        date(2055, 2, 2), date(2055, 2, 3), date(2055, 2, 4), date(2055, 2, 5),
        date(2055, 2, 8))
    assert schedule.resume_session == EARLY_CLOSE
    # Early close: 13:00 New York is 18:00Z; the cut starts 20 minutes later.
    assert schedule.resume_not_before == datetime(2055, 2, 10, 18, 20, tzinfo=UTC)
    published, resumed_at, resume = _simulate(monkeypatch)
    assert not published & paused
    assert min(published) == EARLY_CLOSE
    assert resumed_at - schedule.resume_not_before < timedelta(minutes=15)
    assert resume["resume_signal_session"] == EARLY_CLOSE.isoformat()
    assert _planner_session(resumed_at) == EARLY_CLOSE
    # One poll before the earliest instant the planner's session is still the fifth.
    assert _planner_session(schedule.resume_not_before - timedelta(seconds=1)) == date(
        2055, 2, 8)


def test_e_deferred_resume_sets_the_boundary_at_the_session_current_then(
    rule_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    passes_from = datetime(2055, 2, 11, 21, 50, tzinfo=UTC)  # after the seventh cut
    published, resumed_at, resume = _simulate(monkeypatch, checks_pass_from=passes_from)
    assert resumed_at >= passes_from
    seventh = date(2055, 2, 11)
    assert resume["resume_signal_session"] == seventh.isoformat()
    assert _planner_session(resumed_at) == seventh
    assert min(published) == seventh
    assert EARLY_CLOSE not in published


def test_planner_session_is_the_governor_current_session_at_every_quarter_hour() -> None:
    calendar = _governor_calendar()
    at = datetime(2055, 2, 1, tzinfo=UTC)
    while at < datetime(2055, 2, 14, tzinfo=UTC):
        assert promotion._current_signal_session(calendar, now=at) == _planner_session(at)  # type: ignore[arg-type]
        at += timedelta(minutes=15)


def test_new_york_early_close_conversion_is_what_the_test_assumes() -> None:
    close = datetime.combine(EARLY_CLOSE, time(13, 0), _NY).astimezone(UTC)
    assert close == datetime(2055, 2, 10, 18, tzinfo=UTC)


# --- strategy review reader (review.py) -----------------------------------------------


def _review_row(metrics: dict[str, Any]) -> dict[str, Any]:
    return {
        "assessment_status": "INSUFFICIENT",
        "assessment_reason_codes": ["PROMOTED_RUNTIME_SAMPLE_INSUFFICIENT"],
        "assessment_metrics": metrics, "evidence_cutoff": NOW,
        "assessment_complete": True, "assessment_paper_authority": True,
        "assessment_live_authority": False, "assessment_created_at": NOW,
    }


_V1_METRICS: dict[str, Any] = {
    "policy_version": "paper-runtime-rollback-v1", "minimum_closed_trades": 8,
    "closed_trades": 2, "average_realized_r": "0.40", "maximum_drawdown_r": "0.25",
    "maximum_consecutive_losses": 1, "incomplete_executed_trades": 0,
    "autopilot_policy_version": "paper-auto-promotion-v2", "base_average_realized_r": "0.01",
}


def test_strategy_review_accepts_v2_metrics_and_keeps_its_bounded_output() -> None:
    from swing_trading_assistant import review

    v2 = {
        **_V1_METRICS, "policy_version": "paper-runtime-pause-v2",
        "minimum_closed_trades": 30, "guard_window_signal_session": "2026-12-10",
        "guard_window_start": "2026-11-26T22:45:32+00:00",
        "average_below_base_rule": promotion.E1_REPORT_ONLY_MARKER,
        "base_closed_trades": 120, "window_closed_trades": 2,
        "average_r_gap_to_base": "0.39", "average_below_base_level_reached": False,
        "equity_drawdown_anchor": "2026-11-26T22:45:32+00:00",
        "equity_drawdown_since_anchor": "0.0032", "equity_drawdown_limit": "0.08",
    }
    bounded = review._runtime_assessment(_review_row(v2))["metrics"]
    # guard_window_start has one path under every policy (W-37): validated and in
    # UTC with a Z suffix. The other v2 window and envelope keys stay out.
    assert bounded == {
        **{key: value for key, value in v2.items() if key in _V1_METRICS},
        "guard_window_start": "2026-11-26T22:45:32Z",
    }
    # The same v2 row validates through the API view and the route.
    from fastapi.testclient import TestClient
    from test_review_api import _autopilot_row, _Factory, _Session

    from swing_trading_assistant.api import StrategyReviewAvailable, app

    row = _autopilot_row()
    row["assessment_metrics"] = dict(v2)
    strategy_value = review.PostgresStrategyReviewRepository(
        _Factory(_Session(row))  # type: ignore[arg-type]
    ).latest()
    assert strategy_value is not None
    StrategyReviewAvailable.model_validate(
        {"status": "available", "paper_strategy": strategy_value})
    with patch("swing_trading_assistant.api.latest_strategy_review",
               return_value=strategy_value):
        response = TestClient(app).get("/review/strategy")
    assert response.status_code == 200
    body = response.json()["paper_strategy"]["runtime_assessment"]["metrics"]
    assert body["policy_version"] == "paper-runtime-pause-v2"
    assert body["guard_window_start"] == "2026-11-26T22:45:32Z"
    assert not {"guard_window_signal_session", "equity_drawdown_anchor",
                "average_below_base_rule", "window_closed_trades"} & set(body)
    # v1 keeps its exact key contract.
    v1 = review._runtime_assessment(_review_row(_V1_METRICS))["metrics"]
    assert isinstance(v1, dict) and set(v1) == set(_V1_METRICS)
    with pytest.raises(review.StrategyReviewError, match="metrics"):
        review._runtime_assessment(_review_row({**_V1_METRICS, "window_closed_trades": 2}))
    with pytest.raises(review.StrategyReviewError, match="metrics"):
        review._runtime_assessment(_review_row({**v2, "unbounded_internal_detail": 1}))
