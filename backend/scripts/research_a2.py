"""T9 Phase A2 designs (docs/20), research only.

Pure simulators for the pre-registered designs plus the point-in-time universe
fetch for A2-3. Invoked through ``scripts.research_replay`` (``a2-fetch`` and
``a2``). No bar after ``HOLDOUT_CUTOFF`` is requested or read: that data is the
untouched forward holdout (docs/20 section 4).
"""

from __future__ import annotations

import json
import math
import os
import statistics
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

HOLDOUT_CUTOFF = date(2026, 9, 25)
BASE_DATE = date(2022, 9, 30)
HALF_DATE = date(2024, 9, 30)
SIDE_COST = 0.001
CORE_CHURN_COST = 0.0002

# docs/20 section 3 parameters (fixed; sensitivity rows are report-only)
VM_TARGET_VOL = 0.20
VM_BAND = 0.10
TF_BREAKOUT = 55
TF_CHANNEL = 20
TF_ATR = 20
TF_INITIAL_ATR = 3.0
TF_TRAIL_ATR = 4.0
TF_RISK = 0.01
TF_NOTIONAL_CAP = 0.20
TF_MAX_POSITIONS = 10
XSM_UNIVERSE = 500
XSM_TOP = 20
XSM_MIN_PRICE = 5.0
XSM_DV_SESSIONS = 5


def log(*parts: object) -> None:
    import sys

    print(time.strftime("%H:%M:%S"), *parts, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Indicators


def sma(values: Sequence[float], i: int, n: int) -> float:
    return sum(values[i - n + 1:i + 1]) / n


def realized_vol(closes: Sequence[float], i: int, n: int = 20) -> float:
    rets = [math.log(closes[j] / closes[j - 1]) for j in range(i - n + 1, i + 1)]
    return statistics.stdev(rets) * math.sqrt(252)


def wilder_atr(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float],
               i: int, n: int) -> float:
    """Wilder ATR at i, seeded with the simple mean of the first n true ranges."""
    start = max(1, i - 3 * n)
    trs = [max(highs[j] - lows[j], abs(highs[j] - closes[j - 1]), abs(lows[j] - closes[j - 1]))
           for j in range(start, i + 1)]
    atr = sum(trs[:n]) / n
    for tr in trs[n:]:
        atr = (atr * (n - 1) + tr) / n
    return atr


# ---------------------------------------------------------------------------
# A2-1 volatility-managed core


def vol_managed(
    qqq: Sequence[float], bil: Sequence[float], base: int, end: int, *,
    target: float = VM_TARGET_VOL, trend: bool = True, band: float = VM_BAND,
    cost: float = SIDE_COST,
) -> tuple[list[float], list[float]]:
    """Value path (1.0 at ``base``) and QQQ weight path; signal t trades at close t+1."""
    def target_weight(t: int) -> float:
        if trend and qqq[t] < sma(qqq, t, 200):
            return 0.0
        vol = realized_vol(qqq, t)
        return 1.0 if vol <= 0 else min(1.0, target / vol)

    value, units_q, units_b = 1.0, 0.0, 1.0 / bil[base]
    path, weights = [1.0], [0.0]
    for i in range(base + 1, end + 1):
        value = units_q * qqq[i] + units_b * bil[i]
        current = units_q * qqq[i] / value
        wanted = target_weight(i - 1)
        if abs(wanted - current) >= band:
            value -= abs(wanted - current) * value * cost
            units_q = wanted * value / qqq[i]
            units_b = (1 - wanted) * value / bil[i]
            current = wanted
        path.append(value)
        weights.append(current)
    return path, weights


# ---------------------------------------------------------------------------
# A2-2 long-horizon trend following


@dataclass
class _Position:
    symbol: str
    shares: int
    entry: float
    atr: float
    stop: float
    highest: float


@dataclass(frozen=True)
class Ohlc:
    open: Sequence[float]
    high: Sequence[float]
    low: Sequence[float]
    close: Sequence[float]


def trend_following(
    data: Mapping[str, Ohlc], bil: Sequence[float], base: int, end: int, *,
    breakout: int = TF_BREAKOUT, channel: int = TF_CHANNEL, cash_earns_bil: bool = True,
    capital: float = 100_000.0, cost: float = SIDE_COST,
) -> dict[str, Any]:
    """Daily ETF trend sleeve. Returns equity, gross exposure and closed trades."""
    cash = capital
    held: dict[str, _Position] = {}
    pending_entries: list[str] = []
    pending_exits: set[str] = set()
    equity_path, exposure_path, trades = [capital], [0.0], []

    def mark(i: int) -> float:
        return cash + sum(p.shares * data[p.symbol].close[i] for p in held.values())

    def close_position(p: _Position, price: float, i: int, reason: str) -> None:
        nonlocal cash
        proceeds = p.shares * price * (1 - cost)
        cash += proceeds
        trades.append({"symbol": p.symbol, "exit_index": i, "reason": reason,
                       "r": (price * (1 - cost) - p.entry) / (TF_INITIAL_ATR * p.atr)})
        del held[p.symbol]

    # Signals evaluated at the base close can trade at base + 1.
    def signals(i: int) -> list[str]:
        out = []
        for s, d in data.items():
            c = d.close
            if s in held or i < max(breakout, 200, 126):
                continue
            if c[i] > max(c[i - breakout:i]) and c[i] > sma(c, i, 200):
                out.append(s)
        return sorted(out, key=lambda s: -(data[s].close[i] / data[s].close[i - 126]))

    pending_entries = signals(base)
    for i in range(base + 1, end + 1):
        if cash_earns_bil:
            cash *= bil[i] / bil[i - 1]
        equity_prev = mark(i - 1)
        # 1. channel exits at the open
        for s in sorted(pending_exits):
            if s in held:
                close_position(held[s], data[s].open[i], i, "CHANNEL_EXIT")
        pending_exits = set()
        # 2. entries at the open, sized on the prior close equity
        for s in pending_entries:
            if len(held) >= TF_MAX_POSITIONS:
                break
            d = data[s]
            atr = wilder_atr(d.high, d.low, d.close, i - 1, TF_ATR)
            price = d.open[i] * (1 + cost)
            shares = int(min(TF_RISK * equity_prev / (TF_INITIAL_ATR * atr),
                             TF_NOTIONAL_CAP * equity_prev / price))
            gross = sum(p.shares * data[p.symbol].open[i] for p in held.values())
            shares = min(shares, int(max(0.0, min(cash, equity_prev - gross)) / price))
            if shares < 1:
                continue
            cash -= shares * price
            held[s] = _Position(s, shares, price, atr, price - TF_INITIAL_ATR * atr, price)
        # 3. GTC stops intraday
        for p in list(held.values()):
            d = data[p.symbol]
            if d.low[i] <= p.stop:
                close_position(p, min(d.open[i], p.stop), i, "STOP")
        # 4. close: trail, channel check, new signals
        for p in held.values():
            c = data[p.symbol].close
            p.highest = max(p.highest, c[i])
            p.stop = max(p.stop, p.highest - TF_TRAIL_ATR * p.atr)
            if c[i] < min(c[i - channel:i]):
                pending_exits.add(p.symbol)
        pending_entries = [s for s in signals(i) if s not in pending_exits]
        equity_path.append(mark(i))
        exposure_path.append(sum(p.shares * data[p.symbol].close[i] for p in held.values()))
    for p in list(held.values()):  # open trades at the end: mark only, recorded as OPEN
        c = data[p.symbol].close[end]
        trades.append({"symbol": p.symbol, "exit_index": end, "reason": "OPEN",
                       "r": (c - p.entry) / (TF_INITIAL_ATR * p.atr)})
    return {"equity": equity_path, "exposure": exposure_path, "trades": trades}


# ---------------------------------------------------------------------------
# A2-3 point-in-time cross-sectional momentum


def rank_momentum(
    universe: Sequence[str], dv: Mapping[str, float], price_s: Mapping[str, float],
    anchor_21: Mapping[str, float], anchor_252: Mapping[str, float], *,
    size: int = XSM_UNIVERSE, top: int = XSM_TOP, min_price: float = XSM_MIN_PRICE,
) -> list[str]:
    eligible = [t for t in universe
                if t in dv and price_s.get(t, 0.0) >= min_price
                and anchor_21.get(t, 0.0) > 0 and anchor_252.get(t, 0.0) > 0]
    liquid = sorted(eligible, key=lambda t: (-dv[t], t))[:size]
    return sorted(liquid, key=lambda t: (-(anchor_21[t] / anchor_252[t]), t))[:top]


def momentum_portfolio(
    sessions: Sequence[date], rebalance_indexes: Sequence[int],
    picks: Mapping[int, Sequence[str]], prices: Mapping[str, Mapping[date, float]],
    bil: Sequence[float], base: int, end: int, *, cost: float = SIDE_COST,
) -> tuple[list[float], list[float]]:
    """Equal-weight monthly holdings bought at the rebalance close; delisted -> BIL."""
    value = 1.0
    units: dict[str, float] = {}
    cash_units = value / bil[base]
    last_price: dict[str, float] = {}
    path, exposure = [1.0], [0.0]
    rebal = set(rebalance_indexes)

    def px(t: str, i: int) -> float | None:
        return prices.get(t, {}).get(sessions[i])

    for i in range(base + 1, end + 1):
        for t in list(units):
            p = px(t, i)
            if p is not None:
                last_price[t] = p
            elif max(prices.get(t, {sessions[0]: 0.0})) < sessions[i]:
                # bars ended: sold at the last close into BIL
                cash_units += units.pop(t) * last_price[t] * (1 - cost) / bil[i]
        value = sum(u * last_price[t] for t, u in units.items()) + cash_units * bil[i]
        if i in rebal:
            target = [t for t in picks.get(i, ()) if px(t, i) is not None]
            current = {t: u * last_price[t] for t, u in units.items()}
            weight = value / len(target) if target else 0.0
            wanted = {t: weight for t in target}
            # every stock leg traded (buys and sells) pays the side cost
            turnover = sum(abs(wanted.get(t, 0.0) - current.get(t, 0.0))
                           for t in set(wanted) | set(current))
            value -= turnover * cost
            weight = value / len(target) if target else 0.0
            units = {}
            for t in target:
                price = px(t, i)
                assert price is not None
                units[t] = weight / price
                last_price[t] = price
            cash_units = (value - weight * len(target)) / bil[i]
        path.append(value)
        exposure.append(sum(u * last_price[t] for t, u in units.items()) / value)
    return path, exposure


# ---------------------------------------------------------------------------
# Point-in-time data fetch (Massive, existing subscription, dates <= cutoff)


def _client() -> Any:
    import httpx

    key = os.environ.get("MASSIVE_API_KEY")
    if not key:
        raise SystemExit("MASSIVE_API_KEY is required")
    return httpx.Client(base_url="https://api.massive.com",
                        headers={"Authorization": f"Bearer {key}"}, timeout=120)


def _get_json(client: Any, url: str, params: Mapping[str, Any] | None = None) -> Any:
    for attempt in range(6):
        response = client.get(url, params=params)
        if response.status_code == 200:
            return response.json()
        if response.status_code in (429, 500, 502, 503, 504):
            time.sleep(min(60, 2 ** attempt))
            continue
        raise RuntimeError(f"HTTP {response.status_code} for {url}")
    raise RuntimeError(f"retries exhausted for {url}")


def fetch_grouped(client: Any, cache: Path, day: date, adjusted: bool) -> dict[str, list[float]]:
    if day > HOLDOUT_CUTOFF:
        raise ValueError("holdout data may not be read")
    path = cache / f"grouped-{day}-{'adj' if adjusted else 'raw'}.json"
    if path.exists():
        return dict(json.loads(path.read_text()))
    payload = _get_json(client, f"/v2/aggs/grouped/locale/us/market/stocks/{day}",
                        {"adjusted": str(adjusted).lower()})
    rows = {r["T"]: [r["c"], r["v"]] for r in payload.get("results", [])
            if "c" in r and "v" in r}
    path.write_text(json.dumps(rows))
    return rows


def fetch_reference(client: Any, cache: Path, day: date) -> list[str]:
    if day > HOLDOUT_CUTOFF:
        raise ValueError("holdout data may not be read")
    path = cache / f"reference-cs-{day}.json"
    if path.exists():
        return list(json.loads(path.read_text()))
    tickers: list[str] = []
    payload = _get_json(client, "/v3/reference/tickers",
                        {"type": "CS", "market": "stocks", "date": day.isoformat(),
                         "limit": 1000})
    while True:
        tickers.extend(r["ticker"] for r in payload.get("results", []))
        next_url = payload.get("next_url")
        if not next_url:
            break
        payload = _get_json(client, next_url)
    path.write_text(json.dumps(sorted(set(tickers))))
    return tickers


def fetch_daily(client: Any, cache: Path, ticker: str, start: date) -> list[dict[str, Any]]:
    path = cache / "daily" / f"{ticker}.json"
    if path.exists():
        return list(json.loads(path.read_text()))
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _get_json(client, f"/v2/aggs/ticker/{ticker}/range/1/day/{start}/{HOLDOUT_CUTOFF}",
                        {"adjusted": "true", "sort": "asc", "limit": 50000})
    rows = payload.get("results", []) or []
    path.write_text(json.dumps(rows))
    return rows


# ---------------------------------------------------------------------------
# Orchestration


def _sessions(bars_dir: Path) -> list[date]:
    from scripts.research_replay import row_session

    rows = json.loads((bars_dir / "SPY.json").read_text())
    return [d for d in (row_session(r) for r in rows) if d <= HOLDOUT_CUTOFF]


def rebalance_indexes(sessions: Sequence[date], base: int, end: int) -> list[int]:
    return [i for i in range(base + 1, end + 1) if sessions[i].month != sessions[i - 1].month]


def fetch_pit(bars_dir: Path, cache: Path) -> dict[str, Any]:
    """Reference lists, grouped bars and per-ticker bars needed by A2-3 (top 50 kept)."""
    cache.mkdir(parents=True, exist_ok=True)
    sessions = _sessions(bars_dir)
    base, end = sessions.index(BASE_DATE), len(sessions) - 1
    client = _client()
    picks: dict[str, list[str]] = {}
    diagnostics: dict[str, Any] = {}
    try:
        for r in rebalance_indexes(sessions, base, end):
            s = r - 1
            universe = fetch_reference(client, cache, sessions[s])
            raw = [fetch_grouped(client, cache, sessions[s - k], False)
                   for k in range(XSM_DV_SESSIONS)]
            a21 = fetch_grouped(client, cache, sessions[s - 21], True)
            a252 = fetch_grouped(client, cache, sessions[s - 252], True)
            dv = {t: statistics.median(day[t][0] * day[t][1] for day in raw if t in day)
                  for t in universe if t in raw[0]}
            price = {t: raw[0][t][0] for t in dv}
            top_liquid = sorted((t for t in dv if price[t] >= XSM_MIN_PRICE),
                                key=lambda t: (-dv[t], t))[:XSM_UNIVERSE]
            missing = [t for t in top_liquid if t not in a21 or t not in a252]
            ranked = rank_momentum(universe, dv, price,
                                   {t: v[0] for t, v in a21.items()},
                                   {t: v[0] for t, v in a252.items()}, top=50)
            picks[str(sessions[r])] = ranked
            diagnostics[str(sessions[r])] = {
                "reference_cs": len(universe), "with_bars": len(dv),
                "top500_missing_anchor": len(missing)}
            log("rebalance", sessions[r], "cs", len(universe), "top", ranked[:5],
                "missing-anchor", len(missing))
        union = sorted({t for v in picks.values() for t in v})
        for t in union:
            fetch_daily(client, cache, t, sessions[base - 5])
        log("daily bars", len(union))
    finally:
        client.close()
    out = {"picks_top50": picks, "diagnostics": diagnostics}
    (cache / "picks.json").write_text(json.dumps(out, indent=1))
    return out


def gate(design: Mapping[str, Any], bench: Mapping[str, Any]) -> dict[str, Any]:
    q, spy, blend, bil = (bench[k]["full"] for k in ("QQQ", "SPY", "60/40 SPY-IEF", "BIL"))
    d = design["full"]
    w1 = (d["total_return"] >= q["total_return"]
          and all(d["total_return"] > b["total_return"] for b in (spy, blend, bil)))
    w2 = (d["sharpe"] > q["sharpe"] and abs(d["max_drawdown"]) < abs(q["max_drawdown"])
          and d["total_return"] >= 0.90 * q["total_return"])
    robust = all(design[h]["sharpe"] >= bench["QQQ"][h]["sharpe"] - 0.30 for h in ("h1", "h2"))
    return {"W1": w1, "W2": w2, "robust": robust, "PASS": (w1 or w2) and robust}


def run_a2(bars_dir: Path, cache: Path) -> dict[str, Any]:
    from scripts.research_replay import ETF_UNIVERSE, core_satellite, row_session, series_metrics

    sessions = _sessions(bars_dir)
    base, end = sessions.index(BASE_DATE), len(sessions) - 1
    half = sessions.index(HALF_DATE)

    def load(symbol: str) -> Ohlc:
        rows = [r for r in json.loads((bars_dir / f"{symbol}.json").read_text())
                if row_session(r) <= HOLDOUT_CUTOFF]
        if [row_session(r) for r in rows] != sessions:
            raise ValueError(f"{symbol} not aligned")
        return Ohlc(*([float(r[k]) for r in rows] for k in ("o", "h", "l", "c")))

    close = {s: load(s).close for s in ("QQQ", "SPY", "IEF", "BIL")}
    bil = close["BIL"]

    def metrics(path: Sequence[float]) -> dict[str, Any]:
        p = list(path)
        def part(a: int, b: int) -> dict[str, Any]:
            seg = p[a - base:b - base + 1]
            return series_metrics(seg, bil[a:b + 1], sessions[a:b + 1])
        return {"full": part(base, end), "h1": part(base, half), "h2": part(half, end)}

    def level(values: Sequence[float]) -> list[float]:
        return [v / values[base] for v in values[base:end + 1]]

    bench = {"QQQ": metrics(level(close["QQQ"])), "SPY": metrics(level(close["SPY"])),
             "BIL": metrics(level(bil))}
    blend = [1.0]
    u_s, u_i = 0.6 / close["SPY"][base], 0.4 / close["IEF"][base]
    for i in range(base + 1, end + 1):
        v = u_s * close["SPY"][i] + u_i * close["IEF"][i]
        if sessions[i].month != sessions[i - 1].month:
            u_s, u_i = 0.6 * v / close["SPY"][i], 0.4 * v / close["IEF"][i]
        blend.append(v)
    bench["60/40 SPY-IEF"] = metrics(blend)
    designs: dict[str, Any] = {}
    report_only: dict[str, Any] = {}

    # A2-1
    path, weights = vol_managed(close["QQQ"], bil, base, end)
    designs["A2-1 vol-managed QQQ"] = metrics(path) | {
        "avg_weight": sum(weights) / len(weights)}
    for label, kw in (("target 0.15", {"target": 0.15}), ("target 0.25", {"target": 0.25}),
                      ("no trend filter", {"trend": False})):
        report_only[f"A2-1 {label}"] = metrics(vol_managed(close["QQQ"], bil, base, end,
                                                           **kw)[0])

    # A2-2
    etfs = {s: load(s) for s in ETF_UNIVERSE if s != "BIL"}
    qqq_px = close["QQQ"]

    def tf_blocks(prefix: str, **kw: Any) -> dict[str, Any]:
        standalone = trend_following(etfs, bil, base, end, **kw)
        zero_cash = trend_following(etfs, bil, base, end, cash_earns_bil=False, **kw)
        cs = core_satellite(zero_cash["equity"], zero_cash["exposure"], qqq_px[base:end + 1],
                            CORE_CHURN_COST)
        rs = [t["r"] for t in standalone["trades"] if t["reason"] != "OPEN"]
        wins = [r for r in rs if r > 0]
        stats = {"closed_trades": len(rs), "avg_r": sum(rs) / len(rs) if rs else None,
                 "win_rate": len(wins) / len(rs) if rs else None,
                 "profit_factor": (sum(wins) / -sum(r for r in rs if r <= 0))
                 if any(r <= 0 for r in rs) else None,
                 "avg_exposure": sum(e / q for e, q in zip(standalone["exposure"],
                                                           standalone["equity"], strict=True))
                 / len(standalone["equity"])}
        return {f"{prefix}s standalone": metrics(level_eq(standalone["equity"])) | stats,
                f"{prefix}c QQQ core": metrics(level_eq(cs))}

    def level_eq(values: Sequence[float]) -> list[float]:
        return [v / values[0] for v in values]

    designs.update(tf_blocks("A2-2"))
    report_only.update({f"{k} (20/10)": v for k, v in
                        tf_blocks("A2-2", breakout=20, channel=10).items()})

    # A2-3
    pit = json.loads((cache / "picks.json").read_text())
    prices: dict[str, dict[date, float]] = {}
    for path_ in (cache / "daily").glob("*.json"):
        prices[path_.stem] = {row_session(r): float(r["c"])
                              for r in json.loads(path_.read_text())
                              if row_session(r) <= HOLDOUT_CUTOFF}
    rebal = rebalance_indexes(sessions, base, end)
    spy = close["SPY"]
    risk_off = {r for r in rebal if spy[r - 1] < sma(spy, r - 1, 200)}
    for top, target in ((XSM_TOP, designs), (10, report_only), (50, report_only)):
        picks = {r: ([] if r in risk_off else pit["picks_top50"][str(sessions[r])][:top])
                 for r in rebal}
        path, exposure = momentum_portfolio(sessions, rebal, picks, prices, bil, base, end)
        label = "A2-3 PIT momentum top20" if top == XSM_TOP else f"A2-3 top{top}"
        target[label] = metrics(path) | {"avg_exposure": sum(exposure) / len(exposure),
                                         "risk_off_months": len(risk_off)}
    return {
        "meta": {"window": [str(sessions[base]), str(sessions[end])],
                 "half": str(sessions[half]), "cutoff": str(HOLDOUT_CUTOFF),
                 "rebalances": len(rebal), "pit_diagnostics": pit["diagnostics"]},
        "benchmarks": bench,
        "designs": {k: v | {"gate": gate(v, bench)} for k, v in designs.items()},
        "report_only": report_only,
    }
