from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

from swing_trading_assistant.strategy.backtest import ReplayMetrics, _compare_period


def _metrics() -> ReplayMetrics:
    return ReplayMetrics(
        signal_sessions=20,
        trades=10,
        opportunities_per_session=Decimal("0.5"),
        winning_trades=6,
        losing_trades=4,
        average_return=Decimal("0.01"),
        average_r=Decimal("0.20"),
        profit_factor=Decimal("1.20"),
        maximum_drawdown=Decimal("1.00"),
        regimes=("GREEN", "YELLOW"),
    )


def test_out_of_sample_comparison_requires_performance_and_risk_noninferiority() -> None:
    base = _metrics()
    challenger = replace(
        base,
        average_r=Decimal("0.19"),
        maximum_drawdown=Decimal("1.01"),
    )
    reasons: list[str] = []

    _compare_period(challenger, base, prefix="HOLDOUT", reasons=reasons)

    assert reasons == [
        "HOLDOUT_AVERAGE_R_DEGRADED",
        "HOLDOUT_DRAWDOWN_DEGRADED",
    ]


def test_equal_out_of_sample_risk_and_performance_are_not_degraded() -> None:
    reasons: list[str] = []

    _compare_period(_metrics(), _metrics(), prefix="WALK_FORWARD", reasons=reasons)

    assert reasons == []
