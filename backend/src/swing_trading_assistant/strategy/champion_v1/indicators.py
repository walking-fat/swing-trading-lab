"""Deterministic indicators and regime classification."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from swing_trading_assistant.strategy.champion_v1.models import DailyBar, Regime


@dataclass(frozen=True, slots=True)
class RegimeObservation:
    session: date
    predicates: tuple[bool, bool, bool, bool, bool]
    score: int
    raw_regime: Regime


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


def regime_observations(
    spy: list[DailyBar], qqq: list[DailyBar], xlk: list[DailyBar]
) -> list[RegimeObservation]:
    """Return the exact five regime predicates on aligned sessions."""
    if not (len(spy) == len(qqq) == len(xlk)):
        raise ValueError("Sensor histories must have equal length")
    if any(
        spy[index].session != qqq[index].session
        or spy[index].session != xlk[index].session
        for index in range(len(spy))
    ):
        raise ValueError("Sensor histories must be session-aligned")
    observations: list[RegimeObservation] = []
    for index in range(199, len(spy)):
        predicates = (
            spy[index].close > sma(spy, index, 50),
            sma(spy, index, 50) > sma(spy, index, 200),
            qqq[index].close > sma(qqq, index, 50),
            sma(qqq, index, 50) > sma(qqq, index, 200),
            xlk[index].close > sma(xlk, index, 50),
        )
        score = sum(predicates)
        observations.append(
            RegimeObservation(spy[index].session, predicates, score, raw_regime(score))
        )
    return observations


def regime_scores(
    spy: list[DailyBar], qqq: list[DailyBar], xlk: list[DailyBar]
) -> list[tuple[date, int]]:
    return [
        (observation.session, observation.score)
        for observation in regime_observations(spy, qqq, xlk)
    ]


def effective_regime(
    spy: list[DailyBar], qqq: list[DailyBar], xlk: list[DailyBar]
) -> Regime | None:
    """Apply the two-session confirmation rule over the available history."""
    effective: Regime | None = None
    pending: Regime | None = None
    pending_count = 0
    for observation in regime_observations(spy, qqq, xlk):
        current_raw = observation.raw_regime
        if current_raw == effective:
            pending = None
            pending_count = 0
            continue
        if current_raw == pending:
            pending_count += 1
        else:
            pending = current_raw
            pending_count = 1
        if pending_count >= 2:
            effective = current_raw
            pending = None
            pending_count = 0
    return effective
