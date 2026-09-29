"""CORE Phase 1 backtest (docs/22): core-dca-v1 vs lump sum, plain DCA and dip-only.

Research only, standard library only. Reads the raw files stored under
``backups/core-data/`` (Yahoo chart JSON for QQQ and SPY, FRED DTB3 CSV), rebuilds
total-return series from split-adjusted closes and cash dividends, simulates every
rule x asset from every start month, and writes ``results.json`` plus the markdown
tables pasted below "## Results" in docs/22. Never touches the DB or a broker.

Usage (inside the repo test image, network off):
    python -m scripts.core_accumulation_backtest --data /work --out /work/results.json
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import statistics
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

END_DATE = date(2026, 9, 25)  # T9 holdout starts after this close (docs/21 section 2)
FIRST_START = date(1999, 4, 1)
LOOKBACK = 252
HORIZONS = (1, 3, 5, 10)
GATE_HORIZON = 3
GATE_BEAT_RATE = 0.55
BLEND_CLEAR_MARGIN_PP = 2.0
MAX_TR_DISCREPANCY = 0.01
MAX_SINGLE_DAY_MOVE = 0.35
REMAINDER_EPS = 1e-9  # a plan remainder this small (per dollar of plan) counts as fully deployed


# ----------------------------------------------------------------------------- rules


@dataclass(frozen=True)
class Rule:
    name: str
    kind: str  # lump | dca | core | dip
    months: int = 12
    thresholds: tuple[float, float] = (0.10, 0.20)
    multipliers: tuple[float, float] = (1.5, 2.0)


LUMP = Rule("lump-sum", "lump")
DCA12 = Rule("plain-dca-12", "dca")
CORE = Rule("core-dca-v1", "core")
DIP = Rule("dip-only", "dip")
GATED_RULES = (LUMP, DCA12, CORE, DIP)
SENSITIVITY_RULES = (
    Rule("core thresholds 15/25", "core", thresholds=(0.15, 0.25)),
    Rule("core multipliers x2/x3", "core", multipliers=(2.0, 3.0)),
    Rule("plain-dca-6", "dca", months=6),
    Rule("plain-dca-24", "dca", months=24),
)


def multiplier(drawdown: float, rule: Rule) -> float:
    """Accelerator: x2 at or beyond the deep threshold, x1.5 at the shallow one, else x1."""
    lo, hi = rule.thresholds
    m_lo, m_hi = rule.multipliers
    if drawdown >= hi:
        return m_hi
    if drawdown >= lo:
        return m_lo
    return 1.0


def tranche_amount(
    *, base: float, mult: float, remaining: float, cash: float, floor: float = 0.0
) -> float:
    """Dollars to buy this month: mult x base, capped by the plan remainder and the cash floor."""
    if remaining <= REMAINDER_EPS:
        return 0.0
    wanted = min(mult * base, remaining)
    allowed = cash - floor
    if allowed <= 0:
        return 0.0
    return min(wanted, allowed)


def planned_buy(rule: Rule, *, k: int, drawdown: float, remaining: float, total: float,
                cash: float, floor: float = 0.0) -> tuple[float, float]:
    """(multiplier, dollars) for monthly date k under the rule (docs/22 section 2)."""
    base = total / rule.months
    if rule.kind == "lump":
        return (1.0, tranche_amount(base=total, mult=1.0, remaining=remaining, cash=cash,
                                    floor=floor) if k == 0 else 0.0)
    if rule.kind == "dca":
        if k >= rule.months:
            return (1.0, 0.0)
        return (1.0, tranche_amount(base=base, mult=1.0, remaining=remaining, cash=cash,
                                    floor=floor))
    mult = multiplier(drawdown, rule)
    if rule.kind == "dip" and mult == 1.0:
        return (1.0, 0.0)
    return (mult, tranche_amount(base=base, mult=mult, remaining=remaining, cash=cash,
                                 floor=floor))


# ----------------------------------------------------------------------------- data


@dataclass
class PriceSeries:
    symbol: str
    dates: list[date]
    close: list[float]  # split-adjusted
    adjclose: list[float]  # Yahoo split+dividend adjusted (cross-check only)
    dividends: dict[date, float]
    splits: list[tuple[date, str]]


def load_yahoo(path: Path) -> PriceSeries:
    raw = json.loads(path.read_text())
    result = raw["chart"]["result"][0]
    symbol = result["meta"]["symbol"]
    quote = result["indicators"]["quote"][0]
    adj = result["indicators"]["adjclose"][0]["adjclose"]
    events = result.get("events", {})
    dates: list[date] = []
    close: list[float] = []
    adjclose: list[float] = []
    for ts, c, a in zip(result["timestamp"], quote["close"], adj, strict=True):
        if c is None or a is None:
            continue
        dates.append(datetime.fromtimestamp(ts, tz=UTC).date())
        close.append(float(c))
        adjclose.append(float(a))
    dividends = {
        datetime.fromtimestamp(v["date"], tz=UTC).date(): float(v["amount"])
        for v in events.get("dividends", {}).values()
    }
    splits = [
        (datetime.fromtimestamp(v["date"], tz=UTC).date(), str(v["splitRatio"]))
        for v in events.get("splits", {}).values()
    ]
    return PriceSeries(symbol, dates, close, adjclose, dividends, splits)


def total_return_index(dates: Sequence[date], close: Sequence[float],
                       dividends: dict[date, float]) -> list[float]:
    """Growth of 1 with each cash dividend reinvested at the ex-date close."""
    tr = [1.0]
    for i in range(1, len(close)):
        div = dividends.get(dates[i], 0.0)
        tr.append(tr[-1] * (close[i] + div) / close[i - 1])
    return tr


def check_series(series: PriceSeries, tr: Sequence[float]) -> dict[str, Any]:
    """Docs/22 section 3 data checks. Raises on failure instead of using price-only data."""
    biggest_move = max(
        abs(series.close[i] / series.close[i - 1] - 1) for i in range(1, len(series.close))
    )
    if biggest_move > MAX_SINGLE_DAY_MOVE:
        raise SystemExit(f"{series.symbol}: single-day close move {biggest_move:.1%}; split?")
    adj = [a / series.adjclose[0] for a in series.adjclose]
    discrepancy = max(abs(t / a - 1) for t, a in zip(tr, adj, strict=True))
    if discrepancy > MAX_TR_DISCREPANCY:
        raise SystemExit(f"{series.symbol}: TR vs adjclose discrepancy {discrepancy:.2%}")
    years_without_dividends: list[int] = []
    by_year: dict[int, list[int]] = {}
    for i, d in enumerate(series.dates):
        by_year.setdefault(d.year, []).append(i)
    for year, idx in sorted(by_year.items()):
        if any(d.year == year for d in series.dividends):
            continue
        # No dividend that year: confirm with the independent adjclose series, whose ratio to
        # close only changes on a dividend. A genuinely dividend-free year is not a data gap.
        ratios = [series.adjclose[i] / series.close[i] for i in idx]
        if max(ratios) / min(ratios) - 1 > 1e-4:
            raise SystemExit(f"{series.symbol}: dividends missing in {year} (adjclose moved)")
        years_without_dividends.append(year)
    return {
        "sessions": len(series.dates),
        "first": series.dates[0].isoformat(),
        "last": series.dates[-1].isoformat(),
        "dividend_events": len(series.dividends),
        "splits": [(d.isoformat(), r) for d, r in series.splits],
        "biggest_single_day_move": round(biggest_move, 4),
        "tr_vs_adjclose_max_discrepancy": round(discrepancy, 6),
        "years_without_dividends_confirmed": years_without_dividends,
    }


def load_dtb3(path: Path) -> dict[date, float]:
    rates: dict[date, float] = {}
    with path.open() as fh:
        for row in csv.DictReader(fh):
            value = row["DTB3"].strip()
            if value and value != ".":
                rates[date.fromisoformat(row["observation_date"])] = float(value)
    return rates


def cash_growth_factors(dates: Sequence[date], rates: dict[date, float]) -> list[float]:
    """Factor applied to idle cash from session i-1 to session i (docs/22 section 3)."""
    known = sorted(rates)
    factors = [1.0]
    ptr = 0
    last = rates[known[0]]
    for i in range(1, len(dates)):
        while ptr < len(known) and known[ptr] <= dates[i - 1]:
            last = rates[known[ptr]]
            ptr += 1
        days = (dates[i] - dates[i - 1]).days
        factors.append(1.0 + last / 100.0 * days / 365.0)
    return factors


@dataclass
class Asset:
    name: str
    dates: list[date]
    signal: list[float]  # split-adjusted price index used for the 52-week high
    legs: list[tuple[float, list[float]]]  # (dollar weight, total-return index)
    rolling_high: list[float] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.rolling_high = rolling_max(self.signal, LOOKBACK)


def rolling_max(values: Sequence[float], window: int) -> list[float]:
    out: list[float] = []
    for i in range(len(values)):
        out.append(max(values[max(0, i - window + 1): i + 1]))
    return out


def blend_signal(a: Sequence[float], b: Sequence[float]) -> list[float]:
    """50/50 daily-rebalanced synthetic price index of two close series."""
    out = [1.0]
    for i in range(1, len(a)):
        out.append(out[-1] * (0.5 * a[i] / a[i - 1] + 0.5 * b[i] / b[i - 1]))
    return out


# ----------------------------------------------------------------------------- simulation


@dataclass
class Buy:
    k: int
    date: date
    drawdown: float
    mult: float
    amount: float
    deployed: float


@dataclass
class Sim:
    start: int
    position: list[float]
    cash: list[float]
    deployed: list[float]
    buys: list[Buy]

    def total(self, i: int) -> float:
        return self.position[i] + self.cash[i]


def month_starts(dates: Sequence[date]) -> list[int]:
    return [i for i in range(len(dates)) if i == 0 or dates[i].month != dates[i - 1].month]


def simulate(asset: Asset, rule: Rule, start: int, factors: Sequence[float],
             month_idx: set[int], *, total: float = 1.0, floor: float = 0.0,
             stop: int | None = None) -> Sim:
    """Run one rule from session ``start`` to ``stop`` (exclusive; default: data end).

    Arrays are indexed from the start session. Cash begins at ``total + floor``.
    """
    end = len(asset.dates) if stop is None else stop
    n = end - start
    units = [0.0] * len(asset.legs)
    cash = total + floor
    deployed = 0.0
    k = 0
    position_out = [0.0] * n
    cash_out = [0.0] * n
    deployed_out = [0.0] * n
    buys: list[Buy] = []
    for j in range(n):
        i = start + j
        if j > 0:
            cash *= factors[i]
        if i in month_idx:
            dd = 1.0 - asset.signal[i] / asset.rolling_high[i]
            mult, amount = planned_buy(rule, k=k, drawdown=dd, remaining=total - deployed,
                                      total=total, cash=cash, floor=floor)
            if amount > 0:
                for leg, (weight, tr) in enumerate(asset.legs):
                    units[leg] += amount * weight / tr[i]
                cash -= amount
                deployed += amount
                buys.append(Buy(k, asset.dates[i], dd, mult, amount, deployed))
            k += 1
        position_out[j] = sum(u * tr[i] for u, (_, tr) in zip(units, asset.legs, strict=True))
        cash_out[j] = cash
        deployed_out[j] = deployed
    return Sim(start, position_out, cash_out, deployed_out, buys)


# ----------------------------------------------------------------------------- metrics


def add_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # 29 Feb
        return d.replace(year=d.year + years, day=28)


def index_on_or_before(dates: Sequence[date], target: date, lo: int = 0) -> int | None:
    """Largest index with dates[i] <= target, or None if the data ends before target."""
    if dates[-1] < target:
        return None
    a, b = lo, len(dates) - 1
    while a < b:
        mid = (a + b + 1) // 2
        if dates[mid] <= target:
            a = mid
        else:
            b = mid - 1
    return a


def irr(flows: Sequence[tuple[date, float]]) -> float:
    """Annualized money-weighted return of dated cash flows (bisection on the NPV)."""
    t0 = flows[0][0]

    def npv(rate: float) -> float:
        return sum(a / (1.0 + rate) ** ((d - t0).days / 365.25) for d, a in flows)

    lo, hi = -0.99, 10.0
    f_lo = npv(lo)
    for _ in range(200):
        mid = (lo + hi) / 2
        f_mid = npv(mid)
        if (f_mid > 0) == (f_lo > 0):
            lo, f_lo = mid, f_mid
        else:
            hi = mid
    return (lo + hi) / 2


def max_drawdown(values: Sequence[float]) -> tuple[float, int, int]:
    """(depth, peak index, trough index) on a value series; depth is positive."""
    peak_i = 0
    best = (0.0, 0, 0)
    for i, v in enumerate(values):
        if v > values[peak_i]:
            peak_i = i
        if values[peak_i] > 0:
            depth = 1.0 - v / values[peak_i]
            if depth > best[0]:
                best = (depth, peak_i, i)
    return best


def recovery_days(dates: Sequence[date], values: Sequence[float], peak_i: int,
                  trough_i: int) -> int | None:
    target = values[peak_i]
    for i in range(trough_i + 1, len(values)):
        if values[i] >= target:
            return (dates[i] - dates[peak_i]).days
    return None


def percentile(values: Sequence[float], p: float) -> float:
    s = sorted(values)
    if not s:
        return float("nan")
    pos = (len(s) - 1) * p
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


# ----------------------------------------------------------------------------- study


@dataclass
class RuleAssetResult:
    rule: str
    asset: str
    mwr: dict[int, dict[str, float]]  # horizon -> start iso -> annualized MWR
    dd_position: list[float]
    dd_total: list[float]
    recovery: list[int | None]
    idle_first_year: list[float]
    undeployed_at_3y: int
    worst_start: str | None
    worst_path: list[dict[str, Any]]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def align(q: PriceSeries, s: PriceSeries) -> tuple[list[date], dict[str, list[float]]]:
    common = sorted(set(q.dates) & set(s.dates))
    common = [d for d in common if d <= END_DATE]
    qi = {d: i for i, d in enumerate(q.dates)}
    si = {d: i for i, d in enumerate(s.dates)}
    q_tr = total_return_index(q.dates, q.close, q.dividends)
    s_tr = total_return_index(s.dates, s.close, s.dividends)
    return common, {
        "q_close": [q.close[qi[d]] for d in common],
        "s_close": [s.close[si[d]] for d in common],
        "q_tr": [q_tr[qi[d]] for d in common],
        "s_tr": [s_tr[si[d]] for d in common],
    }


def build_assets(dates: list[date], cols: dict[str, list[float]]) -> list[Asset]:
    return [
        Asset("QQQ", dates, cols["q_close"], [(1.0, cols["q_tr"])]),
        Asset("SPY", dates, cols["s_close"], [(1.0, cols["s_tr"])]),
        Asset("50/50 QQQ/SPY", dates, blend_signal(cols["q_close"], cols["s_close"]),
              [(0.5, cols["q_tr"]), (0.5, cols["s_tr"])]),
    ]


def run_rule(asset: Asset, rule: Rule, starts: Sequence[int], factors: Sequence[float],
             month_idx: set[int]) -> RuleAssetResult:
    dates = asset.dates
    mwr: dict[int, dict[str, float]] = {h: {} for h in HORIZONS}
    dd_pos: list[float] = []
    dd_tot: list[float] = []
    rec: list[int | None] = []
    idle: list[float] = []
    undeployed = 0
    worst: tuple[float, str, Sim] | None = None
    for start in starts:
        sim = simulate(asset, rule, start, factors, month_idx)
        d0 = dates[start]
        for h in HORIZONS:
            hi = index_on_or_before(dates, add_years(d0, h), start)
            if hi is None:
                continue
            value = sim.total(hi - start)
            mwr[h][d0.isoformat()] = irr([(d0, -1.0), (dates[hi], value)])
        h3 = index_on_or_before(dates, add_years(d0, GATE_HORIZON), start)
        if h3 is None:
            continue
        window = h3 - start + 1
        pos = sim.position[:window]
        first_pos = next((i for i, v in enumerate(pos) if v > 0), None)
        dd_pos.append(max_drawdown(pos[first_pos:])[0] if first_pos is not None else 0.0)
        totals = [sim.total(j) for j in range(len(sim.position))]
        depth, peak_i, trough_i = max_drawdown(totals[:window])
        dd_tot.append(depth)
        rec.append(recovery_days(dates[start:], totals, peak_i, trough_i) if depth > 0 else 0)
        h1 = index_on_or_before(dates, add_years(d0, 1), start)
        assert h1 is not None
        idle.append(statistics.fmean(sim.cash[: h1 - start]))
        if sim.deployed[h3 - start] < 1.0 - REMAINDER_EPS:
            undeployed += 1
        value3 = mwr[GATE_HORIZON][d0.isoformat()]
        if worst is None or value3 < worst[0]:
            worst = (value3, d0.isoformat(), sim)
    path: list[dict[str, Any]] = []
    if worst is not None:
        sim = worst[2]
        buys_by_k = {b.k: b for b in sim.buys}
        month_pos = [j for j in range(len(sim.position)) if (sim.start + j) in month_idx]
        for k, j in enumerate(month_pos[:36]):
            i = sim.start + j
            b = buys_by_k.get(k)
            path.append({
                "month": k,
                "date": dates[i].isoformat(),
                "price_drawdown": round(1.0 - asset.signal[i] / asset.rolling_high[i], 4),
                "multiplier": b.mult if b else None,
                "buy": round(b.amount, 4) if b else 0.0,
                "deployed": round(sim.deployed[j], 4),
                "position": round(sim.position[j], 4),
                "cash": round(sim.cash[j], 4),
                "total": round(sim.total(j), 4),
            })
    return RuleAssetResult(rule.name, asset.name, mwr, dd_pos, dd_tot, rec, idle, undeployed,
                           worst[1] if worst else None, path)


def beat_rate(a: dict[str, float], b: dict[str, float]) -> float:
    keys = [k for k in a if k in b]
    return sum(a[k] > b[k] for k in keys) / len(keys) if keys else float("nan")


def summarize(res: RuleAssetResult, dca: RuleAssetResult, lump: RuleAssetResult
              ) -> dict[str, Any]:
    out: dict[str, Any] = {"rule": res.rule, "asset": res.asset, "horizons": {}}
    for h in HORIZONS:
        vals = list(res.mwr[h].values())
        out["horizons"][h] = {
            "starts": len(vals),
            "p5": percentile(vals, 0.05),
            "p50": percentile(vals, 0.50),
            "p95": percentile(vals, 0.95),
            "beat_dca": beat_rate(res.mwr[h], dca.mwr[h]),
            "beat_lump": beat_rate(res.mwr[h], lump.mwr[h]),
        }
    m3 = res.mwr[GATE_HORIZON]
    pre = {k: v for k, v in m3.items() if k < "2010"}
    post = {k: v for k, v in m3.items() if k >= "2010"}
    out["beat_dca_3y_pre2010"] = beat_rate(pre, dca.mwr[GATE_HORIZON])
    out["beat_dca_3y_from2010"] = beat_rate(post, dca.mwr[GATE_HORIZON])
    recovered = [r for r in res.recovery if r is not None]
    out["dd_position_median"] = statistics.median(res.dd_position)
    out["dd_position_worst"] = max(res.dd_position)
    out["dd_total_median"] = statistics.median(res.dd_total)
    out["dd_total_worst"] = max(res.dd_total)
    out["recovery_median_days"] = statistics.median(recovered) if recovered else None
    out["recovery_worst_days"] = max(recovered) if recovered else None
    out["not_recovered"] = sum(r is None for r in res.recovery)
    out["idle_first_year"] = statistics.fmean(res.idle_first_year)
    out["undeployed_at_3y"] = res.undeployed_at_3y
    out["worst_start"] = res.worst_start
    out["worst_path"] = res.worst_path
    return out


def pct(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:.1f} %"


def days_str(x: int | None) -> str:
    return "n/a" if x is None else f"{x} d"


def render(summary: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("### Money-weighted return (annualized), percentiles and beat rates\n")
    lines.append("| Rule | Asset | Horizon | Starts | P5 | P50 | P95 | beats DCA | beats lump |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for row in summary["rows"]:
        for h in HORIZONS:
            hz = row["horizons"][h]
            lines.append(
                f"| {row['rule']} | {row['asset']} | {h} y | {hz['starts']} | {pct(hz['p5'])} |"
                f" {pct(hz['p50'])} | {pct(hz['p95'])} | {pct(hz['beat_dca'])} |"
                f" {pct(hz['beat_lump'])} |"
            )
    lines.append("")
    lines.append("### Drawdown (start to 3 y), recovery, idle cash\n")
    lines.append("| Rule | Asset | Position DD median / worst | Total DD median / worst |"
                 " Recovery median / worst | Not recovered | Idle cash yr 1 |"
                 " Undeployed at 3 y | Beat DCA 3 y pre-2010 / from 2010 |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for row in summary["rows"]:
        lines.append(
            f"| {row['rule']} | {row['asset']} | {pct(row['dd_position_median'])} /"
            f" {pct(row['dd_position_worst'])} | {pct(row['dd_total_median'])} /"
            f" {pct(row['dd_total_worst'])} | {days_str(row['recovery_median_days'])} /"
            f" {days_str(row['recovery_worst_days'])} | {row['not_recovered']} |"
            f" {pct(row['idle_first_year'])} | {row['undeployed_at_3y']} |"
            f" {pct(row['beat_dca_3y_pre2010'])} / {pct(row['beat_dca_3y_from2010'])} |"
        )
    lines.append("")
    lines.append("### Sensitivity (report-only, QQQ, 3-year horizon)\n")
    lines.append("| Variant | Starts | P5 | P50 | P95 | beats DCA-12 | beats lump |")
    lines.append("|---|---|---|---|---|---|---|")
    for row in summary["sensitivity"]:
        hz = row["horizons"][GATE_HORIZON]
        lines.append(
            f"| {row['rule']} | {hz['starts']} | {pct(hz['p5'])} | {pct(hz['p50'])} |"
            f" {pct(hz['p95'])} | {pct(hz['beat_dca'])} | {pct(hz['beat_lump'])} |"
        )
    lines.append("")
    return "\n".join(lines)


def render_path(row: dict[str, Any]) -> str:
    lines = [f"Worst 3-year start for {row['rule']} on {row['asset']}: {row['worst_start']}\n",
             "| Month | Date | Price DD | Mult | Buy | Deployed | Position | Cash | Total |",
             "|---|---|---|---|---|---|---|---|---|"]
    for p in row["worst_path"]:
        mult = "" if p["multiplier"] is None else f"x{p['multiplier']:g}"
        lines.append(
            f"| {p['month']} | {p['date']} | {pct(p['price_drawdown'])} | {mult} |"
            f" {p['buy']:.3f} | {p['deployed']:.3f} | {p['position']:.3f} | {p['cash']:.3f} |"
            f" {p['total']:.3f} |"
        )
    return "\n".join(lines)


def decide(rows: list[dict[str, Any]]) -> dict[str, Any]:
    def find(rule: str, asset: str) -> dict[str, Any]:
        return next(r for r in rows if r["rule"] == rule and r["asset"] == asset)

    def r1(x: float) -> float:
        return round(100 * x, 1)

    dca_q = find(DCA12.name, "QQQ")["horizons"][GATE_HORIZON]
    dca_b = find(DCA12.name, "50/50 QQQ/SPY")["horizons"][GATE_HORIZON]
    blend_clearly_better = r1(dca_b["p5"]) >= r1(dca_q["p5"]) + BLEND_CLEAR_MARGIN_PP
    blend_not_worse = r1(dca_b["p50"]) >= r1(dca_q["p50"])
    chosen = "50/50 QQQ/SPY" if (blend_clearly_better and blend_not_worse) else "QQQ"
    core_q = find(CORE.name, "QQQ")["horizons"][GATE_HORIZON]
    core_b = find(CORE.name, "50/50 QQQ/SPY")["horizons"][GATE_HORIZON]
    gates = {}
    for asset in ("QQQ", "SPY", "50/50 QQQ/SPY"):
        core = find(CORE.name, asset)["horizons"][GATE_HORIZON]
        dca = find(DCA12.name, asset)["horizons"][GATE_HORIZON]
        g1 = core["beat_dca"] >= GATE_BEAT_RATE
        g2 = r1(core["p5"]) >= r1(dca["p5"])
        gates[asset] = {"G1_beat_rate": core["beat_dca"], "G1": g1, "core_p5": core["p5"],
                        "dca_p5": dca["p5"], "G2": g2, "PASS": g1 and g2}
    return {
        "core_mix": {
            "rule_used": DCA12.name,
            "qqq_p5": dca_q["p5"], "blend_p5": dca_b["p5"],
            "qqq_p50": dca_q["p50"], "blend_p50": dca_b["p50"],
            "blend_clearly_better": blend_clearly_better,
            "blend_not_worse": blend_not_worse,
            "under_core_dca_v1": {"qqq_p5": core_q["p5"], "blend_p5": core_b["p5"],
                                  "qqq_p50": core_q["p50"], "blend_p50": core_b["p50"]},
            "chosen": chosen,
        },
        "gate_by_asset": gates,
        "gate_on_chosen_asset": gates[chosen],
        "adopted_rule": CORE.name if gates[chosen]["PASS"] else DCA12.name,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="dir with QQQ.json, SPY.json, "
                        "DTB3.csv")
    parser.add_argument("--out", type=Path, required=True, help="results.json path")
    args = parser.parse_args(argv)
    files = {n: args.data / n for n in ("QQQ.json", "SPY.json", "DTB3.csv")}
    q = load_yahoo(files["QQQ.json"])
    s = load_yahoo(files["SPY.json"])
    checks = {
        "QQQ": check_series(q, total_return_index(q.dates, q.close, q.dividends)),
        "SPY": check_series(s, total_return_index(s.dates, s.close, s.dividends)),
    }
    dates, cols = align(q, s)
    rates = load_dtb3(files["DTB3.csv"])
    factors = cash_growth_factors(dates, rates)
    assets = build_assets(dates, cols)
    month_idx = set(month_starts(dates))
    starts = [i for i in sorted(month_idx) if dates[i] >= FIRST_START
              and index_on_or_before(dates, add_years(dates[i], 1), i) is not None]
    rows: list[dict[str, Any]] = []
    sens: list[dict[str, Any]] = []
    for asset in assets:
        results = {r.name: run_rule(asset, r, starts, factors, month_idx) for r in GATED_RULES}
        for r in GATED_RULES:
            rows.append(summarize(results[r.name], results[DCA12.name], results[LUMP.name]))
        if asset.name == "QQQ":
            for r in SENSITIVITY_RULES:
                sens.append(summarize(run_rule(asset, r, starts, factors, month_idx),
                                      results[DCA12.name], results[LUMP.name]))
    summary = {
        "generated_utc": datetime.now(tz=UTC).isoformat(timespec="seconds"),
        "end_date": END_DATE.isoformat(),
        "files": {n: {"sha256": sha256(p), "bytes": p.stat().st_size} for n, p in files.items()},
        "data_checks": checks,
        "sessions": len(dates),
        "first_session": dates[0].isoformat(),
        "start_months": len(starts),
        "first_start": dates[starts[0]].isoformat(),
        "last_start": dates[starts[-1]].isoformat(),
        "rows": rows,
        "sensitivity": sens,
    }
    summary["decision"] = decide(rows)
    args.out.write_text(json.dumps(summary, indent=1, default=str))
    print(render(summary))
    for row in rows:
        if row["rule"] == CORE.name:
            print(render_path(row))
            print()
    print(json.dumps({k: v for k, v in summary.items() if k not in ("rows", "sensitivity")},
                     indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
