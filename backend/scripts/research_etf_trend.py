"""ETF trend satellite on a QQQ core (docs/26, agenda C2, work-breakdown W-46): design TS.

Research only, standard library only. One design, TS: the docs/20 A2-2 trend rules unchanged, on
the frozen nineteen-fund list, run as a satellite inside a self-financing portfolio with QQQ as
the core, funded by the W-06 algorithm, gated against QQQ buy-and-hold (BH-QQQ); BH-SPY is
diagnostic only. The frozen reading is docs/26 section 1.1. Reused by import and never edited:
the A2-2 reference ``research_a2`` (``wilder_atr``, ``sma``, parameters), the W-06 reference
``core_satellite`` (event and mark types, the funding invariant), the docs/23 metric and gate
code ``research_overlays``, the docs/22 loaders ``core_accumulation_backtest`` and
``total_return``, the W-10 tax code ``capital_eligibility`` and the C1 helpers in
``research_sector_rotation`` (event record, total-return guards, investor flows). Every bar,
dividend, split and DTB3 row after 2021-12-31 is dropped in the loader. Never touches the DB or a
broker. There are no tuning flags.

Two stages (item 11). Stage 1 (``run_sleeve``) is the instrumented A2-2 sleeve on its own
100,000 ledger: the reference loop of ``research_a2.trend_following`` with the per-fund warm-up of
item 5, satellite distributions of item 12, and the records item 14 needs (dated fill stream,
per-position daily marks, requested quantities, warm-up dates and, at every close, the
provisional next-open plan of item 13 built from close-t information only). Stage 2
(``reconstruct``) is the gated portfolio: the W-06 loop of ``core_satellite`` with the funding
need taken from that close-t reservation instead of the next session's actual fills, satellite
distributions credited as settled cash, a FIFO tax inventory and a daily reconciliation that
stops the run on failure.

Two modes (inside the repo test image, network off):

    # docs/26 section 4: data admission only; validates the twenty files against a manifest
    # of "<sha256>  <file name>" lines and writes the data record. It cannot reach the
    # strategy code.
    python -m scripts.research_etf_trend --admit --manifest /etfs/manifest.sha256 \\
        --data /data --sectors /sectors --etfs /etfs --out /out/admission.json

    # docs/26 section 4: the single run. Refuses to compute anything unless every pinned input
    # SHA-256, code blob and frozen admission figure below is set and matches.
    python -m scripts.research_etf_trend --data /data --sectors /sectors --etfs /etfs \\
        --out /out/etf_trend.json
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from scripts import research_a2 as a2

# ============================================================================ frozen constants

REGISTRATION = "docs/26 C2 ETF trend satellite on a QQQ core (TS), work-breakdown W-46"
QQQ, SPY = "QQQ", "SPY"
# Item 1: the frozen nineteen funds in the registered order (ties in the ranking resolve in it).
FUNDS: tuple[str, ...] = (
    "SPY", "QQQ", "DIA", "IWM", "EFA", "EEM", "XLB", "XLE", "XLF", "XLI", "XLK", "XLP", "XLU",
    "XLV", "XLY", "TLT", "IEF", "LQD", "IYR",
)

# Items 6 to 9: the A2-2 parameters, taken from the reference module (never restated).
BREAKOUT = a2.TF_BREAKOUT  # 55: close_t above the highest close of t-55 .. t-1
CHANNEL = a2.TF_CHANNEL  # 20: close_t below the lowest close of t-20 .. t-1
ATR_SESSIONS = a2.TF_ATR  # 20, Wilder, as ``wilder_atr`` is written
INITIAL_ATR = a2.TF_INITIAL_ATR  # 3.0
TRAIL_ATR = a2.TF_TRAIL_ATR  # 4.0
RISK = a2.TF_RISK  # 0.01 of equity per 3 x ATR20
NOTIONAL_CAP = a2.TF_NOTIONAL_CAP  # 0.20 of equity
MAX_POSITIONS = a2.TF_MAX_POSITIONS  # 10
SMA_SESSIONS = 200  # item 6: the 200-session average (``research_a2.trend_following`` L162)
RANK_SESSIONS = 126  # item 9: the 126-session price ratio (``research_a2.trend_following`` L164)
WARMUP_SESSIONS = 200  # item 5: own valid sessions strictly before the signal session
COST = a2.SIDE_COST  # 0.001 per side, stage 1 (float, as the reference)
INITIAL_EQUITY = 100_000.0  # item 4: both ledgers

BUY_RATE = Decimal(1) + Decimal("0.001")  # stage 2 and the reservation (W-06 ``buy_rate``)


# ======================================================================== stage 1 (items 3, 5-12)


@dataclass(frozen=True)
class FundBars:
    """One fund on the common session grid: split-adjusted, dividend-unadjusted open, high, low
    and close (item 3). Entries before ``first_index`` are not observations of the fund and are
    never read (item 5). ``dividends`` maps a grid index (the ex-date) to the cash amount per
    share, in the same units as the prices."""

    open: Sequence[float]
    high: Sequence[float]
    low: Sequence[float]
    close: Sequence[float]
    dividends: Mapping[int, float] = field(default_factory=dict)
    first_index: int = 0


@dataclass
class _Position:
    """As ``research_a2._Position``, with the identity and raw prices the stage-2 stream needs."""

    position_id: str
    symbol: str
    shares: int
    entry: float  # cost-inclusive entry price (stage 1 only; never passed to stage 2)
    atr: float
    stop: float
    highest: float
    raw_entry: float  # the raw open (stage 2 applies its own cost)
    entry_index: int
    initial_stop: float


@dataclass(frozen=True)
class Fill:
    """One stage-1 fill at its raw split-adjusted execution price (item 11)."""

    session: int
    position_id: str
    symbol: str
    side: str  # "BUY" or "SELL"
    quantity: int  # the requested (stage-1) quantity
    price: float  # raw: the open, or min(open, stop) for a stop
    reason: str  # ENTRY, CHANNEL_EXIT, STOP
    cost_inclusive_price: float  # stage-1 accounting only


@dataclass(frozen=True)
class ProvisionalOrder:
    symbol: str
    quantity: int
    close: float  # close_t, substituted for the unknown next open (item 13)
    atr: float


@dataclass(frozen=True)
class ProvisionalExit:
    symbol: str
    position_id: str
    quantity: int
    close: float
    proceeds: float  # provisional: quantity x close_t x (1 - cost)


@dataclass(frozen=True)
class Plan:
    """Item 13: the provisional next-open plan at the close of ``session``, from information
    through that close only (stage-1 cash and marked equity at the close, accrual factor 1.0,
    close_t for every next-session opening price)."""

    session: int
    equity: float
    cash: float
    exits: tuple[ProvisionalExit, ...]
    orders: tuple[ProvisionalOrder, ...]
    skipped: tuple[tuple[str, str], ...]  # (symbol, reason) for ranked signals without an order
    reservation: Decimal  # sum of quantity x close_t x 1.001 (stage-2 units)


@dataclass(frozen=True)
class Distribution:
    session: int
    position_id: str
    symbol: str
    quantity: float  # the quantity entitled from the preceding close
    amount_per_share: float
    amount: float


@dataclass
class WarmupRecord:
    """Item 5, per fund: first observed, first eligible, first actual signal (grid indexes)."""

    first_observed: int
    first_eligible: int
    first_signal: int | None = None


@dataclass
class SleeveResult:
    base: int
    end: int
    equity: list[float]  # equity[k]: the mark at the close of base + k (the diagnostic curve)
    exposure: list[float]
    trades: list[dict[str, Any]]  # as ``trend_following``: symbol, exit_index, reason, r
    fills: list[Fill]
    marks: dict[int, dict[str, float]]  # session -> position id -> close (held at that close)
    quantities: dict[int, dict[str, int]]  # session -> position id -> shares at that close
    distributions: list[Distribution]
    plans: dict[int, Plan]  # close t -> plan for t + 1 (none at the final close, item 16)
    signals: dict[int, list[str]]  # close t -> ranked entry signals (after pending exits)
    warmup: dict[str, WarmupRecord]
    final_signals_not_traded: list[str] = field(default_factory=list)

    def levels(self) -> list[float]:
        """Normalised diagnostic curve: levels[0] is the pre-trade 1.0 at the base close."""
        return [v / self.equity[0] for v in self.equity]


def provisional_reservation(orders: Sequence[ProvisionalOrder]) -> Decimal:
    """Item 13: sum of provisional quantity x close_t x 1.001, in the W-06 operand order."""
    return sum((Decimal(o.quantity) * Decimal(o.close) * BUY_RATE for o in orders), Decimal(0))


def run_sleeve(
    data: Mapping[str, FundBars], factors: Sequence[float], base: int, end: int, *,
    capital: float = INITIAL_EQUITY, cost: float = COST,
) -> SleeveResult:
    """Stage 1: the reference loop of ``research_a2.trend_following`` (L139-210), instrumented.

    ``data`` is iterated in its own order; pass the registered order of item 1 so that exact
    ranking ties resolve in it (item 9). ``factors[i]`` grows idle cash from session i-1 to i
    (docs/23 item 12). Differences from the reference, each required by docs/26: the warm-up is
    counted on each fund's own history (item 5); satellite distributions are credited as cash on
    the ex-date to the quantity held at the preceding close, after the opening and intraday fills
    and before the close (item 12); and the records of item 14 are kept. With every fund observed
    from grid index 0, no distributions and ``factors[i] = bil[i] / bil[i - 1]``, the equity,
    exposure and trades equal the reference bit for bit (differential parity, tested).
    """
    if not 0 <= base < end:
        raise ValueError("base must precede end")
    cash = capital
    held: dict[str, _Position] = {}
    pending_entries: list[str] = []
    pending_exits: set[str] = set()
    equity_path, exposure_path, trades = [capital], [0.0], []
    fills: list[Fill] = []
    marks: dict[int, dict[str, float]] = {base: {}}
    quantities: dict[int, dict[str, int]] = {base: {}}
    distributions: list[Distribution] = []
    plans: dict[int, Plan] = {}
    signal_log: dict[int, list[str]] = {}
    warmup = {s: WarmupRecord(d.first_index, d.first_index + WARMUP_SESSIONS)
              for s, d in data.items()}

    def mark(i: int) -> float:
        return cash + sum(p.shares * data[p.symbol].close[i] for p in held.values())

    def close_position(p: _Position, price: float, i: int, reason: str) -> None:
        nonlocal cash
        proceeds = p.shares * price * (1 - cost)
        cash += proceeds
        trades.append({"symbol": p.symbol, "exit_index": i, "reason": reason,
                       "r": (price * (1 - cost) - p.entry) / (INITIAL_ATR * p.atr)})
        fills.append(Fill(i, p.position_id, p.symbol, "SELL", p.shares, price, reason,
                          price * (1 - cost)))
        del held[p.symbol]

    def eligible(s: str, i: int) -> bool:
        """Item 5: at least 200 valid sessions of the fund's own strictly before i."""
        return i - data[s].first_index >= WARMUP_SESSIONS

    def signals(i: int) -> list[str]:
        out = []
        for s, d in data.items():
            c = d.close
            if s in held or not eligible(s, i):
                continue
            if c[i] > max(c[i - BREAKOUT:i]) and c[i] > a2.sma(c, i, SMA_SESSIONS):
                out.append(s)
        return sorted(out, key=lambda s: -(data[s].close[i] / data[s].close[i - RANK_SESSIONS]))

    def plan(t: int) -> Plan:
        """Item 13 at close t: the registered order and sizing rules on close_t prices, the
        actual stage-1 cash and marked equity at the close, accrual factor 1.0."""
        equity = mark(t)
        cash_p = cash
        held_p = {s: p.shares for s, p in held.items()}
        exits: list[ProvisionalExit] = []
        for s in sorted(pending_exits):
            if s in held_p:
                price = data[s].close[t]
                proceeds = held_p[s] * price * (1 - cost)
                cash_p += proceeds
                exits.append(ProvisionalExit(s, held[s].position_id, held_p[s], price, proceeds))
                del held_p[s]
        orders: list[ProvisionalOrder] = []
        skipped: list[tuple[str, str]] = []
        for k, s in enumerate(pending_entries):
            if len(held_p) >= MAX_POSITIONS:
                skipped += [(x, "POSITION_LIMIT") for x in pending_entries[k:]]
                break
            d = data[s]
            atr = a2.wilder_atr(d.high, d.low, d.close, t, ATR_SESSIONS)
            price = d.close[t] * (1 + cost)
            shares = int(min(RISK * equity / (INITIAL_ATR * atr),
                             NOTIONAL_CAP * equity / price))
            gross = sum(q * data[x].close[t] for x, q in held_p.items())
            shares = min(shares, int(max(0.0, min(cash_p, equity - gross)) / price))
            if shares < 1:
                skipped.append((s, "LESS_THAN_ONE_SHARE"))
                continue
            cash_p -= shares * price
            held_p[s] = shares
            orders.append(ProvisionalOrder(s, shares, d.close[t], atr))
        return Plan(t, equity, cash, tuple(exits), tuple(orders), tuple(skipped),
                    provisional_reservation(orders))

    def log_signals(i: int) -> None:
        signal_log[i] = list(pending_entries)
        for s in pending_entries:
            if warmup[s].first_signal is None:
                warmup[s].first_signal = i

    pending_entries = signals(base)  # the base close signals trade at base + 1
    log_signals(base)
    plans[base] = plan(base)
    for i in range(base + 1, end + 1):
        entitled = {p.symbol: (p.position_id, p.shares) for p in held.values()}
        cash *= factors[i]
        equity_prev = mark(i - 1)
        # 1. channel exits at the open
        for s in sorted(pending_exits):
            if s in held:
                close_position(held[s], data[s].open[i], i, "CHANNEL_EXIT")
        pending_exits = set()
        # 2. entries at the open, sized on the prior close equity
        for s in pending_entries:
            if len(held) >= MAX_POSITIONS:
                break
            d = data[s]
            atr = a2.wilder_atr(d.high, d.low, d.close, i - 1, ATR_SESSIONS)
            price = d.open[i] * (1 + cost)
            shares = int(min(RISK * equity_prev / (INITIAL_ATR * atr),
                             NOTIONAL_CAP * equity_prev / price))
            gross = sum(p.shares * data[p.symbol].open[i] for p in held.values())
            shares = min(shares, int(max(0.0, min(cash, equity_prev - gross)) / price))
            if shares < 1:
                continue
            cash -= shares * price
            pid = f"{s}:{i}"
            stop = price - INITIAL_ATR * atr
            held[s] = _Position(pid, s, shares, price, atr, stop, price, d.open[i], i, stop)
            fills.append(Fill(i, pid, s, "BUY", shares, d.open[i], "ENTRY", price))
        # 3. GTC stops intraday
        for p in list(held.values()):
            d = data[p.symbol]
            if d.low[i] <= p.stop:
                close_position(p, min(d.open[i], p.stop), i, "STOP")
        # 3b. item 12: distributions on the quantity entitled from the preceding close, after
        # the opening and intraday fills and before the close
        for s, (pid, shares) in entitled.items():
            div = data[s].dividends.get(i)
            if div:
                cash += shares * div
                distributions.append(Distribution(i, pid, s, float(shares), div, shares * div))
        # 4. close: trail, channel check, new signals
        for p in held.values():
            c = data[p.symbol].close
            p.highest = max(p.highest, c[i])
            p.stop = max(p.stop, p.highest - TRAIL_ATR * p.atr)
            if c[i] < min(c[i - CHANNEL:i]):
                pending_exits.add(p.symbol)
        pending_entries = [s for s in signals(i) if s not in pending_exits]
        log_signals(i)
        equity_path.append(mark(i))
        exposure_path.append(sum(p.shares * data[p.symbol].close[i] for p in held.values()))
        marks[i] = {p.position_id: data[p.symbol].close[i] for p in held.values()}
        quantities[i] = {p.position_id: p.shares for p in held.values()}
        if i < end:  # item 16 and fixture D: no plan for trading beyond the final close
            plans[i] = plan(i)
    for p in list(held.values()):  # open trades at the end: mark only, recorded as OPEN
        c = data[p.symbol].close[end]
        trades.append({"symbol": p.symbol, "exit_index": end, "reason": "OPEN",
                       "r": (c - p.entry) / (INITIAL_ATR * p.atr)})
    return SleeveResult(base, end, equity_path, exposure_path, trades, fills, marks, quantities,
                        distributions, plans, signal_log, warmup,
                        final_signals_not_traded=list(pending_entries))


def fund_bars_from_ohlc(ohlc: a2.Ohlc) -> FundBars:
    """A reference ``Ohlc`` as stage-1 bars observed from grid index 0, without distributions."""
    return FundBars(ohlc.open, ohlc.high, ohlc.low, ohlc.close)


def bil_factors(bil: Sequence[float]) -> list[float]:
    """The reference accrual ``bil[i] / bil[i - 1]`` as per-session factors (factor 0 unused)."""
    return [1.0] + [bil[i] / bil[i - 1] for i in range(1, len(bil))]


def isfinite_positive(x: float | None) -> bool:
    return x is not None and math.isfinite(x) and x > 0
