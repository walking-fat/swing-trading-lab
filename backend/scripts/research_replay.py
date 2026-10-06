"""T9 research harness: multi-universe historical replay against index benchmarks.

Research only. It never touches the database, a broker or Paper state. The
single evaluator is ``strategy/backtest.py`` (``_replay`` -> portfolio selection
-> ``_simulate_trade``); this module only loads bars, runs exit-policy variants
and computes benchmark, exposure-matched and core+satellite curves
(docs/19 sections 2, 6 and 7 step 1).

Usage (inside the test image, from backend/, with ``src`` on PYTHONPATH):

    # 1. Fetch Massive daily bars once into a cache directory (existing key).
    MASSIVE_API_KEY=... python -m scripts.research_replay fetch --bars /work/bars
    # 2. Replay one universe (core | etf | largecap), JSON to --output.
    python -m scripts.research_replay run --bars /work/bars --universe etf \
        --output /work/results-etf.json

Caveats (docs/19 section 2): daily-bar proxy, split-adjusted prices without
dividends, 0.10 %/side slippage, no commissions, hindsight-biased core universe.

Total return and cash (W-01a/W-01b; ledger M-01, P-01, N-03):

    # 3. Cash distributions of every symbol (ex-dates <= 2026-09-25, hard cap).
    MASSIVE_API_KEY=... python -m scripts.research_replay fetch-dividends \
        --dividends /work/div --dividend-source massive
    # 4. Completion test: TR vs Yahoo adjclose <= 0.1 %, BIL vs DTB3 +-1 pp.
    python -m scripts.research_replay validate-tr --bars /work/bars --dividends /work/div \
        --dividend-source massive --dtb3 /work/DTB3.csv --yahoo-cache /work/yahoo
    # 5. Corrected run (cash accrual is a research flag, default off).
    python -m scripts.research_replay run --bars /work/bars --universe core \
        --dividends /work/div --dividend-source massive --cash-accrual dtb3 --dtb3 /work/DTB3.csv

Without ``--dividends`` the run is the legacy one: ``strategy`` (price-only, cash
0 %) is the +5.39 % reproduction gate and is computed exactly as before; the
benchmarks appear only as ``*_price_only``. With it, the benchmarks under their
plain names are total return and ``strategy_corrected`` adds every held symbol's
split-adjusted distributions and, with ``--cash-accrual dtb3``, the P-01 accrual
on idle cash (``strategy_corrected_definition.eligibility_grade``: the N-03/N-04
eligibility paths require it on). Signals and selection always use the
split-adjusted price bars; nothing here feeds back into a trade.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import sys
import time
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from swing_trading_assistant.strategy import backtest as bt
from swing_trading_assistant.strategy import exit_policy as ep
from swing_trading_assistant.strategy.champion_v1 import DailyBar, TrendPullbackParameters
from swing_trading_assistant.total_return import (
    TotalReturnError,
    checked_cash_growth_factors,
    compounded,
    load_dtb3,
    total_return_closes,
)

CORE_CONFIG = Path(__file__).resolve().parents[1] / "config" / "core-universe-tech-v1.json"
# Massive's pre-2022-06 META/FB history is corrupt (docs/19 section 2).
EXCLUDED = frozenset({"META"})
BENCHMARKS = ("SPY", "QQQ", "IEF", "AGG", "BIL")
SENSORS = ("SPY", "QQQ", "XLK")
START_CAPITAL = 100_000.0
CORE_CHURN_COST = 0.0002  # round-trip ETF churn on each change in sleeve notional
# Phase A pinned history: Massive returns exactly five years.
DEFAULT_START = date(2021, 9, 29)
DEFAULT_END = date(2026, 9, 25)
# Common evaluation window: first replay signal -> last session with a 90-session
# forward horizon for every variant (docs/19: 2022-07-29 -> 2026-05-13).
COMMON_CAP_MAX = 90
NEW_WINDOW_START = date(2026, 5, 14)

ETF_UNIVERSE: dict[str, str] = {
    "QQQ": "technology_etf", "XLK": "technology_etf", "SMH": "technology_etf",
    "SOXX": "technology_etf", "VGT": "technology_etf", "IGV": "technology_etf",
    "XLF": "sector_etf", "XLE": "sector_etf", "XLV": "sector_etf", "XLY": "sector_etf",
    "XLP": "sector_etf", "XLI": "sector_etf", "XLU": "sector_etf", "XLB": "sector_etf",
    "XLRE": "sector_etf", "XLC": "sector_etf",
    "SPY": "broad_etf", "IWM": "broad_etf", "DIA": "broad_etf", "MDY": "broad_etf",
    "IJR": "broad_etf", "EEM": "broad_etf", "EFA": "broad_etf",
    "XBI": "theme_etf", "ITB": "theme_etf", "XHB": "theme_etf", "KRE": "theme_etf",
    "XME": "theme_etf", "GDX": "theme_etf", "GLD": "theme_etf", "TLT": "theme_etf",
    "VNQ": "theme_etf", "IBB": "theme_etf", "ARKK": "theme_etf",
}
# Largest US stocks as of 2021-12-31, listed before looking at any result.
LARGECAP_2021: dict[str, str] = {
    "AAPL": "tech", "MSFT": "tech", "GOOGL": "tech", "AMZN": "cons", "TSLA": "cons",
    "NVDA": "tech", "BRK.B": "fin", "UNH": "health", "JNJ": "health", "JPM": "fin",
    "V": "fin", "PG": "staples", "XOM": "energy", "HD": "cons", "CVX": "energy",
    "MA": "fin", "BAC": "fin", "ABBV": "health", "PFE": "health", "KO": "staples",
    "AVGO": "tech", "PEP": "staples", "COST": "staples", "TMO": "health", "CSCO": "tech",
    "MRK": "health", "WMT": "staples", "ADBE": "tech", "ACN": "tech", "CRM": "tech",
    "MCD": "cons", "ABT": "health", "DHR": "health", "LLY": "health", "NKE": "cons",
    "DIS": "comm", "VZ": "comm", "TXN": "tech", "NEE": "util", "CMCSA": "comm",
    "WFC": "fin", "PM": "staples", "INTC": "tech", "AMD": "tech", "QCOM": "tech",
    "ORCL": "tech", "UPS": "ind", "HON": "ind", "RTX": "ind", "LOW": "cons", "T": "comm",
    "BMY": "health", "UNP": "ind", "MS": "fin", "GS": "fin", "CAT": "ind", "BA": "ind",
    "SBUX": "cons", "BLK": "fin", "DE": "ind", "AMGN": "health", "MDT": "health",
    "GILD": "health", "IBM": "tech", "TGT": "cons", "LMT": "ind",
}
UNIVERSES = ("core", "etf", "largecap")


def log(*parts: object) -> None:
    print(time.strftime("%H:%M:%S"), *parts, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Universe and bars


def universe_buckets(name: str) -> dict[str, str]:
    if name == "etf":
        return dict(ETF_UNIVERSE)
    if name == "largecap":
        return dict(LARGECAP_2021)
    if name == "core":
        entries = json.loads(CORE_CONFIG.read_text())["entries"]
        return {e["symbol"]: e["bucket"] for e in entries if e["symbol"] not in EXCLUDED}
    raise ValueError(f"unknown universe {name!r}")


def all_symbols() -> list[str]:
    symbols: list[str] = []
    for name in UNIVERSES:
        symbols.extend(universe_buckets(name))
    symbols.extend((*BENCHMARKS, *SENSORS))
    return sorted(dict.fromkeys(symbols))


def bar_from_row(session: date, row: Mapping[str, Any]) -> DailyBar:
    o, h, lo, c, v = (Decimal(str(row[k])) for k in ("o", "h", "l", "c", "v"))
    # Massive occasionally reports an OHLC set that is not self-consistent.
    return DailyBar(session, o, max(h, o, c, lo), min(lo, o, c, h), c, v)


def row_session(row: Mapping[str, Any]) -> date:
    return datetime.fromtimestamp(int(row["t"]) / 1000, tz=UTC).date()


@dataclass(frozen=True)
class LoadedBars:
    bars: dict[str, tuple[DailyBar, ...]]
    buckets: dict[str, str]
    sessions: tuple[date, ...]
    dropped: tuple[str, ...] = ()


def align_bars(
    raw: Mapping[str, Sequence[Mapping[str, Any]]], buckets: Mapping[str, str],
) -> LoadedBars:
    """Keep only symbols whose sessions exactly equal SPY's (the replay contract)."""
    by_symbol = {s: {row_session(r): r for r in rows} for s, rows in raw.items()}
    sessions = tuple(sorted(by_symbol["SPY"]))
    kept = dict(buckets)
    bars: dict[str, tuple[DailyBar, ...]] = {}
    dropped: list[str] = []
    for symbol, rows in by_symbol.items():
        if set(rows) != set(sessions):
            dropped.append(symbol)
            kept.pop(symbol, None)
            continue
        bars[symbol] = tuple(bar_from_row(d, rows[d]) for d in sessions)
    missing = [s for s in SENSORS if s not in bars]
    if missing:
        raise ValueError(f"sensor history not aligned: {missing}")
    return LoadedBars(bars, {s: b for s, b in kept.items() if s in bars}, sessions,
                      tuple(sorted(dropped)))


def load_universe(bars_dir: Path, universe: str) -> LoadedBars:
    buckets = universe_buckets(universe)
    symbols = list(dict.fromkeys([*buckets, *BENCHMARKS, *SENSORS]))
    raw = {}
    for symbol in symbols:
        path = bars_dir / f"{symbol}.json"
        if not path.exists():
            log("MISSING", symbol)
            buckets.pop(symbol, None)
            continue
        raw[symbol] = json.loads(path.read_text())
    return align_bars(raw, buckets)


def fetch_bars(bars_dir: Path, start: date, end: date, symbols: Sequence[str]) -> list[str]:
    """Download adjusted daily bars through the existing Massive client (no tier change)."""
    from swing_trading_assistant.providers.massive import MassiveClient

    key = os.environ.get("MASSIVE_API_KEY")
    if not key:
        raise SystemExit("MASSIVE_API_KEY is required for fetch")
    bars_dir.mkdir(parents=True, exist_ok=True)
    client = MassiveClient(key)
    failed: list[str] = []
    try:
        for symbol in symbols:
            path = bars_dir / f"{symbol}.json"
            if path.exists():
                continue
            try:
                rows = client.daily_bars(symbol, start, end)
            except Exception as error:  # research fetch: record and continue
                log("FETCH FAILED", symbol, type(error).__name__)
                failed.append(symbol)
                continue
            path.write_text(json.dumps(rows))
            log("fetched", symbol, len(rows))
    finally:
        client.close()
    return failed


# ---------------------------------------------------------------------------
# Pure curve math (unit-tested on fixtures)


def daily_returns(series: Sequence[float]) -> list[float]:
    return [series[i] / series[i - 1] - 1 for i in range(1, len(series))]


def max_drawdown(series: Sequence[float]) -> float:
    peak, worst = series[0], 0.0
    for value in series:
        peak = max(peak, value)
        worst = min(worst, value / peak - 1)
    return worst


def series_metrics(
    series: Sequence[float], rf_series: Sequence[float], sessions: Sequence[date],
) -> dict[str, Any]:
    """Total, CAGR, max DD, Sharpe (daily excess over BIL, sqrt(252)) and per-year."""
    r = daily_returns(series)
    ex = [a - b for a, b in zip(r, daily_returns(rf_series), strict=True)]
    n = len(r)
    years = n / 252
    total = series[-1] / series[0] - 1
    cagr = (series[-1] / series[0]) ** (1 / years) - 1 if years > 0 else math.nan
    mean = sum(ex) / n if n else math.nan
    var = sum((x - mean) ** 2 for x in ex) / max(1, n - 1) if n else 0.0
    sharpe = mean / math.sqrt(var) * math.sqrt(252) if var > 0 else math.nan
    by_year: dict[int, float] = {}
    for year in sorted({d.year for d in sessions}):
        idx = [i for i, d in enumerate(sessions) if d.year == year]
        by_year[year] = series[idx[-1]] / series[max(0, idx[0] - 1)] - 1
    return {"total_return": total, "cagr": cagr, "max_drawdown": max_drawdown(series),
            "sharpe": sharpe, "by_year": by_year, "sessions": len(series)}


def rebalanced_mix(
    prices: Mapping[str, Sequence[float]], weights: Mapping[str, float],
    sessions: Sequence[date],
) -> list[float]:
    """Constant mix, rebalanced at the first session close of each month."""
    units = {s: w / prices[s][0] for s, w in weights.items()}
    level = [1.0]
    for i in range(1, len(sessions)):
        value = sum(units[s] * prices[s][i] for s in weights)
        if sessions[i].month != sessions[i - 1].month:
            units = {s: value * w / prices[s][i] for s, w in weights.items()}
        level.append(value)
    return level


def exposure_matched(
    equity: Sequence[float], exposure: Sequence[float],
    spy: Sequence[float], bil: Sequence[float],
) -> list[float]:
    """Previous-day deployed fraction in SPY, the rest in BIL."""
    level = [1.0]
    for i in range(1, len(equity)):
        w = min(1.0, exposure[i - 1] / equity[i - 1]) if equity[i - 1] > 0 else 0.0
        level.append(level[-1] * (1 + w * (spy[i] / spy[i - 1] - 1)
                                  + (1 - w) * (bil[i] / bil[i - 1] - 1)))
    return level


def core_satellite(
    equity: Sequence[float], exposure: Sequence[float], core: Sequence[float],
    churn_cost: float = CORE_CHURN_COST,
) -> list[float]:
    """Synthetic core (D1a): idle equity earns the core ETF, sleeve P&L is additive.

    ``churn_cost`` is charged on each change in deployed sleeve notional.
    """
    curve = [equity[0]]
    for i in range(1, len(equity)):
        idle = max(0.0, curve[-1] - exposure[i - 1])
        churn = abs(exposure[i] - exposure[i - 1]) * churn_cost
        curve.append(curve[-1] + idle * (core[i] / core[i - 1] - 1)
                     + (equity[i] - equity[i - 1]) - churn)
    return curve


def equity_and_exposure(
    trades: Sequence[bt.ReplayTrade], sessions: Sequence[date],
) -> tuple[list[float], list[float]]:
    """Daily sleeve equity (realized + open MTM) and deployed notional."""
    index = {d: i for i, d in enumerate(sessions)}
    n = len(sessions)
    pnl = [0.0] * n
    expo = [0.0] * n
    for trade in trades:
        entry, exit_ = index[trade.entry_session], index[trade.exit_session]
        marks = {index[d]: float(p) for d, p in trade.mark_to_market_pnl}
        last = 0.0
        for i in range(entry, n):
            last = marks.get(i, last) if i <= exit_ else float(trade.realized_pnl)
            pnl[i] += last
            if i <= exit_:
                expo[i] += float(trade.maximum_notional)
    return [START_CAPITAL + p for p in pnl], expo


# ---------------------------------------------------------------------------
# Corrected wealth path (W-01a step 4, W-01b): distributions and cash accrual.
# The legacy curve above (price-only, cash 0 %) is untouched and stays the
# +5.39 % reproduction gate; this one is reported beside it, labelled.

CASH_ACCRUAL_OFF = "off"
CASH_ACCRUAL_DTB3 = "dtb3"
CASH_ACCRUALS = (CASH_ACCRUAL_OFF, CASH_ACCRUAL_DTB3)


@dataclass(frozen=True)
class CorrectedCurve:
    """``wealth``: legacy P&L + distributions + (flag) cash accrual on idle cash.
    ``with_distributions``: the same without cash accrual (for curves whose idle
    dollars are invested elsewhere, so no dollar accrues twice)."""

    wealth: list[float]
    with_distributions: list[float]
    distributions: float
    interest: float
    events: int
    cash_accrual: str


def _held_after(trade: bt.ReplayTrade) -> dict[date, float]:
    if not trade.held_fraction_path:
        raise ValueError(f"{trade.symbol} {trade.entry_session}: no held-fraction path")
    return {session: float(fraction) for session, fraction in trade.held_fraction_path}


def corrected_sleeve_curve(
    trades: Sequence[bt.ReplayTrade], sessions: Sequence[date],
    closes_by_symbol: Mapping[str, Sequence[float]],
    dividends: Mapping[str, Mapping[date, float]],
    cash_factors: Sequence[float] | None = None, *, start: int = 0,
) -> CorrectedCurve:
    """Legacy sleeve equity plus every cash distribution of every held symbol and,
    when ``cash_factors`` is given (P-01 DTB3 proxy), interest on idle cash.

    Distributions are split-adjusted per share (the bars are split-adjusted, so
    quantities are in current shares) and credited to cash on the ex-date for the
    shares held after the previous session's close (entry < ex-date <= exit).
    Idle cash at a close = wealth minus the marked value of open positions (the
    legacy mark, close x (1 - 0.10 %)); it accrues ``factor - 1`` to the next
    close, never below zero. A distribution credited once may then earn interest
    as cash; nothing accrues twice. Accrual and credits start after ``start``.
    A held symbol without a dividend record, or an ex-date inside a holding period
    that is not a replay session, stops the run (never assumed to be zero)."""
    n = len(sessions)
    index = {d: i for i, d in enumerate(sessions)}
    legacy, _ = equity_and_exposure(trades, sessions)
    credit = [0.0] * n
    value = [0.0] * n
    slip = 1 - float(bt.ROUND_TRIP_SIDE_SLIPPAGE)
    events = 0
    for trade in trades:
        if trade.symbol not in dividends:
            raise ValueError(f"{trade.symbol}: no dividend record (fetch-dividends first)")
        held = _held_after(trade)
        entry, exit_ = index[trade.entry_session], index[trade.exit_session]
        prices = closes_by_symbol[trade.symbol]
        for i in range(entry, exit_ + 1):
            value[i] += trade.quantity * held[sessions[i]] * prices[i] * slip
        for ex_date, amount in dividends[trade.symbol].items():
            if not trade.entry_session < ex_date <= trade.exit_session:
                continue
            if ex_date not in index:
                raise ValueError(f"{trade.symbol}: ex-date {ex_date} is not a replay session")
            i = index[ex_date]
            if i <= start:
                continue
            shares = trade.quantity * held[sessions[i - 1]]
            if shares:
                credit[i] += shares * amount
                events += 1
    if cash_factors is not None and len(cash_factors) != n:
        raise ValueError("cash factors are not aligned with the sessions")
    wealth, with_distributions = [], []
    distributions = interest = 0.0
    for i in range(n):
        if i > start and cash_factors is not None:
            idle = wealth[-1] - value[i - 1]
            interest += max(0.0, idle) * (cash_factors[i] - 1)
        distributions += credit[i]
        with_distributions.append(legacy[i] + distributions)
        wealth.append(legacy[i] + distributions + interest)
    return CorrectedCurve(wealth, with_distributions, distributions, interest, events,
                          CASH_ACCRUAL_OFF if cash_factors is None else CASH_ACCRUAL_DTB3)


def trade_stats(trades: Sequence[bt.ReplayTrade]) -> dict[str, Any]:
    if not trades:
        return {"trades": 0}
    rs = [float(t.realized_r) for t in trades]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    mean = sum(rs) / len(rs)
    sd = math.sqrt(sum((r - mean) ** 2 for r in rs) / max(1, len(rs) - 1))
    reasons: dict[str, int] = defaultdict(int)
    for t in trades:
        reasons[t.exit_reason] += 1
    hold = [(t.exit_session - t.entry_session).days for t in trades]
    return {
        "trades": len(trades), "avg_r": mean, "sd_r": sd, "win_rate": len(wins) / len(rs),
        "avg_win_r": sum(wins) / len(wins) if wins else 0.0,
        "avg_loss_r": sum(losses) / len(losses) if losses else 0.0,
        "profit_factor": (sum(wins) / -sum(losses)) if sum(losses) < 0 else math.inf,
        "avg_hold_calendar_days": sum(hold) / len(hold), "exit_reasons": dict(reasons),
        "realized_pnl": sum(float(t.realized_pnl) for t in trades),
    }


# ---------------------------------------------------------------------------
# Variants


@dataclass(frozen=True)
class Variant:
    """One exit policy plus optional Phase A overrides for trailing-dead-money-v1."""

    label: str
    exit_policy: str
    holding_cap: int | None = None
    chandelier_multiple: str | None = None


VARIANTS: dict[str, Variant] = {
    v.label: v for v in (
        Variant("fixed-10", ep.FIXED_EXIT_POLICY),
        Variant("cond-hold-15", ep.CONDITIONAL_EXIT_POLICY),
        Variant("v1 cap-60 4xATR (Phase A)", ep.TRAILING_DEAD_MONEY_POLICY,
                holding_cap=60, chandelier_multiple="4"),
        Variant("trailing-dead-money-v2", ep.TRAILING_V2_POLICY),
    )
}


@contextlib.contextmanager
def _overrides(variant: Variant) -> Iterator[None]:
    saved_cap = bt.max_holding_sessions
    saved_mult = ep.CHANDELIER_ATR_MULTIPLE
    try:
        if variant.holding_cap is not None:
            cap = variant.holding_cap

            def patched(policy: str) -> int:
                return cap if policy == ep.TRAILING_DEAD_MONEY_POLICY else saved_cap(policy)

            bt.max_holding_sessions = patched  # type: ignore[assignment]
        if variant.chandelier_multiple is not None:
            ep.CHANDELIER_ATR_MULTIPLE = Decimal(variant.chandelier_multiple)
        yield
    finally:
        bt.max_holding_sessions = saved_cap  # type: ignore[assignment]
        ep.CHANDELIER_ATR_MULTIPLE = saved_mult


def run_variant(
    loaded: LoadedBars, variant: Variant, *, signal_range: tuple[int, int] | None = None,
) -> tuple[bt.ReplayTrade, ...]:
    """Replay through the production evaluator; signals end where the horizon is full."""
    params = TrendPullbackParameters(exit_policy=variant.exit_policy)
    with _overrides(variant):
        cap = bt.max_holding_sessions(variant.exit_policy)
        n = len(loaded.sessions)
        first = bt.STRATEGY_LOOKBACK_SESSIONS - 1
        last = n - cap - 3  # exclusive; full entry window + holding horizon
        if signal_range is not None:
            first, last = max(first, signal_range[0]), min(last, signal_range[1])
        # Phase A kept every universe member tradable (SPY included in etf).
        return bt._replay(loaded.bars, loaded.buckets, params, tuple(range(first, last)),
                          portfolio_constraints_complete=True)


def closes(loaded: LoadedBars, symbol: str) -> list[float]:
    return [float(b.close) for b in loaded.bars[symbol]]


@dataclass(frozen=True)
class Income:
    """Research income inputs (W-01a/W-01b). ``dividends``: split-adjusted cash
    amount per ex-date for every symbol (``fetch-dividends``); ``cash_factors``: the
    P-01 DTB3 factors aligned on the sessions, or None (cash accrual off)."""

    dividends: Mapping[str, Mapping[date, float]]
    cash_factors: Sequence[float] | None = None
    source: str = ""

    @property
    def cash_accrual(self) -> str:
        return CASH_ACCRUAL_OFF if self.cash_factors is None else CASH_ACCRUAL_DTB3


def tr_closes(loaded: LoadedBars, symbol: str, income: Income) -> list[float]:
    """Total-return level on the replay calendar (no gaps by the alignment contract)."""
    if symbol not in income.dividends:
        raise ValueError(f"{symbol}: no dividend record (fetch-dividends first)")
    levels = total_return_closes(loaded.sessions, closes(loaded, symbol),
                                 income.dividends[symbol])
    return [float(level) for level in levels if level is not None]


def evaluate_window(
    loaded: LoadedBars, trades: Sequence[bt.ReplayTrade], i0: int, i1: int,
    income: Income | None = None,
) -> dict[str, Any]:
    sessions = loaded.sessions
    equity, expo = equity_and_exposure(trades, sessions)
    eq, ex = equity[i0:i1 + 1], expo[i0:i1 + 1]
    win = sessions[i0:i1 + 1]
    bil = closes(loaded, "BIL")[i0:i1 + 1]
    spy = closes(loaded, "SPY")[i0:i1 + 1]
    avg_expo = sum(ex) / len(ex) / START_CAPITAL
    window_trades = [t for t in trades if win[0] <= t.signal_session <= win[-1]]
    matched = exposure_matched(eq, ex, spy, bil)
    block = {
        "trade_stats": trade_stats(window_trades),
        "trade_stats_all_signals": trade_stats(trades),
        "avg_exposure_fraction": avg_expo,
        "strategy": series_metrics(eq, bil, win),
        "exposure_matched_SPY_BIL": series_metrics(matched, bil, win),
    }
    for core in ("QQQ", "SPY"):
        curve = core_satellite(eq, ex, closes(loaded, core)[i0:i1 + 1])
        block[f"core_satellite_{core}"] = series_metrics(curve, bil, win)
    if income is None:
        return block
    # Corrected (W-01a step 4 / W-01b): every held symbol's distributions, optional
    # DTB3 accrual on idle cash; comparators on total-return levels.
    held = {t.symbol for t in trades}
    corrected = corrected_sleeve_curve(
        trades, sessions, {s: closes(loaded, s) for s in held}, income.dividends,
        income.cash_factors, start=i0)
    bil_tr = tr_closes(loaded, "BIL", income)[i0:i1 + 1]
    spy_tr = tr_closes(loaded, "SPY", income)[i0:i1 + 1]
    wealth = corrected.wealth[i0:i1 + 1]
    with_distributions = corrected.with_distributions[i0:i1 + 1]
    block["strategy_corrected"] = series_metrics(wealth, bil_tr, win)
    block["strategy_corrected_definition"] = {
        "distributions": "every held symbol, split-adjusted, credited at the ex-date",
        "cash_accrual": corrected.cash_accrual,
        "cash_proxy": ("DTB3 x calendar days / 365, latest rate <= previous session (P-01)"
                       if corrected.cash_accrual == CASH_ACCRUAL_DTB3 else "none (cash 0 %)"),
        "distributions_usd": corrected.distributions,
        "distribution_events": corrected.events,
        "interest_usd": corrected.interest,
        # N-03 / N-04 eligibility paths require the declared cash accrual on.
        "eligibility_grade": corrected.cash_accrual == CASH_ACCRUAL_DTB3,
        "dividend_source": income.source,
    }
    block["exposure_matched_SPY_BIL_tr"] = series_metrics(
        exposure_matched(with_distributions, ex, spy_tr, bil_tr), bil_tr, win)
    for core in ("QQQ", "SPY"):
        # Idle dollars are in the core: sleeve with distributions, no cash accrual.
        curve = core_satellite(with_distributions, ex, tr_closes(loaded, core, income)[i0:i1 + 1])
        block[f"core_satellite_{core}_tr"] = series_metrics(curve, bil_tr, win)
    return block


def benchmark_block(loaded: LoadedBars, i0: int, i1: int,
                    income: Income | None = None) -> dict[str, Any]:
    """Price-only benchmarks labelled ``*_price_only`` (always, computed as before
    W-01a); total-return benchmarks under the plain names when ``income`` is given."""
    win = loaded.sessions[i0:i1 + 1]

    def block(px: Mapping[str, Sequence[float]], suffix: str) -> dict[str, Any]:
        bil = px["BIL"]
        levels: dict[str, Sequence[float]] = {"SPY": px["SPY"], "QQQ": px["QQQ"], "BIL": bil}
        if "IEF" in px:
            levels["60/40 SPY-IEF"] = rebalanced_mix(px, {"SPY": 0.6, "IEF": 0.4}, win)
        if "AGG" in px:
            levels["60/40 SPY-AGG"] = rebalanced_mix(px, {"SPY": 0.6, "AGG": 0.4}, win)
        return {f"{k}{suffix}": series_metrics(v, bil, win) for k, v in levels.items()}

    present = [s for s in BENCHMARKS if s in loaded.bars]
    result = block({s: closes(loaded, s)[i0:i1 + 1] for s in present}, "_price_only")
    if income is not None:
        result.update(block({s: tr_closes(loaded, s, income)[i0:i1 + 1] for s in present}, ""))
    return result


def run_universe(
    loaded: LoadedBars, variant_labels: Sequence[str], income: Income | None = None,
) -> dict[str, Any]:
    sessions = loaded.sessions
    i0 = bt.STRATEGY_LOOKBACK_SESSIONS - 1
    i1 = len(sessions) - COMMON_CAP_MAX - 4
    new0 = next(i for i, d in enumerate(sessions) if d >= NEW_WINDOW_START)
    result: dict[str, Any] = {
        "meta": {
            "symbols": sorted(loaded.buckets), "dropped": list(loaded.dropped),
            "excluded": sorted(EXCLUDED), "history": [str(sessions[0]), str(sessions[-1])],
            "window": [str(sessions[i0]), str(sessions[i1])],
            "new_window": [str(sessions[new0]), str(sessions[-1])],
            "evaluator_version": bt.EVALUATOR_VERSION,
        },
        "benchmarks": benchmark_block(loaded, i0, i1, income),
        "new_window_benchmarks": benchmark_block(loaded, new0 - 1, len(sessions) - 1, income),
        "strategies": {}, "new_window": {},
    }
    # Three named curves (W-01b): the scorecard's observed Paper equity is not part
    # of a replay; "strategy" is the legacy price-only replay (cash 0 %, the +5.39 %
    # reproduction gate); "strategy_corrected" is the corrected wealth path.
    result["meta"]["curves"] = {
        "observed_paper_equity": "scorecard 'Paper' (observed; not produced here)",
        "legacy_price_only_replay": "strategy",
        "corrected": "strategy_corrected" if income is not None
        else "UNAVAILABLE (run without --dividends)",
    }
    result["meta"]["benchmark_levels"] = (
        "total return (plain names) + price-only (*_price_only)" if income is not None
        else "price-only only (*_price_only); total return needs --dividends")
    if income is not None:
        result["meta"]["cash_accrual"] = income.cash_accrual
        result["meta"]["dividend_source"] = income.source
    for label in variant_labels:
        variant = VARIANTS[label]
        started = time.time()
        trades = run_variant(loaded, variant)
        block = evaluate_window(loaded, trades, i0, i1, income)
        result["strategies"][label] = block
        s, t = block["strategy"], block["trade_stats"]
        log(f"{label:32s} tot {s['total_return']:+.2%} dd {s['max_drawdown']:.1%} "
            f"n {t.get('trades', 0)} avgR {t.get('avg_r', 0):+.3f} "
            f"pf {t.get('profit_factor', 0):.2f} expo {block['avg_exposure_fraction']:.0%} "
            f"em {block['exposure_matched_SPY_BIL']['total_return']:+.1%} "
            f"csQQQ {block['core_satellite_QQQ']['total_return']:+.1%} "
            f"({time.time() - started:.0f}s)")
        if income is not None:
            c = block["strategy_corrected"]
            log(f"{label:32s} corrected tot {c['total_return']:+.2%} "
                f"(cash accrual {income.cash_accrual}, distributions "
                f"{block['strategy_corrected_definition']['distributions_usd']:.0f} USD)")
        # New window: signals from 2026-05-14 with a full forward horizon; the curve
        # runs to the last session (open trades are truncated by the horizon rule).
        new_trades = run_variant(loaded, variant, signal_range=(new0, len(sessions)))
        result["new_window"][label] = evaluate_window(
            loaded, new_trades, new0 - 1, len(sessions) - 1, income)
    return result


# ---------------------------------------------------------------------------
# Income inputs: dividend cache, DTB3, validation (W-01a / W-01b)

# docs/21 common window, used for the BIL vs compounded DTB3 sanity check (+-1 pp).
BIL_CHECK_WINDOW = (date(2022, 7, 29), date(2026, 5, 13))
BIL_CHECK_TOLERANCE_PP = 1.0


def fetch_dividend_cache(div_dir: Path, symbols: Sequence[str], source_name: str,
                         start: date, end: date) -> list[str]:
    """One JSON per symbol (records + splits), capped at 2026-09-25 in the loader.
    A failed symbol writes nothing and is returned; ``run`` then refuses to start."""
    from swing_trading_assistant.ingestion import dividends as dv

    client = None
    if source_name == dv.MASSIVE:
        from swing_trading_assistant.providers.massive import MassiveClient

        key = os.environ.get("MASSIVE_API_KEY")
        if not key:
            raise SystemExit("MASSIVE_API_KEY is required for --dividend-source massive")
        client = MassiveClient(key)
    source = dv.source_for(source_name, massive_client=client)
    div_dir.mkdir(parents=True, exist_ok=True)
    failed: list[str] = []
    try:
        for symbol in symbols:
            path = div_dir / f"{symbol}.json"
            if path.exists():
                continue
            try:
                fetch = dv.fetch_dividends(source, symbol, start, end, dv.FetchPurpose.BACKFILL)
            except (dv.DividendSourceError, dv.DividendCapError, ValueError) as error:
                log("DIVIDENDS FAILED", symbol, f"{type(error).__name__}: {error}")
                failed.append(symbol)
                continue
            path.write_text(json.dumps({
                "symbol": symbol, "source": fetch.source, "start": str(fetch.start),
                "end": str(fetch.end), "fetched_at": fetch.fetched_at.isoformat(),
                "raw_payload_sha256": fetch.raw_payload_sha256,
                "records": [{"ex_date": str(r.ex_date), "cash_amount": str(r.cash_amount),
                             "split_adjusted_cash_amount": str(r.split_adjusted_cash_amount),
                             "amount_basis": r.amount_basis, "components": r.components}
                            for r in fetch.records],
                "splits": [{"execution_date": str(s.execution_date),
                            "split_from": str(s.split_from), "split_to": str(s.split_to)}
                           for s in fetch.splits],
            }, indent=1))
            log("dividends", symbol, len(fetch.records), "splits", len(fetch.splits))
    finally:
        if client is not None:
            client.close()
    return failed


def load_dividend_cache(div_dir: Path, symbols: Sequence[str],
                        source_name: str) -> dict[str, dict[date, float]]:
    """Stop (never assume zero) when a symbol's file is missing, from another source,
    or reaches past the cap."""
    missing = [s for s in symbols if not (div_dir / f"{s}.json").exists()]
    if missing:
        raise SystemExit(f"no dividend record for {missing}; run fetch-dividends first")
    result: dict[str, dict[date, float]] = {}
    for symbol in symbols:
        payload = json.loads((div_dir / f"{symbol}.json").read_text())
        if payload["source"] != source_name:
            raise SystemExit(f"{symbol}: dividends from {payload['source']}, not {source_name}")
        amounts = {date.fromisoformat(r["ex_date"]): float(r["split_adjusted_cash_amount"])
                   for r in payload["records"]}
        late = [d for d in amounts if d > DEFAULT_END]
        if late or date.fromisoformat(payload["end"]) > DEFAULT_END:
            raise SystemExit(f"{symbol}: dividend data past the {DEFAULT_END} cap")
        result[symbol] = amounts
    return result


def load_dtb3_capped(path: Path) -> dict[date, float]:
    return {d: r for d, r in load_dtb3(path).items() if d <= DEFAULT_END}


def build_income(loaded: LoadedBars, div_dir: Path, source_name: str,
                 cash_accrual: str, dtb3: Path | None) -> Income:
    symbols = sorted({*loaded.bars})
    dividends = load_dividend_cache(div_dir, symbols, source_name)
    factors = None
    if cash_accrual == CASH_ACCRUAL_DTB3:
        if dtb3 is None:
            raise SystemExit("--cash-accrual dtb3 needs --dtb3 <FRED DTB3 csv>")
        try:
            factors = checked_cash_growth_factors(loaded.sessions, load_dtb3_capped(dtb3))
        except TotalReturnError as error:
            raise SystemExit(f"DTB3: {error}") from None
    return Income(dividends, factors, source_name)


def bil_vs_dtb3(sessions: Sequence[date], bil_tr: Sequence[float],
                rates: Mapping[date, float]) -> dict[str, Any]:
    """BIL total return over the docs/21 common window vs compounded DTB3 (+-1 pp)."""
    start, end = BIL_CHECK_WINDOW
    idx = [i for i, d in enumerate(sessions) if start <= d <= end]
    if not idx or sessions[idx[0]] != start or sessions[idx[-1]] != end:
        return {"passed": False, "error": f"sessions do not cover {start}..{end}"}
    window = [sessions[i] for i in idx]
    factors = checked_cash_growth_factors(window, rates)
    bil_return = bil_tr[idx[-1]] / bil_tr[idx[0]] - 1
    dtb3_return = compounded(factors) - 1
    gap_pp = (bil_return - dtb3_return) * 100
    return {"window": [str(start), str(end)], "bil_total_return": bil_return,
            "dtb3_compounded": dtb3_return, "difference_pp": gap_pp,
            "tolerance_pp": BIL_CHECK_TOLERANCE_PP,
            "passed": abs(gap_pp) <= BIL_CHECK_TOLERANCE_PP}


def validate_tr(bars_dir: Path, div_dir: Path, source_name: str, dtb3: Path | None,
                yahoo_cache: Path | None) -> dict[str, Any]:
    """Completion test on the research cache: TR (Massive bars + cached dividends) vs
    Yahoo adjclose <= 0.1 % at every date, per benchmark; BIL vs DTB3 +-1 pp."""
    from swing_trading_assistant.ingestion import dividends as dv

    client = dv.YahooChartClient()
    report: dict[str, Any] = {"source": source_name, "cap": str(DEFAULT_END), "symbols": {}}
    dividends = load_dividend_cache(div_dir, BENCHMARKS, source_name)
    passed = True
    bil_levels: tuple[list[date], list[float]] | None = None
    for symbol in BENCHMARKS:
        rows = json.loads((bars_dir / f"{symbol}.json").read_text())
        closes_by_day = {row_session(r): float(r["c"]) for r in rows}
        closes_by_day = {d: c for d, c in closes_by_day.items() if d <= DEFAULT_END}
        first = min(closes_by_day)
        cached = yahoo_cache / f"{symbol}.json" if yahoo_cache else None
        if cached is not None and cached.exists():
            raw = json.loads(cached.read_text())
        else:
            raw = client.chart_payload(symbol, first, DEFAULT_END)
            if cached is not None:
                cached.parent.mkdir(parents=True, exist_ok=True)
                cached.write_text(json.dumps(raw))
        chart = dv.chart_within(dv.parse_yahoo_chart(raw), first, DEFAULT_END)
        outcome = dv.validate_total_return(symbol, source_name, closes_by_day,
                                           dividends[symbol], chart)
        report["symbols"][symbol] = outcome.as_data()
        report["symbols"][symbol]["yahoo_payload_sha256"] = dv.payload_sha256(raw)
        passed = passed and outcome.passed
        if symbol == "BIL":
            days = sorted(closes_by_day)
            levels = total_return_closes(days, [closes_by_day[d] for d in days],
                                         dividends["BIL"])
            bil_levels = (days, [float(v) for v in levels if v is not None])
    if dtb3 is not None and bil_levels is not None:
        try:
            report["bil_vs_dtb3"] = bil_vs_dtb3(*bil_levels, load_dtb3_capped(dtb3))
        except TotalReturnError as error:
            report["bil_vs_dtb3"] = {"passed": False, "error": str(error)}
        passed = passed and bool(report["bil_vs_dtb3"]["passed"])
    else:
        report["bil_vs_dtb3"] = "not run (no --dtb3)"
    report["passed"] = passed
    return report


def _json_default(value: object) -> object:
    if isinstance(value, (date, Decimal)):
        return str(value)
    raise TypeError(type(value).__name__)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    fetch = sub.add_parser("fetch")
    fetch.add_argument("--bars", type=Path, required=True)
    fetch.add_argument("--start", type=date.fromisoformat, default=DEFAULT_START)
    fetch.add_argument("--end", type=date.fromisoformat, default=DEFAULT_END)
    run = sub.add_parser("run")
    run.add_argument("--bars", type=Path, required=True)
    run.add_argument("--universe", choices=UNIVERSES, required=True)
    run.add_argument("--variants", nargs="*", default=list(VARIANTS))
    run.add_argument("--output", type=Path)
    # W-01a/W-01b: without --dividends the run is exactly the legacy one (plus the
    # *_price_only labels); with it, total-return benchmarks and the corrected curve.
    run.add_argument("--dividends", type=Path, help="fetch-dividends cache directory")
    run.add_argument("--dividend-source", choices=("massive", "yahoo"))
    run.add_argument("--cash-accrual", choices=CASH_ACCRUALS, default=CASH_ACCRUAL_OFF,
                     help="research flag: DTB3 accrual on idle sleeve cash (default off; "
                          "N-03/N-04 eligibility paths require dtb3)")
    run.add_argument("--dtb3", type=Path, help="FRED DTB3 csv (fredgraph.csv?id=DTB3)")
    fetch_div = sub.add_parser("fetch-dividends")
    fetch_div.add_argument("--dividends", type=Path, required=True)
    fetch_div.add_argument("--dividend-source", choices=("massive", "yahoo"), required=True)
    fetch_div.add_argument("--start", type=date.fromisoformat, default=DEFAULT_START)
    fetch_div.add_argument("--end", type=date.fromisoformat, default=DEFAULT_END)
    validate = sub.add_parser("validate-tr")
    validate.add_argument("--bars", type=Path, required=True)
    validate.add_argument("--dividends", type=Path, required=True)
    validate.add_argument("--dividend-source", choices=("massive", "yahoo"), required=True)
    validate.add_argument("--dtb3", type=Path)
    validate.add_argument("--yahoo-cache", type=Path)
    validate.add_argument("--output", type=Path)
    a2_fetch = sub.add_parser("a2-fetch")
    a2_fetch.add_argument("--bars", type=Path, required=True)
    a2_fetch.add_argument("--cache", type=Path, required=True)
    a2 = sub.add_parser("a2")
    a2.add_argument("--bars", type=Path, required=True)
    a2.add_argument("--cache", type=Path, required=True)
    a2.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.command in ("a2-fetch", "a2"):
        from scripts import research_a2

        if args.command == "a2-fetch":
            research_a2.fetch_pit(args.bars, args.cache)
            return 0
        text = json.dumps(research_a2.run_a2(args.bars, args.cache), indent=1,
                          default=_json_default)
        if args.output:
            args.output.write_text(text)
        else:
            sys.stdout.write(text)
        return 0
    if args.command == "fetch":
        failed = fetch_bars(args.bars, args.start, args.end, all_symbols())
        if failed:
            log("failed symbols:", failed)
        return 0
    if args.command == "fetch-dividends":
        failed = fetch_dividend_cache(args.dividends, all_symbols(), args.dividend_source,
                                      args.start, args.end)
        if failed:
            log("FAILED (nothing written for these):", failed)
            return 1
        return 0
    if args.command == "validate-tr":
        report = validate_tr(args.bars, args.dividends, args.dividend_source, args.dtb3,
                             args.yahoo_cache)
        text = json.dumps(report, indent=1, default=_json_default)
        if args.output:
            args.output.write_text(text)
        sys.stdout.write(text + "\n")
        return 0 if report["passed"] else 1
    loaded = load_universe(args.bars, args.universe)
    log(args.universe, "symbols", len(loaded.buckets), "dropped", loaded.dropped)
    unknown = [v for v in args.variants if v not in VARIANTS]
    if unknown:
        parser.error(f"unknown variants {unknown}; known: {list(VARIANTS)}")
    income = None
    if args.dividends is not None:
        if args.dividend_source is None:
            parser.error("--dividends needs --dividend-source")
        income = build_income(loaded, args.dividends, args.dividend_source,
                              args.cash_accrual, args.dtb3)
    elif args.cash_accrual != CASH_ACCRUAL_OFF:
        parser.error("--cash-accrual dtb3 applies to the corrected curve: add --dividends")
    result = run_universe(loaded, args.variants, income)
    text = json.dumps(result, indent=1, default=_json_default)
    if args.output:
        args.output.write_text(text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
