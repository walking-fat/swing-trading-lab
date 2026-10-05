"""W-04 executable trailing-dead-money-v2: plan contract binding (N-02)."""

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from test_planning import _candidate

from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.persistence.paper_execution import _hydrate_paper_trade_plan
from swing_trading_assistant.planning import PortfolioSnapshot, build_paper_trade_plan
from swing_trading_assistant.planning.champion import exit_lifecycle_for, plan_snapshot
from swing_trading_assistant.strategy.champion_v1 import Regime
from swing_trading_assistant.strategy.exit_policy import TRAILING_V2_POLICY
from swing_trading_assistant.strategy.release import BASELINE_RELEASE

D = Decimal
SESSIONS = tuple(
    MarketSession(
        date(2025, 3, day),
        datetime(2025, 3, day, 13, 30, tzinfo=UTC),
        datetime(2025, 3, day, 20, tzinfo=UTC),
    )
    for day in (10, 11)
)


def _published(policy: str):
    parameters = replace(BASELINE_RELEASE.parameters, exit_policy=policy)
    release = replace(
        BASELINE_RELEASE, parameters=parameters, parameter_hash=parameters.parameter_hash
    )
    plan = build_paper_trade_plan(
        symbol="TEST",
        candidate=_candidate(),
        regime=Regime.GREEN,
        portfolio=PortfolioSnapshot(D("20000"), D("20000")),
        activation_sessions=SESSIONS,
        release=release,
    )
    assert plan is not None
    return plan


def test_v2_plan_binds_the_full_v2_contract_immutably():
    plan = _published(TRAILING_V2_POLICY)
    lifecycle = plan.exit_lifecycle
    assert lifecycle.exit_policy == TRAILING_V2_POLICY
    assert lifecycle.time_exit_holding_day == 60
    assert lifecycle.runner_trailing_atr_multiple == "4.00"
    assert lifecycle.fixed_atr14 == str(_candidate().atr14)  # ATR14 fixed at signal
    assert lifecycle.first_target_r_multiple == "NONE"
    assert lifecycle.first_reduction_fraction == "NONE"
    assert lifecycle.runner_floor == "RAISE_ONLY_AFTER_1R_COMPLETED_CLOSE"
    assert lifecycle.initial_stop == str(_candidate().initial_stop)
    snapshot = plan_snapshot(plan)
    assert snapshot["exit_lifecycle"]["exit_policy"] == TRAILING_V2_POLICY
    hydrated = _hydrate_paper_trade_plan(
        {"decision_snapshot": snapshot, "decision_hash": plan.decision_hash, "symbol": plan.symbol}
    )
    assert hydrated == plan
    # The contract is inside the decision hash: another contract is another plan.
    assert plan.decision_hash != _published("conditional-hold-v1").decision_hash


@pytest.mark.parametrize("policy", ["fixed-10-v1", "conditional-hold-v1"])
def test_legacy_plans_keep_their_exact_contract(policy):
    plan = _published(policy)
    legacy = exit_lifecycle_for(
        policy, initial_stop=_candidate().initial_stop,
        pullback_low=_candidate().pullback_low, fixed_atr14=_candidate().atr14,
    )
    assert plan.exit_lifecycle == legacy
    assert (legacy.first_target_r_multiple, legacy.first_reduction_fraction,
            legacy.runner_floor, legacy.runner_trailing_atr_multiple,
            legacy.time_exit_holding_day) == ("1.50", "0.50_FLOOR", "ACTUAL_ENTRY", "2.00", 10)


def test_design_only_v1_cannot_be_published():
    with pytest.raises(ValueError):
        _published("trailing-dead-money-v1")
