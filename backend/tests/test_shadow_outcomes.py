from datetime import date
from decimal import Decimal

import pytest

from swing_trading_assistant.shadow_outcomes import calculate_shadow_outcome
from swing_trading_assistant.strategy.champion_v1 import DailyBar


def _bar(day: int, high: str, low: str, close: str) -> DailyBar:
    return DailyBar(
        date(2026, 9, day),
        Decimal(close),
        Decimal(high),
        Decimal(low),
        Decimal(close),
        Decimal("1000000"),
    )


def test_shadow_outcome_measures_return_and_excursions_without_a_fill_claim() -> None:
    metrics = calculate_shadow_outcome(
        signal_session=date(2026, 9, 1),
        signal_close=Decimal("100"),
        future_bars=(
            _bar(2, "110", "95", "105"),
            _bar(3, "108", "100", "102"),
            _bar(4, "115", "101", "110"),
        ),
        horizon_sessions=3,
    )

    assert metrics.observed_through_session == date(2026, 9, 4)
    assert metrics.close_return == Decimal("0.100000000000")
    assert metrics.max_favorable_excursion == Decimal("0.150000000000")
    assert metrics.max_adverse_excursion == Decimal("-0.050000000000")


def test_shadow_outcome_rejects_unmatured_or_nonfuture_windows() -> None:
    with pytest.raises(ValueError, match="has not matured"):
        calculate_shadow_outcome(
            signal_session=date(2026, 9, 1),
            signal_close=Decimal("100"),
            future_bars=(_bar(2, "110", "95", "105"),),
            horizon_sessions=3,
        )
    with pytest.raises(ValueError, match="must follow"):
        calculate_shadow_outcome(
            signal_session=date(2026, 9, 2),
            signal_close=Decimal("100"),
            future_bars=(_bar(2, "110", "95", "105"),),
            horizon_sessions=1,
        )
