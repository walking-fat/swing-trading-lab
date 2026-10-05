"""Index-overlay historical screen (ledger N-04 / P-03, work-breakdown W-07a): O1, O2, O3.

Research only, standard library only. Reads the raw docs/22 files (Yahoo chart JSON for QQQ
and SPY, FRED DTB3 CSV) through the loaders in ``core_accumulation_backtest``, drops every bar
dated after 2021-12-31 in the loader, simulates three frozen month-end overlays against QQQ
and SPY buy-and-hold, evaluates the four frozen gates and writes one JSON file. Never touches
the DB or a broker. All parameters are module constants (frozen by N-04); there are no CLI
tuning flags.

Usage (inside the repo test image, network off; W-07b registers the single real run):
    python -m scripts.research_overlays --data /data --out /out/overlays.json
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from scripts import core_accumulation_backtest as cb

# ----------------------------------------------------------------------------- frozen constants

CAP_DATE = date(2021, 12, 31)  # hard cap: later bars are dropped in the loader
WARMUP_START = (1999, 3)  # March 1999: first month whose sessions are kept
PERFORMANCE_START = (2000, 4)  # performance starts at the first April 2000 session close
PERFORMANCE_END = (2021, 12)  # ...and ends at the last December 2021 session close
COST_PER_SIDE = 0.001  # 0.10 % per side on equity notional traded
SMA_MONTHS = 10  # O1: 10 month-end observations, current one included
VOL_LOOKBACK = 21  # O2: daily log total returns
VOL_TARGET = 0.20  # O2: annualised volatility target
REBALANCE_BAND = 0.10  # O2: trade only if |target - drifted month-end weight| >= 0.10
BAND_EPS = 1e-12  # float tolerance on the 0.10 band (0.6 - 0.5 must count as 0.10)
MOMENTUM_MONTHS = 12  # O3: trailing 12 month-ends
ANNUALISATION = 252
SHARPE_MARGIN = 0.15  # Sharpe >= QQQ + 0.15
DRAWDOWN_RATIO = 0.6  # max DD <= 0.6 x QQQ's
CAGR_MARGIN = 0.02  # CAGR >= QQQ - 2 percentage points
SUB_WINDOW_SHARPE_MARGIN = 0.30  # every sub-window: Sharpe >= QQQ - 0.30
SUB_WINDOWS: tuple[tuple[str, tuple[int, int], tuple[int, int]], ...] = (
    ("2000-04..2003-12", (2000, 4), (2003, 12)),
    ("2007-01..2009-12", (2007, 1), (2009, 12)),
    ("2018-01..2021-12", (2018, 1), (2021, 12)),
    ("2009-04..2019-12", (2009, 4), (2019, 12)),
)
TAX_RATE = 0.238  # report-only sensitivity
DAYS_PER_YEAR = 365.25  # CAGR year length (same as docs/22's IRR)
SOLVE_TOL = 1e-15
SOLVE_MAX_ITER = 1000

QQQ = "QQQ"
SPY = "SPY"
ASSETS = (QQQ, SPY)
FILES = ("QQQ.json", "SPY.json", "DTB3.csv")

CASH_DISCLOSURE = (
    "Cash is a proxy: FRED DTB3 is quoted on a discount basis; idle cash accrues "
    "rate/100 x calendar_days/365 between consecutive sessions using the latest rate dated no "
    "later than the previous session. The discount-to-yield conversion is ignored (a few basis "
    "points per year at most). No pre-inception BIL prices are used."
)
TAX_LABEL = (
    "SENSITIVITY ONLY: a hypothetical flat 23.8 % on realised gains and distributions. It is "
    "not a tax estimate, not the owner's tax rate and not a gate."
)


@dataclass(frozen=True)
class Params:
    """The frozen N-04 parameters. Defaults are the constants above; tests shrink the windows."""

    warmup_start: tuple[int, int] = WARMUP_START
    performance_start: tuple[int, int] = PERFORMANCE_START
    performance_end: tuple[int, int] = PERFORMANCE_END
    sub_windows: tuple[tuple[str, tuple[int, int], tuple[int, int]], ...] = SUB_WINDOWS
    cost: float = COST_PER_SIDE
    sma_months: int = SMA_MONTHS
    vol_lookback: int = VOL_LOOKBACK
    vol_target: float = VOL_TARGET
    band: float = REBALANCE_BAND
    momentum_months: int = MOMENTUM_MONTHS
    annualisation: int = ANNUALISATION
    sharpe_margin: float = SHARPE_MARGIN
    drawdown_ratio: float = DRAWDOWN_RATIO
    cagr_margin: float = CAGR_MARGIN
    sub_window_sharpe_margin: float = SUB_WINDOW_SHARPE_MARGIN
    tax_rate: float = TAX_RATE


FROZEN = Params()


def ym(d: date) -> tuple[int, int]:
    return (d.year, d.month)


# ----------------------------------------------------------------------------- data


@dataclass
class CapRecord:
    file: str
    cap: str
    kept: int
    dropped: int
    first_dropped: str | None
    last_dropped: str | None
    dividends_dropped: int = 0
    splits_dropped: int = 0


def cap_series(series: cb.PriceSeries, cap: date = CAP_DATE) -> tuple[cb.PriceSeries, CapRecord]:
    """Drop every bar, dividend and split dated after ``cap``; record what was dropped."""
    keep = [i for i, d in enumerate(series.dates) if d <= cap]
    dropped = [d for d in series.dates if d > cap]
    capped = cb.PriceSeries(
        series.symbol,
        [series.dates[i] for i in keep],
        [series.close[i] for i in keep],
        [series.adjclose[i] for i in keep],
        {d: v for d, v in series.dividends.items() if d <= cap},
        [(d, r) for d, r in series.splits if d <= cap],
    )
    record = CapRecord(
        file=series.symbol,
        cap=cap.isoformat(),
        kept=len(keep),
        dropped=len(dropped),
        first_dropped=min(dropped).isoformat() if dropped else None,
        last_dropped=max(dropped).isoformat() if dropped else None,
        dividends_dropped=sum(d > cap for d in series.dividends),
        splits_dropped=sum(d > cap for d, _ in series.splits),
    )
    return capped, record


def load_yahoo_capped(path: Path, cap: date = CAP_DATE) -> tuple[cb.PriceSeries, CapRecord]:
    """docs/22 Yahoo loader followed immediately by the hard cap; nothing later is returned."""
    capped, record = cap_series(cb.load_yahoo(path), cap)
    record.file = path.name
    return capped, record


def load_dtb3_capped(path: Path, cap: date = CAP_DATE) -> tuple[dict[date, float], CapRecord]:
    rates = cb.load_dtb3(path)
    dropped = sorted(d for d in rates if d > cap)
    kept = {d: r for d, r in rates.items() if d <= cap}
    return kept, CapRecord(
        file=path.name,
        cap=cap.isoformat(),
        kept=len(kept),
        dropped=len(dropped),
        first_dropped=dropped[0].isoformat() if dropped else None,
        last_dropped=dropped[-1].isoformat() if dropped else None,
    )


@dataclass
class Market:
    """Aligned common session grid. ``cash[i]`` grows idle cash from session i-1 to i."""

    dates: list[date]
    tr: dict[str, list[float]]
    div_frac: dict[str, list[float]]  # dividend share of the ex-date TR level (tax runs only)
    cash: list[float]


def check_and_align(
    q: cb.PriceSeries, s: cb.PriceSeries, rates: Mapping[date, float],
    params: Params = FROZEN,
) -> tuple[Market, dict[str, Any]]:
    """docs/22 checks (stop on failure, never price-only), then the common grid from warm-up."""
    checks: dict[str, Any] = {}
    full_tr: dict[str, list[float]] = {}
    for series in (q, s):
        if not series.dates:
            raise SystemExit(f"{series.symbol}: no bars on or before the cap")
        sessions = set(series.dates)
        orphan = sorted(d for d in series.dividends if d not in sessions)
        if orphan:
            raise SystemExit(f"{series.symbol}: dividend dated on a non-session day {orphan[0]}")
        series_tr = cb.total_return_index(series.dates, series.close, series.dividends)
        checks[series.symbol] = cb.check_series(series, series_tr)  # SystemExit on failure
        full_tr[series.symbol] = series_tr
    if not rates:
        raise SystemExit("DTB3: no rates on or before the cap")
    by_symbol = {q.symbol: q, s.symbol: s}
    if set(by_symbol) != set(ASSETS):
        raise SystemExit(f"expected symbols {ASSETS}, got {sorted(by_symbol)}")
    common = sorted(set(q.dates) & set(s.dates))
    common = [d for d in common if ym(d) >= params.warmup_start]
    if len(common) < 2:
        raise SystemExit("common QQQ/SPY session grid is empty")
    if min(rates) > common[0]:
        raise SystemExit(f"DTB3 starts {min(rates)}, after the first session {common[0]}")
    grid = set(common)
    tr: dict[str, list[float]] = {}
    div_frac: dict[str, list[float]] = {}
    skipped: dict[str, int] = {}
    for sym, series in by_symbol.items():
        idx = {d: i for i, d in enumerate(series.dates)}
        tr[sym] = [full_tr[sym][idx[d]] for d in common]
        frac: list[float] = []
        for d in common:
            div = series.dividends.get(d, 0.0)
            frac.append(div / (series.close[idx[d]] + div) if div else 0.0)
        div_frac[sym] = frac
        missing = [d for d in series.dividends if d >= common[0] and d not in grid]
        if missing:
            raise SystemExit(f"{sym}: ex-date {min(missing)} is not on the common session grid")
        skipped[sym] = sum(d >= common[0] and d not in grid for d in series.dates)
    checks["grid"] = {
        "sessions": len(common),
        "first": common[0].isoformat(),
        "last": common[-1].isoformat(),
        "sessions_outside_common_grid": skipped,
    }
    return Market(common, tr, div_frac, cb.cash_growth_factors(common, dict(rates))), checks


def load_market(data: Path, params: Params = FROZEN, cap: date = CAP_DATE
                ) -> tuple[Market, dict[str, Any]]:
    q, q_rec = load_yahoo_capped(data / "QQQ.json", cap)
    s, s_rec = load_yahoo_capped(data / "SPY.json", cap)
    rates, r_rec = load_dtb3_capped(data / "DTB3.csv", cap)
    market, checks = check_and_align(q, s, rates, params)
    checks["cap"] = [asdict(r) for r in (q_rec, s_rec, r_rec)]
    return market, checks


# ----------------------------------------------------------------------------- calendar


def month_end_indices(dates: Sequence[date]) -> list[int]:
    """Sessions that are the last of their calendar month and have a next session to trade on."""
    return [i for i in range(len(dates) - 1) if ym(dates[i + 1]) != ym(dates[i])]


def performance_bounds(dates: Sequence[date], params: Params = FROZEN) -> tuple[int, int]:
    """(first session of the start month, last session of the end month); stop if absent."""
    starts = [i for i, d in enumerate(dates) if ym(d) == params.performance_start]
    ends = [i for i, d in enumerate(dates) if ym(d) == params.performance_end]
    if not starts or not ends:
        raise SystemExit("data do not cover the performance window "
                         f"{params.performance_start} .. {params.performance_end}")
    s0, e = starts[0], ends[-1]
    if s0 == 0 or ym(dates[s0 - 1]) == ym(dates[s0]):
        raise SystemExit("no month-end session before the performance start (no warm-up)")
    if e != len(dates) - 1:
        raise SystemExit("sessions after the performance end are on the grid")
    return s0, e


# ----------------------------------------------------------------------------- designs

Weights = dict[str, float]


def o1_target(tr: Sequence[float], month_ends_upto: Sequence[int], asset: str,
              params: Params = FROZEN) -> Weights | None:
    """Trend: hold ``asset`` iff the month-end TR level > SMA of the last N month-end levels."""
    if len(month_ends_upto) < params.sma_months:
        return None
    window = [tr[i] for i in month_ends_upto[-params.sma_months:]]
    sma = math.fsum(window) / params.sma_months
    return {asset: 1.0} if window[-1] > sma else {}


def realised_vol(tr: Sequence[float], t: int, params: Params = FROZEN) -> float | None:
    if t < params.vol_lookback:
        return None
    logs = [math.log(tr[j] / tr[j - 1]) for j in range(t - params.vol_lookback + 1, t + 1)]
    return statistics.stdev(logs) * math.sqrt(params.annualisation)


def o2_weight(rv: float, params: Params = FROZEN) -> float:
    return 1.0 if rv == 0 else min(1.0, params.vol_target / rv)


def o2_target(tr: Sequence[float], t: int, asset: str, params: Params = FROZEN
              ) -> Weights | None:
    rv = realised_vol(tr, t, params)
    return None if rv is None else {asset: o2_weight(rv, params)}


def cash_return(cash: Sequence[float], a: int, b: int) -> float:
    """Compounded cash-proxy return from the close of session a to the close of session b."""
    growth = 1.0
    for j in range(a + 1, b + 1):
        growth *= cash[j]
    return growth - 1.0


def o3_target(market: Market, month_ends_upto: Sequence[int], params: Params = FROZEN
              ) -> Weights | None:
    """Dual momentum over the last 12 month-ends; equity ties to QQQ; must beat cash strictly."""
    if len(month_ends_upto) < params.momentum_months + 1:
        return None
    t = month_ends_upto[-1]
    a = month_ends_upto[-1 - params.momentum_months]
    r_q = market.tr[QQQ][t] / market.tr[QQQ][a] - 1.0
    r_s = market.tr[SPY][t] / market.tr[SPY][a] - 1.0
    best, r_best = (QQQ, r_q) if r_q >= r_s else (SPY, r_s)
    return {best: 1.0} if r_best > cash_return(market.cash, a, t) else {}


@dataclass(frozen=True)
class Order:
    signal: int  # month-end session whose close sets the target
    execute: int  # next session; the trade happens at its close
    weights: Weights


def schedule(market: Market, design: str, s0: int, e: int, params: Params = FROZEN
             ) -> list[Order]:
    """Month-end targets whose execution close falls in [s0, e]."""
    month_ends = month_end_indices(market.dates)
    orders: list[Order] = []
    for k, t in enumerate(month_ends):
        if not s0 <= t + 1 <= e:
            continue
        upto = month_ends[: k + 1]
        target: Weights | None
        if design == "O1":
            target = o1_target(market.tr[QQQ], upto, QQQ, params)
        elif design == "O1-SPY":
            target = o1_target(market.tr[SPY], upto, SPY, params)
        elif design == "O2":
            target = o2_target(market.tr[QQQ], t, QQQ, params)
        elif design == "O2-SPY":
            target = o2_target(market.tr[SPY], t, SPY, params)
        elif design == "O3":
            target = o3_target(market, upto, params)
        else:
            raise ValueError(design)
        if target is None:
            raise SystemExit(f"{design}: warm-up too short for the signal at {market.dates[t]}")
        orders.append(Order(t, t + 1, target))
    if not orders or orders[0].execute != s0:
        raise SystemExit(f"{design}: no month-end target executes at the performance start")
    return orders


def buy_and_hold(s0: int, asset: str) -> list[Order]:
    return [Order(s0 - 1, s0, {asset: 1.0})]


# ----------------------------------------------------------------------------- simulation


@dataclass
class Book:
    units: dict[str, float]
    cash: float
    basis: dict[str, float]
    carry: float = 0.0  # unused realised losses (tax runs only)

    def values(self, market: Market, i: int) -> dict[str, float]:
        return {a: u * market.tr[a][i] for a, u in self.units.items()}

    def total(self, market: Market, i: int) -> float:
        return math.fsum(self.values(market, i).values()) + self.cash


@dataclass
class TradeResult:
    value_after: float
    notional: float
    cost: float
    tax: float


def _trade_outcome(v_after: float, held: Mapping[str, float], basis: Mapping[str, float],
                   weights: Mapping[str, float], cost: float, tax_rate: float, carry: float
                   ) -> tuple[float, float, float, float]:
    """(notional, cost, tax, net realised gain) if the post-trade value is ``v_after``."""
    notional = 0.0
    gain = 0.0
    for a, h in held.items():
        delta = weights.get(a, 0.0) * v_after - h
        notional += abs(delta)
        if delta < 0 and h > 0:
            sold = -delta
            gain += sold * (1.0 - cost) - basis[a] * sold / h
    tax = 0.0
    if tax_rate and gain > 0:
        tax = tax_rate * max(0.0, gain - carry)
    return notional, cost * notional, tax, gain


def rebalance(book: Book, market: Market, i: int, weights: Mapping[str, float], cost: float,
              tax_rate: float = 0.0) -> TradeResult:
    """Trade at the close of session i so that equity weights of the post-trade value hit target.

    Post-trade value V' = V - cost(V') - tax(V'); solved by fixed-point iteration (a contraction:
    cost and tax change by at most cost + tax_rate per unit of V').
    """
    held = book.values(market, i)
    v = math.fsum(held.values()) + book.cash
    v_after = v
    for _ in range(SOLVE_MAX_ITER):
        _, c, tx, _ = _trade_outcome(v_after, held, book.basis, weights, cost, tax_rate,
                                     book.carry)
        nxt = v - c - tx
        if abs(nxt - v_after) <= SOLVE_TOL * max(1.0, abs(v)):
            v_after = nxt
            break
        v_after = nxt
    else:
        raise RuntimeError("trade solve did not converge")
    notional, c, tx, gain = _trade_outcome(v_after, held, book.basis, weights, cost, tax_rate,
                                           book.carry)
    if notional <= SOLVE_TOL * max(1.0, abs(v)):
        return TradeResult(v, 0.0, 0.0, 0.0)
    for a, h in held.items():
        target = weights.get(a, 0.0) * v_after
        delta = target - h
        if delta < 0 and h > 0:
            book.basis[a] -= book.basis[a] * (-delta) / h
        elif delta > 0:
            book.basis[a] += delta * (1.0 + cost)
        book.units[a] = target / market.tr[a][i]
    if tax_rate:
        if gain < 0:
            book.carry += -gain
        else:
            book.carry = max(0.0, book.carry - gain)
    book.cash = v_after - math.fsum(weights.get(a, 0.0) * v_after for a in held)
    return TradeResult(v_after, notional, c, tx)


@dataclass
class SimResult:
    levels: list[float]  # levels[k] = value at the close of session s0+k; levels[0] = 1.0
    trades: int = 0
    notional: float = 0.0
    costs: float = 0.0
    taxes: float = 0.0
    sessions_invested: int = 0
    liquidation_value: float | None = None
    executions: list[dict[str, Any]] = field(default_factory=list)


def simulate(market: Market, orders: Sequence[Order], s0: int, e: int, params: Params = FROZEN,
             *, band: float | None = None, tax: bool = False, liquidate: bool = False
             ) -> SimResult:
    """Start with 1.0 cash at the close of s0 (before trading) and run to the close of e.

    ``levels[0]`` is that pre-trade 1.0, so the initial purchase cost shows in the first daily
    return. Holdings earn returns through each execution close; trades happen at that close.
    """
    tax_rate = params.tax_rate if tax else 0.0
    book = Book({a: 0.0 for a in ASSETS}, 1.0, {a: 0.0 for a in ASSETS})
    by_exec = {o.execute: o for o in orders}
    signal_weights: dict[int, dict[str, float]] = {}
    for o in orders:
        if o.signal < s0:
            signal_weights[o.signal] = {a: 0.0 for a in ASSETS}
    signals = {o.signal for o in orders}
    res = SimResult(levels=[1.0])
    for i in range(s0, e + 1):
        if i > s0:
            book.cash *= market.cash[i]
            if tax_rate:
                for a in ASSETS:
                    dist = book.units[a] * market.tr[a][i] * market.div_frac[a][i]
                    if dist > 0:
                        paid = tax_rate * dist
                        book.units[a] -= paid / market.tr[a][i]
                        book.basis[a] += dist - paid
                        res.taxes += paid
        order = by_exec.get(i)
        if order is not None:
            drifted = signal_weights[order.signal]
            gap = max(abs(order.weights.get(a, 0.0) - drifted[a]) for a in ASSETS)
            if band is None or gap >= band - BAND_EPS:
                tr_ = rebalance(book, market, i, order.weights, params.cost, tax_rate)
                if tr_.notional > 0:
                    res.trades += 1
                    res.notional += tr_.notional
                    res.costs += tr_.cost
                    res.taxes += tr_.tax
                    res.executions.append({
                        "date": market.dates[i].isoformat(),
                        "signal_date": market.dates[order.signal].isoformat(),
                        "target": dict(order.weights),
                        "notional": tr_.notional,
                    })
        if i in signals and i >= s0:
            total = book.total(market, i)
            signal_weights[i] = {a: v / total for a, v in book.values(market, i).items()}
        if any(u > 0 for u in book.units.values()):
            res.sessions_invested += 1
        if i > s0:
            res.levels.append(book.total(market, i))
    if liquidate:
        tr_ = rebalance(book, market, e, {}, params.cost, tax_rate)
        res.costs += tr_.cost
        res.taxes += tr_.tax
        res.liquidation_value = tr_.value_after
    return res


# ----------------------------------------------------------------------------- metrics


@dataclass
class Metrics:
    sharpe: float | None
    max_drawdown: float | None
    cagr: float | None
    complete: bool
    first: str | None
    last: str | None
    returns: int

    @property
    def defined(self) -> bool:
        return self.complete and None not in (self.sharpe, self.max_drawdown, self.cagr)


def sharpe(levels: Sequence[float], cash: Sequence[float], annualisation: int = ANNUALISATION
           ) -> float | None:
    """Daily cash-excess Sharpe: r_k - (cash_k - 1), mean / sample SD x sqrt(annualisation)."""
    excess = [levels[k] / levels[k - 1] - 1.0 - (cash[k] - 1.0) for k in range(1, len(levels))]
    if len(excess) < 2:
        return None
    sd = statistics.stdev(excess)
    if not sd > 0 or not math.isfinite(sd):
        return None
    return statistics.fmean(excess) / sd * math.sqrt(annualisation)


def cagr(levels: Sequence[float], first: date, last: date) -> float | None:
    years = (last - first).days / DAYS_PER_YEAR
    if years <= 0 or levels[0] <= 0 or levels[-1] <= 0:
        return None
    return float((levels[-1] / levels[0]) ** (1.0 / years)) - 1.0


def window_metrics(market: Market, s0: int, levels: Sequence[float], first: tuple[int, int],
                   last: tuple[int, int], params: Params = FROZEN) -> Metrics:
    """Metrics on the daily returns whose end session lies in months first..last inclusive.

    The base level is the session before the first in-window return. Incomplete (cannot pass)
    if the first or last month has no return in the simulated span.
    """
    ks = [k for k in range(1, len(levels)) if first <= ym(market.dates[s0 + k]) <= last]
    if not ks:
        return Metrics(None, None, None, False, None, None, 0)
    lo, hi = ks[0] - 1, ks[-1]
    complete = (ym(market.dates[s0 + ks[0]]) == first and ym(market.dates[s0 + hi]) == last
                and ks == list(range(ks[0], hi + 1)))
    lv = list(levels[lo: hi + 1])
    cf = [1.0] + [market.cash[s0 + k] for k in range(lo + 1, hi + 1)]
    return Metrics(
        sharpe=sharpe(lv, cf, params.annualisation),
        max_drawdown=cb.max_drawdown(lv)[0],
        cagr=cagr(lv, market.dates[s0 + lo], market.dates[s0 + hi]),
        complete=complete,
        first=market.dates[s0 + lo].isoformat(),
        last=market.dates[s0 + hi].isoformat(),
        returns=len(ks),
    )


@dataclass
class Evaluated:
    full: Metrics
    sub: dict[str, Metrics]


def evaluate(market: Market, s0: int, levels: Sequence[float], params: Params = FROZEN
             ) -> Evaluated:
    return Evaluated(
        window_metrics(market, s0, levels, params.performance_start, params.performance_end,
                       params),
        {name: window_metrics(market, s0, levels, a, b, params)
         for name, a, b in params.sub_windows},
    )


def _at_least(value: float | None, threshold: float | None) -> bool:
    return value is not None and threshold is not None and value >= threshold


def _at_most(value: float | None, threshold: float | None) -> bool:
    return value is not None and threshold is not None and value <= threshold


def gates(design: Evaluated, qqq: Evaluated, params: Params = FROZEN) -> dict[str, Any]:
    """The four frozen gates against the comparator; undefined/incomplete metrics fail.

    Comparisons are on unrounded values.
    """
    d, b = design.full, qqq.full
    full_ok = d.defined and b.defined
    sharpe_th = None if b.sharpe is None else b.sharpe + params.sharpe_margin
    dd_th = None if b.max_drawdown is None else params.drawdown_ratio * b.max_drawdown
    cagr_th = None if b.cagr is None else b.cagr - params.cagr_margin
    subs: dict[str, dict[str, Any]] = {}
    for name, _, _ in params.sub_windows:
        dm, bm = design.sub[name], qqq.sub[name]
        th = None if bm.sharpe is None else bm.sharpe - params.sub_window_sharpe_margin
        subs[name] = {
            "design_sharpe": dm.sharpe,
            "threshold": th,
            "complete": dm.complete and bm.complete,
            "pass": dm.complete and bm.complete and _at_least(dm.sharpe, th),
        }
    result: dict[str, Any] = {
        "sharpe": {"value": d.sharpe, "threshold": sharpe_th,
                   "pass": full_ok and _at_least(d.sharpe, sharpe_th)},
        "max_drawdown": {"value": d.max_drawdown, "threshold": dd_th,
                         "pass": full_ok and _at_most(d.max_drawdown, dd_th)},
        "cagr": {"value": d.cagr, "threshold": cagr_th,
                 "pass": full_ok and _at_least(d.cagr, cagr_th)},
        "sub_windows": {"windows": subs, "pass": all(v["pass"] for v in subs.values())},
    }
    result["pass"] = all(result[k]["pass"] for k in ("sharpe", "max_drawdown", "cagr",
                                                       "sub_windows"))
    return result


# ----------------------------------------------------------------------------- study


PRIMARY = ("O1", "O2", "O3")
SECONDARY = ("O1-SPY", "O2-SPY")
BANDED = {"O2", "O2-SPY"}


def run_design(market: Market, name: str, s0: int, e: int, params: Params = FROZEN,
               *, tax: bool = False) -> SimResult:
    if name in ("BH-QQQ", "BH-SPY"):
        orders = buy_and_hold(s0, name[3:])
    else:
        orders = schedule(market, name, s0, e, params)
    band = params.band if name in BANDED else None
    return simulate(market, orders, s0, e, params, band=band, tax=tax, liquidate=tax)


def _metrics_json(ev: Evaluated) -> dict[str, Any]:
    return {"full": asdict(ev.full), "sub_windows": {k: asdict(v) for k, v in ev.sub.items()}}


def _sim_json(sim: SimResult, s0: int, e: int) -> dict[str, Any]:
    return {
        "final_level": sim.levels[-1],
        "trades": sim.trades,
        "notional_traded": sim.notional,
        "costs_paid": sim.costs,
        "sessions_invested": sim.sessions_invested,
        "sessions": e - s0 + 1,
        "executions": sim.executions,
    }


def study(market: Market, params: Params = FROZEN) -> dict[str, Any]:
    s0, e = performance_bounds(market.dates, params)
    first, last = market.dates[s0], market.dates[e]
    years = (last - first).days / DAYS_PER_YEAR
    out: dict[str, Any] = {
        "performance": {"start": first.isoformat(), "end": last.isoformat(),
                        "sessions": e - s0 + 1, "years": years},
        "comparators": {}, "designs": {}, "secondary_report_only": {},
        "tax_sensitivity": {"label": TAX_LABEL, "rows": {}},
    }
    evaluated: dict[str, Evaluated] = {}
    for name in ("BH-QQQ", "BH-SPY", *PRIMARY, *SECONDARY):
        sim = run_design(market, name, s0, e, params)
        ev = evaluate(market, s0, sim.levels, params)
        evaluated[name] = ev
        row = {**_metrics_json(ev), **_sim_json(sim, s0, e)}
        if name.startswith("BH-"):
            out["comparators"][name] = row
        elif name in PRIMARY:
            out["designs"][name] = {**row, "gates": gates(ev, evaluated["BH-QQQ"], params)}
        else:
            row["informational_gates_vs_BH-SPY"] = gates(ev, evaluated["BH-SPY"], params)
            row["note"] = "report-only; cannot earn a slot"
            out["secondary_report_only"][name] = row
        taxed = run_design(market, name, s0, e, params, tax=True)
        assert taxed.liquidation_value is not None
        out["tax_sensitivity"]["rows"][name] = {
            "after_tax_terminal_value": taxed.liquidation_value,
            "after_tax_cagr": cagr([1.0, taxed.liquidation_value], first, last),
            "taxes_paid": taxed.taxes,
            "costs_paid_incl_liquidation": taxed.costs,
        }
    passed = [n for n in PRIMARY if out["designs"][n]["gates"]["pass"]]
    out["multiplicity"] = {"designs_tested": len(PRIMARY), "designs_passed": len(passed),
                           "passed": passed, "all_attempts_retained": True,
                           "note": "exploratory historical screen, not a significance claim"}
    out["summary"] = render_summary(out)
    return out


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:.2f} %"


def _num(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.3f}"


def render_summary(out: dict[str, Any]) -> str:
    perf = out["performance"]
    lines = [
        f"Index-overlay screen (N-04), performance {perf['start']} to {perf['end']}.",
        f"Designs tested: {out['multiplicity']['designs_tested']}; passed all four gates: "
        f"{out['multiplicity']['designs_passed']}"
        + (f" ({', '.join(out['multiplicity']['passed'])})." if out['multiplicity']['passed']
           else "."),
        "Exploratory screen on non-holdout data; all attempts are retained.",
    ]
    for group in ("comparators", "designs", "secondary_report_only"):
        for name, row in out[group].items():
            f = row["full"]
            line = (f"{name}: Sharpe {_num(f['sharpe'])}, max drawdown "
                    f"{_pct(f['max_drawdown'])}, CAGR {_pct(f['cagr'])}")
            if "gates" in row:
                g = row["gates"]
                line += (f"; gates Sharpe {g['sharpe']['pass']}, drawdown "
                         f"{g['max_drawdown']['pass']}, CAGR {g['cagr']['pass']}, sub-windows "
                         f"{g['sub_windows']['pass']}; PASS {g['pass']}")
            elif group == "secondary_report_only":
                line += " (report-only)"
            lines.append(line + ".")
    lines.append(TAX_LABEL)
    for name, row in out["tax_sensitivity"]["rows"].items():
        lines.append(f"  {name}: after-tax terminal value {row['after_tax_terminal_value']:.4f},"
                     f" after-tax CAGR {_pct(row['after_tax_cagr'])}.")
    lines.append(CASH_DISCLOSURE)
    return "\n".join(lines)


def parameters_json(params: Params = FROZEN) -> dict[str, Any]:
    raw = asdict(params)
    raw["cap_date"] = CAP_DATE.isoformat()
    raw["band_float_tolerance"] = BAND_EPS
    raw["cagr_days_per_year"] = DAYS_PER_YEAR
    return raw


def run(data: Path, out_path: Path) -> dict[str, Any]:
    files = {n: data / n for n in FILES}
    market, checks = load_market(data)
    result = {
        "generated_utc": datetime.now(tz=UTC).isoformat(timespec="seconds"),
        "registration": "W-07b",
        "inputs": {
            "files": {n: {"sha256": cb.sha256(p), "bytes": p.stat().st_size}
                      for n, p in files.items()},
            "date_cap": CAP_DATE.isoformat(),
            "cap_records": checks.pop("cap"),
            "parameters": parameters_json(),
            "cash_disclosure": CASH_DISCLOSURE,
        },
        "data_checks": checks,
        **study(market),
    }
    out_path.write_text(json.dumps(result, indent=1, default=str))
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True,
                        help="dir with QQQ.json, SPY.json, DTB3.csv")
    parser.add_argument("--out", type=Path, required=True, help="output JSON path")
    args = parser.parse_args(argv)
    result = run(args.data, args.out)
    print(result["summary"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

