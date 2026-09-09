"""Deterministic Champion V1 candidate priority."""

from __future__ import annotations

from decimal import Decimal
from statistics import median

from swing_trading_assistant.strategy.champion_v1.models import DailyBar, SignalCandidate


def priority_values(
    *,
    symbol: str,
    bars: list[DailyBar],
    qqq_bars: list[DailyBar],
    candidate: SignalCandidate,
) -> tuple[Decimal, int, Decimal, Decimal, str]:
    if len(bars) < 21 or len(qqq_bars) < 21:
        raise ValueError("Priority requires 21 aligned sessions.")
    symbol_window = bars[-21:]
    qqq_window = qqq_bars[-21:]
    if [bar.session for bar in symbol_window] != [bar.session for bar in qqq_window]:
        raise ValueError("Priority histories must be session-aligned.")
    excess_return = (
        symbol_window[-1].close / symbol_window[0].close - Decimal(1)
    ) - (qqq_window[-1].close / qqq_window[0].close - Decimal(1))
    stop_distance = (
        candidate.maximum_entry - candidate.initial_stop
    ) / candidate.maximum_entry
    dollar_volumes = [bar.close * bar.volume for bar in symbol_window[-20:]]
    median_dollar_volume = Decimal(median(dollar_volumes))
    return (
        excess_return,
        candidate.confirmation_count,
        stop_distance,
        median_dollar_volume,
        symbol,
    )


def priority_sort_key(
    values: tuple[Decimal, int, Decimal, Decimal, str],
) -> tuple[Decimal, int, Decimal, Decimal, str]:
    excess_return, confirmations, stop_distance, dollar_volume, symbol = values
    return (-excess_return, -confirmations, stop_distance, -dollar_volume, symbol)
