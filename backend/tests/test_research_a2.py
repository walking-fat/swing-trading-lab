"""T9 Phase A2 simulators (docs/20) on synthetic fixtures."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from scripts import research_a2 as a2


def _geom(n: int, start: float, step: float) -> list[float]:
    return [start * (1 + step) ** i for i in range(n)]


def test_wilder_atr_constant_range_known_answer() -> None:
    closes = [100.0] * 80
    highs = [101.0] * 80
    lows = [99.0] * 80
    assert a2.wilder_atr(highs, lows, closes, 79, 20) == pytest.approx(2.0)


def test_vol_managed_is_all_bil_below_sma200_and_full_above_in_calm_uptrend() -> None:
    n = 260
    bil = _geom(n, 100.0, 0.0001)
    falling = _geom(n, 100.0, -0.001)
    path, weights = a2.vol_managed(falling, bil, 230, n - 1)
    assert max(weights) == 0.0
    assert path[-1] == pytest.approx(bil[-1] / bil[230])
    rising = _geom(n, 100.0, 0.001)  # zero realized vol -> weight capped at 1.0
    path, weights = a2.vol_managed(rising, bil, 230, n - 1, cost=0.0)
    assert weights[-1] == pytest.approx(1.0)
    # one session of BIL (lag), then fully in QQQ
    assert path[-1] == pytest.approx(bil[231] / bil[230] * rising[-1] / rising[231])


def test_vol_managed_charges_cost_only_when_band_is_crossed() -> None:
    n = 260
    bil = [100.0] * n
    rising = _geom(n, 100.0, 0.001)
    path, _ = a2.vol_managed(rising, bil, 230, n - 1, cost=0.001)
    no_cost, _ = a2.vol_managed(rising, bil, 230, n - 1, cost=0.0)
    assert path[-1] == pytest.approx(no_cost[-1] * (1 - 0.001), rel=1e-9)


def _ohlc(closes: list[float], spread: float = 0.5) -> a2.Ohlc:
    return a2.Ohlc(closes, [c + spread for c in closes], [c - spread for c in closes], closes)


def test_trend_following_enters_on_breakout_and_exits_on_stop() -> None:
    n = 300
    flat = [100.0] * 250
    # breakout on index 250, ride up, then collapse through the trailing stop
    up = [101.0 + i for i in range(20)]
    down = [up[-1] - 5.0] * (n - 270)  # gap through the 4xATR trail, above entry
    closes = flat + up + down
    closes[:200] = _geom(200, 80.0, 0.001)  # keep SMA200 below price at the breakout
    data = {"AAA": _ohlc(closes)}
    bil = [100.0] * n
    result = a2.trend_following(data, bil, 240, n - 1, cost=0.0)
    closed = [t for t in result["trades"] if t["reason"] != "OPEN"]
    assert len(closed) >= 1 and closed[0]["reason"] in {"STOP", "CHANNEL_EXIT"}
    assert closed[0]["r"] > 0
    # flat after the exit: equity equals cash, exposure zero
    assert result["exposure"][-1] == 0.0
    assert result["equity"][-1] > result["equity"][0]


def test_trend_following_respects_notional_cap() -> None:
    n = 300
    closes = _geom(200, 80.0, 0.001) + [100.0] * 50 + [101.0 + i * 0.1 for i in range(50)]
    data = {"AAA": _ohlc(closes, spread=0.05)}  # tiny ATR -> risk sizing would exceed cap
    result = a2.trend_following(data, [100.0] * n, 240, n - 1, cost=0.0)
    peak_fraction = max(e / q for e, q in zip(result["exposure"], result["equity"], strict=True))
    assert peak_fraction <= a2.TF_NOTIONAL_CAP * 1.2


def test_rank_momentum_filters_price_anchor_and_liquidity() -> None:
    universe = ["A", "B", "C", "D", "E"]
    dv = {"A": 5.0, "B": 4.0, "C": 3.0, "D": 2.0, "E": 1.0}
    price = {"A": 10.0, "B": 3.0, "C": 10.0, "D": 10.0, "E": 10.0}
    a21 = {"A": 110.0, "B": 300.0, "C": 150.0, "D": 200.0}
    a252 = {"A": 100.0, "B": 100.0, "C": 100.0, "D": 100.0}
    assert a2.rank_momentum(universe, dv, price, a21, a252, size=2, top=5) == ["C", "A"]
    assert a2.rank_momentum(universe, dv, price, a21, a252, size=10, top=2) == ["D", "C"]


def test_momentum_portfolio_sells_delisted_ticker_at_last_close_into_bil() -> None:
    sessions = [date(2024, 1, 29) + timedelta(days=i) for i in range(10)]
    bil = [100.0] * 10
    prices = {"X": {d: 10.0 + i for i, d in enumerate(sessions[:6])}}
    path, exposure = a2.momentum_portfolio(sessions, [1], {1: ["X"]}, prices, bil, 0, 9,
                                           cost=0.0)
    # bought at 11 on index 1, last close 15 on index 5, then BIL (flat)
    assert path[-1] == pytest.approx(15 / 11)
    assert exposure[-1] == 0.0


def test_gate_w1_w2_and_robustness() -> None:
    def m(total: float, sharpe: float, dd: float) -> dict[str, float]:
        return {"total_return": total, "sharpe": sharpe, "max_drawdown": dd}

    def block(total: float, sharpe: float, dd: float, h: float = 1.0) -> dict[str, object]:
        return {"full": m(total, sharpe, dd), "h1": m(0, h, 0), "h2": m(0, h, 0)}

    bench = {"QQQ": block(1.0, 1.0, -0.23), "SPY": block(0.8, 0.9, -0.19),
             "60/40 SPY-IEF": block(0.4, 0.8, -0.14), "BIL": block(0.1, 0.0, 0.0)}
    assert a2.gate(block(1.1, 0.9, -0.3), bench)["PASS"]  # W1
    g = a2.gate(block(0.92, 1.2, -0.15), bench)
    assert g["W2"] and not g["W1"] and g["PASS"]
    assert not a2.gate(block(0.85, 1.2, -0.15), bench)["PASS"]  # < 90 % of QQQ
    assert not a2.gate(block(1.1, 0.9, -0.3, h=0.5), bench)["PASS"]  # robustness
