"""Deterministic mark-to-market evidence for selected and shadow candidates."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from swing_trading_assistant.strategy.champion_v1 import DailyBar

SHADOW_OUTCOME_HORIZONS = (1, 3, 5, 10)
RETURN_QUANTUM = Decimal("0.000000000001")


@dataclass(frozen=True, slots=True)
class ShadowOutcomeMetrics:
    horizon_sessions: int
    signal_session: date
    observed_through_session: date
    signal_close: Decimal
    horizon_close: Decimal
    maximum_high: Decimal
    minimum_low: Decimal
    close_return: Decimal
    max_favorable_excursion: Decimal
    max_adverse_excursion: Decimal


def calculate_shadow_outcome(
    *,
    signal_session: date,
    signal_close: Decimal,
    future_bars: tuple[DailyBar, ...],
    horizon_sessions: int,
) -> ShadowOutcomeMetrics:
    """Measure future price movement without claiming that a trade occurred."""
    if horizon_sessions not in SHADOW_OUTCOME_HORIZONS:
        raise ValueError("Unsupported shadow outcome horizon.")
    if signal_close <= 0 or not signal_close.is_finite():
        raise ValueError("Signal close must be finite and positive.")
    if len(future_bars) < horizon_sessions:
        raise ValueError("The requested shadow outcome horizon has not matured.")
    window = future_bars[:horizon_sessions]
    if any(bar.session <= signal_session for bar in window):
        raise ValueError("Future bars must follow the signal session.")
    if any(window[index - 1].session >= window[index].session for index in range(1, len(window))):
        raise ValueError("Future bars must be strictly ordered.")

    horizon_close = window[-1].close
    maximum_high = max(bar.high for bar in window)
    minimum_low = min(bar.low for bar in window)

    def change(value: Decimal) -> Decimal:
        return ((value / signal_close) - Decimal("1")).quantize(
            RETURN_QUANTUM,
            rounding=ROUND_HALF_UP,
        )

    return ShadowOutcomeMetrics(
        horizon_sessions=horizon_sessions,
        signal_session=signal_session,
        observed_through_session=window[-1].session,
        signal_close=signal_close,
        horizon_close=horizon_close,
        maximum_high=maximum_high,
        minimum_low=minimum_low,
        close_return=change(horizon_close),
        max_favorable_excursion=change(maximum_high),
        max_adverse_excursion=change(minimum_low),
    )
