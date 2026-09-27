"""Exit experiments preserve entry and stop contracts and exclude future evidence."""
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from swing_trading_assistant.strategy.backtest import _simulate_trade, evaluate_challenger
from swing_trading_assistant.strategy.champion_v1 import DEFAULT_PARAMETERS, DailyBar

D = Decimal


def bars():
    # 100.10 slipped entry, 90 stop: 0.5R is 105.15, 1.5R is 115.25.
    closes = [D(100)] + [D(100) + D(i) * D('0.7') for i in range(1, 18)]
    return tuple(
        DailyBar(date(2026, 1, 1) + timedelta(days=i),
                 D(100) if i == 1 else close, close + D('.1'),
                 D('99.9') if i == 1 else close - D('.1'), close, D(100000))
        for i, close in enumerate(closes)
    )


def replay(values, policy='conditional-hold-v1'):
    return _simulate_trade(symbol='TEST', bars=values, signal_index=0, regime='GREEN',
                           entry_trigger=D(100), maximum_entry=D(101),
                           initial_stop=D(90), atr14=D(10), exit_policy=policy)


def test_extension_has_hard_day_15_boundary_and_same_entry_baseline():
    values = bars()
    conditional, fixed = replay(values), replay(values, 'fixed-10-v1')
    assert conditional is not None and fixed is not None
    assert conditional.entry_price == fixed.entry_price == D('100.10000000')
    assert conditional.initial_stop == fixed.initial_stop == D(90)
    assert fixed.exit_session == values[10].session
    assert conditional.exit_session == values[15].session
    assert conditional.fixed_baseline_exit_session == fixed.exit_session
    assert conditional.fixed_baseline_realized_r == fixed.realized_r


def test_today_close_cannot_retroactively_prevent_extension():
    values = list(bars())
    # Previous closes justify day 10 extension; day 10 itself fails trend.
    values[10] = replace(values[10], open=D(100), low=D(99), close=D(100))
    result = replay(tuple(values))
    assert result is not None
    assert result.exit_session == values[11].session


def test_losing_position_cannot_extend_on_positive_slope():
    values = list(bars())
    for i in range(1, 16):
        close = D(95) + D(i) * D('.1')
        values[i] = replace(values[i], open=D(100) if i == 1 else close,
                            high=D(101) if i == 1 else close + D('.1'),
                            low=close - D('.1'), close=close)
    result = replay(tuple(values))
    assert result is not None and result.exit_session == values[10].session


def test_stop_preempts_extension_and_does_not_widen():
    values = list(bars())
    values[10] = replace(values[10], low=D(89))
    result = replay(tuple(values))
    assert result is not None
    assert result.exit_session == values[10].session
    assert result.exit_reason == 'INITIAL_STOP'
    assert result.fixed_baseline_realized_r == result.realized_r


def test_conditional_requires_complete_forward_horizon():
    with pytest.raises(ValueError, match='full policy forward horizon'):
        replay(bars()[:15])


def test_trial_uses_common_horizon_and_keeps_conditional_research_only():
    values = tuple(
        DailyBar(date(2025, 1, 1) + timedelta(days=i), D(100), D(101), D(99),
                 D(100), D(100000)) for i in range(252)
    )
    trial = evaluate_challenger(
        bars_by_symbol={symbol: values for symbol in ('SPY', 'QQQ', 'XLK', 'TEST')},
        base_parameters=DEFAULT_PARAMETERS,
        challenger_parameters=replace(DEFAULT_PARAMETERS, exit_policy='conditional-hold-v1'),
        source_set_hash='a' * 64,
    )
    assert trial.exit_policy_evidence['common_forward_sessions'] == 16
    assert trial.base.all_periods.signal_sessions == trial.challenger.all_periods.signal_sessions
    assert not trial.promotable
    assert 'CONDITIONAL_EXIT_RESEARCH_ONLY_INTRADAY_EVENT_VALIDATION_REQUIRED' in trial.reason_codes
