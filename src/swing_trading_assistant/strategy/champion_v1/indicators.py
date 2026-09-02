"""Deterministic indicators and regime classification."""

from decimal import Decimal

from swing_trading_assistant.strategy.champion_v1.models import DailyBar, Regime


def _mean(values: list[Decimal]) -> Decimal:
    return sum(values, Decimal(0)) / Decimal(len(values))


def sma(bars: list[DailyBar], end: int, length: int) -> Decimal:
    if end - length + 1 < 0:
        raise ValueError("Insufficient bars for SMA")
    return _mean([bar.close for bar in bars[end - length + 1 : end + 1]])


def wilder_atr14(bars: list[DailyBar], end: int) -> Decimal:
    if end < 14:
        raise ValueError("ATR14 requires 15 bars including a preceding close")
    true_ranges = []
    for index in range(1, end + 1):
        bar = bars[index]
        previous_close = bars[index - 1].close
        true_ranges.append(
            max(
                bar.high - bar.low,
                abs(bar.high - previous_close),
                abs(bar.low - previous_close),
            )
        )
    atr = _mean(true_ranges[:14])
    for true_range in true_ranges[14:]:
        atr = ((Decimal(13) * atr) + true_range) / Decimal(14)
    return atr


def raw_regime(score: int) -> Regime:
    if not 0 <= score <= 5:
        raise ValueError("Regime score must be between zero and five")
    if score >= 4:
        return Regime.GREEN
    if score >= 2:
        return Regime.YELLOW
    return Regime.RED
