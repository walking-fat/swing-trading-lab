"""T9 D2 trailing-dead-money-v2 contract: replay known answers; W-04 executable status."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from swing_trading_assistant.strategy import promotion
from swing_trading_assistant.strategy.activation import (
    PaperStrategyFrozen,
    _release_from_authority_row,
)
from swing_trading_assistant.strategy.backtest import _simulate_trade
from swing_trading_assistant.strategy.champion_v1 import DEFAULT_PARAMETERS, DailyBar
from swing_trading_assistant.strategy.exit_policy import (
    CHAMPION_ACTIVATABLE_EXIT_POLICIES,
    EXECUTABLE_EXIT_POLICIES,
    EXIT_POLICIES,
    TRAILING_DEAD_MONEY_POLICY,
    TRAILING_V2_POLICY,
    chandelier_atr_multiple,
    chandelier_stop,
    dead_money_rule_enabled,
    max_holding_sessions,
    time_exit_due,
)
from swing_trading_assistant.strategy.hypothesis import (
    HYPOTHESIS_INSTRUCTIONS,
    PARAMETER_PROPERTIES,
)

D = Decimal
POLICY = TRAILING_V2_POLICY
ENTRY = D("100.10000000")
RISK = ENTRY - D(90)


def _bars(held_closes, *, lows=None, opens=None, total=70):
    rows = []
    for index in range(total):
        if index <= 5:
            rows.append(DailyBar(date(2026, 1, 1) + timedelta(days=index), D("100.5"),
                                 D("101.1"), D("100.4"), D(101), D(100000)))
            continue
        day = index - 5
        close = held_closes[min(day, len(held_closes)) - 1]
        opened = (opens or {}).get(day, D(100) if day == 1 else close)
        low = (lows or {}).get(day, min(opened, close) - D("0.1"))
        rows.append(DailyBar(date(2026, 1, 1) + timedelta(days=index), opened,
                             max(opened, close) + D("0.1"), low, close, D(100000)))
    return tuple(rows)


def _replay(values):
    return _simulate_trade(symbol="TEST", bars=values, signal_index=5, regime="GREEN",
                           entry_trigger=D(100), maximum_entry=D(101), initial_stop=D(90),
                           atr14=D(2), exit_policy=POLICY)


def test_contract_constants_and_executable_but_not_champion_status():
    # W-04: the exit engine runs v2 (Shadow programs); v1 stays design-only and
    # neither may be carried by a Champion authority before N-03 qualification.
    assert POLICY in EXIT_POLICIES and POLICY in EXECUTABLE_EXIT_POLICIES
    assert TRAILING_DEAD_MONEY_POLICY not in EXECUTABLE_EXIT_POLICIES
    assert frozenset(
        ("fixed-10-v1", "conditional-hold-v1")
    ) == CHAMPION_ACTIVATABLE_EXIT_POLICIES
    assert max_holding_sessions(POLICY) == 60
    assert chandelier_atr_multiple(POLICY) == D(4)
    assert not dead_money_rule_enabled(POLICY)
    assert DEFAULT_PARAMETERS.exit_policy == "fixed-10-v1"


def test_no_dead_money_exit_and_hard_cap_on_day_60_close():
    # Flat 100.5 closes would trip v1's day-7 dead-money rule; v2 holds to day 60.
    trade = _replay(_bars([D("100.5")] * 60))
    assert trade is not None and trade.exit_reason == "TIME_EXIT"
    assert trade.exit_session == _bars([D("100.5")] * 60)[65].session
    assert trade.fixed_baseline_realized_r is not None


def test_no_half_sell_and_four_atr_trail_after_one_r_close():
    # Day 3 close 112 >= +1R (110.2): stop 112 - 4x2 = 104; day 4 close 113 -> 105.
    closes = [D(102), D(106), D(112), D(113), D(109)] + [D(109)] * 55
    values = _bars(closes, lows={4: D(110), 5: D("104.5")}, opens={5: D(110)})
    trade = _replay(values)
    assert trade is not None and trade.exit_reason == "TRAILING_STOP"
    assert trade.exit_session == values[10].session
    # Full position exits at the 105 stop less slippage: no +1.5R partial.
    assert trade.realized_r == (D("104.89500000") - ENTRY) / RISK


def test_chandelier_multiple_is_explicit_and_ratchets():
    kw = dict(initial_stop=D(90), entry=ENTRY, initial_risk=RISK, atr14=D(2))
    assert chandelier_stop(previous_stop=D(90), highest_close=D(112),
                           atr_multiple=D(4), **kw) == D(104)
    assert chandelier_stop(previous_stop=D(106), highest_close=D(112),
                           atr_multiple=D(4), **kw) == D(106)
    assert chandelier_stop(previous_stop=D(90), highest_close=D(110),
                           atr_multiple=D(4), **kw) == D(90)


def test_time_exit_is_cap_only_at_1545_on_day_60():
    cutoff = datetime(2026, 3, 11, 19, 45, tzinfo=UTC)  # 15:45 EDT
    early = datetime(2026, 3, 11, 15, 0, tzinfo=UTC)
    closes = (D(101),) * 3 + (D("100.5"),) * 7
    assert not time_exit_due(policy=POLICY, holding_day=8, observed_at=early,
                             entry=ENTRY, initial_risk=RISK, closes=closes,
                             complete_at=early - timedelta(hours=20),
                             expected_complete_at=early - timedelta(hours=20))
    assert not time_exit_due(policy=POLICY, holding_day=59, observed_at=cutoff)
    assert not time_exit_due(policy=POLICY, holding_day=60, observed_at=early)
    assert time_exit_due(policy=POLICY, holding_day=60, observed_at=cutoff)
    assert time_exit_due(policy=POLICY, holding_day=61, observed_at=early)


def test_v2_is_in_the_hypothesis_space_but_never_champion_activatable():
    """T14: the loop may propose v2; W-04 makes it executable for Shadow programs,
    but Champion activation, promotion and Champion planning still refuse it."""
    assert POLICY in PARAMETER_PROPERTIES["exit_policy"]["enum"]
    assert POLICY in EXECUTABLE_EXIT_POLICIES
    assert POLICY not in CHAMPION_ACTIVATABLE_EXIT_POLICIES
    assert "trailing-dead-money-v2" in HYPOTHESIS_INSTRUCTIONS
    assert "4 ATR14" in HYPOTHESIS_INSTRUCTIONS and "60 sessions" in HYPOTHESIS_INSTRUCTIONS
    assert "250 trades" in HYPOTHESIS_INSTRUCTIONS


def test_v2_cannot_become_the_champion_exit():
    """W-04: executable for Shadow programs, but no Champion authority may carry v2."""
    parameters = replace(promotion.RESEARCH_PARAMETERS, exit_policy=POLICY)
    with pytest.raises(RuntimeError, match="research-only"):
        promotion._activate_parameters(
            None, active={}, parameters=parameters, hypothesis_id=None,  # type: ignore[arg-type]
            source_trial_id=None, evidence_hash="a" * 64, reason_code="X",
            now=datetime(2026, 10, 5, tzinfo=UTC), assessment=None, version="v",
            activation_action="PROMOTED",
        )
    from swing_trading_assistant.strategy.champion_v1.identity import CODE_HASH, STRATEGY_ID
    from swing_trading_assistant.strategy.champion_v1.models import PARAMETER_SCHEMA_VERSION

    with pytest.raises(PaperStrategyFrozen):
        _release_from_authority_row({
            "action": "PROMOTED", "paper_authority": True, "live_authority": False,
            "strategy_id": STRATEGY_ID, "code_hash": CODE_HASH,
            "schema_version": PARAMETER_SCHEMA_VERSION, "family": "trend_pullback_v1",
            "parameter_hash": parameters.parameter_hash,
            "stored_parameter_hash": parameters.parameter_hash,
            "parameters": parameters.as_json_value(), "version": "v",
        })


def test_plan_exit_contract_is_versioned_per_policy():
    from swing_trading_assistant.strategy.exit_policy import (
        first_reduction_enabled,
        plan_exit_contract,
        time_exit_cutoff_days,
    )

    assert plan_exit_contract(POLICY) == {
        "first_target_r_multiple": "NONE",
        "first_reduction_fraction": "NONE",
        "runner_floor": "RAISE_ONLY_AFTER_1R_COMPLETED_CLOSE",
        "runner_trailing_atr_multiple": "4.00",
        "time_exit_holding_day": 60,
    }
    legacy = {
        "first_target_r_multiple": "1.50",
        "first_reduction_fraction": "0.50_FLOOR",
        "runner_floor": "ACTUAL_ENTRY",
        "runner_trailing_atr_multiple": "2.00",
        "time_exit_holding_day": 10,
    }
    assert plan_exit_contract("fixed-10-v1") == legacy
    assert plan_exit_contract("conditional-hold-v1") == legacy
    with pytest.raises(ValueError):
        plan_exit_contract(TRAILING_DEAD_MONEY_POLICY)
    assert not first_reduction_enabled(POLICY)
    assert first_reduction_enabled("conditional-hold-v1")
    assert time_exit_cutoff_days(POLICY) == frozenset((60,))
    assert time_exit_cutoff_days("conditional-hold-v1") == frozenset((10, 15))
    # The plan contract string and the replay constant are the same number.
    assert D(str(plan_exit_contract(POLICY)["runner_trailing_atr_multiple"])) == (
        chandelier_atr_multiple(POLICY)
    )
