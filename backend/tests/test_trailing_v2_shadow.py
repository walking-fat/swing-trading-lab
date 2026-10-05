"""W-04 step 3: a v2 Shadow plan runs the production exit state machine.

Same phases and commands the worker would produce: no half-sell, chandelier
raises only from current completed closes, day-60 time exit; replay reads the
recorded close coverage so Shadow evidence reproduces.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from test_shadow_challenger import NOW, _observation, _shadow_plan
from test_shadow_qualification import (
    _event_row,
    _execution_fixture,
    _observation_row,
    _raw_cycle_row,
)

from swing_trading_assistant.execution import PaperExitCommandKind, PaperExitPhase
from swing_trading_assistant.planning.champion import exit_lifecycle_for
from swing_trading_assistant.strategy import shadow_qualification
from swing_trading_assistant.strategy.exit_policy import TRAILING_V2_POLICY
from swing_trading_assistant.strategy.shadow_challenger import (
    ShadowLifecycle,
    ShadowPlanState,
    apply_shadow_observation,
)
from swing_trading_assistant.strategy.shadow_repository import trailing_close_coverage

D = Decimal
PRIOR_CLOSE = datetime(2026, 9, 8, 20, tzinfo=UTC)  # previous session's close
CURRENT = {"complete_close_through_at": PRIOR_CLOSE, "complete_close_expected_at": PRIOR_CLOSE}


def _v2_shadow_plan():
    plan = _shadow_plan()
    paper = plan.paper_plan
    return replace(plan, paper_plan=replace(paper, exit_lifecycle=exit_lifecycle_for(
        TRAILING_V2_POLICY, initial_stop=paper.initial_stop, pullback_low=paper.pullback_low,
        fixed_atr14=D(paper.exit_lifecycle.fixed_atr14),
    )))


def _open(plan):
    """Entry at the 102 marketable-limit cap: R = 7, +1R = 109, trail = close - 8."""
    trigger = _observation(sequence=1, received_at=NOW, last="100.5", bid="100.4", ask="100.6")
    pending = apply_shadow_observation(
        plan=plan, lifecycle=ShadowLifecycle(), observation=trigger, holding_session=0,
    )
    fill = _observation(
        sequence=2, received_at=NOW + timedelta(seconds=30), last="101", bid="100.9",
        ask="101.1", previous=pending.last_observation_hash,
        interval_start=pending.last_evidence_cutoff_at, interval_low="100",
        interval_min_ask="101",
    )
    lifecycle = apply_shadow_observation(
        plan=plan, lifecycle=pending, observation=fill, holding_session=0,
    )
    assert lifecycle.state is ShadowPlanState.OPEN
    return lifecycle


HIGH_CLOSE = D("113")


def _next(plan, lifecycle, seconds, *, last, low, holding=2, close=HIGH_CLOSE, **coverage):
    observation = _observation(
        sequence=lifecycle.last_sequence + 1, received_at=NOW + timedelta(seconds=seconds),
        last=last, bid=str(D(last) - D("0.1")), ask=str(D(last) + D("0.1")),
        previous=lifecycle.last_observation_hash,
        interval_start=lifecycle.last_evidence_cutoff_at, interval_low=low,
        interval_min_ask=last,
    )
    return apply_shadow_observation(
        plan=plan, lifecycle=lifecycle, observation=observation, holding_session=holding,
        highest_complete_close=close, highest_complete_close_at=PRIOR_CLOSE,
        event_snapshot_current=True, **coverage,
    )


def test_v2_shadow_never_half_sells_and_raises_from_completed_closes():
    plan = _v2_shadow_plan()
    lifecycle = _open(plan)
    # 114 is above the legacy +1.5R target (112.5): v2 records a raise, not a sale.
    lifecycle = _next(plan, lifecycle, 60, last="114", low="113", **CURRENT)
    command = lifecycle.pending_exit_command
    assert command is not None and command.kind is PaperExitCommandKind.RAISE_RUNNER_STOP
    assert command.stop_price == D("105.00")  # 113 - 4 x ATR14 (2)
    assert lifecycle.reason_codes == ("RAISE_RUNNER_STOP",)
    assert lifecycle.state is ShadowPlanState.OPEN and lifecycle.remaining_quantity == 10
    # Next cycle: the synthetic replacement is acknowledged; RUNNER on 105.
    lifecycle = _next(plan, lifecycle, 90, last="112", low="111", **CURRENT)
    assert lifecycle.confirmed_stop == D("105.00")
    assert lifecycle.exit_state is not None
    assert lifecycle.exit_state.phase is PaperExitPhase.RUNNER
    assert lifecycle.pending_exit_command is None
    # Interval breach of the raised stop: protective exit of the whole position.
    lifecycle = _next(plan, lifecycle, 120, last="104.5", low="104.5", **CURRENT)
    assert lifecycle.state is ShadowPlanState.CLOSED
    assert lifecycle.exit_reason == "PROTECTIVE_STOP"
    assert lifecycle.realized_pnl == 10 * (D("104.5") - D("102"))


@pytest.mark.parametrize("coverage", [
    {},  # legacy settlement without coverage keys
    {"complete_close_through_at": PRIOR_CLOSE - timedelta(days=1),
     "complete_close_expected_at": PRIOR_CLOSE},  # the latest bar is not ingested yet
])
def test_v2_shadow_stale_close_coverage_never_raises(coverage):
    plan = _v2_shadow_plan()
    lifecycle = _next(plan, _open(plan), 60, last="114", low="113", **coverage)
    assert lifecycle.pending_exit_command is None
    assert lifecycle.state is ShadowPlanState.OPEN
    assert lifecycle.confirmed_stop == D("95")


def test_v2_shadow_time_exit_on_day_60_only():
    plan = _v2_shadow_plan()
    lifecycle = _open(plan)
    late = (datetime(2026, 9, 9, 19, 46, tzinfo=UTC) - NOW).total_seconds()  # 15:46 EDT
    held = _next(plan, lifecycle, late, last="104", low="103.5", holding=59, close=D("105"),
                 **CURRENT)
    assert held.pending_exit_command is None
    due = _next(plan, lifecycle, late, last="104", low="103.5", holding=60, close=D("105"),
                **CURRENT)
    assert due.pending_exit_command is not None
    assert due.pending_exit_command.kind is PaperExitCommandKind.TIME_EXIT


def test_trailing_close_coverage_stops_at_the_first_missing_bar():
    a, b, c = (datetime(2026, 9, day, 20, tzinfo=UTC) for day in (4, 5, 8))
    assert trailing_close_coverage(((a, True), (b, True), (c, True))) == {
        "complete_close_through_at": c, "complete_close_expected_at": c,
    }
    assert trailing_close_coverage(((a, True), (b, False), (c, True))) == {
        "complete_close_through_at": a, "complete_close_expected_at": c,
    }
    assert trailing_close_coverage(()) == {
        "complete_close_through_at": None, "complete_close_expected_at": None,
    }


def test_replay_passes_recorded_close_coverage_to_the_same_state_machine(monkeypatch):
    plan, observation = _execution_fixture()
    raw = _raw_cycle_row(plan, observation)
    row = _observation_row(observation, raw)
    row["settlement_context"].update(
        complete_close_through_at=PRIOR_CLOSE.isoformat(),
        complete_close_expected_at=PRIOR_CLOSE.isoformat(),
    )
    seen: list[dict[str, object]] = []
    real = shadow_qualification.apply_shadow_observation

    def spy(**kwargs):
        seen.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(shadow_qualification, "apply_shadow_observation", spy)
    shadow_qualification.replay_plan_lifecycle(
        plan=plan, raw_cycles=(raw,), observations=(row,),
        events=(_event_row(plan, observation),), claims=(),
    )
    assert seen[0]["complete_close_through_at"] == PRIOR_CLOSE
    assert seen[0]["complete_close_expected_at"] == PRIOR_CLOSE
