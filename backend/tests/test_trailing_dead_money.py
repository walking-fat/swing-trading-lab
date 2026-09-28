"""T6 design-only exit policy trailing-dead-money-v1: replay known answers and guards."""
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
    EXECUTABLE_EXIT_POLICIES,
    EXIT_POLICIES,
    TRAILING_DEAD_MONEY_POLICY,
    chandelier_stop,
    dead_money_exit_due,
    max_holding_sessions,
    time_exit_due,
)
from swing_trading_assistant.strategy.hypothesis import PARAMETER_PROPERTIES

D = Decimal
POLICY = TRAILING_DEAD_MONEY_POLICY
ENTRY = D("100.10000000")  # trigger 100 + 0.10% entry slippage
RISK = ENTRY - D(90)
ATR = D(2)


def _bars(held_closes, *, lows=None, opens=None, total=30):
    """Five pre-signal closes of 101, signal at index 5, entry at the index-6 open (100)."""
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


def _replay(values, policy=POLICY, atr=ATR):
    return _simulate_trade(symbol="TEST", bars=values, signal_index=5, regime="GREEN",
                           entry_trigger=D(100), maximum_entry=D(101), initial_stop=D(90),
                           atr14=atr, exit_policy=policy)


def test_policy_is_enumerated_research_only_and_not_default():
    assert POLICY in EXIT_POLICIES and POLICY not in EXECUTABLE_EXIT_POLICIES
    assert POLICY in PARAMETER_PROPERTIES["exit_policy"]["enum"]
    assert DEFAULT_PARAMETERS.exit_policy == "fixed-10-v1"
    assert max_holding_sessions(POLICY) == 20
    replace(DEFAULT_PARAMETERS, exit_policy=POLICY)  # valid research parameters


def test_dead_money_known_answer_exits_on_day_8_open():
    # Days 1-7 close 100.5 < entry + 0.5R (105.15) and < SMA10 100.65.
    values = _bars([D("100.5")] * 7 + [D("100.2")] * 13, opens={8: D("100.2")})
    trade = _replay(values)
    assert trade is not None and trade.exit_reason == "DEAD_MONEY_EXIT"
    assert trade.entry_price == ENTRY
    assert trade.exit_session == values[13].session
    assert trade.realized_r == (D("100.09980000") - ENTRY) / RISK
    # Paired fixed-10 comparator on the identical entry/stop.
    assert trade.fixed_baseline_realized_r is not None
    assert trade.fixed_baseline_exit_session == values[15].session


def test_progress_above_half_r_is_not_dead_money_and_hard_max_is_day_20():
    values = _bars([D(106)] * 20)
    trade = _replay(values)
    assert trade is not None and trade.exit_reason == "TIME_EXIT"
    assert trade.exit_session == values[25].session  # holding day 20
    assert trade.realized_r == (D("105.89400000") - ENTRY) / RISK


def test_chandelier_trails_after_one_r_and_stops_out():
    # Day 3 close 112 >= +1R (110.20): stop 112 - 3x2 = 106; day 4 close 113 -> 107.
    closes = [D(102), D(106), D(112), D(113), D(109)] + [D(109)] * 15
    values = _bars(closes, lows={4: D(110), 5: D("106.5")}, opens={5: D(110)})
    trade = _replay(values)
    assert trade is not None and trade.exit_reason == "TRAILING_STOP"
    assert trade.exit_session == values[10].session
    assert trade.realized_r == (D("106.89300000") - ENTRY) / RISK


def test_chandelier_never_below_initial_stop_and_never_lowered():
    assert chandelier_stop(initial_stop=D(90), previous_stop=D(90), highest_close=D(105),
                           entry=ENTRY, initial_risk=RISK, atr14=D(2)) == D(90)
    assert chandelier_stop(initial_stop=D(90), previous_stop=D(90), highest_close=D(111),
                           entry=ENTRY, initial_risk=RISK, atr14=D(10)) == D(90)
    assert chandelier_stop(initial_stop=D(90), previous_stop=D(108), highest_close=D(111),
                           entry=ENTRY, initial_risk=RISK, atr14=D(2)) == D(108)


def test_dead_money_needs_exactly_ten_valid_closes():
    assert dead_money_exit_due((D(101),) * 3 + (D("100.5"),) * 7, ENTRY, RISK)
    assert not dead_money_exit_due((D("100.5"),) * 9, ENTRY, RISK)
    assert not dead_money_exit_due((D(99),) * 3 + (D(100),) * 7, ENTRY, RISK)  # above SMA
    assert not dead_money_exit_due((D(106),) * 10, ENTRY, RISK)


def test_execution_time_exit_logic_matches_replay_contract():
    day8 = datetime(2026, 3, 11, 15, 0, tzinfo=UTC)
    complete = datetime(2026, 3, 10, 20, 0, tzinfo=UTC)
    closes = (D(101),) * 3 + (D("100.5"),) * 7
    common = dict(policy=POLICY, entry=ENTRY, initial_risk=RISK, closes=closes)
    assert time_exit_due(holding_day=8, observed_at=day8, complete_at=complete,
                         expected_complete_at=complete, **common)
    # Unverified close evidence never forces the early exit.
    assert not time_exit_due(holding_day=8, observed_at=day8, **common)
    assert not time_exit_due(holding_day=9, observed_at=day8, complete_at=complete,
                             expected_complete_at=complete, **common)
    cutoff = datetime(2026, 3, 11, 19, 45, tzinfo=UTC)  # 15:45 ET (EDT)
    assert not time_exit_due(policy=POLICY, holding_day=19, observed_at=cutoff)
    assert not time_exit_due(policy=POLICY, holding_day=20, observed_at=day8)
    assert time_exit_due(policy=POLICY, holding_day=20, observed_at=cutoff)
    assert time_exit_due(policy=POLICY, holding_day=21, observed_at=day8)


def test_design_only_policy_cannot_become_active():
    parameters = replace(promotion.RESEARCH_PARAMETERS, exit_policy=POLICY)
    with pytest.raises(RuntimeError, match="research-only"):
        promotion._activate_parameters(
            None, active={}, parameters=parameters, hypothesis_id=None,  # type: ignore[arg-type]
            source_trial_id=None, evidence_hash="a" * 64, reason_code="X",
            now=datetime(2026, 9, 28, tzinfo=UTC), assessment=None, version="v",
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
