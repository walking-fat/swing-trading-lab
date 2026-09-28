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
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from swing_trading_assistant.strategy import backtest as bt
from swing_trading_assistant.strategy import exit_policy as ep
from swing_trading_assistant.strategy.champion_v1 import DailyBar, TrendPullbackParameters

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
    """One exit policy plus optional research-only constant overrides.

    Overrides reproduce Phase A monkeypatches (``holding_cap`` and
    ``chandelier_multiple`` apply to trailing-dead-money-v1 only).
    """

    label: str
    exit_policy: str
    holding_cap: int | None = None
    chandelier_multiple: str | None = None
    no_dead_money: bool = False
    parameters: Mapping[str, object] = field(default_factory=dict)


VARIANTS: dict[str, Variant] = {
    v.label: v for v in (
        Variant("fixed-10", ep.FIXED_EXIT_POLICY),
        Variant("cond-hold-15", ep.CONDITIONAL_EXIT_POLICY),
        Variant("v1 cap-60 4xATR (Phase A)", ep.TRAILING_DEAD_MONEY_POLICY,
                holding_cap=60, chandelier_multiple="4"),
    )
}
if hasattr(ep, "TRAILING_V2_POLICY"):
    VARIANTS["trailing-dead-money-v2"] = Variant(
        "trailing-dead-money-v2", ep.TRAILING_V2_POLICY)


@contextlib.contextmanager
def _overrides(variant: Variant) -> Iterator[None]:
    saved_cap = bt.max_holding_sessions
    saved_dead = bt.dead_money_exit_due
    saved_mult = ep.CHANDELIER_ATR_MULTIPLE
    try:
        if variant.holding_cap is not None:
            cap = variant.holding_cap

            def patched(policy: str) -> int:
                return cap if policy == ep.TRAILING_DEAD_MONEY_POLICY else saved_cap(policy)

            bt.max_holding_sessions = patched  # type: ignore[assignment]
        if variant.no_dead_money:
            bt.dead_money_exit_due = lambda *a, **k: False  # type: ignore[assignment]
        if variant.chandelier_multiple is not None:
            ep.CHANDELIER_ATR_MULTIPLE = Decimal(variant.chandelier_multiple)
        yield
    finally:
        bt.max_holding_sessions = saved_cap  # type: ignore[assignment]
        bt.dead_money_exit_due = saved_dead  # type: ignore[assignment]
        ep.CHANDELIER_ATR_MULTIPLE = saved_mult


def run_variant(
    loaded: LoadedBars, variant: Variant, *, signal_range: tuple[int, int] | None = None,
) -> tuple[bt.ReplayTrade, ...]:
    """Replay through the production evaluator; signals end where the horizon is full."""
    params = TrendPullbackParameters(exit_policy=variant.exit_policy, **variant.parameters)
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


def evaluate_window(
    loaded: LoadedBars, trades: Sequence[bt.ReplayTrade], i0: int, i1: int,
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
    return block


def benchmark_block(loaded: LoadedBars, i0: int, i1: int) -> dict[str, Any]:
    win = loaded.sessions[i0:i1 + 1]
    px = {s: closes(loaded, s)[i0:i1 + 1] for s in BENCHMARKS if s in loaded.bars}
    bil = px["BIL"]
    levels: dict[str, Sequence[float]] = {"SPY": px["SPY"], "QQQ": px["QQQ"], "BIL": bil}
    if "IEF" in px:
        levels["60/40 SPY-IEF"] = rebalanced_mix(px, {"SPY": 0.6, "IEF": 0.4}, win)
    if "AGG" in px:
        levels["60/40 SPY-AGG"] = rebalanced_mix(px, {"SPY": 0.6, "AGG": 0.4}, win)
    return {k: series_metrics(v, bil, win) for k, v in levels.items()}


def run_universe(
    loaded: LoadedBars, variant_labels: Sequence[str],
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
        "benchmarks": benchmark_block(loaded, i0, i1),
        "new_window_benchmarks": benchmark_block(loaded, new0 - 1, len(sessions) - 1),
        "strategies": {}, "new_window": {},
    }
    for label in variant_labels:
        variant = VARIANTS[label]
        started = time.time()
        trades = run_variant(loaded, variant)
        block = evaluate_window(loaded, trades, i0, i1)
        result["strategies"][label] = block
        s, t = block["strategy"], block["trade_stats"]
        log(f"{label:32s} tot {s['total_return']:+.2%} dd {s['max_drawdown']:.1%} "
            f"n {t.get('trades', 0)} avgR {t.get('avg_r', 0):+.3f} "
            f"pf {t.get('profit_factor', 0):.2f} expo {block['avg_exposure_fraction']:.0%} "
            f"em {block['exposure_matched_SPY_BIL']['total_return']:+.1%} "
            f"csQQQ {block['core_satellite_QQQ']['total_return']:+.1%} "
            f"({time.time() - started:.0f}s)")
        # New window: signals from 2026-05-14 with a full forward horizon; the curve
        # runs to the last session (open trades are truncated by the horizon rule).
        new_trades = run_variant(loaded, variant, signal_range=(new0, len(sessions)))
        result["new_window"][label] = evaluate_window(
            loaded, new_trades, new0 - 1, len(sessions) - 1)
    return result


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
    loaded = load_universe(args.bars, args.universe)
    log(args.universe, "symbols", len(loaded.buckets), "dropped", loaded.dropped)
    unknown = [v for v in args.variants if v not in VARIANTS]
    if unknown:
        parser.error(f"unknown variants {unknown}; known: {list(VARIANTS)}")
    result = run_universe(loaded, args.variants)
    text = json.dumps(result, indent=1, default=_json_default)
    if args.output:
        args.output.write_text(text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
