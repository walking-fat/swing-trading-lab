"""C2 stage 1, the instrumented A2-2 sleeve (docs/26 items 3, 5-12): synthetic fixtures only.

Every input is built in the test; no market data file is read. Names carry the docs/26 section
1.3 bullet they cover.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence

import pytest

from scripts import research_a2 as a2
from scripts import research_etf_trend as et

NAN = math.nan
C = 0.001


def _bars(close: Sequence[float], *, open_: Sequence[float] | None = None,
          spread: float = 0.5, first: int = 0, dividends: dict[int, float] | None = None,
          low: dict[int, float] | None = None) -> et.FundBars:
    o = list(open_) if open_ is not None else list(close)
    h = [NAN if k < first else max(o[k], close[k]) + spread for k in range(len(close))]
    lo = [NAN if k < first else min(o[k], close[k]) - spread for k in range(len(close))]
    for k, v in (low or {}).items():
        lo[k] = v
    c = [NAN if k < first else x for k, x in enumerate(close)]
    o = [NAN if k < first else x for k, x in enumerate(o)]
    return et.FundBars(o, h, lo, c, dict(dividends or {}), first)


def _rising(n: int, start: float = 50.0, step: float = 0.1) -> list[float]:
    return [start + step * k for k in range(n)]


def _random_ohlc(seed: int, n: int) -> a2.Ohlc:
    rng = random.Random(seed)
    o, h, lo, c = [], [], [], []
    prev = 40.0 + 7 * seed
    drift = 0.0
    for k in range(n):
        if k % 120 == 0:
            drift = rng.choice([-0.004, -0.001, 0.002, 0.004, 0.006])
        op = prev * math.exp(rng.gauss(0.0, 0.006))
        cl = op * math.exp(rng.gauss(drift, 0.015))
        hi = max(op, cl) * math.exp(abs(rng.gauss(0.0, 0.006)))
        lw = min(op, cl) * math.exp(-abs(rng.gauss(0.0, 0.006)))
        o.append(op)
        h.append(hi)
        lo.append(lw)
        c.append(cl)
        prev = cl
    return a2.Ohlc(o, h, lo, c)


def _bil(n: int, seed: int) -> list[float]:
    rng = random.Random(1000 + seed)
    out = [100.0]
    for _ in range(n - 1):
        out.append(out[-1] * (1 + rng.uniform(0.0, 0.0003)))
    return out


# --------------------------------------------------------------------------- parity (item 14)


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
@pytest.mark.parametrize("earns", [True, False])
def test_parity_sleeve_equals_trend_following_equity_exposure_trades(seed: int,
                                                                     earns: bool) -> None:
    n, base = 900, 230
    names = et.FUNDS[:9]
    data = {s: _random_ohlc(seed * 31 + k, n) for k, s in enumerate(names)}
    bil = _bil(n, seed)
    ref = a2.trend_following(data, bil, base, n - 1, cash_earns_bil=earns)
    factors = et.bil_factors(bil) if earns else [1.0] * n
    got = et.run_sleeve({s: et.fund_bars_from_ohlc(d) for s, d in data.items()}, factors,
                        base, n - 1)
    assert got.equity == ref["equity"]
    assert got.exposure == ref["exposure"]
    assert got.trades == ref["trades"]
    assert len([t for t in ref["trades"] if t["reason"] == "STOP"]) > 0
    assert len([t for t in ref["trades"] if t["reason"] == "CHANNEL_EXIT"]) > 0
    # the fill stream carries every trade of the reference, with requested quantities
    sells = [f for f in got.fills if f.side == "SELL"]
    assert [(f.symbol, f.session, f.reason) for f in sells] == [
        (t["symbol"], t["exit_index"], t["reason"]) for t in ref["trades"]
        if t["reason"] != "OPEN"]


def test_parity_holds_with_the_registered_nineteen_funds() -> None:
    n, base = 700, 210
    data = {s: _random_ohlc(500 + k, n) for k, s in enumerate(et.FUNDS)}
    bil = _bil(n, 9)
    ref = a2.trend_following(data, bil, base, n - 1)
    got = et.run_sleeve({s: et.fund_bars_from_ohlc(d) for s, d in data.items()},
                        et.bil_factors(bil), base, n - 1)
    assert (got.equity, got.exposure, got.trades) == (ref["equity"], ref["exposure"],
                                                      ref["trades"])
    assert max(len(q) for q in got.quantities.values()) > 0


def test_parity_records_per_position_daily_marks_and_quantities() -> None:
    n, base = 600, 220
    data = {s: _random_ohlc(70 + k, n) for k, s in enumerate(et.FUNDS[:6])}
    got = et.run_sleeve({s: et.fund_bars_from_ohlc(d) for s, d in data.items()},
                        [1.0] * n, base, n - 1)
    held: dict[str, int] = {}
    sym: dict[str, str] = {}
    for i in range(base + 1, n):
        for f in (f for f in got.fills if f.session == i):
            if f.side == "BUY":
                held[f.position_id] = f.quantity
                sym[f.position_id] = f.symbol
            else:
                assert held.pop(f.position_id) == f.quantity
        assert got.quantities[i] == held
        assert got.marks[i] == {p: data[sym[p]].close[i] for p in held}
        exposure = sum(q * got.marks[i][p] for p, q in held.items())
        assert got.exposure[i - base] == pytest.approx(exposure, rel=1e-12)


# --------------------------------------------------------------------------- item 5 warm-up


@pytest.mark.parametrize("prior, signals", [(199, False), (200, True), (201, True)])
def test_warmup_199_200_201_own_prior_sessions_with_a_late_admission(prior: int,
                                                                     signals: bool) -> None:
    n, base = 300, 260
    first = base - prior  # a late fund: no observation before ``first`` on the grid
    late = _bars(_rising(n, 20.0, 0.2), first=first)
    early = _bars([50.0] * n)  # flat: never signals
    got = et.run_sleeve({"SPY": early, "EEM": late}, [1.0] * n, base, n - 1)
    assert ("EEM" in got.signals[base]) is signals
    rec = got.warmup["EEM"]
    assert rec.first_observed == first
    assert rec.first_eligible == first + 200
    assert rec.first_signal == (base if signals else base + 1)
    assert got.warmup["SPY"].first_signal is None


def test_warmup_counts_the_funds_own_history_not_the_grid_position() -> None:
    # Grid position 260 is far past 200, but the fund started at 100: 160 own sessions.
    n, base = 330, 260
    late = _bars(_rising(n, 20.0, 0.2), first=100)
    got = et.run_sleeve({"EEM": late}, [1.0] * n, base, n - 1)
    assert got.signals[base] == []
    assert got.warmup["EEM"].first_eligible == 300
    assert got.warmup["EEM"].first_signal == 300
    assert got.fills[0].session == 301 and got.fills[0].symbol == "EEM"


# --------------------------------------------------------------------------- item 9 ranking


def test_ranking_stable_order_for_equal_ranks_follows_the_registered_order() -> None:
    n, base = 300, 250
    same = _rising(n, 30.0, 0.1)
    for order in (("SPY", "QQQ"), ("QQQ", "SPY")):
        data = {s: _bars(same) for s in order}
        got = et.run_sleeve(data, [1.0] * n, base, base + 1)
        assert got.signals[base] == list(order)
        assert [f.symbol for f in got.fills if f.session == base + 1] == list(order)


def test_ranking_by_the_126_session_ratio_highest_first() -> None:
    n, base = 300, 250
    data = {s: _bars(_rising(n, 30.0, step)) for s, step in
            (("SPY", 0.05), ("QQQ", 0.15), ("DIA", 0.10))}
    got = et.run_sleeve(data, [1.0] * n, base, base + 1)
    assert got.signals[base] == ["QQQ", "DIA", "SPY"]


def test_binding_ten_position_limit() -> None:
    n, base = 300, 250
    # A wide bar (spread 4) keeps each risk-sized position near 5 % of equity, so the cash and
    # gross capacity allow far more than ten: the ten-position limit binds.
    data = {s: _bars(_rising(n, 100.0, 0.05 + 0.001 * k), spread=4.0)
            for k, s in enumerate(et.FUNDS[:12])}
    got = et.run_sleeve(data, [1.0] * n, base, base + 1)
    ranked = got.signals[base]
    assert len(ranked) == 12
    bought = [f.symbol for f in got.fills if f.session == base + 1]
    assert bought == ranked[:10]
    plan = got.plans[base]
    assert [o.symbol for o in plan.orders] == ranked[:10]
    assert plan.skipped == tuple((s, "POSITION_LIMIT") for s in ranked[10:])
    assert got.equity[-1] > 0 and got.exposure[-1] < 0.6 * got.equity[-1]


# --------------------------------------------------------------------------- items 6, 7, 9


def _one_entry(open_next: float, *, spread: float = 0.5, n: int = 262, base: int = 250,
               cash_rate: float = 0.0) -> tuple[et.SleeveResult, et.FundBars]:
    close = _rising(n, 50.0, 0.1)
    opens = list(close)
    opens[base + 1] = open_next
    bars = _bars(close, open_=opens, spread=spread)
    factors = [1.0 + cash_rate] * n
    return et.run_sleeve({"XLK": bars}, factors, base, n - 1), bars


def test_entry_cap_calculations_risk_notional_cash_and_gross_capacity() -> None:
    got, bars = _one_entry(75.0)
    base = 250
    atr = a2.wilder_atr(bars.high, bars.low, bars.close, base, 20)
    price = 75.0 * (1 + C)
    eq = 100_000.0
    risk_shares = 0.01 * eq / (3 * atr)
    cap_shares = 0.20 * eq / price
    assert cap_shares < risk_shares  # the 20 % notional cap binds here
    buy = got.fills[0]
    assert buy.quantity == int(min(risk_shares, cap_shares)) == 266
    # the ATR is the reference function at the signal session, not a full-history series
    assert got.plans[base].orders[0].atr == atr


def test_entry_cap_cash_and_gross_capacity_bind_after_the_opening_exit() -> None:
    # Six funds signal together with a tight bar: the 20 % cap gives each about 20 %; the sixth
    # is cut by available cash and gross capacity (held positions valued at that open).
    n, base = 300, 250
    data = {s: _bars(_rising(n, 40.0, 0.05 + 0.01 * k), spread=0.05)
            for k, s in enumerate(et.FUNDS[:6])}
    got = et.run_sleeve(data, [1.0] * n, base, base + 1)
    buys = [f for f in got.fills if f.session == base + 1]
    spent = sum(f.quantity * f.cost_inclusive_price for f in buys)
    assert spent <= 100_000.0
    last = buys[-1]
    gross = sum(f.quantity * f.price for f in buys[:-1])
    expect = min(int(min(0.01 * 1e5 / (3 * a2.wilder_atr(data[last.symbol].high,
                                                         data[last.symbol].low,
                                                         data[last.symbol].close, base, 20)),
                         0.2 * 1e5 / last.cost_inclusive_price)),
                 int(max(0.0, min(1e5 - spent + last.quantity * last.cost_inclusive_price,
                                  1e5 - gross)) / last.cost_inclusive_price))
    assert last.quantity == expect
    assert len(buys) == 6
    uncapped = int(0.2 * 1e5 / last.cost_inclusive_price)
    assert 1 <= last.quantity < uncapped  # cut by available cash and gross capacity


def test_opening_channel_exit_frees_cash_before_entries() -> None:
    n, base, start = 290, 250, 230
    # XLB is bought at start + 1, then at the base close falls just below its 20-session low
    # (but stays above its stop): a channel exit at the next open, before that open's entries.
    xlb_close = _rising(n, 60.0, 0.1)
    xlb_close[base] = xlb_close[base - 20] - 0.05
    for k in range(base + 1, n):
        xlb_close[k] = xlb_close[base]
    xlb_open = list(xlb_close)
    xlb_open[base + 1] = xlb_close[base] - 1.0
    # XLE signals at the base close: its entry at base + 1 uses the freed cash.
    xle = _bars([40.0] * base + _rising(n - base, 41.0, 0.3), spread=0.05)
    data = {"XLB": _bars(xlb_close, open_=xlb_open), "XLE": xle}
    got = et.run_sleeve(data, [1.0] * n, start, n - 1)
    exits = [f for f in got.fills if f.reason == "CHANNEL_EXIT"]
    assert [(f.symbol, f.session, f.price) for f in exits] == [
        ("XLB", base + 1, xlb_close[base] - 1.0)]
    day = [f for f in got.fills if f.session == base + 1]
    assert [(f.symbol, f.side) for f in day][:2] == [("XLB", "SELL"), ("XLE", "BUY")]
    plan = got.plans[base]
    assert [e.symbol for e in plan.exits] == ["XLB"]
    assert plan.exits[0].close == xlb_close[base]  # provisional proceeds use close_t
    assert plan.exits[0].proceeds == exits[0].quantity * xlb_close[base] * (1 - C)
    assert [o.symbol for o in plan.orders] == ["XLE"]


def test_cost_inclusive_initial_stop_and_raw_execution_price() -> None:
    n, base = 262, 250
    close = _rising(n, 50.0, 0.1)
    probe = _bars(close)
    atr = a2.wilder_atr(probe.high, probe.low, probe.close, base, 20)
    raw_open = close[base + 1]
    stop_cost_inclusive = raw_open * (1 + C) - 3 * atr
    stop_if_raw = raw_open - 3 * atr  # lower by 10 bp of the open
    between = (stop_cost_inclusive + stop_if_raw) / 2
    bars = _bars(close, low={base + 2: between})
    got = et.run_sleeve({"XLK": bars}, [1.0] * n, base, n - 1)
    buy, sell = got.fills[0], got.fills[1]
    assert buy.price == raw_open  # the raw open: what stage 2 receives
    assert buy.cost_inclusive_price == raw_open * (1 + C)  # stage 1 accounting only
    # a low between the two candidate stops exits only under the cost-inclusive stop
    assert (sell.session, sell.reason) == (base + 2, "STOP")
    assert sell.price == stop_cost_inclusive  # raw stop price; the selling cost is separate
    assert sell.cost_inclusive_price == stop_cost_inclusive * (1 - C)
    assert got.trades[0]["r"] == (stop_cost_inclusive * (1 - C) - raw_open * (1 + C)) / (3 * atr)
    # a low exactly at the stop exits too ("at or below")
    exact = et.run_sleeve({"XLK": _bars(close, low={base + 2: stop_cost_inclusive})},
                          [1.0] * n, base, n - 1)
    assert exact.fills[1].session == base + 2


def test_entry_and_stop_in_one_session() -> None:
    n, base = 262, 250
    close = _rising(n, 50.0, 0.1)
    atr_probe = _bars(close)
    atr = a2.wilder_atr(atr_probe.high, atr_probe.low, atr_probe.close, base, 20)
    entry = close[base + 1] * (1 + C)  # the open of base + 1, cost-inclusive
    stop = entry - 3 * atr
    bars = _bars(close, low={base + 1: stop - 0.01})
    got = et.run_sleeve({"XLK": bars}, [1.0] * n, base, n - 1)
    day = [f for f in got.fills if f.session == base + 1]
    assert [(f.side, f.reason) for f in day] == [("BUY", "ENTRY"), ("SELL", "STOP")]
    assert day[1].price == min(close[base + 1], stop) == stop
    assert got.quantities[base + 1] == {}


def test_opening_gap_below_the_stop_fills_at_the_open() -> None:
    n, base = 270, 250
    close = _rising(n, 50.0, 0.1)
    probe = _bars(close)
    atr = a2.wilder_atr(probe.high, probe.low, probe.close, base, 20)
    stop = close[base] * (1 + C) - 3 * atr
    opens = list(close)
    gap = stop - 2.0
    opens[base + 3] = gap
    close[base + 3] = gap + 0.1
    bars = _bars(close, open_=opens)
    got = et.run_sleeve({"XLK": bars}, [1.0] * n, base, n - 1)
    sell = next(f for f in got.fills if f.side == "SELL")
    assert (sell.session, sell.reason, sell.price) == (base + 3, "STOP", gap)


def test_trail_takes_effect_the_next_session() -> None:
    n, base = 270, 250
    close = _rising(n, 50.0, 0.1)
    close[base + 2] = close[base + 1] + 20.0  # a jump raises the trail at that close
    for k in range(base + 3, n):
        close[k] = close[base + 2] + 0.1 * (k - base - 2)
    probe = _bars(close)
    atr = a2.wilder_atr(probe.high, probe.low, probe.close, base, 20)
    trail = close[base + 2] - 4 * atr
    # session base + 2 itself dips to just above the old stop but below the new trail: no exit
    # that session; base + 3 dips below the trail: exit at min(open, trail).
    low = {base + 2: trail - 1.0, base + 3: trail - 0.01}
    bars = _bars(close, low=low)
    got = et.run_sleeve({"XLK": bars}, [1.0] * n, base, n - 1)
    sell = next(f for f in got.fills if f.side == "SELL")
    assert sell.session == base + 3 and sell.reason == "STOP"
    assert sell.price == pytest.approx(min(close[base + 3], trail), abs=1e-12)


# --------------------------------------------------------------------------- item 12 stage 1


def test_dividend_entitlement_stage1_purchase_on_the_ex_date_gets_none() -> None:
    n, base = 290, 250
    # XLK is bought at base + 1, which is an ex-date: nothing; base + 3 is one: credited.
    xlk = _bars(_rising(n, 50.0, 0.1), dividends={base + 1: 0.5, base + 3: 0.25})
    got = et.run_sleeve({"XLK": xlk}, [1.0] * n, base, n - 1)
    assert [(d.session, d.symbol) for d in got.distributions] == [(base + 3, "XLK")]
    q = got.fills[0].quantity
    assert got.distributions[0].amount == q * 0.25
    plain = et.run_sleeve({"XLK": _bars(_rising(n, 50.0, 0.1))}, [1.0] * n, base, n - 1)
    assert got.equity[3] == pytest.approx(plain.equity[3] + q * 0.25, rel=1e-13)
    assert got.equity[2] == plain.equity[2]


def test_dividend_entitlement_stage1_sale_on_the_ex_date_keeps_it() -> None:
    n, base = 270, 250
    close = _rising(n, 50.0, 0.1)
    probe = _bars(close)
    atr = a2.wilder_atr(probe.high, probe.low, probe.close, base, 20)
    stop = close[base] * (1 + C) - 3 * atr
    bars = _bars(close, low={base + 4: stop - 0.5}, dividends={base + 4: 0.3})
    got = et.run_sleeve({"XLK": bars}, [1.0] * n, base, n - 1)
    sell = next(f for f in got.fills if f.side == "SELL")
    assert sell.session == base + 4
    assert [(d.session, d.quantity) for d in got.distributions] == [(base + 4, sell.quantity)]


def test_dividend_cannot_fund_an_opening_purchase_on_its_own_ex_date_stage1() -> None:
    # A held fund pays a large distribution on the session a second fund enters: the entry is
    # sized on the prior close equity and cash, so the distribution changes nothing in it.
    n, base = 300, 250
    a = _bars(_rising(n, 50.0, 0.1), dividends={base + 2: 5.0})
    b_close = [40.0] * n
    for k in range(base + 1, n):
        b_close[k] = 40.0 + 0.5 * (k - base)
    b = _bars([40.0 + 0.02 * k for k in range(base - 200)] + b_close[base - 200:])
    with_div = et.run_sleeve({"XLK": a, "XLE": b}, [1.0] * n, base, n - 1)
    a_nodiv = _bars(_rising(n, 50.0, 0.1))
    without = et.run_sleeve({"XLK": a_nodiv, "XLE": b}, [1.0] * n, base, n - 1)
    buys_w = [(f.session, f.symbol, f.quantity) for f in with_div.fills if f.side == "BUY"]
    buys_o = [(f.session, f.symbol, f.quantity) for f in without.fills if f.side == "BUY"]
    xle = [b for b in buys_w if b[1] == "XLE"]
    assert xle and xle[0][0] == base + 2
    assert [b for b in buys_w if b[0] <= base + 2] == [b for b in buys_o if b[0] <= base + 2]
    q = with_div.fills[0].quantity
    assert with_div.equity[2] == pytest.approx(without.equity[2] + q * 5.0, rel=1e-12)


def test_final_close_builds_no_plan_and_keeps_open_positions() -> None:
    got, _ = _one_entry(75.0)
    assert got.end not in got.plans
    assert set(got.plans) == set(range(got.base, got.end))
    assert got.trades[-1]["reason"] == "OPEN"
    assert got.quantities[got.end]  # still held: OPEN, no closing trade forced (item 16)


def test_initial_cost_inside_the_first_daily_return_stage1() -> None:
    # Flat prices, zero cash rate: the first entry at base + 1 costs exactly 10 bp of notional,
    # and that is the whole first daily return of the diagnostic curve.
    n, base = 260, 250
    close = [50.0 + 0.1 * k for k in range(base + 1)] + [75.0] * (n - base - 1)
    bars = _bars(close)
    got = et.run_sleeve({"XLK": bars}, [1.0] * n, base, base + 1)
    lv = got.levels()
    assert lv[0] == 1.0
    buy = got.fills[0]
    assert lv[1] == pytest.approx(1.0 - buy.quantity * 75.0 * C / 1e5, abs=1e-15)
