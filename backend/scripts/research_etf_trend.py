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

import argparse
import json
import math
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from scripts import core_accumulation_backtest as cb
from scripts import research_a2 as a2
from scripts import research_overlays as ro
from scripts import research_sector_rotation as rsr
from swing_trading_assistant import total_return as trm
from swing_trading_assistant.strategy import capital_eligibility as ce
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

CAP_DATE = ro.CAP_DATE  # 2021-12-31: later rows are dropped in the loader (docs/26 Holdout)
SECTOR_FUNDS = ("XLB", "XLE", "XLF", "XLI", "XLK", "XLP", "XLU", "XLV", "XLY")  # docs/25 files
NEW_FUNDS = ("DIA", "IWM", "EFA", "EEM", "TLT", "IEF", "LQD", "IYR")  # docs/26 section 2
CORE_FILES = ro.FILES  # QQQ.json, SPY.json, DTB3.csv in --data
SECTOR_FILES = tuple(f"{t}.json" for t in SECTOR_FUNDS)  # in --sectors
NEW_FILES = tuple(f"{t}.json" for t in NEW_FUNDS)  # in --etfs
INPUT_FILES = CORE_FILES + SECTOR_FILES + NEW_FILES  # the twenty pinned inputs (section 2)
assert sorted((*SECTOR_FUNDS, *NEW_FUNDS, QQQ, SPY)) == sorted(FUNDS)

# docs/26 section 4 step 6: PINNED on 2026-12-16 UTC from the admission record
# docs/reviews/data/2026-12-16-c2-data-admission.json (SHA-256 91fd87f5...4634d; docs/26
# section 2.2). Run mode stops unless every value matches (item 18, as docs/25 items 13 and 15).
PINNED_INPUT_SHA256: dict[str, str | None] = {
    "QQQ.json": "efe3cd121f31164b9c096f99480942cce7178b620fd5da711ca644cbd90041fc",
    "SPY.json": "b44a0bfb4bb5ce84a01a1f1397f776a8577a016c82ce97d92e26751fbcba53f8",
    "DTB3.csv": "03ec32ba6230e1349f4062a0999a45722059afa2dbb78e7a5170b77e450a67b9",
    "XLB.json": "9f78c6c65c7ff2ed7f0dbcd7f75532bf3cead2a6516c6c4ffdae22d90993a46c",
    "XLE.json": "f5fec7d5db931d076003dde25e266872816d554ce7cb94743a8e4fbc84b864e7",
    "XLF.json": "8e9ee23de0648f0fa15cdee6760c66bbdeab51b57bb19702a220353450e460f8",
    "XLI.json": "b65014b3dab5ebf6c4116f78cefab41b546c6da6fc9cb1728430f18a5e3e2dfb",
    "XLK.json": "138c5706c01503688a49f8c9086294f4388e35fe3a6d2a53f90247226af3c0dc",
    "XLP.json": "dc698fc500bdf7661d6cf19b28d660499beea562643f79162afb2adf28b5debb",
    "XLU.json": "271808124ba0070c28b8654f8f0a6cd1523b46537ded6975f7b30f01338fa115",
    "XLV.json": "0e447c35d92e727a0b2d0ab1f3fe1fc3f2b58c689cd8066901a2ca373ed1b3a4",
    "XLY.json": "3ab79124c827f714eae9a8ea236a5d114dd4b4b31fc9c61a9ff7bd65e28d6afa",
    "DIA.json": "0c286b345e39d80f2ff2457125fb4e7de4725ec1b52e8e0aa9a1e8d3154dd821",
    "IWM.json": "c5d35e310cd94929505e84ff44a486039051ee7f42c1d2ef32be47831dc6f379",
    "EFA.json": "9f1827723d9de31183fd504ab3937497a39ad4a8cf2b1f216b4f60a66a87d6a9",
    "EEM.json": "93f9619d39b4321bf280b76844b89aedf2637178031aabc3915e6e427fa2c76e",
    "TLT.json": "053fca090bd3d1f3f754526e7ed26c611a1e078a79959b68bd8649c505ade859",
    "IEF.json": "6e1f4a4bb02a04d10eb70679d59d8f8a4fcc1951e48730590a6a02fde23a1285",
    "LQD.json": "9176675e56d07ee0cdfa8ad027ec566de270107706692be5597f2ec94c89a9e5",
    "IYR.json": "04cc2f96ec7b4cdb1919913171faae456124f052b7b7cea791ec04d0fb9ea8ae",
}
assert tuple(PINNED_INPUT_SHA256) == INPUT_FILES
PINNED_CODE_BLOBS: dict[str, str | None] = {
    "backend/scripts/research_a2.py":
        "a28b50c3dfeabe0a69915f4771cee31e26a0bd05",
    "backend/src/swing_trading_assistant/strategy/core_satellite.py":
        "5fbb87be318d35b1c6f0c1bd8b9f33bfc3bc805f",
    "backend/scripts/research_overlays.py":
        "9d9665e729a593377d5a756087523dd49eac022f",
    "backend/scripts/core_accumulation_backtest.py":
        "c92dafd927a02353f4e59b858ee1ca13dc5f5b41",
    "backend/src/swing_trading_assistant/total_return.py":
        "0ad67b932961847117962f7043226c4097c10188",
    "backend/src/swing_trading_assistant/strategy/capital_eligibility.py":
        "d251b48b6ed7d81f683ddbd1fc2d105bb528dd7c",
    "backend/scripts/research_sector_rotation.py":
        "7efa96d78617627f257c0b1487d3b1023ecc85ee",
}
# docs/26 section 2: frozen before signing, from the admission run. Run mode stops unless the
# rebuilt figures equal these.
PINNED_ADMISSION: dict[str, Any] = {
    "session_list_sha256":
        "06f8fe72efb46e57ef352b31b609236c0dd80c8336464c48973cf6934c2f17fc",
    "performance_first": "2004-01-02",
    "performance_sessions": 4532,
    "performance_daily_intervals": 4531,
    "coverage": {  # fund -> the COVERAGE_FIGURES below
        "SPY": {"first_observed_session": "1999-03-01",
                "first_grid_session": "1999-03-10",
                "required_grid_sessions": 5743,
                "first_eligible_session": "1999-12-22"},
        "QQQ": {"first_observed_session": "1999-03-10",
                "first_grid_session": "1999-03-10",
                "required_grid_sessions": 5743,
                "first_eligible_session": "1999-12-22"},
        "DIA": {"first_observed_session": "1998-12-01",
                "first_grid_session": "1999-03-10",
                "required_grid_sessions": 5743,
                "first_eligible_session": "1999-12-22"},
        "IWM": {"first_observed_session": "2000-05-26",
                "first_grid_session": "2000-05-26",
                "required_grid_sessions": 5435,
                "first_eligible_session": "2001-03-14"},
        "EFA": {"first_observed_session": "2001-08-27",
                "first_grid_session": "2001-08-27",
                "required_grid_sessions": 5120,
                "first_eligible_session": "2002-06-19"},
        "EEM": {"first_observed_session": "2003-04-14",
                "first_grid_session": "2003-04-14",
                "required_grid_sessions": 4714,
                "first_eligible_session": "2004-01-29"},
        "XLB": {"first_observed_session": "1998-12-22",
                "first_grid_session": "1999-03-10",
                "required_grid_sessions": 5743,
                "first_eligible_session": "1999-12-22"},
        "XLE": {"first_observed_session": "1998-12-22",
                "first_grid_session": "1999-03-10",
                "required_grid_sessions": 5743,
                "first_eligible_session": "1999-12-22"},
        "XLF": {"first_observed_session": "1998-12-22",
                "first_grid_session": "1999-03-10",
                "required_grid_sessions": 5743,
                "first_eligible_session": "1999-12-22"},
        "XLI": {"first_observed_session": "1998-12-22",
                "first_grid_session": "1999-03-10",
                "required_grid_sessions": 5743,
                "first_eligible_session": "1999-12-22"},
        "XLK": {"first_observed_session": "1998-12-22",
                "first_grid_session": "1999-03-10",
                "required_grid_sessions": 5743,
                "first_eligible_session": "1999-12-22"},
        "XLP": {"first_observed_session": "1998-12-22",
                "first_grid_session": "1999-03-10",
                "required_grid_sessions": 5743,
                "first_eligible_session": "1999-12-22"},
        "XLU": {"first_observed_session": "1998-12-22",
                "first_grid_session": "1999-03-10",
                "required_grid_sessions": 5743,
                "first_eligible_session": "1999-12-22"},
        "XLV": {"first_observed_session": "1998-12-22",
                "first_grid_session": "1999-03-10",
                "required_grid_sessions": 5743,
                "first_eligible_session": "1999-12-22"},
        "XLY": {"first_observed_session": "1998-12-22",
                "first_grid_session": "1999-03-10",
                "required_grid_sessions": 5743,
                "first_eligible_session": "1999-12-22"},
        "TLT": {"first_observed_session": "2002-07-30",
                "first_grid_session": "2002-07-30",
                "required_grid_sessions": 4892,
                "first_eligible_session": "2003-05-15"},
        "IEF": {"first_observed_session": "2002-07-30",
                "first_grid_session": "2002-07-30",
                "required_grid_sessions": 4892,
                "first_eligible_session": "2003-05-15"},
        "LQD": {"first_observed_session": "2002-07-30",
                "first_grid_session": "2002-07-30",
                "required_grid_sessions": 4892,
                "first_eligible_session": "2003-05-15"},
        "IYR": {"first_observed_session": "2000-06-19",
                "first_grid_session": "2000-06-19",
                "required_grid_sessions": 5420,
                "first_eligible_session": "2001-04-04"},
    },
}
COVERAGE_FIGURES = ("first_observed_session", "first_grid_session", "required_grid_sessions",
                    "first_eligible_session")

SUB_WINDOWS: tuple[tuple[str, tuple[int, int], tuple[int, int]], ...] = (  # section 3, gate 4
    ("2004-01..2006-12", (2004, 1), (2006, 12)),
    ("2007-01..2009-12", (2007, 1), (2009, 12)),
    ("2009-04..2019-12", (2009, 4), (2019, 12)),
    ("2018-01..2021-12", (2018, 1), (2021, 12)),
)
# docs/23 metric, window and gate code with the docs/26 window: performance from the first
# January 2004 session close to the last December 2021 close (item 4, section 2). The margins
# (0.15, 0.60, 2 points, 0.30), the cost, the annualisation and the docs/23 grid start are
# unchanged.
OVERLAY = replace(ro.FROZEN, performance_start=(2004, 1), performance_end=(2021, 12),
                  sub_windows=SUB_WINDOWS)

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
       0.10 % cost; a BUY spends settled cash only and is reduced (recorded) when short, a
       partial fill spending all of it; a SELL sells the funded quantity, proceeds settling
       next session (item 11), on the final session too: they stay pending at the final mark
       and count once there, in the terminal reconciliation and in the tax liquidation;
    4. satellite distributions on the funded quantity held at the preceding close, credited as
       settled cash (item 12, R2);
    5. the core trade: the need is the close-t provisional reservation (``close_reservation``);
       a shortfall against settled plus pending cash sells QQQ at this close including its own
       selling cost, capped by the core; otherwise surplus settled cash buys QQQ. At the final
       close no reservation is built (need 0), so no funding sale for trading beyond the cap;
    6. the mark, the W-06 funding invariant and the daily reconciliation (a failure stops).

    With no satellite distribution and a reservation equal to the next session's actual entries
    (same funds, quantities and order, funding price close_t) the marks and events equal
    ``reconstruct_core_satellite`` exactly (differential parity, tested), with two deliberate,
    named exceptions where the W-06 reference (unchanged) differs: (1) a sale on the final
    session, which the reference credits as settled cash (its closing surplus buys QQQ with
    it) and this stage keeps pending (T+1); (2) after a partial fill, the reference keeps the
    Decimal residue of rebuilding the cost from the fractional quantity and trades it
    (residue-sized transactions), where this stage leaves settled cash at exactly zero.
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
                    # A partial fill spends all settled cash: rebuilding its cost from the
                    # fractional quantity may leave a Decimal residue, never spendable.
                    settled = ZERO if shortfall > ZERO else max(settled - notional - cost, ZERO)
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
                    # Item 11, T+1 for every sale, the final session's included: those
                    # proceeds stay pending through the final mark (never spendable that day).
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


# ============================================================================ parameters


@dataclass(frozen=True)
class GridSpec:
    """Item 2: the verified docs/23 QQQ/SPY common grid (as docs/25 item 2)."""

    first: date = date(1999, 3, 10)
    last: date = date(2021, 12, 31)
    sessions: int = 5743


@dataclass(frozen=True)
class Params:
    """Frozen docs/26 values. Tests substitute small synthetic grids; the CLI never does."""

    overlay: ro.Params = OVERLAY
    grid: GridSpec = GridSpec()
    event_fund: str = "XLF"  # docs/25 item 3: the XLF distribution of XLRE shares
    event_window: tuple[date, date] = (date(2016, 9, 1), date(2016, 9, 30))
    initial_equity: float = INITIAL_EQUITY


FROZEN = Params()


# ============================================================================ pinning


def input_paths(data: Path, sectors: Path, etfs: Path) -> dict[str, Path]:
    paths = {name: data / name for name in CORE_FILES}
    paths.update({name: sectors / name for name in SECTOR_FILES})
    paths.update({name: etfs / name for name in NEW_FILES})
    return paths


def code_paths() -> dict[str, Path]:
    return {
        "backend/scripts/research_a2.py": Path(a2.__file__),
        "backend/src/swing_trading_assistant/strategy/core_satellite.py": Path(cs.__file__),
        "backend/scripts/research_overlays.py": Path(ro.__file__),
        "backend/scripts/core_accumulation_backtest.py": Path(cb.__file__),
        "backend/src/swing_trading_assistant/total_return.py": Path(trm.__file__),
        "backend/src/swing_trading_assistant/strategy/capital_eligibility.py": Path(ce.__file__),
        "backend/scripts/research_sector_rotation.py": Path(rsr.__file__),
    }


def verify_inputs(paths: Mapping[str, Path], expected: Mapping[str, str | None],
                  label: str = "pinned") -> dict[str, dict[str, Any]]:
    """Stop unless every one of the twenty files exists and matches its expected SHA-256."""
    if set(expected) != set(INPUT_FILES):
        raise SystemExit(f"{label} input hashes must name exactly {list(INPUT_FILES)}")
    out: dict[str, dict[str, Any]] = {}
    for name in INPUT_FILES:
        want = expected[name]
        if want is None:
            raise SystemExit(f"{name}: {label} SHA-256 is unset; refusing to compute anything")
        path = paths[name]
        if not path.is_file():
            raise SystemExit(f"{name}: input file missing at {path}")
        got = rsr.file_sha256(path)
        if got != want:
            raise SystemExit(f"{name}: SHA-256 {got} differs from the {label} value {want}")
        out[name] = {"sha256": got, "bytes": path.stat().st_size, "matches": label}
    return out


def verify_code_blobs(expected: Mapping[str, str | None]) -> dict[str, str]:
    """Stop unless every pinned dependency blob is set and equals the executed file's blob."""
    paths = code_paths()
    if set(expected) != set(paths):
        raise SystemExit(f"pinned code blobs must name exactly {sorted(paths)}")
    out: dict[str, str] = {}
    for name, path in sorted(paths.items()):
        want = expected[name]
        if want is None:
            raise SystemExit(f"{name}: pinned code blob is unset; refusing to compute anything")
        got = rsr.git_blob(path)
        if got != want:
            raise SystemExit(f"{name}: code blob {got} differs from the pinned blob {want}")
        out[name] = got
    return out


def code_blob_record() -> dict[str, str]:
    rec = {name: rsr.git_blob(path) for name, path in sorted(code_paths().items())}
    rec["backend/scripts/research_etf_trend.py"] = rsr.git_blob(Path(__file__))
    return rec


_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def read_manifest(path: Path) -> dict[str, str | None]:
    """``shasum -a 256`` lines naming exactly the twenty input files, once each."""
    if not path.is_file():
        raise SystemExit(f"manifest missing at {path}")
    found: dict[str, str | None] = {}
    for n, line in enumerate(path.read_text().splitlines(), start=1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        parts = text.split(maxsplit=1)
        if len(parts) != 2 or not _SHA_RE.match(parts[0]):
            raise SystemExit(f"manifest line {n} is not '<sha256>  <file name>': {text!r}")
        name = Path(parts[1].strip().lstrip("*")).name
        if name in found:
            raise SystemExit(f"manifest names {name} twice")
        found[name] = parts[0]
    if set(found) != set(INPUT_FILES):
        missing = sorted(set(INPUT_FILES) - set(found))
        extra = sorted(set(found) - set(INPUT_FILES))
        raise SystemExit(f"manifest must name exactly the twenty inputs; missing {missing}, "
                         f"unexpected {extra}")
    return found


def verify_admission_figures(record: Mapping[str, Any], expected: Mapping[str, Any]
                             ) -> dict[str, Any]:
    """Section 2: the figures frozen from the admission run must be set and equal the rebuilt
    ones (grid hash, performance counts, per-fund coverage and eligibility dates)."""
    if set(expected) != set(PINNED_ADMISSION):
        raise SystemExit(f"frozen admission figures must name exactly {sorted(PINNED_ADMISSION)}")
    rebuilt = admission_figures(record)
    for key in PINNED_ADMISSION:
        if expected[key] is None:
            raise SystemExit(f"frozen admission figure {key} is unset; refusing to compute "
                             "anything")
        if expected[key] != rebuilt[key]:
            raise SystemExit(f"admission figure {key} {rebuilt[key]!r} differs from the frozen "
                             f"value {expected[key]!r}")
    return rebuilt


def admission_figures(record: Mapping[str, Any]) -> dict[str, Any]:
    cal = record["calendar"]
    return {
        "session_list_sha256": cal["session_list_sha256"],
        "performance_first": cal["performance_first"],
        "performance_sessions": cal["performance_sessions"],
        "performance_daily_intervals": cal["performance_daily_intervals"],
        "coverage": {t: {k: f["coverage"][k] for k in COVERAGE_FIGURES}
                     for t, f in record["funds"].items()},
    }


# ============================================================================ data (items 2, 3)
#
# Everything in this section is data admission: hashes and source metadata, calendar membership
# and coverage, duplicate/missing/null/invalid observations and bar validity, the total-return
# rebuild and its guards, first observed sessions, coverage-based eligibility dates, event
# reconciliation, DTB3 coverage and the canonical calendar. Nothing here computes a breakout,
# ATR, ranking, position, funding quantity, return, metric or gate (item 18).

FIELDS = ("open", "high", "low", "close", "adjclose")


@dataclass
class RawBars:
    """Every source bar on or before the cap, read before the shared loader drops anything."""

    ticker: str
    file: str
    dates: list[date]
    values: dict[str, list[float | None]]  # FIELDS -> per bar
    dividends: list[tuple[date, float]]
    splits: list[tuple[date, str]]
    cap: dict[str, Any]

    def is_null(self, k: int) -> bool:
        return any(self.values[f][k] is None for f in FIELDS)

    def loader_dates(self) -> list[date]:
        """The bars the shared docs/22 loader keeps: close and adjusted close not null."""
        return [d for k, d in enumerate(self.dates)
                if self.values["close"][k] is not None and self.values["adjclose"][k] is not None]


def _raw_value(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        return math.nan
    return float(value)


def read_raw_bars(path: Path, ticker: str, cap: date = CAP_DATE) -> RawBars:
    """Parse the Yahoo chart file directly (UTC session dates as docs/23 item 1). Timestamps and
    the five arrays are checked for equal length before anything is filtered (item 2); then every
    bar, dividend and split after the cap is dropped and recorded."""
    if not path.is_file():
        raise SystemExit(f"{ticker}: input file missing at {path}")
    try:
        result = json.loads(path.read_text())["chart"]["result"][0]
        symbol = result["meta"]["symbol"]
        stamps = list(result["timestamp"])
        quote = result["indicators"]["quote"][0]
        arrays = {f: list(quote[f]) for f in ("open", "high", "low", "close")}
        arrays["adjclose"] = list(result["indicators"]["adjclose"][0]["adjclose"])
        events = result.get("events") or {}
        div_entries = list((events.get("dividends") or {}).values())
        split_entries = list((events.get("splits") or {}).values())
        dividends = [(datetime.fromtimestamp(v["date"], tz=UTC).date(), float(v["amount"]))
                     for v in div_entries]
        splits = [(datetime.fromtimestamp(v["date"], tz=UTC).date(), str(v["splitRatio"]))
                  for v in split_entries]
    except (OSError, OverflowError, ValueError, KeyError, IndexError, TypeError) as exc:
        raise SystemExit(f"{ticker}: {path.name} is not a Yahoo chart file the loader can read"
                         f" ({exc!r})") from None
    if symbol != ticker:
        raise SystemExit(f"{ticker}: {path.name} holds symbol {symbol!r}")
    lengths = {f: len(v) for f, v in arrays.items()}
    if any(n != len(stamps) for n in lengths.values()):
        raise SystemExit(f"{ticker}: timestamp ({len(stamps)}) and price array lengths "
                         f"{lengths} differ")
    try:
        dates = [datetime.fromtimestamp(ts, tz=UTC).date() for ts in stamps]
    except (OverflowError, ValueError, TypeError, OSError) as exc:
        raise SystemExit(f"{ticker}: unreadable timestamp ({exc!r})") from None
    keep = [k for k, d in enumerate(dates) if d <= cap]
    dropped = [d for d in dates if d > cap]
    return RawBars(
        ticker=ticker, file=path.name,
        dates=[dates[k] for k in keep],
        values={f: [_raw_value(arrays[f][k]) for k in keep] for f in FIELDS},
        dividends=sorted((d, a) for d, a in dividends if d <= cap),
        splits=sorted((d, r) for d, r in splits if d <= cap),
        cap={"file": path.name, "cap": cap.isoformat(), "kept": len(keep),
             "dropped": len(dropped),
             "first_dropped": min(dropped).isoformat() if dropped else None,
             "last_dropped": max(dropped).isoformat() if dropped else None,
             "dividends_dropped": sum(d > cap for d, _ in dividends),
             "splits_dropped": sum(d > cap for d, _ in splits)},
    )


def check_raw_bars(raw: RawBars) -> dict[str, Any]:
    """Order, duplicate sessions, duplicate dividend dates, and invalid values (each stops); a
    non-null value that is not finite and positive is invalid wherever it appears. Null bars are
    recorded here and become a fault only on a required session (``check_coverage``)."""
    t = raw.ticker
    if not raw.dates:
        raise SystemExit(f"{t}: no bars on or before the cap")
    seen: set[date] = set()
    for k, d in enumerate(raw.dates):
        if d in seen:
            raise SystemExit(f"{t}: duplicate session {d}")
        if k and d < raw.dates[k - 1]:
            raise SystemExit(f"{t}: bar dated {d} is out of order")
        seen.add(d)
    div_days = [d for d, _ in raw.dividends]
    if len(div_days) != len(set(div_days)):
        raise SystemExit(f"{t}: two dividend entries on one date; the loader keeps only one")
    for f in FIELDS:
        for k, v in enumerate(raw.values[f]):
            if v is not None and not (math.isfinite(v) and v > 0):
                raise SystemExit(f"{t}: invalid {f} {v} on {raw.dates[k]}")
    for d, amount in raw.dividends:
        if not (math.isfinite(amount) and amount > 0):
            raise SystemExit(f"{t}: invalid dividend amount {amount} on {d}")
    nulls = [d for k, d in enumerate(raw.dates) if raw.is_null(k)]
    return {
        "source_bars": len(raw.dates),
        "first_observed_session": raw.dates[0].isoformat(),
        "last_observed_session": raw.dates[-1].isoformat(),
        "null_bars": len(nulls),
        "null_bar_dates": [d.isoformat() for d in nulls],
        "dividend_entries": len(raw.dividends),
        "split_entries": [[d.isoformat(), r] for d, r in raw.splits],
    }


def check_coverage(raw: RawBars, grid: Sequence[date]) -> dict[str, Any]:
    """Item 2 for one fund. Required sessions: every grid session from the fund's raw first
    observed session (nulls included) through the cap. Each required bar has finite positive
    open, high, low, close and adjusted close with low <= min(open, close) <= max(open, close)
    <= high. A bar or an ex-date inside the grid range off the grid stops; nothing is filled,
    repaired or deleted. Observations before the first grid session are not required."""
    t = raw.ticker
    grid_set = set(grid)
    lo, hi = grid[0], grid[-1]
    for d in raw.dates:
        if lo <= d <= hi and d not in grid_set:
            raise SystemExit(f"{t}: bar dated {d} inside the grid range is not a grid session")
    for d, _ in raw.dividends:
        if lo <= d <= hi and d not in grid_set:
            raise SystemExit(f"{t}: dividend ex-date {d} inside the grid range has no grid "
                             "session")
    first = raw.dates[0]
    pos = {d: k for k, d in enumerate(raw.dates)}
    required = [d for d in grid if d >= first]
    if not required:
        raise SystemExit(f"{t}: first observed session {first} is after the grid")
    for d in required:
        k = pos.get(d)
        if k is None:
            raise SystemExit(f"{t}: missing required session {d}")
        if raw.is_null(k):
            raise SystemExit(f"{t}: null value on required session {d} (a missing session)")
        o, h, low, c = (raw.values[f][k] for f in ("open", "high", "low", "close"))
        assert o is not None and h is not None and low is not None and c is not None
        if not low <= min(o, c) <= max(o, c) <= h:
            raise SystemExit(f"{t}: invalid bar on {d}: open {o}, high {h}, low {low}, "
                             f"close {c}")
    first_index = grid.index(required[0])
    eligible = first_index + WARMUP_SESSIONS
    return {
        "first_observed_session": first.isoformat(),
        "first_grid_session": required[0].isoformat(),
        "required_grid_sessions": len(required),
        "valid_on_required_sessions": len(required),
        "pre_inception_grid_sessions": first_index,
        "observations_before_first_grid_session": sum(d < lo for d in raw.dates),
        # item 5 / item 18: eligibility from coverage alone (200 own valid grid sessions)
        "first_eligible_session": grid[eligible].isoformat() if eligible < len(grid) else None,
    }


def shared_series(raw: RawBars, path: Path, cap: date = CAP_DATE) -> cb.PriceSeries:
    """The docs/22 loader plus the docs/23 cap; it must agree with our own raw read."""
    series, _ = ro.load_yahoo_capped(path, cap)
    if series.dates != raw.loader_dates():
        raise SystemExit(f"{raw.ticker}: shared loader and raw read disagree on the sessions")
    return series


def check_grid(market: ro.Market, params: Params = FROZEN) -> dict[str, Any]:
    """Item 2: the rebuilt QQQ/SPY grid must equal the canonical figures, else stop. The
    performance figures are recorded (section 2: frozen from the admission run)."""
    dates, g = market.dates, params.grid
    if dates[0] != g.first or dates[-1] != g.last or len(dates) != g.sessions:
        raise SystemExit(
            f"session grid: first {dates[0]}, last {dates[-1]}, {len(dates)} sessions; "
            f"expected {g.first}, {g.last}, {g.sessions}")
    s0, e = ro.performance_bounds(dates, params.overlay)
    return {
        "first": dates[0].isoformat(), "last": dates[-1].isoformat(), "sessions": len(dates),
        "performance_first": dates[s0].isoformat(), "performance_last": dates[e].isoformat(),
        "performance_sessions": e - s0 + 1, "performance_daily_intervals": e - s0,
        "session_list_sha256": rsr.calendar_sha256(dates),
        "session_list_hash_convention": "sha256 of ISO dates joined by '\\n', UTF-8",
    }


@dataclass
class EtfMarket:
    """The aligned grid. ``base`` is the docs/23 QQQ/SPY Market (QQQ and SPY total-return levels
    and the DTB3 cash factors); ``bars`` the nineteen funds' raw split-adjusted bars on the grid
    in the registered order, with their ex-date dividends."""

    base: ro.Market
    bars: dict[str, FundBars]
    first_observed: dict[str, date]

    @property
    def dates(self) -> list[date]:
        return self.base.dates


def load_and_check(data: Path, sectors: Path, etfs: Path, params: Params = FROZEN,
                   record: dict[str, Any] | None = None) -> EtfMarket:
    """All of item 2, the item 3 guards, the DTB3 start and the grid; fills ``record`` as it goes
    so that a stop still leaves the checks done so far. Stops before any strategy code."""
    rec: dict[str, Any] = {} if record is None else record
    paths = input_paths(data, sectors, etfs)
    cap = CAP_DATE
    funds: dict[str, dict[str, Any]] = {}
    rec["funds"] = funds
    raws: dict[str, RawBars] = {}
    for t in FUNDS:
        raw = read_raw_bars(paths[f"{t}.json"], t, cap)
        raws[t] = raw
        funds[t] = {"cap": raw.cap, "source": check_raw_bars(raw)}
    q = shared_series(raws[QQQ], paths["QQQ.json"], cap)
    s = shared_series(raws[SPY], paths["SPY.json"], cap)
    rates, dtb3_cap = ro.load_dtb3_capped(paths["DTB3.csv"], cap)
    rec["dtb3"] = {"cap": asdict(dtb3_cap)}
    qs_market, qs_checks = ro.check_and_align(q, s, rates, params.overlay)
    rec["calendar"] = check_grid(qs_market, params)
    rec["calendar"]["sessions_outside_common_grid"] = qs_checks["grid"][
        "sessions_outside_common_grid"]
    grid = qs_market.dates
    rec["dtb3"].update(rsr.dtb3_record(rates, grid))
    pos = {d: i for i, d in enumerate(grid)}
    bars: dict[str, FundBars] = {}
    first_observed: dict[str, date] = {}
    for t in FUNDS:
        raw = raws[t]
        funds[t]["coverage"] = check_coverage(raw, grid)
        series = q if t == QQQ else s if t == SPY else shared_series(raw, paths[f"{t}.json"], cap)
        if t in (QQQ, SPY):
            funds[t]["tr_guards"] = qs_checks[t]
            tr = None
        else:
            tr, funds[t]["tr_guards"] = rsr.fund_total_return(series)
        if t == params.event_fund:
            assert tr is not None
            funds[t]["event_record"] = rsr.event_record(series, tr, params.event_window)
        first_index = grid.index(date.fromisoformat(funds[t]["coverage"]["first_grid_session"]))
        values = {f: [math.nan] * len(grid) for f in ("open", "high", "low", "close")}
        rawpos = {d: k for k, d in enumerate(raw.dates)}
        for i in range(first_index, len(grid)):
            k = rawpos[grid[i]]
            for f in values:
                v = raw.values[f][k]
                assert v is not None  # checked by check_coverage
                values[f][i] = v
        sdx = {d: k for k, d in enumerate(series.dates)}
        for i in range(first_index, len(grid)):  # the loader's close is the same close
            if series.close[sdx[grid[i]]] != values["close"][i]:
                raise SystemExit(f"{t}: loader close differs from the raw close on {grid[i]}")
        divs = {pos[d]: a for d, a in series.dividends.items()
                if d in pos and pos[d] >= first_index}
        bars[t] = FundBars(values["open"], values["high"], values["low"], values["close"],
                           divs, first_index)
        first_observed[t] = raw.dates[0]
    rec["status_after_checks"] = "all data checks passed"
    return EtfMarket(qs_market, bars, first_observed)


# ============================================================================ admission mode


ADMISSION_NOTE = (
    "Data admission only (docs/26 item 18, section 4). Coverage-based eligibility dates are "
    "recorded. No breakout, ATR, ranking, position, funding quantity, portfolio value, Sharpe, "
    "drawdown or gate figure is computed or shown. A failed admission is a data fault, not a "
    "failure of the strategy screen; a correction or a further attempt needs a two-model "
    "amendment."
)


def _json_default(x: Any) -> Any:
    if isinstance(x, Decimal):
        return float(x)
    if isinstance(x, date):
        return x.isoformat()
    raise TypeError(f"not JSON serialisable: {type(x)}")


def _write(out: Path, payload: Mapping[str, Any]) -> None:
    out.write_text(json.dumps(payload, indent=1, default=_json_default))


def admit(data: Path, sectors: Path, etfs: Path, manifest: Path, out: Path,
          params: Params = FROZEN) -> dict[str, Any]:
    """Validate the twenty files against the manifest and write the data record only. Calls
    the pinning and data sections only. A stop writes a retained DATA_FAULT record and re-raises
    (non-zero exit)."""
    record: dict[str, Any] = {
        "generated_utc": datetime.now(tz=UTC).isoformat(timespec="seconds"),
        "mode": "admission",
        "registration": REGISTRATION,
        "note": ADMISSION_NOTE,
        "status": "IN_PROGRESS",
        "manifest": {"file": manifest.name},
        "code_blobs": code_blob_record(),
    }
    checks: dict[str, Any] = {}
    record["data_checks"] = checks
    try:
        expected = read_manifest(manifest)
        record["manifest"]["sha256"] = rsr.file_sha256(manifest)
        record["inputs"] = verify_inputs(input_paths(data, sectors, etfs), expected, "manifest")
        load_and_check(data, sectors, etfs, params, checks)
        record["frozen_figures_for_pinning"] = admission_figures(checks)
    except SystemExit as stop:
        record["status"] = "DATA_FAULT"
        record["fault"] = str(stop.code)
        _write(out, record)
        raise
    record["status"] = "ADMITTED"
    _write(out, record)
    return record


# ============================================================================ comparators (15)


@dataclass
class BuyAndHold:
    """A comparator: the docs/23 curve (gated levels) and its tax inventory in USD."""

    name: str
    levels: list[float]
    tax: TaxInventory
    final_value: Decimal
    final_cash: Decimal
    costs: Decimal
    executions: list[dict[str, Any]]


BH_LEVEL_TOLERANCE = 1e-12  # our replay vs the docs/23 simulate(), as C1


def buy_and_hold(market: EtfMarket, asset: str, s0: int, e: int, params: Params = FROZEN
                 ) -> BuyAndHold:
    """Item 15 and item 4: pre-trade 1.0 at s0, buy 100 % at that close with 10 bp, never trade
    again; the levels are the docs/23 ``run_design`` curve. The replay on the docs/23 ``Book``
    and ``rebalance`` supplies the holding for the tax inventory and must equal that curve."""
    docs23 = ro.run_design(market.base, f"BH-{asset}", s0, e, params.overlay)
    book = ro.Book({asset: 0.0}, 1.0, {asset: 0.0})
    res = ro.rebalance(book, market.base, s0, {asset: 1.0}, params.overlay.cost)
    replay = [1.0]
    for i in range(s0 + 1, e + 1):
        book.cash *= market.base.cash[i]
        replay.append(book.total(market.base, i))
    if len(replay) != len(docs23.levels) or any(
            abs(a - b) > BH_LEVEL_TOLERANCE * max(1.0, abs(b))
            for a, b in zip(replay, docs23.levels, strict=True)):
        raise SystemExit(f"BH-{asset}: ledger replay differs from the docs/23 curve")
    init = Decimal(params.initial_equity)
    bars = market.bars[asset]
    tax = TaxInventory()
    notional, cost = Decimal(res.notional) * init, Decimal(res.cost) * init
    shares = notional / Decimal(bars.close[s0])
    dates = market.dates
    tax.buy(asset, dates[s0], shares, notional + cost, "BUY_AND_HOLD")
    for i in range(s0 + 1, e + 1):
        div = bars.dividends.get(i)
        if div:
            held = tax.shares(asset)
            amount = held * Decimal(div)
            tax.reinvest(asset, dates[i], amount, amount / Decimal(bars.close[i]), held)
    final = Decimal(docs23.levels[-1]) * init
    cash = Decimal(book.cash) * init
    value = tax.shares(asset) * Decimal(bars.close[e])
    if abs(value + cash - final) > RECONCILE_TOLERANCE * max(Decimal(1), final):
        raise SystemExit(f"BH-{asset}: tax lots + cash do not equal the final value")
    return BuyAndHold(f"BH-{asset}", list(docs23.levels), tax, final, cash, cost,
                      [{"date": dates[s0].isoformat(), "target": {asset: 1.0},
                        "notional": notional, "cost": cost}])


# ============================================================================ tax stresses (17)

TAX_ROWS = rsr.TAX_ROWS  # FLAT_23_8, ST37_LT23_8, ST37_LT23_8_NONQUALIFIED (as docs/25)
TAX_DISCLOSURE = (
    "Hypothetical stress schedules from the W-10 code, reported, not a gate. They are not an "
    "estimate of anyone's tax liability. The ST37_LT23_8 row treats every distribution as "
    "qualified (an assumption, optimistic for the bond funds TLT, IEF and LQD, for IYR and for "
    "the higher-yield funds) and ST37_LT23_8_NONQUALIFIED treats every one as non-qualified; "
    "together they show the sensitivity to the two extreme classifications, not a verified "
    "classification. Wash sales are not modelled (W-10 convention). A corporate event is taxed "
    "as the source represents it: a dividend entry is a distribution, a split entry is not "
    "taxable (the XLF September 2016 event, as docs/25). Amounts are in units of the initial "
    "equity (1.0 = USD 100,000). The terminal liquidation is hypothetical, confined to this "
    "stress, done once with its cost and the terminal-year tax charged once; the strategy "
    "curve keeps its OPEN positions marked."
)


@dataclass(frozen=True)
class TaxSubject:
    """What a tax row needs from a portfolio, in USD."""

    name: str
    tax: TaxInventory
    final_value: Decimal
    final_cash: Decimal
    terminal_close: Mapping[str, Decimal]
    trading_costs: Decimal


def tax_ledger(subject: TaxSubject, qualified: bool, unit: Decimal) -> ce.TaxLedger:
    """The W-10 ledger in units of the initial equity (W-10 and the flows are linear)."""
    led = subject.tax
    return ce.TaxLedger(
        realised=tuple(ce.RealisedLot(s["acquired"], s["date"], s["basis"] / unit,
                                      s["proceeds"] / unit) for s in led.sales),
        open_lots=tuple(ce.OpenLot(o["acquired"], o["basis"] / unit, o["value"] / unit)
                        for o in led.open_lots(subject.terminal_close)),
        distributions=tuple(ce.Distribution(d["date"], d["amount"] / unit, qualified)
                            for d in led.distributions),
        cash_interest=tuple(ce.CashInterest(c["date"], c["amount"] / unit)
                            for c in led.cash_interest),
    )


def tax_row(subject: TaxSubject, schedule: ce.TaxSchedule, qualified: bool, start: date,
            terminal: date, unit: Decimal) -> dict[str, Any]:
    ledger = tax_ledger(subject, qualified, unit)
    sim = ce.simulate_taxes(ledger, schedule, terminal)
    wealth = subject.final_value / unit
    cash = subject.final_cash / unit
    if abs(sim.liquidation_value + cash - wealth) > RECONCILE_TOLERANCE * max(Decimal(1),
                                                                              wealth):
        raise SystemExit(f"{subject.name}: open lots + cash do not reconcile to the final value")
    flows, after = rsr.investor_flows(start, terminal, wealth, sim)
    mwr = ce.money_weighted_return(flows)
    last = sim.years[-1] if sim.years else None
    return {
        "schedule": schedule.name,
        "distributions_qualified": qualified,
        "pre_tax_ending_value": float(wealth),
        "hypothetical_liquidations": 1,
        "liquidated_open_lots": len(ledger.open_lots),
        "terminal_proceeds_after_liquidation_cost_and_terminal_tax": float(after),
        "annual_tax_payments": [{"year": y.year, "paid_on": y.paid_on.isoformat(),
                                 "tax": float(y.tax)} for y in sim.years],
        "years": [{"year": y.year, "short_term_taxable": float(y.short_term_taxable),
                   "long_term_taxable": float(y.long_term_taxable),
                   "qualified_distributions": float(y.qualified_distributions),
                   "ordinary_distributions": float(y.ordinary_distributions),
                   "cash_interest": float(y.cash_interest), "tax": float(y.tax),
                   "short_term_carryforward": float(y.short_term_carryforward),
                   "long_term_carryforward": float(y.long_term_carryforward)}
                  for y in sim.years],
        "total_tax_paid": float(sim.total_tax),
        "trading_costs": float(subject.trading_costs / unit),
        "liquidation_cost": float(sim.liquidation_cost),
        "total_trading_and_liquidation_costs": float(subject.trading_costs / unit
                                                     + sim.liquidation_cost),
        "realised_gains": rsr._realised_by_character(ledger, terminal),
        "unused_loss_carryforward": {
            "short_term": float(last.short_term_carryforward) if last else 0.0,
            "long_term": float(last.long_term_carryforward) if last else 0.0,
        },
        "investor_flows": [[d.isoformat(), float(a)] for d, a in flows],
        "money_weighted_return": {
            "status": mwr.status.value, "rate": mwr.rate,
            "unavailable_reason": None if mwr.rate is not None else mwr.reason,
            "roots": list(mwr.roots), "sign_changes": mwr.sign_changes,
            "convention": "W-10: Actual/365, root bracket -99 % .. +1,000 %, unique root",
        },
    }


def tax_report(subjects: Sequence[TaxSubject], start: date, terminal: date, unit: Decimal
               ) -> dict[str, Any]:
    rows: dict[str, dict[str, Any]] = {}
    for row_name, schedule, qualified in TAX_ROWS:
        row = {s.name: tax_row(s, schedule, qualified, start, terminal, unit) for s in subjects}
        q = row["BH-QQQ"]["money_weighted_return"]["rate"]
        for name, item in row.items():
            r = item["money_weighted_return"]["rate"]
            if r is None or q is None:
                who = name if r is None else "BH-QQQ"
                item["mwr_gap_to_BH-QQQ"] = None
                item["mwr_gap_unavailable_reason"] = f"{who} money-weighted return unavailable"
            else:
                item["mwr_gap_to_BH-QQQ"] = r - q
        rows[row_name] = row
    return {"disclosure": TAX_DISCLOSURE, "terminal_date": terminal.isoformat(),
            "liquidation_cost_rate": float(ce.LIQUIDATION_COST_RATE), "rows": rows}


# ============================================================================ study (15-17)


def stage2_inputs(market: EtfMarket, params: Params = FROZEN) -> Stage2Inputs:
    return Stage2Inputs(
        dates=market.dates,
        qqq_level=market.base.tr[QQQ],
        qqq_close=market.bars[QQQ].close,
        factors=market.base.cash,
        closes={t: b.close for t, b in market.bars.items()},
        dividends={t: b.dividends for t, b in market.bars.items()},
        initial_equity=Decimal(params.initial_equity),
    )


def _curve_json(levels: Sequence[float], ev: ro.Evaluated) -> dict[str, Any]:
    return {"full": asdict(ev.full), "sub_windows": {k: asdict(v) for k, v in ev.sub.items()},
            "final_level": levels[-1], "sessions": len(levels)}


def _date(dates: Sequence[date], i: int | None) -> str | None:
    return None if i is None or i >= len(dates) else dates[i].isoformat()


def study(market: EtfMarket, params: Params = FROZEN) -> dict[str, Any]:
    dates = market.dates
    s0, e = ro.performance_bounds(dates, params.overlay)
    unit = Decimal(params.initial_equity)
    sleeve = run_sleeve(market.bars, market.base.cash, s0, e, capital=params.initial_equity)
    ts = reconstruct(sleeve, stage2_inputs(market, params))
    bh = {a: buy_and_hold(market, a, s0, e, params) for a in (QQQ, SPY)}
    levels = {"TS": ts.levels(), "BH-QQQ": bh[QQQ].levels, "BH-SPY": bh[SPY].levels,
              "TS stage 1 (diagnostic)": sleeve.levels()}
    ev = {name: ro.evaluate(market.base, s0, lv, params.overlay) for name, lv in levels.items()}
    gate = ro.gates(ev["TS"], ev["BH-QQQ"], params.overlay)
    gate["signed_distance_from_threshold"] = rsr.gate_distances(gate)
    terminal_close = {t: Decimal(b.close[e]) for t, b in market.bars.items()}
    last = ts.marks[-1]
    subjects = [
        TaxSubject("TS", ts.tax, last.equity, last.settled_cash + last.pending_cash,
                   terminal_close, ts.costs()),
        *(TaxSubject(b.name, b.tax, b.final_value, b.final_cash, terminal_close, b.costs)
          for b in bh.values()),
    ]
    k = {i: dates[i].isoformat() for i in range(s0, e + 1)}
    out: dict[str, Any] = {
        "performance": {"start": dates[s0].isoformat(), "end": dates[e].isoformat(),
                        "sessions": e - s0 + 1,
                        "years": (dates[e] - dates[s0]).days / ro.DAYS_PER_YEAR},
        "warmup": {t: {"first_observed_session": market.first_observed[t].isoformat(),
                       "first_eligible_session": _date(dates, w.first_eligible),
                       "first_actual_signal": _date(dates, w.first_signal)}
                   for t, w in sleeve.warmup.items()},
        "curves": {name: _curve_json(lv, ev[name]) for name, lv in levels.items()},
        "gates_vs_BH-QQQ": gate,
        "diagnostics_note": ("BH-SPY and the stage-1 curve are diagnostics: no gate, route or "
                             "slot is computed against or from them"),
        "start_convention": {"pre_trade_level": 1.0,
                             "TS_s0_post_trade_equity": ts.s0_post_trade_equity,
                             "initial_equity": params.initial_equity},
        "stage1": {
            "position_id_convention": "'<fund>:<grid index of the entry session>'",
            "fills": [{"date": k[f.session], "position_id": f.position_id,
                       "symbol": f.symbol, "side": f.side, "requested_quantity": f.quantity,
                       "raw_price": f.price, "cost_inclusive_price": f.cost_inclusive_price,
                       "reason": f.reason} for f in sleeve.fills],
            "trades": [t | {"exit_date": k[t["exit_index"]]} for t in sleeve.trades],
            "distributions": [asdict(d) | {"date": k[d.session]}
                              for d in sleeve.distributions],
            "open_positions_at_end": sorted(sleeve.quantities[e]),
            "final_signals_not_traded": sleeve.final_signals_not_traded,
        },
        "stage2": {
            "events": [asdict(x) for x in ts.events],
            "entries": [x | {"date": k[x["session"]]} for x in ts.entries],
            "unfilled_provisional_orders": ts.unfilled_orders,
            "funding": ts.funding,
            "distributions": ts.distributions,
            "costs": {"funding_sales": ts.costs(cs.EventKind.QQQ_SELL),
                      "core_reinvestment": ts.costs(cs.EventKind.QQQ_BUY),
                      "satellite": ts.costs(cs.EventKind.SLEEVE_BUY, cs.EventKind.SLEEVE_SELL),
                      "total": ts.costs()},
            "gross_qqq_exposure": ts.gross_qqq,
            "daily_marks": [asdict(m) | {"equity": m.equity} for m in ts.marks],
            "daily_reconciliations": ts.reconciliations,
            "open_positions_at_end": "OPEN, marked; no closing trade (item 16)",
        },
        "lot_ledgers": {s.name: {"purchases": s.tax.purchases, "sales": s.tax.sales,
                                 "distributions": s.tax.distributions,
                                 "cash_interest": s.tax.cash_interest,
                                 "open_lots_at_end": s.tax.open_lots(terminal_close)}
                        for s in subjects},
        "tax_stresses": tax_report(subjects, dates[s0], dates[e], unit),
        "multiplicity": {"designs_tested": 1, "design": "TS", "passed": gate["pass"],
                         "all_attempts_retained": True,
                         "note": "exploratory historical screen, not a significance claim"},
    }
    out["summary"] = render_summary(out)
    return out


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:.2f} %"


def _num(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.3f}"


def render_summary(out: Mapping[str, Any]) -> str:
    perf, g = out["performance"], out["gates_vs_BH-QQQ"]
    lines = [f"ETF trend satellite TS (docs/26), performance {perf['start']} to {perf['end']}; "
             "one design, one attempt, retained whatever the result."]
    for name, row in out["curves"].items():
        f = row["full"]
        lines.append(f"{name}: Sharpe {_num(f['sharpe'])}, max drawdown "
                     f"{_pct(f['max_drawdown'])}, CAGR {_pct(f['cagr'])}.")
    lines.append(f"Gates vs BH-QQQ: Sharpe {g['sharpe']['pass']}, drawdown "
                 f"{g['max_drawdown']['pass']}, CAGR {g['cagr']['pass']}, sub-windows "
                 f"{g['sub_windows']['pass']}; PASS {g['pass']}.")
    for row_name, row in out["tax_stresses"]["rows"].items():
        parts = []
        for name, item in row.items():
            m = item["money_weighted_return"]
            parts.append(f"{name} {_pct(m['rate'])}" if m["rate"] is not None
                         else f"{name} unavailable ({m['unavailable_reason']})")
        lines.append(f"After-tax MWR {row_name}: " + ", ".join(parts) + ".")
    lines.append(TAX_DISCLOSURE)
    lines.append(ro.CASH_DISCLOSURE)
    lines.append(DISTRIBUTION_DISCLOSURE)
    return "\n".join(lines)


DISTRIBUTION_DISCLOSURE = (
    "Satellite distributions are recognised as settled cash at the ex-date close. Actual "
    "distribution payment dates may be later, so the research model can make distribution cash "
    "available for reinvestment earlier than an executable account would receive it (docs/26 "
    "item 12, R2). The close-based QQQ funding sale is an idealised research execution "
    "convention and does not establish manual executability (item 13)."
)


def parameters_json(params: Params = FROZEN) -> dict[str, Any]:
    o = params.overlay
    return {
        "cap_date": CAP_DATE.isoformat(),
        "universe": list(FUNDS),
        "grid": {k: (v.isoformat() if isinstance(v, date) else v)
                 for k, v in asdict(params.grid).items()},
        "performance_start": list(o.performance_start),
        "performance_end": list(o.performance_end),
        "sub_windows": [[n, list(a), list(b)] for n, a, b in o.sub_windows],
        "breakout": BREAKOUT, "channel": CHANNEL, "atr": ATR_SESSIONS,
        "initial_stop_atr": INITIAL_ATR, "trail_atr": TRAIL_ATR, "risk": RISK,
        "notional_cap": NOTIONAL_CAP, "max_positions": MAX_POSITIONS, "sma": SMA_SESSIONS,
        "rank_sessions": RANK_SESSIONS, "warmup_sessions": WARMUP_SESSIONS,
        "cost_per_side": o.cost, "initial_equity": params.initial_equity,
        "annualisation": o.annualisation, "sharpe_margin": o.sharpe_margin,
        "drawdown_ratio": o.drawdown_ratio, "cagr_margin": o.cagr_margin,
        "sub_window_sharpe_margin": o.sub_window_sharpe_margin,
        "event_fund": params.event_fund,
        "event_window": [d.isoformat() for d in params.event_window],
        "liquidation_cost_rate": float(ce.LIQUIDATION_COST_RATE),
    }


# ============================================================================ run mode


def run(data: Path, sectors: Path, etfs: Path, out: Path, params: Params = FROZEN, *,
        expected_inputs: Mapping[str, str | None] = PINNED_INPUT_SHA256,
        expected_blobs: Mapping[str, str | None] = PINNED_CODE_BLOBS,
        expected_admission: Mapping[str, Any] = PINNED_ADMISSION) -> dict[str, Any]:
    """The single registered run. Pins first, then every data check and the frozen admission
    figures, then the strategy. Any stop is written to ``out`` as a retained STOPPED record and
    re-raised (non-zero exit)."""
    generated = datetime.now(tz=UTC).isoformat(timespec="seconds")
    checks: dict[str, Any] = {}
    stage = "pinning"
    try:
        blobs = verify_code_blobs(expected_blobs)
        inputs = verify_inputs(input_paths(data, sectors, etfs), expected_inputs)
        for key in PINNED_ADMISSION:  # refuse before reading any data while a figure is unset
            if expected_admission.get(key) is None:
                raise SystemExit(f"frozen admission figure {key} is unset; refusing to compute "
                                 "anything")
        stage = "data checks"
        market = load_and_check(data, sectors, etfs, params, checks)
        frozen = verify_admission_figures(checks, expected_admission)
        stage = "strategy"
        body = study(market, params)
    except SystemExit as stop:
        _write(out, {"generated_utc": generated, "mode": "run", "registration": REGISTRATION,
                     "status": "STOPPED", "stage": stage, "stop": str(stop.code),
                     "data_checks": checks if stage != "pinning" else {}})
        raise
    result = {
        "generated_utc": generated,
        "mode": "run",
        "registration": REGISTRATION,
        "status": "COMPLETED",
        "inputs": {"files": inputs, "code_blobs": blobs, "executed_blobs": code_blob_record(),
                   "frozen_admission_figures": frozen,
                   "parameters": parameters_json(params),
                   "cash_disclosure": ro.CASH_DISCLOSURE},
        "data_checks": checks,
        **body,
    }
    _write(out, result)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", type=Path, required=True,
                        help="dir with QQQ.json, SPY.json, DTB3.csv")
    parser.add_argument("--sectors", type=Path, required=True,
                        help="dir with the nine sector files XLB ... XLY")
    parser.add_argument("--etfs", type=Path, required=True,
                        help="dir with DIA, IWM, EFA, EEM, TLT, IEF, LQD, IYR")
    parser.add_argument("--out", type=Path, required=True, help="output JSON path")
    parser.add_argument("--admit", action="store_true",
                        help="data admission only (docs/26 item 18, section 4)")
    parser.add_argument("--manifest", type=Path,
                        help="admission: file of '<sha256>  <file name>' lines")
    args = parser.parse_args(argv)
    if args.admit != (args.manifest is not None):
        parser.error("--admit and --manifest go together, and only in admission mode")
    if args.admit:
        record = admit(args.data, args.sectors, args.etfs, args.manifest, args.out)
        print(f"admission {record['status']}: {args.out}")
        return 0
    result = run(args.data, args.sectors, args.etfs, args.out)
    print(result["summary"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
