from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

import swing_trading_assistant.strategy.backtest as backtest_module
from swing_trading_assistant.strategy.backtest import (
    EVALUATOR_VERSION,
    ChallengerTrial,
    ReplayMetrics,
    ReplayTrade,
    _compare_period,
    _metrics,
    _replay,
    _ReplayOpportunity,
    _select_portfolio_trades,
    _simulate_trade,
    evaluate_challenger,
)
from swing_trading_assistant.strategy.champion_v1 import (
    DEFAULT_PARAMETERS,
    DailyBar,
    Evaluation,
    Regime,
    SignalCandidate,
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


def _varying_bars(seed: int, *, sessions: int = 70) -> tuple[DailyBar, ...]:
    first = date(2025, 1, 2)
    values = []
    for index in range(sessions):
        close = Decimal("100") + Decimal(
            (index * (2 * seed + 1) + seed * seed) % 29
        ) / Decimal("10")
        values.append(
            DailyBar(
                first + timedelta(days=index),
                close - Decimal("0.10"),
                close + Decimal("0.50"),
                close - Decimal("0.50"),
                close,
                Decimal("1000000"),
            )
        )
    return tuple(values)


def _portfolio_opportunity(
    symbol: str,
    bucket: str,
    bars: tuple[DailyBar, ...],
    *,
    priority: int,
) -> _ReplayOpportunity:
    signal_index = 61
    candidate = SignalCandidate(
        pivot_session=bars[signal_index - 1].session,
        signal_session=bars[signal_index].session,
        pivot_high=Decimal("99"),
        pullback_low=Decimal("95"),
        pullback_depth=Decimal("0.04"),
        atr14=Decimal("2"),
        confirmation_count=2,
        confirmation_predicates=(True, True, False),
        entry_trigger=Decimal("99"),
        maximum_entry=Decimal("100"),
        initial_stop=Decimal("90"),
    )
    trade = ReplayTrade(
        symbol=symbol,
        signal_session=bars[signal_index].session,
        regime="GREEN",
        entry_session=bars[signal_index + 1].session,
        exit_session=bars[-1].session,
        entry_price=Decimal("100"),
        initial_stop=Decimal("90"),
        gross_return=Decimal("0.01"),
        realized_r=Decimal("0.10"),
        exit_reason="TIME_EXIT",
        realized_pnl=Decimal("1"),
    )
    return _ReplayOpportunity(
        symbol=symbol,
        signal_index=signal_index,
        signal_session=bars[signal_index].session,
        regime="GREEN",
        bucket=bucket,
        candidate=candidate,
        priority=(
            Decimal(priority),
            2,
            Decimal("0.10"),
            Decimal("1000000"),
            symbol,
        ),
        trade=trade,
    )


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
    assert result.challenger.holdout.signal_sessions == 8
    assert result.metrics_value()["cost_model"] == {
        "side_slippage_fraction": "0.0010",
        "same_bar_ambiguity": "ADVERSE_PATH_FIRST",
        "maximum_entry_breach": "PERMANENT_CANCEL_BEFORE_ENTRY",
        "entry_window_sessions": 2,
        "holding_window_sessions": 10,
        "first_target_r_multiple": "1.50",
        "runner_trailing_atr_multiple": "2.00",
        "runner_trailing_reference": "HIGHEST_COMPLETE_CLOSE_FIXED_ATR",
        "time_exit_ambiguity": "LOWER_PNL_PATH_ON_HOLDING_DAY_10",
        "time_exit_price_proxy": "SESSION_CLOSE",
        "entry_activation_proxy": "SESSION_OPEN_OR_DAILY_RANGE_AFTER_09_45_UNKNOWN",
        "event_exit": "PRODUCTION_ONLY_IMMUTABLE_GATE_NOT_REPLAYED",
    }
    portfolio = result.metrics_value()["portfolio_replay"]
    assert portfolio["starting_capital"] == "100000"
    assert portfolio["active_or_pending_positions"] == 15
    assert portfolio["portfolio_planned_risk_fraction"] == "0.06"
    assert portfolio["sizing_policy_version"] == "champion-paper-research-15-v2"
    assert portfolio["portfolio_gross_notional_fraction"] == "1.00"
    assert not portfolio["available_capabilities"]["bucket_classification"]
    assert not portfolio["available_capabilities"]["intraday_activation_quotes"]
    assert portfolio["model_risks"] == [
        "CURRENT_RELEASE_MEMBERSHIP_APPLIED_RETROSPECTIVELY",
        "EVENT_EXIT_IS_IMMUTABLE_PRODUCTION_GATE_OUTSIDE_CHALLENGER_FAMILY",
        "09_45_ACTIVATION_USES_CONSERVATIVE_DAILY_OHLC_PROXY",
    ]
    assert "REPLAY_CORRELATION_EVIDENCE_UNAVAILABLE" in result.reason_codes
    assert "REPLAY_EVENT_EXIT_EVIDENCE_UNAVAILABLE" not in result.reason_codes
    assert "REPLAY_INTRADAY_ACTIVATION_EVIDENCE_UNAVAILABLE" not in result.reason_codes
    assert result.trial_hash == repeated.trial_hash


def test_complete_bucket_evidence_enables_portfolio_gates_and_binds_trial_hash() -> None:
    bars = _bars()

    def replay(symbol_buckets: dict[str, str]) -> ChallengerTrial:
        return evaluate_challenger(
            bars_by_symbol={"SPY": bars, "QQQ": bars, "XLK": bars, "TEST": bars},
            symbol_buckets=symbol_buckets,
            base_parameters=DEFAULT_PARAMETERS,
            challenger_parameters=DEFAULT_PARAMETERS,
            source_set_hash="a" * 64,
        )

    complete = replay(
        {
            "QQQ": "broad_growth_etf",
            "XLK": "technology_etf",
            "TEST": "core_technology",
        }
    )
    changed = replay(
        {
            "QQQ": "broad_growth_etf",
            "XLK": "technology_etf",
            "TEST": "dynamic_candidate",
        }
    )
    invalid = replay({"test": "core_technology"})

    portfolio = complete.metrics_value()["portfolio_replay"]
    assert complete.portfolio_constraints_complete
    assert complete.symbol_bucket_hash is not None
    assert len(complete.symbol_bucket_hash) == 64
    assert portfolio["available_capabilities"]["bucket_classification"]
    assert portfolio["available_capabilities"]["technology_etf_classification"]
    assert portfolio["available_capabilities"]["pairwise_correlation"]
    assert portfolio["required_trial_input_extensions"] == []
    assert not set(complete.reason_codes) & {
        "REPLAY_BUCKET_CLASSIFICATION_UNAVAILABLE",
        "REPLAY_CORRELATION_EVIDENCE_UNAVAILABLE",
        "REPLAY_ETF_CLASSIFICATION_UNAVAILABLE",
    }
    assert complete.symbol_bucket_hash != changed.symbol_bucket_hash
    assert complete.trial_hash != changed.trial_hash
    assert not invalid.portfolio_constraints_complete
    assert invalid.symbol_bucket_hash is None
    assert "REPLAY_BUCKET_CLASSIFICATION_UNAVAILABLE" in invalid.reason_codes


def test_complete_release_buckets_keep_qqq_and_xlk_as_tradable_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bars_by_symbol = {
        "SPY": _bars(start=Decimal("100")),
        "QQQ": _bars(start=Decimal("200")),
        "XLK": _bars(start=Decimal("300")),
        "TEST": _bars(start=Decimal("400")),
    }
    evaluated_closes: list[Decimal] = []

    def record_evaluation(
        bars: list[DailyBar],
        regime: Regime,
        *,
        parameters: object,
    ) -> Evaluation:
        assert regime is Regime.GREEN
        assert parameters is DEFAULT_PARAMETERS
        evaluated_closes.append(bars[-1].close)
        return Evaluation(None, ("NO_QUALIFYING_PIVOT",), {})

    monkeypatch.setattr(backtest_module, "effective_regime", lambda *_: Regime.GREEN)
    monkeypatch.setattr(backtest_module, "evaluate", record_evaluation)

    _replay(
        bars_by_symbol,
        {
            "QQQ": "broad_growth_etf",
            "XLK": "technology_etf",
            "TEST": "core_test",
        },
        DEFAULT_PARAMETERS,
        (209,),
        portfolio_constraints_complete=True,
    )

    assert evaluated_closes == [
        bars_by_symbol["QQQ"][209].close,
        bars_by_symbol["TEST"][209].close,
        bars_by_symbol["XLK"][209].close,
    ]


def test_complete_portfolio_replay_enforces_bucket_and_etf_concentration() -> None:
    bucket_histories = {
        f"B{index}": _varying_bars(index) for index in range(6)
    }
    bucket_opportunities = [
        _portfolio_opportunity(
            symbol,
            "core_technology",
            bars,
            priority=10 - index,
        )
        for index, (symbol, bars) in enumerate(bucket_histories.items())
    ]
    session = next(iter(bucket_histories.values()))[61].session

    bucket_selected = _select_portfolio_trades(
        {session: bucket_opportunities},
        bucket_histories,
        portfolio_constraints_complete=True,
    )

    etf_histories = {
        f"E{index}": _varying_bars(index + 6) for index in range(3)
    }
    etf_opportunities = [
        _portfolio_opportunity(symbol, "technology_etf", bars, priority=10 - index)
        for index, (symbol, bars) in enumerate(etf_histories.items())
    ]
    etf_selected = _select_portfolio_trades(
        {session: etf_opportunities},
        etf_histories,
        portfolio_constraints_complete=True,
    )

    assert len(bucket_selected) == 5
    assert len(etf_selected) == 2


def test_complete_portfolio_replay_rejects_high_pairwise_correlation() -> None:
    bars = _varying_bars(3)
    histories = {"LEFT": bars, "RIGHT": bars}
    opportunities = [
        _portfolio_opportunity("LEFT", "left_bucket", bars, priority=2),
        _portfolio_opportunity("RIGHT", "right_bucket", bars, priority=1),
    ]

    selected = _select_portfolio_trades(
        {bars[61].session: opportunities},
        histories,
        portfolio_constraints_complete=True,
    )

    assert tuple(trade.symbol for trade in selected) == ("LEFT",)


def test_portfolio_replay_applies_priority_whole_shares_and_cross_session_caps() -> None:
    bars = _bars(sessions=15, step=Decimal("0"))
    candidate = SignalCandidate(
        pivot_session=bars[0].session,
        signal_session=bars[0].session,
        pivot_high=Decimal("99"),
        pullback_low=Decimal("95"),
        pullback_depth=Decimal("0.04"),
        atr14=Decimal("2"),
        confirmation_count=2,
        confirmation_predicates=(True, True, False),
        entry_trigger=Decimal("99"),
        maximum_entry=Decimal("100"),
        initial_stop=Decimal("90"),
    )
    opportunities = []
    histories: dict[str, tuple[DailyBar, ...]] = {}
    for index in range(13):
        symbol = f"T{index:02d}"
        histories[symbol] = bars
        trade = ReplayTrade(
            symbol=symbol,
            signal_session=bars[0].session,
            regime="GREEN",
            entry_session=bars[1].session,
            exit_session=bars[10].session,
            entry_price=Decimal("100"),
            initial_stop=Decimal("90"),
            gross_return=Decimal("0.01"),
            realized_r=Decimal("0.10"),
            exit_reason="TIME_EXIT",
            realized_pnl=Decimal("1"),
        )
        opportunities.append(
            _ReplayOpportunity(
                symbol=symbol,
                signal_index=0,
                signal_session=bars[0].session,
                regime="GREEN",
                bucket="dynamic_candidate",
                candidate=candidate,
                priority=(
                    Decimal(13 - index),
                    2,
                    Decimal("0.10"),
                    Decimal("1000000"),
                    symbol,
                ),
                trade=trade,
            )
        )
    first_trade = opportunities[0].trade
    assert first_trade is not None
    late_trade = replace(
        first_trade,
        symbol="LATE",
        signal_session=bars[1].session,
        entry_session=bars[2].session,
    )
    late_opportunity = replace(
        opportunities[0],
        symbol="LATE",
        signal_index=1,
        signal_session=bars[1].session,
        priority=(Decimal("99"), 3, Decimal("0.01"), Decimal("2000000"), "LATE"),
        trade=late_trade,
    )
    histories["LATE"] = bars

    selected = _select_portfolio_trades(
        {
            bars[0].session: opportunities,
            bars[1].session: [late_opportunity],
        },
        histories,
    )

    assert len(selected) == 12
    assert tuple(trade.symbol for trade in selected) == tuple(
        f"T{index:02d}" for index in range(12)
    )
    assert "LATE" not in {trade.symbol for trade in selected}
    # 0.5% risk: 49 shares each; the 6% total-risk cap (not 15 slots) binds at 12.
    assert {trade.quantity for trade in selected} == {49}
    assert sum((trade.planned_risk for trade in selected), Decimal(0)) == Decimal(
        "5880"
    )
    assert sum((trade.maximum_notional for trade in selected), Decimal(0)) == Decimal(
        "58800"
    )


def test_portfolio_metrics_apply_realized_cash_flow_on_actual_exit_sessions() -> None:
    bars = _bars(sessions=4)
    trades = (
        ReplayTrade(
            "LOSS",
            bars[0].session,
            "GREEN",
            bars[1].session,
            bars[2].session,
            Decimal("100"),
            Decimal("90"),
            Decimal("-0.01"),
            Decimal("-0.10"),
            "INITIAL_STOP",
            realized_pnl=Decimal("-100"),
        ),
        ReplayTrade(
            "WIN",
            bars[1].session,
            "GREEN",
            bars[2].session,
            bars[3].session,
            Decimal("100"),
            Decimal("90"),
            Decimal("0.005"),
            Decimal("0.05"),
            "TIME_EXIT",
            realized_pnl=Decimal("50"),
        ),
    )

    metrics = _metrics(trades, signal_sessions=4)

    assert metrics.trade_signal_sessions == 2
    assert metrics.trade_exit_sessions == 2
    assert metrics.starting_cash == Decimal("100000")
    assert metrics.ending_equity == Decimal("99950")
    assert metrics.realized_pnl == Decimal("-50")
    assert metrics.maximum_drawdown == Decimal("0.001")
    assert metrics.profit_factor == Decimal("0.5")


def test_portfolio_drawdown_uses_daily_mark_to_market_not_only_exit_cash() -> None:
    bars = _bars(sessions=4)
    trade = ReplayTrade(
        "RECOVERY",
        bars[0].session,
        "GREEN",
        bars[1].session,
        bars[3].session,
        Decimal("100"),
        Decimal("90"),
        Decimal("0.001"),
        Decimal("0.01"),
        "TIME_EXIT",
        realized_pnl=Decimal("100"),
        mark_to_market_pnl=(
            (bars[1].session, Decimal("-10000")),
            (bars[2].session, Decimal("-5000")),
            (bars[3].session, Decimal("100")),
        ),
    )

    metrics = _metrics((trade,), signal_sessions=1)

    assert metrics.ending_equity == Decimal("100100")
    assert metrics.maximum_drawdown == Decimal("0.10")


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
        maximum_entry=Decimal("107"),
        initial_stop=Decimal("95"),
        atr14=Decimal("2"),
    )

    assert trade is not None
    assert trade.exit_session == bars[1].session
    assert trade.exit_reason == "INITIAL_STOP"
    assert trade.gross_return < 0


def test_replay_permanently_cancels_ambiguous_maximum_entry_breach() -> None:
    bars = list(_bars(sessions=15, step=Decimal("0")))
    bars[1] = DailyBar(
        bars[1].session,
        Decimal("100"),
        Decimal("104"),
        Decimal("99"),
        Decimal("102"),
        Decimal("1000000"),
    )
    bars[2] = DailyBar(
        bars[2].session,
        Decimal("101"),
        Decimal("102"),
        Decimal("100"),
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

    assert trade is None


def test_replay_uses_known_open_before_a_later_maximum_entry_breach() -> None:
    bars = list(_bars(sessions=15, step=Decimal("0")))
    bars[1] = DailyBar(
        bars[1].session,
        Decimal("101"),
        Decimal("110"),
        Decimal("100"),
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
    assert trade.entry_session == bars[1].session


def test_runner_trails_highest_complete_close_not_intraday_high() -> None:
    bars = list(_bars(sessions=15, step=Decimal("0")))
    bars[1] = DailyBar(
        bars[1].session,
        Decimal("100"),
        Decimal("108"),
        Decimal("100.50"),
        Decimal("101"),
        Decimal("1000000"),
    )
    bars[2] = DailyBar(
        bars[2].session,
        Decimal("101"),
        Decimal("150"),
        Decimal("100.50"),
        Decimal("102"),
        Decimal("1000000"),
    )
    bars[3] = DailyBar(
        bars[3].session,
        Decimal("110"),
        Decimal("111"),
        Decimal("109"),
        Decimal("110"),
        Decimal("1000000"),
    )
    bars[4] = DailyBar(
        bars[4].session,
        Decimal("107"),
        Decimal("108"),
        Decimal("105"),
        Decimal("106"),
        Decimal("1000000"),
    )

    trade = _simulate_trade(
        symbol="TEST",
        bars=tuple(bars),
        signal_index=0,
        regime="GREEN",
        entry_trigger=Decimal("100"),
        maximum_entry=Decimal("110"),
        initial_stop=Decimal("95"),
        atr14=Decimal("2"),
    )

    assert trade is not None
    assert trade.exit_reason == "RUNNER_STOP"
    assert trade.exit_session == bars[4].session
    entry = Decimal("100.10000000")
    target_exit = Decimal("107.64225000")
    runner_exit = Decimal("105.89400000")
    expected_pnl = Decimal("0.5") * (target_exit - entry) + Decimal("0.5") * (
        runner_exit - entry
    )
    assert trade.gross_return == expected_pnl / entry


def test_time_exit_occurs_on_tenth_holding_day_after_late_entry() -> None:
    bars = list(_bars(sessions=15, step=Decimal("0")))
    bars[1] = DailyBar(
        bars[1].session,
        Decimal("98"),
        Decimal("99"),
        Decimal("97"),
        Decimal("98"),
        Decimal("1000000"),
    )

    trade = _simulate_trade(
        symbol="TEST",
        bars=tuple(bars),
        signal_index=0,
        regime="GREEN",
        entry_trigger=Decimal("100"),
        maximum_entry=Decimal("103"),
        initial_stop=Decimal("90"),
        atr14=Decimal("2"),
    )

    assert trade is not None
    assert trade.entry_session == bars[2].session
    assert trade.exit_session == bars[11].session
    assert trade.exit_reason == "TIME_EXIT"


def test_tenth_day_target_time_ambiguity_uses_lower_pnl_path() -> None:
    bars = list(_bars(sessions=15, step=Decimal("0")))
    bars[10] = DailyBar(
        bars[10].session,
        Decimal("101"),
        Decimal("108"),
        Decimal("100"),
        Decimal("106"),
        Decimal("1000000"),
    )

    trade = _simulate_trade(
        symbol="TEST",
        bars=tuple(bars),
        signal_index=0,
        regime="GREEN",
        entry_trigger=Decimal("100"),
        maximum_entry=Decimal("103"),
        initial_stop=Decimal("95"),
        atr14=Decimal("2"),
    )

    assert trade is not None
    entry = Decimal("100.10000000")
    full_time_exit = Decimal("105.89400000")
    assert trade.exit_session == bars[10].session
    assert trade.exit_reason == "TIME_EXIT"
    assert trade.gross_return == (full_time_exit - entry) / entry


def test_positive_period_without_losses_passes_profit_factor_gate() -> None:
    metrics = ReplayMetrics(
        signal_sessions=8,
        trades=8,
        opportunities_per_session=Decimal("1"),
        winning_trades=8,
        losing_trades=0,
        average_return=Decimal("0.01"),
        average_r=Decimal("0.5"),
        profit_factor=None,
        maximum_drawdown=Decimal("0"),
        regimes=("GREEN",),
    )
    reasons: list[str] = []

    _compare_period(metrics, metrics, prefix="HOLDOUT", reasons=reasons)

    assert "HOLDOUT_PROFIT_FACTOR_BELOW_MINIMUM" not in reasons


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
