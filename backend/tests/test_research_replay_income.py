"""W-01a/W-01b replay: held-fraction path, corrected wealth (distributions, splits,
DTB3 accrual), total-return benchmarks and the untouched legacy curve."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from scripts import research_replay as rr
from swing_trading_assistant.strategy import backtest as bt
from swing_trading_assistant.strategy.champion_v1 import DailyBar
from swing_trading_assistant.total_return import cash_growth_factors, compounded

D = Decimal


def _bars_with_target() -> tuple[DailyBar, ...]:
    """Entry day 1 at 100.10 (stop 90, 1.5R target 115.25); target on day 3."""
    values = []
    for i in range(16):
        day = date(2026, 1, 5) + timedelta(days=i)
        if i == 0:
            values.append(DailyBar(day, D(99), D(99.5), D(98), D(99), D(1000)))
        elif i == 1:
            values.append(DailyBar(day, D(100), D(101), D("99.5"), D(100.5), D(1000)))
        elif i == 3:
            values.append(DailyBar(day, D(110), D(116), D(109), D(112), D(1000)))
        else:
            values.append(DailyBar(day, D(110), D(111), D(109), D(110), D(1000)))
    return tuple(values)


def test_held_fraction_path_observes_the_lifecycle_without_changing_it() -> None:
    values = _bars_with_target()
    trade = bt._simulate_trade(symbol="T", bars=values, signal_index=0, regime="GREEN",
                               entry_trigger=D(100), maximum_entry=D(101),
                               initial_stop=D(90), atr14=D(2), exit_policy="fixed-10-v1")
    assert trade is not None and trade.exit_session == values[10].session
    path = dict(trade.held_fraction_path)
    assert [path[values[i].session] for i in range(1, 11)] == (
        [D(1), D(1)] + [D("0.5")] * 7 + [D(0)])
    # Excluded from equality: every existing ReplayTrade contract compares unchanged.
    from dataclasses import replace

    assert replace(trade, held_fraction_path=()) == trade


def _days(n: int) -> list[date]:
    out, day = [], date(2026, 1, 5)
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def _trade(days: list[date], entry: int, exit_: int, *, quantity: int = 10,
           half_from: int | None = None, symbol: str = "AAA") -> bt.ReplayTrade:
    held = tuple(
        (days[i], D(0) if i == exit_ else D("0.5") if half_from is not None and i >= half_from
         else D(1))
        for i in range(entry, exit_ + 1))
    marks = tuple((days[i], D(0)) for i in range(entry, exit_ + 1))
    return bt.ReplayTrade(symbol, days[entry - 1], "GREEN", days[entry], days[exit_], D(100),
                          D(90), D(0), D(0), "TIME_EXIT", quantity=quantity,
                          maximum_notional=D(100 * quantity), realized_pnl=D(0),
                          mark_to_market_pnl=marks, held_fraction_path=held)


def test_flat_cash_accrual_equals_dtb3_compounding() -> None:
    days = _days(40)
    rates = {days[0] - timedelta(days=1): 4.0, days[20]: 5.0}
    factors = cash_growth_factors(days, rates)
    curve = rr.corrected_sleeve_curve([], days, {}, {}, factors)
    assert curve.wealth[-1] == pytest.approx(rr.START_CAPITAL * compounded(factors), rel=1e-12)
    assert curve.with_distributions == [rr.START_CAPITAL] * 40
    assert curve.cash_accrual == rr.CASH_ACCRUAL_DTB3
    off = rr.corrected_sleeve_curve([], days, {}, {}, None)
    assert off.wealth == [rr.START_CAPITAL] * 40 and off.interest == 0.0


def test_distributions_are_credited_for_shares_held_into_the_ex_date() -> None:
    days = _days(12)
    trade = _trade(days, 2, 8, quantity=10, half_from=5)
    closes = {"AAA": [100.0] * 12}
    dividends = {"AAA": {
        days[2]: 9.0,   # entry day: bought during the session, not entitled
        days[4]: 1.0,   # 10 shares held after day 3's close
        days[6]: 2.0,   # 5 shares held after day 5's close (half sold on day 5)
        days[8]: 4.0,   # exit day: still held at the open, entitled (5 shares)
        days[9]: 8.0,   # after the exit
    }}
    curve = rr.corrected_sleeve_curve([trade], days, closes, dividends)
    assert curve.distributions == pytest.approx(10 * 1.0 + 5 * 2.0 + 5 * 4.0)
    assert curve.events == 3
    assert curve.wealth[3] == rr.START_CAPITAL
    assert curve.wealth[4] == pytest.approx(rr.START_CAPITAL + 10.0)
    assert curve.wealth[-1] == pytest.approx(rr.START_CAPITAL + 40.0)
    # Credits before the evaluation start are not part of the window.
    late = rr.corrected_sleeve_curve([trade], days, closes, dividends, start=5)
    assert late.distributions == pytest.approx(30.0)


def test_a_distribution_credited_once_then_earns_interest_as_cash() -> None:
    days = _days(6)
    trade = _trade(days, 1, 2, quantity=100)
    factors = [1.0] + [1.001] * 5
    curve = rr.corrected_sleeve_curve([trade], days, {"AAA": [100.0] * 6},
                                      {"AAA": {days[2]: 1.0}}, factors)
    no_dividend = rr.corrected_sleeve_curve([trade], days, {"AAA": [100.0] * 6},
                                            {"AAA": {}}, factors)
    # Day 1: 100 shares marked at 99.9 are not idle cash; day 2 exit returns them.
    idle_day1 = rr.START_CAPITAL - 100 * 100.0 * (1 - 0.001)
    assert no_dividend.wealth[2] == pytest.approx(
        rr.START_CAPITAL + rr.START_CAPITAL * 0.001 + idle_day1 * 0.001)
    # The 100 USD distribution is credited once and then accrues like any cash.
    extra = [c - n for c, n in zip(curve.wealth, no_dividend.wealth, strict=True)]
    assert extra[2] == pytest.approx(100.0)
    assert extra[5] == pytest.approx(100.0 * 1.001 ** 3)


def test_missing_records_and_off_calendar_ex_dates_stop_the_run() -> None:
    days = _days(6)
    trade = _trade(days, 1, 5)  # Tue 2026-01-06 .. Mon 2026-01-12
    with pytest.raises(ValueError, match="no dividend record"):
        rr.corrected_sleeve_curve([trade], days, {"AAA": [100.0] * 6}, {})
    saturday = date(2026, 1, 10)
    with pytest.raises(ValueError, match="not a replay session"):
        rr.corrected_sleeve_curve([trade], days, {"AAA": [100.0] * 6},
                                  {"AAA": {saturday: 1.0}})
    bare = bt.ReplayTrade("AAA", days[0], "GREEN", days[1], days[3], D(100), D(90), D(0),
                          D(0), "TIME_EXIT", quantity=1)
    with pytest.raises(ValueError, match="held-fraction path"):
        rr.corrected_sleeve_curve([bare], days, {"AAA": [100.0] * 6}, {"AAA": {}})


def _row(day: date, close: float) -> dict[str, float]:
    ts = datetime(day.year, day.month, day.day, 4, tzinfo=UTC).timestamp() * 1000
    return {"t": ts, "o": close, "h": close + 1, "l": close - 1, "c": close, "v": 1000}


def _loaded(days: list[date]) -> rr.LoadedBars:
    raw: dict[str, Any] = {}
    for k, symbol in enumerate(("SPY", "QQQ", "XLK", "IEF", "AGG", "BIL")):
        raw[symbol] = [_row(d, 100 + k + 0.1 * i) for i, d in enumerate(days)]
    return rr.align_bars(raw, {})


def test_benchmark_block_keeps_price_only_labelled_and_adds_total_return() -> None:
    days = _days(30)
    loaded = _loaded(days)
    legacy = rr.benchmark_block(loaded, 0, 29)
    assert set(legacy) == {"SPY_price_only", "QQQ_price_only", "BIL_price_only",
                           "60/40 SPY-IEF_price_only", "60/40 SPY-AGG_price_only"}
    none = rr.Income({s: {} for s in loaded.bars})
    same = rr.benchmark_block(loaded, 0, 29, none)
    for key in ("SPY", "QQQ", "BIL"):
        assert same[key] == legacy[f"{key}_price_only"]
    paid = rr.Income({**{s: {} for s in loaded.bars}, "BIL": {days[10]: 0.4}})
    with_bil = rr.benchmark_block(loaded, 0, 29, paid)
    assert with_bil["BIL"]["total_return"] > with_bil["BIL_price_only"]["total_return"]
    assert with_bil["BIL_price_only"] == legacy["BIL_price_only"]


def test_evaluate_window_legacy_curve_is_unchanged_by_income() -> None:
    days = _days(30)
    loaded = _loaded(days)
    trade = _trade(days, 3, 9, quantity=5, symbol="QQQ")
    legacy = rr.evaluate_window(loaded, [trade], 0, 29)
    income = rr.Income({s: {} for s in loaded.bars})
    corrected = rr.evaluate_window(loaded, [trade], 0, 29, income)
    for key, value in legacy.items():
        assert corrected[key] == value, key
    # No distributions and no accrual: the corrected curve is the legacy curve.
    assert corrected["strategy_corrected"] == legacy["strategy"]
    assert corrected["strategy_corrected_definition"]["eligibility_grade"] is False
    factors = cash_growth_factors(list(loaded.sessions), {days[0]: 4.0})
    accrued = rr.evaluate_window(loaded, [trade], 0, 29, rr.Income(income.dividends, factors))
    assert accrued["strategy_corrected_definition"]["eligibility_grade"] is True
    assert accrued["strategy_corrected"]["total_return"] > legacy["strategy"]["total_return"]
    assert accrued["strategy"] == legacy["strategy"]


def test_bil_vs_dtb3_sanity_check() -> None:
    start, end = rr.BIL_CHECK_WINDOW
    days, day = [], start
    while day <= end:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    rates = {d: 4.0 for d in days}
    factors = cash_growth_factors(days, rates)
    levels = [100.0 * compounded(factors, 1, i) for i in range(len(days))]
    ok = rr.bil_vs_dtb3(days, levels, rates)
    assert ok["passed"] and abs(ok["difference_pp"]) < 1e-9
    off = rr.bil_vs_dtb3(days, [v * (1 + 0.02 * i / len(days)) for i, v in enumerate(levels)],
                         rates)
    assert not off["passed"]
