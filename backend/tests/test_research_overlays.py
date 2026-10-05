"""Index-overlay harness (N-04 / W-07a): synthetic fixtures only, never the real data."""

from __future__ import annotations

import json
import math
import random
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from scripts import core_accumulation_backtest as cb
from scripts import research_overlays as ro

TOL = 1e-9

# --------------------------------------------------------------------------- fixture helpers
#
# Short grid: two sessions per month (the 10th and the 20th), March 1999 .. June 2000.
# Indices: month m (0 = March 1999) has sessions 2m and 2m+1; the 20th is the month end.
# Warm-up March 1999 .. March 2000 = 13 month-ends (indices 1, 3, .., 25).
# Performance: first April 2000 session (index 26) .. last June 2000 session (index 31).

S0, END = 26, 31
PARAMS = replace(ro.FROZEN, performance_end=(2000, 6),
                 sub_windows=(("apr-may", (2000, 4), (2000, 5)),))


def _grid() -> list[date]:
    out: list[date] = []
    year, month = 1999, 3
    for _ in range(16):
        out += [date(year, month, 10), date(year, month, 20)]
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return out


DATES = _grid()


def _market(q: list[float], s: list[float] | None = None, rate: float = 0.0,
            dates: list[date] | None = None) -> ro.Market:
    dates = dates or DATES
    s = s if s is not None else list(q)
    zeros = [0.0] * len(dates)
    return ro.Market(dates, {ro.QQQ: list(q), ro.SPY: list(s)},
                     {ro.QQQ: list(zeros), ro.SPY: list(zeros)},
                     cb.cash_growth_factors(dates, {dates[0]: rate}))


def _factors(rate: float, dates: list[date] | None = None) -> list[float]:
    """Hand-written DTB3 accrual for a constant rate: 1 + rate/100 x calendar days / 365."""
    dates = dates or DATES
    return [1.0] + [1.0 + rate / 100.0 * (dates[i] - dates[i - 1]).days / 365.0
                    for i in range(1, len(dates))]


def _hand_sharpe(levels: list[float], factors: list[float]) -> float:
    xs = [levels[k] / levels[k - 1] - 1.0 - (factors[k] - 1.0) for k in range(1, len(levels))]
    n = len(xs)
    mean = sum(xs) / n
    var = sum((x - mean) ** 2 for x in xs) / (n - 1)
    return mean / math.sqrt(var) * math.sqrt(252)


def _hand_mdd(levels: list[float]) -> float:
    peak, worst = levels[0], 0.0
    for v in levels:
        peak = max(peak, v)
        worst = max(worst, 1.0 - v / peak)
    return worst


def _hand_cagr(levels: list[float], first: date, last: date) -> float:
    return float((levels[-1] / levels[0]) ** (365.25 / (last - first).days)) - 1.0


def _assert_metrics(m: ro.Metrics, levels: list[float], factors: list[float]) -> None:
    """``factors`` is grid-indexed; levels[k] is session S0+k."""
    factors = [1.0] + factors[S0 + 1: END + 1]
    assert m.complete
    assert m.first == DATES[S0].isoformat() and m.last == DATES[END].isoformat()
    assert m.sharpe == pytest.approx(_hand_sharpe(levels, factors), abs=TOL)
    assert m.max_drawdown == pytest.approx(_hand_mdd(levels), abs=TOL)
    assert m.cagr == pytest.approx(_hand_cagr(levels, DATES[S0], DATES[END]), abs=TOL)


# --------------------------------------------------------------------------- 1. known answers


def _o1_series() -> list[float]:
    return [100.0 + i for i in range(27)] + [90.0, 99.0, 95.0, 97.0, 100.0]


def test_o1_known_answer() -> None:
    q = _o1_series()
    m = _market(q)
    # Hand signals: March ME level 125 > SMA(107..125) = 116 -> QQQ; April ME 90 < 114.3 and
    # May ME 95 < 112.9 -> cash. Buy at the 26 close, sell at the 28 close (after earning 27-28).
    orders = ro.schedule(m, "O1", S0, END, PARAMS)
    assert [(o.signal, o.execute, o.weights) for o in orders] == [
        (25, 26, {"QQQ": 1.0}), (27, 28, {}), (29, 30, {})]
    c = 0.001
    eq = 1.0 / (1.0 + c)
    held_28 = eq * q[28] / q[26]
    after_sale = held_28 * (1.0 - c)
    levels = [1.0, eq * q[27] / q[26], after_sale, after_sale, after_sale, after_sale]
    sim = ro.run_design(m, "O1", S0, END, PARAMS)
    assert sim.levels == pytest.approx(levels, abs=TOL)
    assert sim.trades == 2
    assert sim.costs == pytest.approx(c * eq + c * held_28, abs=TOL)
    ev = ro.evaluate(m, S0, sim.levels, PARAMS)
    _assert_metrics(ev.full, levels, _factors(0.0))


def _o2_log_returns(a: float, b: float) -> list[float]:
    lr = [0.0]
    for j in range(1, 28):
        lr.append(a if j % 2 else -a)
    lr += [-b, b, 0.01, -0.02]
    return lr


def _hand_rv(xs: list[float]) -> float:
    n = len(xs)
    mean = sum(xs) / n
    return math.sqrt(sum((x - mean) ** 2 for x in xs) / (n - 1)) * math.sqrt(252)


def test_o2_known_answer() -> None:
    a, b, rate, c = 0.04, 0.3, 3.0, 0.001
    lr = _o2_log_returns(a, b)
    q = [100.0]
    for j in range(1, len(lr)):
        q.append(q[-1] * math.exp(lr[j]))
    m = _market(q, rate=rate)
    f = _factors(rate)
    assert m.cash == pytest.approx(f, abs=1e-15)
    # March ME (25): 11 x +a and 10 x -a -> sample SD = a sqrt(22/21).
    rv0 = a * math.sqrt(22.0 / 21.0) * math.sqrt(252)
    assert rv0 == pytest.approx(_hand_rv(lr[5:26]), abs=TOL)
    w0 = min(1.0, 0.20 / rv0)
    rv1 = _hand_rv(lr[9:30])  # May ME (29): returns 9..29
    w1 = min(1.0, 0.20 / rv1)
    assert w1 < w0 - 0.10  # forces the May rebalance; April's target equals w0 (no trade)
    v = 1.0 / (1.0 + c * w0)  # buy w0 at the 26 close from all cash
    eq, cash = w0 * v, (1.0 - w0) * v
    levels = [1.0]
    for k in (27, 28, 29, 30, 31):
        eq *= q[k] / q[k - 1]
        cash *= f[k]
        if k == 30:
            total = eq + cash
            v_after = (total - c * eq) / (1.0 - c * w1)  # sell down to w1 of post-cost value
            assert w1 * v_after < eq
            eq, cash = w1 * v_after, (1.0 - w1) * v_after
        levels.append(eq + cash)
    sim = ro.run_design(m, "O2", S0, END, PARAMS)
    assert [e["date"] for e in sim.executions] == ["2000-04-10", "2000-06-10"]
    assert sim.levels == pytest.approx(levels, abs=TOL)
    ev = ro.evaluate(m, S0, sim.levels, PARAMS)
    _assert_metrics(ev.full, levels, f)


def _o3_series() -> tuple[list[float], list[float]]:
    q, s = [100.0] * 32, [100.0] * 32
    q[25], s[25] = 120.0, 130.0  # March: SPY 30 % > QQQ 20 % > cash -> SPY
    q[26], s[26] = 121.0, 131.0
    q[27], s[27] = 150.0, 150.0  # April: exact tie 50 % each > cash -> QQQ
    q[28], s[28] = 151.0, 152.0
    q[29], s[29] = 100.5, 100.2  # May: 0.5 % / 0.2 %, below 12 months of 2 % cash -> cash
    q[30], s[30] = 101.0, 99.0
    q[31], s[31] = 102.0, 98.0
    return q, s


def test_o3_known_answer() -> None:
    rate, c = 2.0, 0.001
    q, s = _o3_series()
    m = _market(q, s, rate=rate)
    f = _factors(rate)
    orders = ro.schedule(m, "O3", S0, END, PARAMS)
    assert [o.weights for o in orders] == [{"SPY": 1.0}, {"QQQ": 1.0}, {}]
    e = 1.0 / (1.0 + c)  # buy SPY at the 26 close
    l27 = e * s[27] / s[26]
    held_28 = e * s[28] / s[26]
    switched = held_28 * (1.0 - c) / (1.0 + c)  # sell SPY, buy QQQ, both sides charged
    l29 = switched * q[29] / q[28]
    sold = switched * q[30] / q[28] * (1.0 - c)
    levels = [1.0, l27, switched, l29, sold, sold * f[31]]
    sim = ro.run_design(m, "O3", S0, END, PARAMS)
    assert sim.levels == pytest.approx(levels, abs=TOL)
    assert sim.trades == 3
    ev = ro.evaluate(m, S0, sim.levels, PARAMS)
    _assert_metrics(ev.full, levels, f)


# --------------------------------------------------------------------------- 2. calendar, ties


def test_month_end_detection_skips_the_final_session() -> None:
    dates = [date(2021, 1, 28), date(2021, 1, 29), date(2021, 2, 1), date(2021, 2, 26),
             date(2021, 3, 1), date(2021, 3, 31)]
    assert ro.month_end_indices(dates) == [1, 3]


def test_targets_execute_at_the_next_session_close() -> None:
    m = _market(_o1_series())
    month_ends = set(ro.month_end_indices(DATES))
    for design in ("O1", "O2", "O3", "O1-SPY", "O2-SPY"):
        orders = ro.schedule(m, design, S0, END, PARAMS)
        assert orders[0].execute == S0
        for o in orders:
            assert o.signal in month_ends and o.execute == o.signal + 1


def test_performance_window_bounds() -> None:
    assert ro.performance_bounds(DATES, PARAMS) == (S0, END)
    with pytest.raises(SystemExit):
        ro.performance_bounds(DATES[:-1] + [date(2000, 7, 3)], PARAMS)
    with pytest.raises(SystemExit):  # nothing before the start month: no warm-up month end
        ro.performance_bounds(DATES[S0:], PARAMS)


def test_o1_equality_goes_to_cash() -> None:
    flat = [100.0] * 32
    month_ends = ro.month_end_indices(DATES)[:13]
    assert ro.o1_target(flat, month_ends, ro.QQQ) == {}
    rising = list(flat)
    rising[month_ends[-1]] = 100.0 + 1e-9
    assert ro.o1_target(rising, month_ends, ro.QQQ) == {"QQQ": 1.0}
    assert ro.o1_target(flat, month_ends[:9], ro.QQQ) is None  # 9 observations: undefined


def test_o2_zero_vol_is_full_weight_and_cap_at_one() -> None:
    assert ro.o2_target([100.0] * 30, 25, ro.QQQ) == {"QQQ": 1.0}
    assert ro.o2_weight(0.0) == 1.0
    assert ro.o2_weight(0.10) == 1.0
    assert ro.o2_weight(0.40) == pytest.approx(0.5)
    assert ro.realised_vol([100.0] * 30, 20) is None  # 20 returns only


def test_o3_equity_tie_needs_to_beat_cash_strictly() -> None:
    month_ends = ro.month_end_indices(DATES)[:13]
    flat = _market([100.0] * 32, rate=0.0)
    assert ro.o3_target(flat, month_ends) == {}  # tie at 0 % == cash 0 %: not strictly above
    q, s = [100.0] * 32, [100.0] * 32
    q[25] = s[25] = 101.0
    assert ro.o3_target(_market(q, s, rate=0.0), month_ends) == {"QQQ": 1.0}  # tie -> QQQ
    s[25] = 101.5
    assert ro.o3_target(_market(q, s, rate=0.0), month_ends) == {"SPY": 1.0}
    assert ro.o3_target(flat, month_ends[:12]) is None


def test_o2_band_is_inclusive_at_ten_points_and_uses_the_drifted_weight() -> None:
    params = replace(PARAMS, cost=0.0)
    m = _market([100.0] * 32)
    first = ro.Order(25, 26, {"QQQ": 0.5})
    for target, trades in ((0.6, 2), (0.59, 1), (0.4, 2), (0.41, 1)):
        sim = ro.simulate(m, [first, ro.Order(27, 28, {"QQQ": target})], S0, END, params,
                          band=params.band)
        assert sim.trades == trades, target
    # initial order from all cash: a target below 0.10 is never bought
    sim = ro.simulate(m, [ro.Order(25, 26, {"QQQ": 0.09})], S0, END, params, band=params.band)
    assert sim.trades == 0


# --------------------------------------------------------------------------- yahoo fixtures


def _ts(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, 14, 30, tzinfo=UTC).timestamp())


def _weekdays(start: date, end: date) -> list[date]:
    out, d = [], start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _yahoo(symbol: str, dates: list[date], close: list[float], dividends: dict[date, float],
           splits: dict[date, str] | None = None, adjclose: list[float] | None = None
           ) -> dict[str, Any]:
    if adjclose is None:
        tr = cb.total_return_index(dates, close, dividends)
        adjclose = [t * close[0] for t in tr]
    events: dict[str, Any] = {
        "dividends": {str(_ts(d)): {"amount": a, "date": _ts(d)} for d, a in dividends.items()},
        "splits": {str(_ts(d)): {"date": _ts(d), "splitRatio": r}
                   for d, r in (splits or {}).items()},
    }
    return {"chart": {"result": [{
        "meta": {"symbol": symbol},
        "timestamp": [_ts(d) for d in dates],
        "events": events,
        "indicators": {"quote": [{"close": close}], "adjclose": [{"adjclose": adjclose}]},
    }]}}


def _walk(n: int, seed: int) -> list[float]:
    rng = random.Random(seed)
    out = [100.0]
    for _ in range(n - 1):
        out.append(out[-1] * math.exp(rng.gauss(0.0003, 0.012)))
    return out


def _quarterly(dates: list[date], close: list[float], first_year: int) -> dict[date, float]:
    out: dict[date, float] = {}
    for i, d in enumerate(dates):
        if d.year >= first_year and d.month in (3, 6, 9, 12) and 20 <= d.day <= 24 and not any(
                p.year == d.year and p.month == d.month for p in out):
            out[d] = round(0.002 * close[i], 4)
    return out


def _write_dataset(root: Path, end: date = date(2022, 1, 7), *, qqq_dividends: Any = None,
                   qqq_adj: Any = None) -> None:
    s_dates = _weekdays(date(1999, 3, 1), end)
    q_dates = [d for d in s_dates if d >= date(1999, 3, 10)]
    q_close, s_close = _walk(len(q_dates), 1), _walk(len(s_dates), 2)
    q_div = _quarterly(q_dates, q_close, 2003) if qqq_dividends is None else qqq_dividends
    s_div = _quarterly(s_dates, s_close, 1999)
    adj = qqq_adj(q_dates, q_close, q_div) if qqq_adj else None
    (root / "QQQ.json").write_text(json.dumps(_yahoo("QQQ", q_dates, q_close, q_div,
                                                     adjclose=adj)))
    (root / "SPY.json").write_text(json.dumps(_yahoo("SPY", s_dates, s_close, s_div)))
    rows = ["observation_date,DTB3"]
    for d in _weekdays(date(1999, 1, 4), end):
        value = "." if (d.month, d.day) == (7, 4) else f"{4.5 if d.year < 2002 else 1.5:.2f}"
        rows.append(f"{d.isoformat()},{value}")
    (root / "DTB3.csv").write_text("\n".join(rows) + "\n")


# --------------------------------------------------------------------------- 3. the hard cap


def test_loader_drops_bars_after_2021_12_31_and_reports_it(tmp_path: Path) -> None:
    dates = _weekdays(date(2021, 12, 27), date(2022, 1, 6))
    close = [100.0 + i for i in range(len(dates))]
    divs = {date(2021, 12, 29): 0.5, date(2022, 1, 4): 0.5}
    path = tmp_path / "QQQ.json"
    path.write_text(json.dumps(_yahoo("QQQ", dates, close, divs,
                                      splits={date(2022, 1, 5): "2:1"})))
    series, record = ro.load_yahoo_capped(path)
    assert series.dates[-1] == date(2021, 12, 31)
    assert max(series.dividends) == date(2021, 12, 29) and series.splits == []
    assert (record.dropped, record.kept) == (4, 5)
    assert (record.first_dropped, record.last_dropped) == ("2022-01-03", "2022-01-06")
    assert (record.dividends_dropped, record.splits_dropped) == (1, 1)
    csv = tmp_path / "DTB3.csv"
    csv.write_text("observation_date,DTB3\n2021-12-30,0.05\n2021-12-31,.\n2022-01-03,0.06\n")
    rates, r_rec = ro.load_dtb3_capped(csv)
    assert rates == {date(2021, 12, 30): 0.05}
    assert (r_rec.dropped, r_rec.first_dropped) == (1, "2022-01-03")


# --------------------------------------------------------------------------- 4. data guards


def test_missing_dividend_year_stops_the_run(tmp_path: Path) -> None:
    def adj_with_hidden_2000_dividend(dates: list[date], close: list[float],
                                      _divs: dict[date, float]) -> list[float]:
        hidden = {date(2000, 6, 20): round(0.003 * close[dates.index(date(2000, 6, 20))], 4)}
        tr = cb.total_return_index(dates, close, hidden)
        return [t * close[0] for t in tr]

    _write_dataset(tmp_path, end=date(2001, 12, 31), qqq_dividends={},
                   qqq_adj=adj_with_hidden_2000_dividend)
    with pytest.raises(SystemExit, match="dividends missing in 2000"):
        ro.load_market(tmp_path)
    with pytest.raises(SystemExit):
        ro.run(tmp_path, tmp_path / "out.json")
    assert not (tmp_path / "out.json").exists()


def test_failed_adjclose_cross_check_stops_the_run(tmp_path: Path) -> None:
    def drifting_adj(dates: list[date], close: list[float], divs: dict[date, float]
                     ) -> list[float]:
        tr = cb.total_return_index(dates, close, divs)
        return [t * close[0] * (1.02 if d.year == 2001 else 1.0)
                for d, t in zip(dates, tr, strict=True)]

    _write_dataset(tmp_path, end=date(2001, 12, 31), qqq_adj=drifting_adj)
    with pytest.raises(SystemExit, match="TR vs adjclose discrepancy"):
        ro.load_market(tmp_path)


def test_dividend_off_the_session_grid_stops_the_run(tmp_path: Path) -> None:
    _write_dataset(tmp_path, end=date(2001, 12, 31), qqq_dividends={date(2000, 6, 17): 0.1})
    with pytest.raises(SystemExit, match="non-session day"):
        ro.load_market(tmp_path)


# --------------------------------------------------------------------------- 5. gates


def _metrics(sharpe: float | None, dd: float | None = 0.3, cagr: float | None = 0.05,
             complete: bool = True) -> ro.Metrics:
    return ro.Metrics(sharpe, dd, cagr, complete, "2000-04-03", "2021-12-31", 100)


def _evaluated(full: ro.Metrics, subs: list[ro.Metrics]) -> ro.Evaluated:
    names = [name for name, _, _ in ro.SUB_WINDOWS]
    return ro.Evaluated(full, dict(zip(names, subs, strict=True)))


QQQ_EV = _evaluated(_metrics(0.5, 0.8, 0.05), [_metrics(s) for s in (0.2, 0.3, 0.4, 0.5)])


def test_gates_pass_three_and_fail_the_fourth_sub_window() -> None:
    design = _evaluated(_metrics(0.7, 0.4, 0.04),
                        [_metrics(s) for s in (0.2, 0.3, 0.4, 0.1999)])
    g = ro.gates(design, QQQ_EV)
    assert g["sharpe"]["pass"] and g["max_drawdown"]["pass"] and g["cagr"]["pass"]
    windows = g["sub_windows"]["windows"]
    assert [w["pass"] for w in windows.values()] == [True, True, True, False]
    assert windows["2009-04..2019-12"]["threshold"] == pytest.approx(0.2)
    assert not g["sub_windows"]["pass"] and not g["pass"]


def test_gates_all_pass_at_the_unrounded_boundaries() -> None:
    design = _evaluated(_metrics(0.5 + 0.15, 0.6 * 0.8, 0.05 - 0.02),
                        [_metrics(s - 0.30) for s in (0.2, 0.3, 0.4, 0.5)])
    g = ro.gates(design, QQQ_EV)
    assert g["pass"]
    worse = _evaluated(_metrics(0.5 + 0.15 - 1e-12, 0.48, 0.03),
                       [_metrics(s) for s in (0.2, 0.3, 0.4, 0.5)])
    assert not ro.gates(worse, QQQ_EV)["sharpe"]["pass"]


def test_undefined_or_incomplete_metrics_cannot_pass() -> None:
    good_subs = [_metrics(s) for s in (0.2, 0.3, 0.4, 0.5)]
    undefined = ro.gates(_evaluated(_metrics(None, 0.4, 0.04), good_subs), QQQ_EV)
    assert not undefined["sharpe"]["pass"] and not undefined["pass"]
    # an undefined full-window metric also blocks the other full-window gates
    assert not undefined["max_drawdown"]["pass"] and not undefined["cagr"]["pass"]
    incomplete = ro.gates(_evaluated(_metrics(0.7, 0.4, 0.04, complete=False), good_subs),
                          QQQ_EV)
    assert not incomplete["pass"]
    subs = good_subs[:3] + [_metrics(0.9, complete=False)]
    assert not ro.gates(_evaluated(_metrics(0.7, 0.4, 0.04), subs), QQQ_EV)["pass"]


def test_window_metrics_flags_windows_outside_the_simulation() -> None:
    m = _market(_o1_series())
    sim = ro.run_design(m, "O1", S0, END, PARAMS)
    inside = ro.window_metrics(m, S0, sim.levels, (2000, 5), (2000, 6), PARAMS)
    assert inside.complete and inside.first == "2000-04-20" and inside.returns == 4
    early = ro.window_metrics(m, S0, sim.levels, (2000, 3), (2000, 6), PARAMS)
    assert not early.complete
    late = ro.window_metrics(m, S0, sim.levels, (2000, 5), (2000, 7), PARAMS)
    assert not late.complete
    assert ro.sharpe([1.0, 1.0, 1.0], [1.0, 1.0, 1.0]) is None  # zero variance: undefined
    assert ro.sharpe([1.0, 1.1], [1.0, 1.0]) is None  # one return: undefined


# --------------------------------------------------------------------------- 6. comparator costs


def test_buy_and_hold_comparators_pay_the_initial_purchase_cost() -> None:
    q, s = _o3_series()
    m = _market(q, s, rate=2.0)
    for name, tr in (("BH-QQQ", q), ("BH-SPY", s)):
        sim = ro.run_design(m, name, S0, END, PARAMS)
        expected = [1.0] + [tr[k] / tr[S0] / 1.001 for k in range(S0 + 1, END + 1)]
        assert sim.levels == pytest.approx(expected, abs=TOL)
        assert sim.trades == 1
        assert sim.costs == pytest.approx(0.001 / 1.001, abs=TOL)
    flat = ro.run_design(_market([100.0] * 32), "BH-QQQ", S0, END, PARAMS)
    assert flat.levels[1:] == pytest.approx([1 / 1.001] * 5, abs=TOL)


# --------------------------------------------------------------------------- tax sensitivity


def test_tax_on_distributions_and_terminal_liquidation() -> None:
    q = [100.0] * 26 + [100.0, 101.0, 102.0, 103.0, 104.0, 110.0]
    m = _market(q)
    m.div_frac[ro.QQQ][28] = 0.01  # 1 % of the ex-date level is a distribution
    c, t = 0.001, 0.238
    sim = ro.run_design(m, "BH-QQQ", S0, END, PARAMS, tax=True)
    units = (1.0 / (1.0 + c)) / q[26]
    basis = 1.0  # purchase notional plus its cost
    dist = units * q[28] * 0.01
    units -= t * dist / q[28]
    basis += dist * (1.0 - t)
    value = units * q[31]
    gain = value * (1.0 - c) - basis
    expected = value * (1.0 - c) - t * gain
    assert sim.liquidation_value == pytest.approx(expected, abs=TOL)
    assert sim.taxes == pytest.approx(t * dist + t * gain, abs=TOL)


def test_loss_carryforward_offsets_later_gains_but_not_distributions() -> None:
    params = replace(PARAMS, cost=0.0)
    q = [100.0] * 26 + [100.0, 80.0, 80.0, 80.0, 120.0, 120.0]
    orders = [ro.Order(25, 26, {"QQQ": 1.0}), ro.Order(27, 28, {}),
              ro.Order(28, 29, {"QQQ": 1.0}), ro.Order(29, 30, {})]
    # Buy 1.0 at 100; sell 0.8 at 80 (loss 0.2 carried, no refund); rebuy 0.8 at 80; sell
    # 1.2 at 120 (gain 0.4, 0.2 of it offset) -> tax 0.238 x 0.2.
    sim = ro.simulate(_market(q), orders, S0, END, params, tax=True, liquidate=True)
    assert sim.taxes == pytest.approx(0.238 * 0.2, abs=TOL)
    assert sim.liquidation_value == pytest.approx(1.2 - 0.238 * 0.2, abs=TOL)
    # A distribution while the 0.2 loss is carried is taxed in full: 5 % of 1.2 at the 30 close.
    m = _market(q)
    m.div_frac[ro.QQQ][30] = 0.05
    sim = ro.simulate(m, orders[:3], S0, END, params, tax=True)
    assert sim.taxes == pytest.approx(0.238 * 1.2 * 0.05, abs=TOL)


# --------------------------------------------------------------------------- end to end


def test_study_on_the_short_fixture_reports_every_attempt() -> None:
    q, s = _o3_series()
    out = ro.study(_market(q, s, rate=2.0), PARAMS)
    assert set(out["designs"]) == {"O1", "O2", "O3"}
    assert set(out["comparators"]) == {"BH-QQQ", "BH-SPY"}
    assert set(out["secondary_report_only"]) == {"O1-SPY", "O2-SPY"}
    assert out["multiplicity"]["designs_tested"] == 3
    assert out["multiplicity"]["designs_passed"] == sum(
        out["designs"][n]["gates"]["pass"] for n in ("O1", "O2", "O3"))
    assert set(out["tax_sensitivity"]["rows"]) == {"BH-QQQ", "BH-SPY", "O1", "O2", "O3",
                                                   "O1-SPY", "O2-SPY"}
    assert "SENSITIVITY ONLY" in out["summary"] and "discount basis" in out["summary"]


def test_main_end_to_end_on_a_synthetic_dataset(tmp_path: Path,
                                                capsys: pytest.CaptureFixture[str]) -> None:
    _write_dataset(tmp_path)
    out = tmp_path / "overlays.json"
    assert ro.main(["--data", str(tmp_path), "--out", str(out)]) == 0
    result = json.loads(out.read_text())
    caps = {r["file"]: r for r in result["inputs"]["cap_records"]}
    assert caps["QQQ.json"]["dropped"] == 5 and caps["QQQ.json"]["first_dropped"] == "2022-01-03"
    assert caps["DTB3.csv"]["dropped"] == 5
    assert result["inputs"]["date_cap"] == "2021-12-31"
    assert set(result["inputs"]["files"]) == {"QQQ.json", "SPY.json", "DTB3.csv"}
    assert result["data_checks"]["grid"]["last"] == "2021-12-31"
    assert result["data_checks"]["QQQ"]["years_without_dividends_confirmed"] == [
        1999, 2000, 2001, 2002]
    assert result["performance"]["start"] == "2000-04-03"
    assert result["performance"]["end"] == "2021-12-31"
    assert result["multiplicity"]["designs_tested"] == 3
    for name in ("O1", "O2", "O3"):
        row = result["designs"][name]
        assert row["full"]["complete"]
        assert set(row["sub_windows"]) == {w[0] for w in ro.SUB_WINDOWS}
        assert all(row["sub_windows"][w]["complete"] for w in row["sub_windows"])
        assert isinstance(row["gates"]["pass"], bool)
    assert result["comparators"]["BH-QQQ"]["trades"] == 1
    assert "Designs tested: 3" in capsys.readouterr().out
