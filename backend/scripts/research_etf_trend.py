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

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from scripts import research_a2 as a2
from swing_trading_assistant.strategy import core_satellite as cs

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


# ============================================================================ tax inventory (17)

ZERO = Decimal(0)
RECONCILE_TOLERANCE = Decimal("1e-9")  # relative to max(1, equity): every daily reconciliation
SHARE_RESIDUE = Decimal("1e-9")  # a FIFO sale may exceed the lots by this share of itself


@dataclass
class TaxLot:
    lot_id: int
    fund: str
    acquired: date
    shares: Decimal  # economic share units (split-adjusted), fractional where funded so
    basis: Decimal
    origin: str  # CORE_BUY, SATELLITE_BUY, CORE_DISTRIBUTION (information only)


@dataclass
class TaxInventory:
    """Item 17: one FIFO lot inventory per economic fund, in share units. QQQ's core and
    satellite roles share one QQQ inventory: core total-return units enter as equivalent shares
    (units x TR level / close), a core distribution opens a reinvestment lot of amount / close
    shares (gross, as docs/25 item 14), a satellite distribution is cash and opens no lot.
    Purchase cost is in the basis; selling cost comes off the proceeds."""

    lots: dict[str, list[TaxLot]] = field(default_factory=dict)
    purchases: list[dict[str, Any]] = field(default_factory=list)
    sales: list[dict[str, Any]] = field(default_factory=list)
    distributions: list[dict[str, Any]] = field(default_factory=list)
    cash_interest: list[dict[str, Any]] = field(default_factory=list)
    next_id: int = 1

    def shares(self, fund: str) -> Decimal:
        return sum((lot.shares for lot in self.lots.get(fund, [])), ZERO)

    def buy(self, fund: str, day: date, shares: Decimal, basis: Decimal, origin: str) -> None:
        lot = TaxLot(self.next_id, fund, day, shares, basis, origin)
        self.next_id += 1
        self.lots.setdefault(fund, []).append(lot)
        self.purchases.append({"date": day, "fund": fund, "lot": lot.lot_id, "shares": shares,
                               "basis": basis, "origin": origin})

    def sell(self, fund: str, day: date, shares: Decimal, proceeds: Decimal,
             remaining_book: Decimal, role: str) -> None:
        """First in, first out across every lot of the fund, whatever role bought it. The net
        proceeds are shared pro rata by shares. When the book holds none of the fund after the
        sale, a float residue left in the lots is closed with it (never more than the residue)."""
        lots = self.lots.get(fund, [])
        held = self.shares(fund)
        if shares > held * (1 + SHARE_RESIDUE):
            raise SystemExit(f"{fund}: tax sale of {shares} on {day} exceeds the {held} held")
        take_all = remaining_book == 0
        remaining = shares
        for lot in lots:
            if remaining <= 0 and not take_all:
                break
            take = lot.shares if take_all or remaining >= lot.shares else remaining
            if take <= 0:
                continue
            share = take / lot.shares
            basis = lot.basis if take == lot.shares else lot.basis * share
            self.sales.append({"date": day, "fund": fund, "lot": lot.lot_id,
                               "acquired": lot.acquired, "shares": take, "basis": basis,
                               "proceeds": proceeds * take / shares, "role": role})
            lot.shares -= take
            lot.basis -= basis
            remaining -= take
        if take_all and abs(remaining) > shares * SHARE_RESIDUE:
            raise SystemExit(f"{fund}: tax lots and the book disagree after the sale on {day}")
        self.lots[fund] = [lot for lot in lots if lot.shares > 0]

    def reinvest(self, fund: str, day: date, amount: Decimal, shares: Decimal,
                 entitled: Decimal) -> None:
        self.buy(fund, day, shares, amount, "CORE_DISTRIBUTION")
        self.distributions.append({"date": day, "fund": fund, "amount": amount,
                                   "entitled_shares": entitled, "kind": "REINVESTED_CORE",
                                   "lot": self.next_id - 1})

    def cash_distribution(self, fund: str, day: date, amount: Decimal, entitled: Decimal,
                          position_id: str) -> None:
        self.distributions.append({"date": day, "fund": fund, "amount": amount,
                                   "entitled_shares": entitled, "kind": "SATELLITE_CASH",
                                   "position_id": position_id})

    def interest(self, day: date, amount: Decimal) -> None:
        if amount != 0:
            self.cash_interest.append({"date": day, "amount": amount})

    def open_lots(self, close: Mapping[str, Decimal]) -> list[dict[str, Any]]:
        return [{"fund": f, "lot": lot.lot_id, "acquired": lot.acquired, "shares": lot.shares,
                 "basis": lot.basis, "value": lot.shares * close[f], "origin": lot.origin}
                for f in sorted(self.lots) for lot in self.lots[f]]


# ============================================================================ stage 2 (4, 11-16)


@dataclass(frozen=True)
class Stage2Inputs:
    """Market inputs of the reconstruction, indexed by grid session (the sleeve's indexes)."""

    dates: Sequence[date]
    qqq_level: Sequence[float]  # QQQ total-return level: the core (item 12)
    qqq_close: Sequence[float]  # QQQ raw close: core share equivalence for the tax inventory
    factors: Sequence[float]  # docs/23 cash factors, the same as stage 1 and the Sharpe
    closes: Mapping[str, Sequence[float]]  # raw close per fund
    dividends: Mapping[str, Mapping[int, float]]  # ex-date index -> amount per share, per fund
    initial_equity: Decimal = Decimal(100_000)


@dataclass
class Stage2Result:
    base: int
    end: int
    marks: list[cs.DailyMark]
    events: list[cs.FundingEvent]
    distributions: list[dict[str, Any]]  # satellite cash distributions (item 12)
    funding: list[dict[str, Any]]  # per close: the reservation and the core trade (item 13)
    entries: list[dict[str, Any]]  # per actual entry: requested, funded, status
    unfilled_orders: list[dict[str, Any]]  # provisional orders without an actual entry
    interest: list[tuple[int, Decimal]]
    tax: TaxInventory
    gross_qqq: list[dict[str, Any]]
    s0_post_trade_equity: Decimal
    initial_equity: Decimal
    reconciliations: int = 0

    def levels(self) -> list[float]:
        """Item 4: levels[0] is the pre-trade 1.0 at s0; then each close's mark / initial. The
        post-trade s0 mark is kept separately (``s0_post_trade_equity``), never a base."""
        return [1.0] + [float(m.equity / self.initial_equity) for m in self.marks[1:]]

    def costs(self, *kinds: cs.EventKind) -> Decimal:
        selected = set(kinds) or set(cs.EventKind)
        return sum((e.cost for e in self.events if e.kind in selected), ZERO)


def close_reservation(sleeve: SleeveResult, t: int) -> Decimal:
    """Item 13: the funding need recorded at close t is the close-t provisional reservation of
    the sleeve's plan. It reads nothing dated after t: no actual next-session quantity, fill
    membership, opening price, stop, distribution or accrual."""
    return sleeve.plans[t].reservation


def _stop(message: str) -> SystemExit:
    return SystemExit(f"reconciliation failed: {message}")


def reconstruct(sleeve: SleeveResult, inp: Stage2Inputs) -> Stage2Result:
    """Stage 2: the W-06 loop of ``core_satellite.reconstruct_core_satellite`` (L205-353) with
    docs/26 items 12 and 13. Per session close, in this order:

    1. accrual of settled and pending cash (the session's docs/23 factor; none at s0);
    2. T+1 settlement;
    3. the sleeve's fills of the session in stage-1 order, at raw prices with this stage's
       0.10 % cost; a BUY spends settled cash only and is reduced (recorded) when short; a SELL
       sells the funded quantity, proceeds settling next session;
    4. satellite distributions on the funded quantity held at the preceding close, credited as
       settled cash (item 12, R2);
    5. the core trade: the need is the close-t provisional reservation (``close_reservation``);
       a shortfall against settled plus pending cash sells QQQ at this close including its own
       selling cost, capped by the core; otherwise surplus settled cash buys QQQ. At the final
       close no reservation is built (need 0), so no funding sale for trading beyond the cap;
    6. the mark, the W-06 funding invariant and the daily reconciliation (a failure stops).

    With no satellite distribution and a reservation equal to the next session's actual entries
    (same funds, quantities and order, funding price close_t) the marks and events equal
    ``reconstruct_core_satellite`` exactly (differential parity, tested).
    """
    base, end = sleeve.base, sleeve.end
    dates = inp.dates
    buy_rate, sell_rate = cs.ONE + cs.COST_PER_SIDE, cs.ONE - cs.COST_PER_SIDE
    fills_by_session: dict[int, list[Fill]] = defaultdict(list)
    for fill in sleeve.fills:
        fills_by_session[fill.session].append(fill)
    symbol_of = {f.position_id: f.symbol for f in sleeve.fills}

    settled = inp.initial_equity
    pending: list[tuple[int, Decimal]] = []
    qqq_units = ZERO
    shadow_quantity: dict[str, Decimal] = {}
    research_quantity: dict[str, Decimal] = {}
    events: list[cs.FundingEvent] = []
    marks: list[cs.DailyMark] = []
    distributions: list[dict[str, Any]] = []
    funding: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    unfilled: list[dict[str, Any]] = []
    interest_log: list[tuple[int, Decimal]] = []
    gross_qqq: list[dict[str, Any]] = []
    tax = TaxInventory()
    seen_distributions: set[tuple[str, int]] = set()
    held_prev: dict[str, Decimal] = {}  # funded quantity per position at the preceding close
    equity_prev = inp.initial_equity
    cash_prev = inp.initial_equity
    reconciled = 0
    s0_post = ZERO

    def eq_shares(units: Decimal, i: int) -> Decimal:
        return units * Decimal(inp.qqq_level[i]) / Decimal(inp.qqq_close[i])

    for i in range(base, end + 1):
        index = i - base
        day = dates[i]
        level = Decimal(inp.qqq_level[i])
        n_events = len(events)
        core_units_prev = qqq_units
        interest = ZERO
        # 1. Accrual from the previous close.
        if index:
            factor = Decimal(inp.factors[i])
            before = settled + sum((amount for _, amount in pending), ZERO)
            settled *= factor
            pending = [(due, amount * factor) for due, amount in pending]
            interest = settled + sum((amount for _, amount in pending), ZERO) - before
            tax.interest(day, interest)
            interest_log.append((i, interest))
            # The core's own distribution is inside its total-return level; for the tax
            # inventory it is recorded once, on the core units held at the preceding close.
            div = inp.dividends.get(QQQ, {}).get(i)
            if div and core_units_prev > 0:
                entitled = eq_shares(core_units_prev, i - 1)
                amount = entitled * Decimal(div)
                tax.reinvest(QQQ, day, amount, amount / Decimal(inp.qqq_close[i]), entitled)
        # 2. T+1 settlement.
        settled += sum((amount for due, amount in pending if due <= i), ZERO)
        pending = [(due, amount) for due, amount in pending if due > i]
        settles_on = dates[i + 1] if i < end else None
        # 3. Sleeve fills, in stage-1 order.
        plan_prev = sleeve.plans.get(i - 1)
        provisional = {o.symbol: o.quantity for o in plan_prev.orders} if plan_prev else {}
        for fill in fills_by_session.get(i, ()):
            quantity, price = Decimal(fill.quantity), Decimal(fill.price)
            pid = fill.position_id
            if fill.side == "BUY":
                required = quantity * price * buy_rate
                funded_quantity = quantity
                shortfall = ZERO
                if settled < required:
                    funded_quantity = settled / (price * buy_rate)
                    shortfall = required - settled
                    events.append(cs.FundingEvent(
                        session=day, kind=cs.EventKind.FUNDING_SHORTFALL, position_id=pid,
                        quantity=quantity - funded_quantity, price=price, notional=ZERO,
                        cost=ZERO, unfunded_cash=shortfall,
                    ))
                shadow_quantity[pid] = shadow_quantity.get(pid, ZERO) + quantity
                research_quantity[pid] = research_quantity.get(pid, ZERO) + funded_quantity
                if funded_quantity > 0:
                    notional = funded_quantity * price
                    cost = notional * cs.COST_PER_SIDE
                    settled = max(settled - notional - cost, ZERO)
                    events.append(cs.FundingEvent(
                        session=day, kind=cs.EventKind.SLEEVE_BUY, position_id=pid,
                        quantity=funded_quantity, price=price, notional=notional, cost=cost,
                    ))
                    tax.buy(fill.symbol, day, funded_quantity, notional + cost,
                            "SATELLITE_BUY")
                status = ("FUNDED" if funded_quantity == quantity else
                          "UNFUNDED" if funded_quantity == 0 else "PARTIAL")
                entries.append({"session": i, "position_id": pid, "symbol": fill.symbol,
                                "requested": fill.quantity, "funded": funded_quantity,
                                "status": status, "shortfall_cash": shortfall,
                                "provisional_quantity": provisional.get(fill.symbol)})
            else:
                held = shadow_quantity.get(pid, ZERO)
                if quantity > held:
                    raise ValueError(f"Sell of {pid} exceeds the stage-1 position.")
                sold = research_quantity[pid] * quantity / held
                shadow_quantity[pid] = held - quantity
                research_quantity[pid] -= sold
                if not shadow_quantity[pid]:
                    del shadow_quantity[pid]
                    del research_quantity[pid]
                if sold > 0:
                    notional = sold * price
                    cost = notional * cs.COST_PER_SIDE
                    if settles_on is None:
                        settled += notional - cost  # the calendar ends: count it as cash.
                    else:
                        pending.append((i + 1, notional - cost))
                    events.append(cs.FundingEvent(
                        session=day, kind=cs.EventKind.SLEEVE_SELL, position_id=pid,
                        quantity=sold, price=price, notional=notional, cost=cost,
                        settles_on=settles_on,
                    ))
                    remaining = _book_shares(fill.symbol, research_quantity, symbol_of,
                                             qqq_units, eq_shares, i)
                    tax.sell(fill.symbol, day, sold, notional - cost, remaining, "SATELLITE")
        if plan_prev is not None:
            entered = {f.symbol for f in fills_by_session.get(i, ()) if f.side == "BUY"}
            unfilled += [{"session": i, "signal_session": i - 1, "symbol": o.symbol,
                          "provisional_quantity": o.quantity,
                          "reserved": Decimal(o.quantity) * Decimal(o.close) * BUY_RATE}
                         for o in plan_prev.orders if o.symbol not in entered]
        # 4. Satellite distributions (item 12): funded quantity held at the preceding close.
        for pid, q in held_prev.items():
            fund = symbol_of[pid]
            div = inp.dividends.get(fund, {}).get(i)
            if div and q > 0:
                key = (pid, i)
                if key in seen_distributions:
                    raise _stop(f"distribution {key} recorded twice")
                seen_distributions.add(key)
                amount = q * Decimal(div)
                settled += amount
                distributions.append({"session": i, "position_id": pid, "symbol": fund,
                                      "quantity": q, "amount_per_share": Decimal(div),
                                      "amount": amount})
                tax.cash_distribution(fund, day, amount, q, pid)
        # 5. Core trade for the next session's entries (item 13).
        need = close_reservation(sleeve, i) if settles_on is not None else ZERO
        available_next = settled + sum((amount for _, amount in pending), ZERO)
        record: dict[str, Any] = {"session": i, "reservation": need,
                                  "available_next": available_next, "action": "NONE",
                                  "core_exhausted": False}
        if index:
            # Item 13 records: what the preceding close reserved, what this session's actual
            # entries spent, and the reservation left unused (it rejoins the W-06 cash).
            reserved = funding[-1]["reservation"]
            spent = sum((e.notional + e.cost for e in events[n_events:]
                         if e.kind is cs.EventKind.SLEEVE_BUY), ZERO)
            record.update(reserved_at_prior_close=reserved, entry_spend=spent,
                          unused_reservation=max(reserved - spent, ZERO))
        if available_next < need:
            notional = (need - available_next) / sell_rate
            units = notional / level
            if units >= qqq_units:  # the core is exhausted; the entry will be short.
                units, notional = qqq_units, qqq_units * level
                record["core_exhausted"] = True
            if units > 0:
                shares = eq_shares(units, i)
                qqq_units -= units
                cost = notional * cs.COST_PER_SIDE
                assert settles_on is not None  # need > 0 only before the last session
                pending.append((i + 1, notional - cost))
                events.append(cs.FundingEvent(
                    session=day, kind=cs.EventKind.QQQ_SELL, position_id=None,
                    quantity=units, price=level, notional=notional, cost=cost,
                    settles_on=settles_on,
                ))
                remaining = _book_shares(QQQ, research_quantity, symbol_of, qqq_units,
                                         eq_shares, i)
                tax.sell(QQQ, day, shares, notional - cost, remaining, "CORE")
                record.update(action="QQQ_SELL", units=units, notional=notional, cost=cost)
        else:
            spend = min(available_next - need, settled)
            if spend > 0:
                notional = spend / buy_rate
                units = notional / level
                qqq_units += units
                settled -= spend
                events.append(cs.FundingEvent(
                    session=day, kind=cs.EventKind.QQQ_BUY, position_id=None,
                    quantity=units, price=level, notional=notional, cost=spend - notional,
                ))
                tax.buy(QQQ, day, eq_shares(units, i), spend, "CORE_BUY")
                record.update(action="QQQ_BUY", units=units, notional=notional,
                              cost=spend - notional)
        if settles_on is not None:
            plan = sleeve.plans[i]
            record["provisional_orders"] = [(o.symbol, o.quantity, o.close) for o in plan.orders]
            record["provisional_exits"] = [(x.symbol, x.quantity, x.close) for x in plan.exits]
        funding.append(record)
        # 6. Mark.
        session_marks = sleeve.marks.get(i, {})
        sleeve_value = ZERO
        for pid, quantity in research_quantity.items():
            if not quantity:
                continue  # wholly unfunded entry: nothing held to mark.
            mark = session_marks.get(pid)
            if mark is None:
                raise _stop(f"no mark for {pid} on {day}")
            sleeve_value += quantity * Decimal(mark)
        daily = cs.DailyMark(
            session=day, settled_cash=settled,
            pending_cash=sum((amount for _, amount in pending), ZERO),
            qqq_units=qqq_units, qqq_value=qqq_units * level, sleeve_value=sleeve_value,
        )
        try:
            cs.check_funding_invariant(daily)
        except cs.FundingInvariantError as exc:
            raise _stop(str(exc)) from None
        marks.append(daily)
        if index == 0:
            s0_post = daily.equity
        sat_qqq = sum((q * Decimal(session_marks[p]) for p, q in research_quantity.items()
                       if q and symbol_of[p] == QQQ), ZERO)
        gross_qqq.append({"session": i, "core": daily.qqq_value, "satellite": sat_qqq,
                          "gross": daily.qqq_value + sat_qqq})
        _reconcile(i, day, daily, equity_prev, cash_prev, interest, events[n_events:],
                   held_prev, research_quantity, distributions, core_units_prev, inp, sleeve,
                   symbol_of, tax, eq_shares, qqq_units, index)
        reconciled += 1
        equity_prev = daily.equity
        cash_prev = daily.settled_cash + daily.pending_cash
        held_prev = {p: q for p, q in research_quantity.items() if q}
    _reconcile_terminal(marks[-1], tax, inp, end, symbol_of)
    return Stage2Result(base, end, marks, events, distributions, funding, entries, unfilled,
                        interest_log, tax, gross_qqq, s0_post, inp.initial_equity, reconciled)


def _book_shares(fund: str, research: Mapping[str, Decimal], symbol_of: Mapping[str, str],
                 qqq_units: Decimal, eq_shares: Any, i: int) -> Decimal:
    """Shares of ``fund`` held by the book: funded satellite quantity, plus the core's
    equivalent shares for QQQ."""
    held = sum((q for p, q in research.items() if symbol_of[p] == fund), ZERO)
    if fund == QQQ:
        held += eq_shares(qqq_units, i)
    return held


def _reconcile(i: int, day: date, daily: cs.DailyMark, equity_prev: Decimal,
               cash_prev: Decimal, interest: Decimal, today: Sequence[cs.FundingEvent],
               held_prev: Mapping[str, Decimal],
               research: Mapping[str, Decimal], distributions: Sequence[dict[str, Any]],
               core_units_prev: Decimal, inp: Stage2Inputs, sleeve: SleeveResult,
               symbol_of: Mapping[str, str], tax: TaxInventory, eq_shares: Any,
               qqq_units: Decimal, index: int) -> None:
    """Item 14: daily cash, positions, distributions, costs, the tax inventory and equity are
    reconciled from independent records; any gap above the tolerance stops the run."""
    tol = RECONCILE_TOLERANCE * max(Decimal(1), daily.equity)
    dist_today = sum((d["amount"] for d in distributions if d["session"] == i), ZERO)
    costs = sum((e.cost for e in today), ZERO)
    # costs: 0.10 % of every actual transaction's notional, once
    for e in today:
        if abs(e.cost - e.notional * cs.COST_PER_SIDE) > tol:
            raise _stop(f"{e.kind} cost {e.cost} is not 10 bp of {e.notional} on {day}")
    # cash: previous cash + interest + transaction cash flows + distributions
    flows = ZERO
    for e in today:
        if e.kind in (cs.EventKind.SLEEVE_BUY, cs.EventKind.QQQ_BUY):
            flows -= e.notional + e.cost
        elif e.kind in (cs.EventKind.SLEEVE_SELL, cs.EventKind.QQQ_SELL):
            flows += e.notional - e.cost
    cash = daily.settled_cash + daily.pending_cash
    if abs(cash - (cash_prev + interest + flows + dist_today)) > tol:
        raise _stop(f"cash {cash} differs from the cash flows on {day}")
    # positions: funded quantity from the events equals the book
    for pid, q in research.items():
        bought = sum((e.quantity for e in today if e.position_id == pid
                      and e.kind is cs.EventKind.SLEEVE_BUY), ZERO)
        sold = sum((e.quantity for e in today if e.position_id == pid
                    and e.kind is cs.EventKind.SLEEVE_SELL), ZERO)
        if abs(held_prev.get(pid, ZERO) + bought - sold - q) * Decimal(
                sleeve.marks[i].get(pid, 1.0)) > tol:
            raise _stop(f"funded quantity of {pid} differs from its fills on {day}")
    # equity: P&L attribution (interest, distributions, core return, satellite prices, costs)
    pnl = interest + dist_today - costs
    if index:
        pnl += core_units_prev * (Decimal(inp.qqq_level[i]) - Decimal(inp.qqq_level[i - 1]))
    exit_price = {e.position_id: e.price for e in today if e.kind is cs.EventKind.SLEEVE_SELL}
    for pid, q in held_prev.items():
        prev_close = Decimal(sleeve.marks[i - 1][pid])
        now = exit_price.get(pid, Decimal(sleeve.marks[i].get(pid, 0.0)))
        pnl += q * (now - prev_close)
    for e in today:
        if e.kind is cs.EventKind.SLEEVE_BUY:
            assert e.position_id is not None
            now = exit_price.get(e.position_id, Decimal(sleeve.marks[i].get(e.position_id,
                                                                             0.0)))
            pnl += e.quantity * (now - e.price)
    if abs(daily.equity - equity_prev - pnl) > tol:
        raise _stop(f"equity change {daily.equity - equity_prev} differs from its attribution "
                    f"{pnl} on {day}")
    # tax inventory: shares per fund equal the book (QQQ: core equivalent + satellite)
    funds = {symbol_of[p] for p in research} | set(tax.lots) | ({QQQ} if qqq_units else set())
    for fund in funds:
        book = _book_shares(fund, research, symbol_of, qqq_units, eq_shares, i)
        price = Decimal(inp.closes[fund][i])
        if abs(tax.shares(fund) - book) * price > tol:
            raise _stop(f"tax inventory of {fund} ({tax.shares(fund)} shares) differs from the "
                        f"book ({book}) on {day}")


def _reconcile_terminal(last: cs.DailyMark, tax: TaxInventory, inp: Stage2Inputs, end: int,
                        symbol_of: Mapping[str, str]) -> None:
    """Item 16: open lots at the final close plus cash equal the final mark (OPEN positions and
    the core, marked, nothing sold)."""
    close = {f: Decimal(inp.closes[f][end]) for f in tax.lots}
    value = sum((lot["value"] for lot in tax.open_lots(close)), ZERO)
    tol = RECONCILE_TOLERANCE * max(Decimal(1), last.equity)
    if abs(value + last.settled_cash + last.pending_cash - last.equity) > tol:
        raise _stop("open lots + cash do not equal the final mark")
