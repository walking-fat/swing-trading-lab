from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from swing_trading_assistant.strategy.backtest import (
    EVALUATOR_VERSION,
    _simulate_trade,
    evaluate_challenger,
)
from swing_trading_assistant.strategy.champion_v1 import (
    DEFAULT_PARAMETERS,
    DailyBar,
)


def _bars(
    *,
    sessions: int = 252,
    start: Decimal = Decimal("100"),
    step: Decimal = Decimal("0.20"),
) -> tuple[DailyBar, ...]:
    first = date(2025, 1, 2)
    values = []
    for index in range(sessions):
        close = start + step * Decimal(index)
        values.append(
            DailyBar(
                first + timedelta(days=index),
                close - Decimal("0.20"),
                close + Decimal("0.60"),
                close - Decimal("0.60"),
                close,
                Decimal("1000000"),
            )
        )
    return tuple(values)


def test_replay_is_chronological_deterministic_and_fails_closed_without_trades() -> None:
    bars = _bars()
    result = evaluate_challenger(
        bars_by_symbol={"SPY": bars, "QQQ": bars, "XLK": bars, "TEST": bars},
        base_parameters=DEFAULT_PARAMETERS,
        challenger_parameters=DEFAULT_PARAMETERS.from_mapping(
            {**DEFAULT_PARAMETERS.as_json_value(), "pullback_depth_max": "0.12"}
        ),
        source_set_hash="a" * 64,
    )
    repeated = evaluate_challenger(
        bars_by_symbol={"SPY": bars, "QQQ": bars, "XLK": bars, "TEST": bars},
        base_parameters=DEFAULT_PARAMETERS,
        challenger_parameters=DEFAULT_PARAMETERS.from_mapping(
            {**DEFAULT_PARAMETERS.as_json_value(), "pullback_depth_max": "0.12"}
        ),
        source_set_hash="a" * 64,
    )

    assert result.evaluator_version == EVALUATOR_VERSION
    assert result.status == "INCOMPLETE"
    assert not result.promotable
    assert "INSUFFICIENT_TOTAL_REPLAY_TRADES" in result.reason_codes
    assert "INSUFFICIENT_OPPORTUNITY_RATE" in result.reason_codes
    assert result.challenger.all_periods.opportunities_per_session == 0
    assert result.challenger.development.signal_sessions == 16
    assert result.challenger.walk_forward.signal_sessions == 8
    assert result.challenger.holdout.signal_sessions == 9
    assert result.trial_hash == repeated.trial_hash


def test_daily_bar_replay_uses_adverse_path_first_on_ambiguous_entry_bar() -> None:
    bars = list(_bars(sessions=15, step=Decimal("0")))
    bars[1] = DailyBar(
        bars[1].session,
        Decimal("100"),
        Decimal("106"),
        Decimal("94"),
        Decimal("101"),
        Decimal("1000000"),
    )
    trade = _simulate_trade(
        symbol="TEST",
        bars=tuple(bars),
        signal_index=0,
        regime="GREEN",
        entry_trigger=Decimal("101"),
        maximum_entry=Decimal("103"),
        initial_stop=Decimal("95"),
        atr14=Decimal("2"),
    )

    assert trade is not None
    assert trade.exit_session == bars[1].session
    assert trade.exit_reason == "INITIAL_STOP"
    assert trade.gross_return < 0


def test_replay_rejects_missing_or_unaligned_sensor_evidence() -> None:
    bars = _bars()
    for histories in (
        {"SPY": bars, "QQQ": bars, "TEST": bars},
        {"SPY": bars, "QQQ": bars, "XLK": bars[:-1], "TEST": bars},
    ):
        try:
            evaluate_challenger(
                bars_by_symbol=histories,
                base_parameters=DEFAULT_PARAMETERS,
                challenger_parameters=DEFAULT_PARAMETERS,
                source_set_hash="a" * 64,
            )
        except ValueError:
            pass
        else:
            raise AssertionError("Replay accepted incomplete or unaligned evidence")
