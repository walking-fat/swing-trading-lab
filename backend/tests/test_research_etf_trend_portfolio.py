"""C2 stage 2, the gated reconstruction (docs/26 items 4, 11-17): synthetic fixtures only.

Every input is built in the test; no market data file is read. Names carry the docs/26 section
1.3 bullet they cover.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest

from scripts import research_etf_trend as et
from swing_trading_assistant.strategy import core_satellite as cs
from swing_trading_assistant.total_return import total_return_index

NAN = math.nan
D0 = Decimal(0)
K = cs.EventKind


def _dates(n: int) -> list[date]:
    return [date(2003, 1, 1) + timedelta(days=k) for k in range(n)]


def _bars(close: Sequence[float], *, open_: Sequence[float] | None = None,
          spread: float = 0.05, dividends: dict[int, float] | None = None,
          low: dict[int, float] | None = None, high: dict[int, float] | None = None,
          first: int = 0) -> et.FundBars:
    o = list(open_) if open_ is not None else list(close)
    h = [max(o[k], close[k]) + spread for k in range(len(close))]
    lo = [min(o[k], close[k]) - spread for k in range(len(close))]
    for k, v in (low or {}).items():
        lo[k] = v
    for k, v in (high or {}).items():
        h[k] = v
    return et.FundBars(o, h, lo, list(close), dict(dividends or {}), first)


def _rising(n: int, start: float, step: float) -> list[float]:
    return [start + step * k for k in range(n)]


def _inputs(n: int, data: dict[str, et.FundBars], *, qqq: et.FundBars | None = None,
            factors: Sequence[float] | None = None) -> et.Stage2Inputs:
    """QQQ's core level is rebuilt from its raw close and dividends exactly as the loader does
    (docs/23 item 2), so core units and raw shares stay consistent between ex-dates."""
    dates = _dates(n)
    q = qqq if qqq is not None else data.get("QQQ", _bars(_rising(n, 30.0, 0.02)))
    level = total_return_index(dates, list(q.close), {dates[k]: v for k, v in q.dividends.items()})
    closes = {s: list(b.close) for s, b in data.items()}
    closes["QQQ"] = list(q.close)
    divs = {s: dict(b.dividends) for s, b in data.items()}
    divs["QQQ"] = dict(q.dividends)
    return et.Stage2Inputs(dates, level, list(q.close), list(factors or [1.0] * n), closes, divs)


def _run(data: dict[str, et.FundBars], n: int, base: int, *, end: int | None = None,
         qqq: et.FundBars | None = None, factors: Sequence[float] | None = None
         ) -> tuple[et.SleeveResult, et.Stage2Result, et.Stage2Inputs]:
    f = list(factors or [1.0] * n)
    sleeve = et.run_sleeve(data, f, base, end if end is not None else n - 1)
    inp = _inputs(n, data, qqq=qqq, factors=f)
    return sleeve, et.reconstruct(sleeve, inp), inp


def _gapless(seed: int, n: int) -> et.FundBars:
    """Random bars whose open equals the previous close (no opening gap)."""
    rng = random.Random(seed)
    o, h, lo, c = [], [], [], []
    prev = 40.0 + 3 * seed
    drift = 0.0
    for k in range(n):
        if k % 100 == 0:
            drift = rng.choice([-0.004, 0.001, 0.003, 0.006])
        op = prev
        cl = op * math.exp(rng.gauss(drift, 0.013))
        o.append(op)
        h.append(max(op, cl) * math.exp(abs(rng.gauss(0.0, 0.006))))
        lo.append(min(op, cl) * math.exp(-abs(rng.gauss(0.0, 0.006))))
        c.append(cl)
        prev = cl
    return et.FundBars(o, h, lo, c)


def _reservation_equals_next_entries(sleeve: et.SleeveResult) -> bool:
    for t, plan in sleeve.plans.items():
        actual = [(f.symbol, f.quantity) for f in sleeve.fills
                  if f.session == t + 1 and f.side == "BUY"]
        if [(o.symbol, o.quantity) for o in plan.orders] != actual:
            return False
    return True


def _w06_inputs(sleeve: et.SleeveResult, inp: et.Stage2Inputs) -> cs.CoreSatelliteInputs:
    """The reference W-06 inputs for the same stream: BUY fills carry close_t as the funding
    price (the plan's price), marks are the sleeve's per-position closes."""
    cal = tuple(inp.dates[sleeve.base:sleeve.end + 1])
    fills = tuple(
        cs.SleeveFill(
            session=inp.dates[f.session], position_id=f.position_id,
            side=cs.FillSide.BUY if f.side == "BUY" else cs.FillSide.SELL,
            quantity=Decimal(f.quantity), price=Decimal(f.price),
            funding_price=(Decimal(inp.closes[f.symbol][f.session - 1])
                           if f.side == "BUY" else None))
        for f in sleeve.fills)
    marks = {inp.dates[i]: {p: Decimal(c) for p, c in sleeve.marks[i].items()}
             for i in range(sleeve.base, sleeve.end + 1)}
    return cs.CoreSatelliteInputs(
        calendar=cal,
        qqq_levels={inp.dates[i]: Decimal(inp.qqq_level[i]) for i in range(len(inp.dates))},
        cash_factors={inp.dates[i]: Decimal(inp.factors[i]) for i in range(len(inp.dates))},
        fills=fills, marks=marks, initial_equity=inp.initial_equity)


# --------------------------------------------------------------------------- parity (item 14)


@pytest.mark.parametrize("seed, rate", [(1, 0.0), (2, 0.0), (3, 0.0), (4, 0.0),
                                        (3, 0.00012), (4, 0.00012), (6, 0.00012)])
def test_parity_reconstruction_equals_reconstruct_core_satellite(seed: int, rate: float) -> None:
    n, base = 700, 220
    data = {s: _gapless(seed * 17 + k, n) for k, s in enumerate(et.FUNDS[:8])}
    factors = [1.0] + [1.0 + rate] * (n - 1)
    sleeve, got, inp = _run(data, n, base, factors=factors)
    # The parity condition: no satellite distribution and a close-t reservation equal to the
    # next session's actual entries (no opening gap; the provisional accrual factor 1.0 and the
    # actual accrual agree on every integer quantity here).
    assert _reservation_equals_next_entries(sleeve)
    assert not sleeve.distributions
    ref = cs.reconstruct_core_satellite(_w06_inputs(sleeve, inp))
    assert ref.status == cs.AVAILABLE
    assert tuple(got.marks) == ref.marks
    assert tuple(got.events) == ref.events
    assert any(e.kind is K.QQQ_SELL for e in ref.events)
    assert any(e.kind is K.SLEEVE_SELL for e in ref.events)
    assert got.reconciliations == n - base


# --------------------------------------------------------------------------- the invariance
#
# One engineered scenario, two futures. Through close T both are identical. At T: SPY, DIA and
# IWM are held (about 20 % each), XLB is held and has just closed below its 20-session low (a
# scheduled channel exit), and XLK breaks out (a provisional entry). Future A: no gap. Future B:
# the held funds gap up 80 % (actual gross capacity is gone, so XLK does not fill), XLB opens
# 30 % lower (other channel proceeds), SPY and XLB (the scheduled exit) go ex-dividend, DIA's
# low hits its stop, and the realised cash accrual differs.

N, START, T = 300, 240, 262


def _scenario(future: str) -> dict[str, et.FundBars]:
    data: dict[str, et.FundBars] = {}
    for k, s in enumerate(("SPY", "DIA", "IWM")):
        close = _rising(N, 40.0 + 5 * k, 0.1)
        opens = list(close)
        divs: dict[int, float] = {}
        low: dict[int, float] = {}
        if future == "B":
            opens[T + 1] = close[T] * 1.8
            if s == "SPY":
                divs[T + 1] = 0.7
            if s == "DIA":
                low[T + 1] = 1.0
        data[s] = _bars(close, open_=opens, dividends=divs, low=low)
    xlb = _rising(N, 60.0, 0.1)
    xlb[T] = xlb[T - 20] - 0.05
    for k in range(T + 1, N):
        xlb[k] = xlb[T]
    xlb_open = list(xlb)
    xlb_open[T + 1] = xlb[T] * (0.7 if future == "B" else 1.0)
    data["XLB"] = _bars(xlb, open_=xlb_open, spread=1.0,  # a wide bar keeps its stop far
                        dividends={T + 1: 0.9} if future == "B" else {})
    xlk = [30.0] * T + _rising(N - T, 31.0, 0.05)
    data["XLK"] = _bars(xlk)
    return data


def _factors(future: str) -> list[float]:
    f = [1.0] + [1.0001] * (N - 1)
    if future == "B":
        f[T + 1] = 1.01
    return f


def _future(future: str) -> tuple[et.SleeveResult, et.Stage2Result, et.Stage2Inputs]:
    return _run(_scenario(future), N, START, factors=_factors(future))


def _through(res: et.Stage2Result, inp: et.Stage2Inputs, t: int) -> dict[str, Any]:
    day = inp.dates[t]
    return {
        "funding": res.funding[:t - res.base + 1],
        "events": [e for e in res.events if e.session <= day],
        "marks": res.marks[:t - res.base + 1],
        "distributions": [d for d in res.distributions if d["session"] <= t],
        "tax_sales": [s for s in res.tax.sales if s["date"] <= day],
        "tax_purchases": [s for s in res.tax.purchases if s["date"] <= day],
    }


def invariance_differences(t: int) -> list[str]:
    """The section 1.3 invariance fixture: names of every close-t record that differs."""
    _, a, inp = _future("A")
    _, b, _ = _future("B")
    ta, tb = _through(a, inp, t), _through(b, inp, t)
    return [k for k in ta if ta[k] != tb[k]]


def test_prior_close_funding_invariance_fixture_futures_really_differ() -> None:
    sa, a, _ = _future("A")
    sb, b, _ = _future("B")
    plan = sa.plans[T]
    assert [x.symbol for x in plan.exits] == ["XLB"]
    assert [o.symbol for o in plan.orders] == ["XLK"]
    assert sa.plans[T] == sb.plans[T]
    day_a = [(f.symbol, f.side, f.quantity, f.price) for f in sa.fills if f.session == T + 1]
    day_b = [(f.symbol, f.side, f.quantity, f.price) for f in sb.fills if f.session == T + 1]
    assert ("XLK", "BUY") in [(s, x) for s, x, _, _ in day_a]  # A: the entry fills
    assert ("XLK", "BUY") not in [(s, x) for s, x, _, _ in day_b]  # B: rejected by capacity
    assert [x for x in day_a if x[0] == "XLB"] != [x for x in day_b if x[0] == "XLB"]
    assert ("DIA", "SELL") in [(s, x) for s, x, _, _ in day_b]  # an actual stop event in B
    assert {d["symbol"] for d in b.distributions if d["session"] == T + 1} == {"SPY", "XLB"}
    assert not [d for d in a.distributions if d["session"] == T + 1]
    assert a.interest[T + 1 - a.base] != b.interest[T + 1 - b.base]
    assert a.marks[T + 1 - a.base] != b.marks[T + 1 - b.base]


def test_prior_close_funding_invariance_same_close_t_reservation_sale_and_portfolio() -> None:
    _, a, inp = _future("A")
    _, b, _ = _future("B")
    k = T - a.base
    assert a.funding[k]["reservation"] > 0
    assert a.funding[k]["action"] == "QQQ_SELL"  # a funding sale at the close of T
    assert a.funding[k] == b.funding[k]
    sale = [e for e in a.events if e.session == inp.dates[T] and e.kind is K.QQQ_SELL]
    assert sale and sale == [e for e in b.events
                             if e.session == inp.dates[T] and e.kind is K.QQQ_SELL]
    assert (a.marks[k].settled_cash, a.marks[k].pending_cash) == (
        b.marks[k].settled_cash, b.marks[k].pending_cash)
    assert invariance_differences(T) == []


def test_parity_breaks_when_the_reservation_differs_from_the_actual_next_entries() -> None:
    # Future B: XLK is planned at close T but does not fill at T + 1. The reference W-06 code
    # sizes the T funding sale from the actual T + 1 fills (none), so it would not sell QQQ at T;
    # the registered reconstruction sells for the close-T reservation.
    sleeve, got, inp = _future("B")
    assert not _reservation_equals_next_entries(sleeve)
    ref = cs.reconstruct_core_satellite(_w06_inputs(sleeve, inp))
    day = inp.dates[T]
    mine = [e for e in got.events if e.session == day and e.kind is K.QQQ_SELL]
    theirs = [e for e in ref.events if e.session == day and e.kind is K.QQQ_SELL]
    assert mine and not theirs


@pytest.mark.parametrize("mutation", ["actual_quantities", "actual_membership"])
def test_mutation_feeding_next_session_fills_into_funding_fails_the_fixture(
        mutation: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def from_actual_quantities(sleeve: et.SleeveResult, t: int) -> Decimal:
        # examines the future fill stream: actual t + 1 quantities priced at close t
        closes = {o.symbol: o.close for o in sleeve.plans[t].orders}
        return sum((Decimal(f.quantity) * Decimal(closes.get(f.symbol, f.price)) * et.BUY_RATE
                    for f in sleeve.fills if f.session == t + 1 and f.side == "BUY"), D0)

    def from_actual_membership(sleeve: et.SleeveResult, t: int) -> Decimal:
        # provisional quantities, filtered by actual t + 1 fill existence
        filled = {f.symbol for f in sleeve.fills if f.session == t + 1 and f.side == "BUY"}
        return et.provisional_reservation([o for o in sleeve.plans[t].orders
                                           if o.symbol in filled])

    mutated: Callable[[et.SleeveResult, int], Decimal] = (
        from_actual_quantities if mutation == "actual_quantities" else from_actual_membership)
    monkeypatch.setattr(et, "close_reservation", mutated)
    assert "funding" in invariance_differences(T)
    assert "events" in invariance_differences(T)


# --------------------------------------------------------------------------- GPT round 2 A-D


def test_provisional_channel_exit_uses_close_t_and_never_actual_proceeds() -> None:
    sa, a, _ = _future("A")
    sb, b, _ = _future("B")
    exit_a = next(f for f in sa.fills if f.session == T + 1 and f.symbol == "XLB")
    exit_b = next(f for f in sb.fills if f.session == T + 1 and f.symbol == "XLB")
    assert exit_a.price != exit_b.price
    plan = sa.plans[T]
    xlb_close = _scenario("A")["XLB"].close[T]
    assert plan.exits[0].close == xlb_close
    assert plan.exits[0].proceeds == plan.exits[0].quantity * xlb_close * (1 - et.COST)
    # The provisional sizing of XLK: the exit's close-t proceeds join the cash, and the
    # remaining held funds are valued at close t for the gross capacity.
    data = _scenario("A")
    order = plan.orders[0]
    price = order.close * (1 + et.COST)
    gross = sum(sa.quantities[T][p] * data[p.split(":")[0]].close[T]
                for p in sa.quantities[T] if not p.startswith("XLB"))
    expect = min(int(min(et.RISK * plan.equity / (et.INITIAL_ATR * order.atr),
                         et.NOTIONAL_CAP * plan.equity / price)),
                 int(max(0.0, min(plan.cash + plan.exits[0].proceeds,
                                  plan.equity - gross)) / price))
    assert order.quantity == expect
    assert a.funding[T - a.base] == b.funding[T - b.base]


def test_reservation_for_an_order_that_does_not_fill_is_kept_and_recorded() -> None:
    sb, b, inp = _future("B")
    plan = sb.plans[T]
    assert b.funding[T - b.base]["reservation"] == et.provisional_reservation(plan.orders) > 0
    assert [u["symbol"] for u in b.unfilled_orders if u["session"] == T + 1] == ["XLK"]
    unfilled = next(u for u in b.unfilled_orders if u["session"] == T + 1)
    assert unfilled["reserved"] == b.funding[T - b.base]["reservation"]
    assert not [e for e in b.entries if e["session"] == T + 1]
    nxt = b.funding[T + 1 - b.base]
    assert nxt["reserved_at_prior_close"] == unfilled["reserved"]
    assert nxt["entry_spend"] == D0 and nxt["unused_reservation"] == unfilled["reserved"]
    # the unused reserved cash goes back into the core at the next close (W-06 surplus)
    assert any(e.kind is K.QQQ_BUY and e.session == inp.dates[T + 1] for e in b.events)


def test_no_next_session_leakage_in_the_provisional_step() -> None:
    # Everything recorded at close T is identical although B differs at T + 1 in opening
    # prices, intraday highs and lows, a stop event, distributions (one on the scheduled exit)
    # and the realised accrual; the plan itself is an object built at close T.
    sa, _, _ = _future("A")
    sb, _, _ = _future("B")
    assert sa.plans[T] == sb.plans[T]
    assert sa.equity[:T - START + 1] == sb.equity[:T - START + 1]
    assert invariance_differences(T) == []


def test_terminal_session_keeps_the_marked_portfolio_and_builds_no_funding_sale() -> None:
    end = T  # XLK signals at the final close: nothing can trade beyond the cap
    sleeve, res, inp = _run(_scenario("A"), N, START, end=end, factors=_factors("A"))
    assert sleeve.final_signals_not_traded == ["XLK"]
    assert end not in sleeve.plans
    last = res.funding[-1]
    assert last["session"] == end and last["reservation"] == D0
    assert last["action"] != "QQQ_SELL"
    assert not [e for e in res.events if e.session == inp.dates[end] and e.kind is K.QQQ_SELL]
    assert res.marks[-1].session == inp.dates[end]
    assert len(res.marks) == end - START + 1
    assert sleeve.quantities[end]  # OPEN positions stay marked; no closing trade
    assert [t["reason"] for t in sleeve.trades].count("OPEN") == len(sleeve.quantities[end])


# --------------------------------------------------------------------------- funding cases


def test_partial_funding_when_the_actual_quantity_exceeds_the_reservation() -> None:
    # XLK breaks out at T and gaps down at T + 1: the actual 20 % notional cap buys more
    # shares than the close-t plan reserved for, so the entry is partly funded.
    n, start, t = 280, 240, 262
    data = {"XLK": _bars([30.0] * t + [31.0] + [27.0] * (n - t - 1),
                         open_=[30.0] * t + [31.0, 26.0] + [27.0] * (n - t - 2))}
    sleeve, res, inp = _run(data, n, start)
    plan = sleeve.plans[t]
    buy = next(f for f in sleeve.fills if f.side == "BUY")
    assert buy.session == t + 1 and buy.quantity > plan.orders[0].quantity
    entry = res.entries[0]
    assert entry["status"] == "PARTIAL"
    assert entry["funded"] < Decimal(entry["requested"])
    assert entry["provisional_quantity"] == plan.orders[0].quantity
    short = [e for e in res.events if e.kind is K.FUNDING_SHORTFALL]
    assert len(short) == 1 and short[0].unfunded_cash > 0
    # funded exactly by the reservation (the sale settled at T + 1); no cash borrowed
    k = t + 1 - res.base
    assert res.marks[k].settled_cash >= 0
    spent = sum((e.notional + e.cost for e in res.events if e.kind is K.SLEEVE_BUY), D0)
    assert spent == pytest.approx(plan.reservation, rel=Decimal("1e-20"))


def test_wholly_unfunded_entry_gets_nothing_and_no_distribution() -> None:
    # IWM trades near 25,000: at close T the 20 % cap gives less than one share, so the plan
    # skips it and nothing is reserved; it opens at 15,000 at T + 1, where one share fits.
    # Settled cash is exactly zero after the close-T surplus went to the core: wholly unfunded.
    n, start, t = 290, 240, 262
    close = [24_000.0] * t + [25_000.0] + [15_100.0 + 5.0 * k for k in range(n - t - 1)]
    opens = list(close)
    opens[t + 1] = 15_000.0
    data = {"IWM": _bars(close, open_=opens, spread=50.0, dividends={t + 2: 100.0})}
    sleeve, res, _ = _run(data, n, start)
    assert sleeve.plans[t].orders == ()
    assert sleeve.plans[t].skipped == (("IWM", "LESS_THAN_ONE_SHARE"),)
    assert res.funding[t - start]["reservation"] == D0
    assert res.marks[t + 1 - start].settled_cash == D0
    entry = res.entries[0]
    assert (entry["session"], entry["requested"]) == (t + 1, 1)
    assert entry["status"] == "UNFUNDED" and entry["funded"] == D0
    assert entry["provisional_quantity"] is None
    assert [e.kind for e in res.events if e.position_id] == [K.FUNDING_SHORTFALL]
    assert not res.distributions  # only funded quantities receive distributions
    assert [d.quantity for d in sleeve.distributions] == [1.0]  # stage 1: its own quantity
    assert res.marks[-1].sleeve_value == D0


def test_t_plus_1_proceeds_exhausted_core_and_no_double_use_of_cash() -> None:
    sa, a, inp = _future("A")
    # T + 1 proceeds: the XLB channel exit settles on the next session
    sell = next(e for e in a.events if e.kind is K.SLEEVE_SELL and e.position_id
                and e.position_id.startswith("XLB"))
    assert sell.settles_on == inp.dates[T + 2]
    k = T + 1 - a.base
    assert a.marks[k].pending_cash >= sell.notional - sell.cost
    # no double use: every session's purchases never exceed the settled cash available
    for i in range(a.base, a.end + 1):
        day = inp.dates[i]
        buys = sum((e.notional + e.cost for e in a.events
                    if e.session == day and e.kind is K.SLEEVE_BUY), D0)
        assert buys <= a.marks[i - a.base].equity
        assert a.marks[i - a.base].settled_cash >= 0
    # the reserved cash is spent once: the T + 1 entry uses what the T sale settled
    k = T - a.base
    entry = next(e for e in a.entries if e["session"] == T + 1)
    assert entry["status"] in ("FUNDED", "PARTIAL")
    spend = sum((e.notional + e.cost for e in a.events
                 if e.session == inp.dates[T + 1] and e.kind is K.SLEEVE_BUY), D0)
    accrued = (a.marks[k].settled_cash + a.marks[k].pending_cash) * Decimal(_factors("A")[T + 1])
    assert spend <= accrued


def test_exhausted_core_caps_the_funding_sale_and_records_the_shortfall() -> None:
    # The core is tiny: a QQQ crash before T leaves too little to fund the reservation.
    n, start, t = 280, 240, 262
    q_close = [30.0] * n
    for k in range(start + 2, n):
        q_close[k] = 0.3  # the core loses 99 %
    qqq = _bars(q_close, spread=0.01)
    data = {"XLK": _bars([30.0] * t + _rising(n - t, 31.0, 0.05))}
    sleeve, res, inp = _run(data, n, start, qqq=qqq)
    rec = res.funding[t - start]
    assert rec["core_exhausted"] is True and rec["action"] == "QQQ_SELL"
    assert res.marks[t - start].qqq_units == D0
    entry = res.entries[0]
    assert entry["status"] == "PARTIAL"
    assert [e.kind for e in res.events if e.session == inp.dates[t + 1]][:2] == [
        K.FUNDING_SHORTFALL, K.SLEEVE_BUY]


# --------------------------------------------------------------------------- item 12 stage 2


def _dividend_case(divs: dict[int, float], *, gap: float = 1.0
                   ) -> tuple[et.SleeveResult, et.Stage2Result, et.Stage2Inputs, int]:
    n, start, t = 290, 240, 262
    xlk = [30.0] * t + _rising(n - t, 31.0, 0.05)
    xlk_open = list(xlk)
    xlk_open[t + 1] = xlk[t] * gap
    data = {"XLK": _bars(xlk, open_=xlk_open, dividends=divs)}
    sleeve, res, inp = _run(data, n, start)
    return sleeve, res, inp, t


def test_dividend_entitlement_purchase_on_the_ex_date_receives_none() -> None:
    _, res, _, t = _dividend_case({263: 0.5, 266: 0.25})
    assert [d["session"] for d in res.distributions] == [266]


def test_dividend_entitlement_sale_on_the_ex_date_keeps_it() -> None:
    n, start, t = 290, 240, 262
    xlk = [30.0] * t + _rising(n - t, 31.0, 0.05)
    probe = et.run_sleeve({"XLK": _bars(xlk)}, [1.0] * n, start, n - 1)
    stop_level = next(f for f in probe.fills if f.side == "BUY").cost_inclusive_price
    data = {"XLK": _bars(xlk, low={t + 4: stop_level - 10.0}, dividends={t + 4: 0.3})}
    sleeve, res, inp = _run(data, n, start)
    sell = next(e for e in res.events if e.kind is K.SLEEVE_SELL)
    assert sell.session == inp.dates[t + 4]
    assert [(d["session"], d["quantity"]) for d in res.distributions] == [(t + 4, sell.quantity)]


def test_dividend_on_partial_funding_is_paid_on_the_funded_quantity_only() -> None:
    sleeve, res, _, t = _dividend_case({t: 0.4 for t in (266,)}, gap=0.85)
    entry = res.entries[0]
    assert entry["status"] == "PARTIAL"
    d = res.distributions[0]
    assert d["quantity"] == entry["funded"]
    assert d["amount"] == entry["funded"] * Decimal(0.4)
    s1 = sleeve.distributions[0]
    assert s1.quantity == entry["requested"]  # stage 1 credits its standalone quantity


def test_dividend_cannot_fund_an_opening_purchase_on_its_ex_date() -> None:
    # A held fund (XLE) goes ex on the session XLK enters partly funded: the distribution is
    # credited after the fill, so the funded quantity is the same with or without it.
    n, start, t = 290, 240, 262
    xle = _bars(_rising(n, 40.0, 0.1), dividends={t + 1: 3.0})
    xle_plain = _bars(_rising(n, 40.0, 0.1))
    xlk = [30.0] * t + _rising(n - t, 31.0, 0.05)
    xlk_open = list(xlk)
    xlk_open[t + 1] = xlk[t] * 0.85
    xlk_bars = _bars(xlk, open_=xlk_open)
    _, with_div, _ = _run({"XLE": xle, "XLK": xlk_bars}, n, start)
    _, without, _ = _run({"XLE": xle_plain, "XLK": xlk_bars}, n, start)
    e_with = next(e for e in with_div.entries if e["symbol"] == "XLK")
    e_without = next(e for e in without.entries if e["symbol"] == "XLK")
    assert e_with["status"] == "PARTIAL"
    assert e_with["funded"] == e_without["funded"]
    d = next(d for d in with_div.distributions if d["session"] == t + 1)
    # ...and the closing funding decision of that session uses the credited distribution
    k = t + 1 - with_div.base
    buy_with = with_div.funding[k]
    buy_without = without.funding[k]
    assert buy_with["available_next"] - buy_without["available_next"] == pytest.approx(
        d["amount"], rel=Decimal("1e-20"))


def test_dividend_recorded_exactly_once_in_wealth_and_tax_accounting() -> None:
    _, res, inp, t = _dividend_case({266: 0.25, 270: 0.25})
    assert [d["session"] for d in res.distributions] == [266, 270]
    tax_cash = [d for d in res.tax.distributions if d["kind"] == "SATELLITE_CASH"]
    assert [(d["date"], d["amount"]) for d in tax_cash] == [
        (inp.dates[d["session"]], d["amount"]) for d in res.distributions]
    # wealth: the equity change on the ex-date carries the credit once (reconciled daily)
    assert res.reconciliations == res.end - res.base + 1


# --------------------------------------------------------------------------- QQQ in both roles


def _qqq_both_roles() -> tuple[et.SleeveResult, et.Stage2Result, et.Stage2Inputs, int]:
    n, start, t = 330, 240, 262
    q = [30.0] * t + _rising(n - t, 31.0, 0.05)
    # satellite QQQ stops out at t + 30 (a sharp low), with QQQ dividends on the way
    probe = et.run_sleeve({"QQQ": _bars(q)}, [1.0] * n, start, n - 1)
    stop = next(f for f in probe.fills if f.side == "BUY").cost_inclusive_price - 3.0
    qqq = _bars(q, low={t + 30: stop - 0.5}, dividends={t + 10: 0.2, t + 40: 0.2})
    spy = _bars([50.0] * n)
    sleeve, res, inp = _run({"SPY": spy, "QQQ": qqq}, n, start)
    return sleeve, res, inp, t


def test_core_and_satellite_qqq_held_together_with_fifo_across_roles() -> None:
    sleeve, res, inp, t = _qqq_both_roles()
    k = t + 5 - res.base
    gross = res.gross_qqq[k]
    assert gross["core"] > 0 and gross["satellite"] > 0
    assert gross["gross"] == gross["core"] + gross["satellite"]
    # satellite QQQ distributions are cash; the core's are reinvested lots, each once
    kinds = [(d["date"], d["kind"]) for d in res.tax.distributions]
    assert (inp.dates[t + 10], "SATELLITE_CASH") in kinds
    assert (inp.dates[t + 10], "REINVESTED_CORE") in kinds
    assert len(kinds) == len(set(kinds))
    # the satellite stop sale consumes the oldest QQQ lots first: the core's s0 lot
    sat_sales = [s for s in res.tax.sales if s["role"] == "SATELLITE"]
    assert sat_sales and sat_sales[0]["date"] == inp.dates[t + 30]
    first_lot = res.tax.purchases[0]
    assert first_lot["origin"] == "CORE_BUY" and first_lot["date"] == inp.dates[START]
    assert sat_sales[0]["lot"] == first_lot["lot"]
    # the two roles stay apart for strategy accounting
    assert any(e.kind is K.SLEEVE_BUY and e.position_id.startswith("QQQ") for e in res.events
               if e.position_id)
    assert res.costs(K.QQQ_SELL) > 0 and res.costs(K.QQQ_BUY) > 0
    assert res.costs() == sum((e.cost for e in res.events), D0)


def test_satellite_qqq_purchase_sells_core_only_for_a_cash_shortfall() -> None:
    sleeve, res, inp, t = _qqq_both_roles()
    rec = res.funding[t - res.base]
    assert rec["provisional_orders"][0][0] == "QQQ"
    assert rec["action"] == "QQQ_SELL"
    sale = next(e for e in res.events if e.session == inp.dates[t] and e.kind is K.QQQ_SELL)
    need = rec["reservation"] - rec["available_next"]
    assert sale.notional - sale.cost == pytest.approx(need, rel=Decimal("1e-20"))


# --------------------------------------------------------------------------- item 4, 14


def test_initial_costs_inside_the_first_daily_return_stage2() -> None:
    n, start = 260, 240
    data = {"SPY": _bars([50.0] * n)}
    qqq = _bars([30.0] * n)
    sleeve, res, _ = _run(data, n, start, qqq=qqq)
    lv = res.levels()
    assert lv[0] == 1.0  # pre-trade, never the post-purchase mark
    first_buy = res.events[0]
    assert first_buy.kind is K.QQQ_BUY and first_buy.cost > 0
    assert res.s0_post_trade_equity == Decimal(100_000) - first_buy.cost
    assert lv[1] == float(res.s0_post_trade_equity / Decimal(100_000))
    assert lv[1] < 1.0


def test_daily_reconciliation_failure_stops_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    original = et.TaxInventory.buy

    def bad_buy(self: et.TaxInventory, fund: str, day: date, shares: Decimal, basis: Decimal,
                origin: str) -> None:
        original(self, fund, day, shares * Decimal("1.01"), basis, origin)

    monkeypatch.setattr(et.TaxInventory, "buy", bad_buy)
    with pytest.raises(SystemExit, match="reconciliation failed: tax inventory of QQQ"):
        _future("A")


def test_daily_reconciliation_stops_on_a_missing_mark() -> None:
    sleeve, _, inp = _future("A")
    pid = next(iter(sleeve.marks[T]))
    broken = replace(sleeve, marks={**sleeve.marks, T: {p: c for p, c in sleeve.marks[T].items()
                                                        if p != pid}})
    with pytest.raises(SystemExit, match=f"reconciliation failed: no mark for {pid}"):
        et.reconstruct(broken, inp)


def test_core_units_reconcile_to_shares_and_distribution_lots_or_the_run_stops() -> None:
    # The core level contains QQQ's distribution; if the distribution list the tax inventory
    # sees omitted it, core units would no longer equal the lots' shares: the run stops.
    n, start = 280, 240
    qqq = _bars(_rising(n, 30.0, 0.02), dividends={250: 0.3})
    data = {"SPY": _bars([50.0] * n)}
    _, res, inp = _run(data, n, start, qqq=qqq)
    lots = [d for d in res.tax.distributions if d["kind"] == "REINVESTED_CORE"]
    assert [d["date"] for d in lots] == [inp.dates[250]]
    sleeve = et.run_sleeve(data, [1.0] * n, start, n - 1)
    hidden = replace(inp, dividends={**inp.dividends, "QQQ": {}})
    with pytest.raises(SystemExit, match="reconciliation failed: tax inventory of QQQ"):
        et.reconstruct(sleeve, hidden)
