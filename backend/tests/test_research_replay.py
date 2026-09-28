"""T9 research harness: pure curve math and bar alignment on fixtures."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from scripts import research_replay as rr
from swing_trading_assistant.strategy import backtest as bt
from swing_trading_assistant.strategy import exit_policy as ep


def _row(day: date, close: float) -> dict[str, float]:
    ts = datetime(day.year, day.month, day.day, 4, tzinfo=UTC).timestamp() * 1000
    return {"t": ts, "o": close, "h": close + 1, "l": close - 1, "c": close, "v": 1000}


def test_max_drawdown_and_total_return_known_answers() -> None:
    assert rr.max_drawdown([100, 120, 90, 130]) == pytest.approx(-0.25)
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(4)]
    m = rr.series_metrics([100.0, 110.0, 99.0, 121.0], [1.0] * 4, days)
    assert m["total_return"] == pytest.approx(0.21)
    assert m["max_drawdown"] == pytest.approx(-0.1)
    assert m["by_year"] == {2024: pytest.approx(0.21)}


def test_exposure_matched_full_exposure_is_spy_and_zero_is_bil() -> None:
    spy, bil = [100.0, 110.0, 99.0], [50.0, 50.5, 51.0]
    full = rr.exposure_matched([100.0] * 3, [100.0] * 3, spy, bil)
    assert full[-1] == pytest.approx(0.99)
    none = rr.exposure_matched([100.0] * 3, [0.0] * 3, spy, bil)
    assert none[-1] == pytest.approx(1.02)


def test_core_satellite_idle_equity_earns_core_and_sleeve_pnl_adds() -> None:
    core = [100.0, 110.0, 121.0]
    # No sleeve: pure core compounding on the start equity.
    assert rr.core_satellite([1000.0] * 3, [0.0] * 3, core)[-1] == pytest.approx(1210.0)
    # Half deployed on day 0 (sleeve +50 by day 1), fully flat on day 2.
    curve = rr.core_satellite([1000.0, 1050.0, 1050.0], [500.0, 500.0, 0.0], core, 0.0002)
    assert curve[1] == pytest.approx(1000 + 500 * 0.10 + 50)
    assert curve[2] == pytest.approx(curve[1] + (curve[1] - 500) * 0.10 - 500 * 0.0002)


def test_rebalanced_mix_resets_weights_on_month_change() -> None:
    days = [date(2024, 1, 30), date(2024, 1, 31), date(2024, 2, 1), date(2024, 2, 2)]
    px = {"A": [1.0, 2.0, 2.0, 4.0], "B": [1.0, 1.0, 1.0, 1.0]}
    level = rr.rebalanced_mix(px, {"A": 0.5, "B": 0.5}, days)
    assert level[1] == pytest.approx(1.5)
    assert level[3] == pytest.approx(1.5 * (0.5 * 2 + 0.5))


def test_align_bars_drops_symbols_with_missing_sessions() -> None:
    days = [date(2024, 1, 2) + timedelta(days=i) for i in range(5)]
    full = [_row(d, 100 + i) for i, d in enumerate(days)]
    raw = {s: full for s in ("SPY", "QQQ", "XLK", "AAA")} | {"BBB": full[:-1]}
    loaded = rr.align_bars(raw, {"AAA": "x", "BBB": "y"})
    assert loaded.dropped == ("BBB",) and set(loaded.buckets) == {"AAA"}
    assert loaded.sessions == tuple(days)
    assert loaded.bars["AAA"][2].close == Decimal("102")
    with pytest.raises(ValueError, match="sensor"):
        rr.align_bars({"SPY": full, "QQQ": full, "XLK": full[:-1]}, {})


def test_universes_are_fixed_and_meta_excluded() -> None:
    core = rr.universe_buckets("core")
    assert "META" not in core and len(core) == 53
    assert len(rr.universe_buckets("etf")) == 34
    assert len(rr.universe_buckets("largecap")) == 66
    assert {"SPY", "QQQ", "IEF", "AGG", "BIL", "XLK"} <= set(rr.all_symbols())


def test_variant_overrides_are_restored_even_on_error() -> None:
    before = (bt.max_holding_sessions, bt.dead_money_exit_due, ep.CHANDELIER_ATR_MULTIPLE)
    variant = rr.Variant("x", ep.TRAILING_DEAD_MONEY_POLICY, holding_cap=60,
                         chandelier_multiple="4", no_dead_money=True)
    with pytest.raises(RuntimeError), rr._overrides(variant):
        assert bt.max_holding_sessions(ep.TRAILING_DEAD_MONEY_POLICY) == 60
        assert ep.chandelier_atr_multiple(ep.TRAILING_DEAD_MONEY_POLICY) == Decimal(4)
        raise RuntimeError
    assert (bt.max_holding_sessions, bt.dead_money_exit_due,
            ep.CHANDELIER_ATR_MULTIPLE) == before
    assert "trailing-dead-money-v2" in rr.VARIANTS


def test_trade_stats_profit_factor_and_sd() -> None:
    day = date(2024, 1, 2)

    def trade(r: str) -> bt.ReplayTrade:
        return bt.ReplayTrade("A", day, "GREEN", day, day + timedelta(days=3), Decimal(10),
                              Decimal(9), Decimal(0), Decimal(r), "TIME_EXIT")

    stats = rr.trade_stats([trade("2"), trade("-1"), trade("-1")])
    assert stats["profit_factor"] == pytest.approx(1.0)
    assert stats["avg_r"] == pytest.approx(0.0)
    assert stats["sd_r"] == pytest.approx(math.sqrt(3))
    assert rr.trade_stats([]) == {"trades": 0}
