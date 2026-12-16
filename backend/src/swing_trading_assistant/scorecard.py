"""Paper benchmark scorecard (T3c): Paper vs SPY, QQQ, 60/40 and T-bills.

Monthly email (IMMEDIATE class) on the first trading day of each month at
08:00 America/Los_Angeles, dedupe ``scorecard:{YYYY-MM}`` (the reported month),
and on demand via ``scripts/render_scorecard.py``.

Metrics per window (month-to-date and since Paper start):

* benchmark levels are total return (W-01a, ledger M-01): the split-adjusted,
  dividend-unadjusted closes with every cash distribution of the configured
  source (``BENCHMARK_DIVIDEND_SOURCE``, table ``benchmark_dividends``)
  reinvested at its ex-date close (``total_return.total_return_closes``). A
  symbol whose stored dividend fetch windows do not cover the window is
  total-return UNKNOWN for it (flagged; never silently price-only). The
  price-only figures stay available under ``<key>_price_only`` (SPY, QQQ,
  60/40, T-bill, ExpMatch);
* observed Paper equity ("Paper") is unchanged. "Paper + cash yield" (W-01b) is
  a separate hypothetical line: observed Paper plus an interest account that
  earns the T-bill (BIL total return) daily return on Paper's prior-close idle
  cash (equity minus invested value, carried over invested gaps); the interest
  account compounds at the same rate. It is never merged into "Paper";
* total return: last / first session close value - 1;
* 60/40: 60% SPY + 40% IEF, rebalanced at the first session close of each month
  (AGG if IEF bars are missing, UNKNOWN if both are missing);
* T-bills: BIL (UNKNOWN if missing);
* exposure-matched: each day, Paper's prior-close invested fraction in SPY and
  the rest in BIL (cash at 0% when BIL is missing, flagged);
* max drawdown (peak-to-trough on session closes);
* Sharpe: daily excess over BIL, annualized with sqrt(252) (rf = 0 when BIL is
  missing, flagged).

Running costs (W-01f, ledger M-07/N-05): not netted out of any return and not
mailed (owner decision 2026-09-28; owner-decisions "Email"). They are carried as
data in ``ScorecardFacts.costs`` (``Costs``): the fixed monthly figure from host
config ``RUNNING_COST_USD_MONTHLY`` / ``RUNNING_COST_AS_OF`` plus token cost for
the reported calendar month (UTC, up to ``as_of``) from ``model_usage`` priced
with ``MODEL_PRICE_TABLE_JSON``. Missing config or a missing price is UNKNOWN
(``None``), never 0. The token part is PARTIAL (a lower bound) when some model
attempts did not report usage, and the total inherits that status.

Data gaps (W-01c). ``score_window`` carries the last observed value over an
interior gap so the series still displays, but every gap is recorded as a
``SeriesGap`` (symbol, count, dates) on ``WindowScore.gaps`` and, merged over the
windows, on ``ScorecardFacts.data_gaps``. A terminal gap (no observed value on
the window's last session, so the last mark would be a carried, stale value)
makes that series' metrics UNKNOWN (``None``) for the window, and with it every
series derived from it (60/40 from SPY and bonds, ExpMatch from SPY and Paper).
A missing base close is UNKNOWN. Paper's invested value is a series of
its own ("invested"): a session with equity observed but no invested value is a
recorded gap whose weight is carried from the prior session, and a terminal one
makes ExpMatch UNKNOWN. Later eligibility code refuses incomplete sources through
this metadata.

Three outputs (W-01d), each its own dataclass on ``ScorecardFacts``. None of
them is a verdict word; the stop rule is expressed as flags.

* ``performance``: total return, max drawdown and Sharpe for Paper, QQQ, SPY,
  60/40, T-bill (BIL) and ExpMatch, since start and for the reported month, plus
  the Paper-minus-QQQ total-return gap in percentage points. Report only.
* ``safety_flags``: the four docs/19 §6 kill conditions as independent
  ``SafetyFlag`` values (``triggered`` True / False / None = UNKNOWN) with the
  inputs they were decided on. A missing input gives UNKNOWN, never False.
  A checkpoint that has not been reached yet is not a missing input: the
  rolling-6-month flag is False with ``checkpoints_reached`` in its inputs until
  two checkpoints exist. A checkpoint counts as reached from the scorecard's
  ``as_of`` date (the send slot), not from the last data session; a reached
  checkpoint whose window has no data at the checkpoint session is UNKNOWN,
  never False. Thresholds compare unrounded values; rounding is for display.
  Closed-trade R comes from the T6 exit comparison (``exit_comparison.py`` over
  ``paper_performance.py`` realized R multiples).
* ``eligibility``: placeholders with a fixed vocabulary that later rows fill in
  (W-06 Shadow generation program, W-10 capital).
  ``paper_eligibility`` takes a value from ``PAPER_ELIGIBILITY_VOCABULARY``:
  ``UNREGISTERED`` = no Shadow generation program is registered (today's only
  value; there is no such program and no date for one).
  ``capital_eligibility`` takes a value from ``CAPITAL_ELIGIBILITY_VOCABULARY``:
  ``UNKNOWN`` = no N-06 capital-eligibility result is wired in (W-10 inputs
  await T10), so nothing can be said either way (today's only value; never
  "none" or a pass).

The email is plain English for a non-expert, at most 14 lines, in this order:
the reported month vs QQQ in points; since start vs QQQ in points; the same-risk
SPY line; two labelled hypothetical lines (W-23): "If idle cash had earned
T-bills" (the W-01b series, month and since start) and "If the money not in
trades had been held in QQQ" (``scorecard_core_satellite``: the W-06
self-financing reconstruction on the Paper fills vs the same-calendar QQQ comparator; data on
``ScorecardFacts.core_satellite``, never in ``performance``, the safety flags or
eligibility), each "not available yet" when any input is missing; one line per
safety flag that is TRUE (none if none); the lab status
line (no Shadow generation registered, next formal review date); one plain
sentence only when a terminal gap leaves a displayed number unavailable. Gap
details, Sharpe, collection flags and the raw exit line stay in the computed facts
only (owner-decisions "Email": data flags are not mailed).

Pre-registered checkpoints (docs/19 §6): 3, 6 and 12 months from the Paper start
(first fill 2026-09-10): 2026-12-10, 2027-03-10, 2027-09-10.
"""

from __future__ import annotations

import calendar
import math
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from swing_trading_assistant.model_usage import (
    COST_KNOWN,
    COST_PARTIAL,
    MODEL_USAGE_BY_MODEL_SQL,
    RESERVED,
    ModelPrice,
    price_model_usage,
)
from swing_trading_assistant.owner_advice import is_trading_day
from swing_trading_assistant.persistence.benchmark_dividends import dividend_coverage
from swing_trading_assistant.persistence.research_dispositions import (
    ResearchDispositionSummary,
    collect_disposition_summary,
)
from swing_trading_assistant.scorecard_core_satellite import (
    CoreSatelliteLine,
    collect_sleeve_rows,
    core_satellite_line,
)
from swing_trading_assistant.total_return import TotalReturnError, total_return_closes

if TYPE_CHECKING:
    from swing_trading_assistant.config import Settings

LOS_ANGELES = ZoneInfo("America/Los_Angeles")
PAPER_START = date(2026, 9, 10)
CHECKPOINT_3M = date(2026, 12, 10)
CHECKPOINT_6M = date(2027, 3, 10)
CHECKPOINT_12M = date(2027, 9, 10)
CHECKPOINTS = (CHECKPOINT_3M, CHECKPOINT_6M, CHECKPOINT_12M)
BENCHMARK_SYMBOLS = ("SPY", "QQQ", "IEF", "AGG", "BIL")
SCORECARD_LOCAL_TIME = time(8, 0)
SCORECARD_GRACE = timedelta(days=3)
SCORECARD_NAMESPACE = uuid.UUID("0c4f3b7e-6f39-4a55-9d0e-3b1e2a7c5d11")
TRADING_DAYS = 252
MAX_BODY_LINES = 14
SUBJECT_PREFIX = "[Swing]"
UNKNOWN = "UNKNOWN"
# docs/19 §6 kill conditions (fixed; not tunable after seeing results).
ROLLING_BEHIND_POINTS = -3.0  # Paper minus QQQ, percentage points, rolling 6 months
ROLLING_BEHIND_CHECKPOINTS = 2  # consecutive checkpoints
AVERAGE_R_FLOOR = Decimal("-0.10")
AVERAGE_R_FLOOR_TRADES = 100
NO_EDGE_TRADES = 150
DRAWDOWN_EXCESS_POINTS = 0.08
# Eligibility vocabulary (placeholders; W-06 / W-10 extend these tuples).
PAPER_ELIGIBILITY_UNREGISTERED = "UNREGISTERED"
PAPER_ELIGIBILITY_VOCABULARY = (PAPER_ELIGIBILITY_UNREGISTERED,)
CAPITAL_ELIGIBILITY_UNKNOWN = UNKNOWN  # until the W-10 engine supplies evidence
CAPITAL_ELIGIBILITY_VOCABULARY = (CAPITAL_ELIGIBILITY_UNKNOWN,)

QueryRunner = Callable[[str, Mapping[str, Any]], list[dict[str, Any]]]


# ---------------------------------------------------------------------------
# Scheduling


@dataclass(frozen=True, slots=True)
class ScorecardSlot:
    month: str  # reported (completed) month, YYYY-MM
    scheduled_at: datetime

    @property
    def dedupe_key(self) -> str:
        return f"scorecard:{self.month}"

    @property
    def source_id(self) -> uuid.UUID:
        return uuid.uuid5(SCORECARD_NAMESPACE, self.dedupe_key)

    @property
    def as_of(self) -> datetime:
        return self.scheduled_at


def first_trading_day(year: int, month: int) -> date:
    day = date(year, month, 1)
    while not is_trading_day(day):
        day += timedelta(days=1)
    return day


def slot_for_send_month(year: int, month: int) -> ScorecardSlot:
    send_day = first_trading_day(year, month)
    reported = date(year, month, 1) - timedelta(days=1)
    scheduled = datetime.combine(send_day, SCORECARD_LOCAL_TIME, LOS_ANGELES).astimezone(UTC)
    return ScorecardSlot(f"{reported.year}-{reported.month:02d}", scheduled)


def due_scorecard_slot(now: datetime) -> ScorecardSlot | None:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    local = now.astimezone(LOS_ANGELES).date()
    slot = slot_for_send_month(local.year, local.month)
    if slot.scheduled_at <= now.astimezone(UTC) < slot.scheduled_at + SCORECARD_GRACE:
        return slot
    return None


# ---------------------------------------------------------------------------
# Pure math


def total_return(values: Sequence[float]) -> float | None:
    if len(values) < 2 or values[0] <= 0:
        return None
    return values[-1] / values[0] - 1


def daily_returns(values: Sequence[float]) -> list[float]:
    return [values[i] / values[i - 1] - 1 for i in range(1, len(values)) if values[i - 1] > 0]


def max_drawdown(values: Sequence[float]) -> float | None:
    if len(values) < 2:
        return None
    peak, worst = values[0], 0.0
    for value in values:
        peak = max(peak, value)
        if peak > 0:
            worst = max(worst, 1 - value / peak)
    return worst


def drawdown_path(values: Sequence[float]) -> list[float]:
    """Drawdown from the running peak on each session (0.0 at a new high)."""
    peak, path = values[0] if values else 0.0, []
    for value in values:
        peak = max(peak, value)
        path.append(1 - value / peak if peak > 0 else 0.0)
    return path


def excess_drawdown(paper: Sequence[float], benchmark: Sequence[float]) -> float | None:
    """Largest same-session excess of Paper's drawdown over the benchmark's
    (docs/19 §6 "Paper drawdown > core drawdown + 8 pp at any time")."""
    if len(paper) < 2 or len(paper) != len(benchmark):
        return None
    return max(p - b for p, b in zip(drawdown_path(paper), drawdown_path(benchmark), strict=True))


def sharpe(returns: Sequence[float], risk_free: Sequence[float] | None = None) -> float | None:
    if len(returns) < 2:
        return None
    rf = list(risk_free) if risk_free is not None else [0.0] * len(returns)
    if len(rf) != len(returns):
        return None
    excess = [r - f for r, f in zip(returns, rf, strict=True)]
    mean = sum(excess) / len(excess)
    variance = sum((x - mean) ** 2 for x in excess) / (len(excess) - 1)
    if variance <= 0:
        return None
    return mean / math.sqrt(variance) * math.sqrt(TRADING_DAYS)


def sixty_forty(
    sessions: Sequence[date], spy: Sequence[float], bonds: Sequence[float],
) -> list[float]:
    """60/40 value path, rebalanced at the first session close of each month."""
    value = 1.0
    units_spy = 0.6 * value / spy[0]
    units_bond = 0.4 * value / bonds[0]
    path = [value]
    for i in range(1, len(sessions)):
        value = units_spy * spy[i] + units_bond * bonds[i]
        path.append(value)
        if sessions[i].month != sessions[i - 1].month:
            units_spy = 0.6 * value / spy[i]
            units_bond = 0.4 * value / bonds[i]
    return path


def exposure_matched(
    fractions: Sequence[float], spy: Sequence[float], cash: Sequence[float] | None,
) -> list[float]:
    """Prior-close invested fraction in SPY, remainder in BIL (or 0% cash)."""
    value, path = 1.0, [1.0]
    for i in range(1, len(spy)):
        weight = min(max(fractions[i - 1], 0.0), 1.0)
        cash_return = cash[i] / cash[i - 1] - 1 if cash is not None else 0.0
        value *= 1 + weight * (spy[i] / spy[i - 1] - 1) + (1 - weight) * cash_return
        path.append(value)
    return path


def paper_plus_cash_yield(
    paper: Sequence[float], fractions: Sequence[float], cash: Sequence[float],
) -> list[float]:
    """Hypothetical "Paper + cash yield" (W-01b): observed Paper equity plus an
    interest account. Each session the account earns the cash level's return on
    Paper's prior-close idle cash ``(1 - invested fraction) x equity`` (fraction
    clamped to [0, 1]) and on its own balance. ``paper`` itself is never changed."""
    interest, path = 0.0, [paper[0]]
    for i in range(1, len(paper)):
        rate = cash[i] / cash[i - 1] - 1
        idle = (1 - min(max(fractions[i - 1], 0.0), 1.0)) * paper[i - 1]
        interest = interest * (1 + rate) + idle * rate
        path.append(paper[i] + interest)
    return path


# ---------------------------------------------------------------------------
# Window metrics and data gaps


@dataclass(frozen=True, slots=True)
class SeriesMetrics:
    total_return: float | None
    max_drawdown: float | None
    sharpe: float | None


EMPTY_METRICS = SeriesMetrics(None, None, None)
PRICE_ONLY_SUFFIX = "_price_only"
PRICE_ONLY_KEYS = tuple(f"{key}{PRICE_ONLY_SUFFIX}"
                        for key in ("SPY", "QQQ", "60/40", "T-bill", "ExpMatch"))
PAPER_CASH_YIELD = "Paper + cash yield"  # hypothetical (W-01b), never merged into "Paper"


@dataclass(frozen=True, slots=True)
class SeriesGap:
    """Sessions of a window with no observed value for one series.

    ``terminal`` is True when the window's last session is among them: the last
    mark would be carried, so that series' metrics are UNKNOWN for the window."""

    symbol: str
    count: int
    dates: tuple[date, ...]
    terminal: bool = False


@dataclass(frozen=True, slots=True)
class WindowScore:
    label: str
    start: date | None
    end: date | None
    series: Mapping[str, SeriesMetrics]
    gaps: tuple[SeriesGap, ...] = ()
    # Largest same-session excess of Paper's drawdown over QQQ's; None = UNKNOWN.
    excess_drawdown_vs_qqq: float | None = None


def _metrics(path: Sequence[float] | None, rf: Sequence[float] | None) -> SeriesMetrics:
    if path is None or len(path) < 2:
        return EMPTY_METRICS
    return SeriesMetrics(total_return(path), max_drawdown(path), sharpe(daily_returns(path), rf))


def score_window(
    label: str,
    sessions: Sequence[date],
    equity: Sequence[float | None],
    invested: Sequence[float | None],
    closes: Mapping[str, Sequence[float | None]],
    price_only: Mapping[str, Sequence[float | None]] | None = None,
) -> tuple[WindowScore, tuple[str, ...]]:
    """All inputs aligned on ``sessions``; the first session is the base close.

    ``closes`` are the primary benchmark levels (total return; the collection
    passes all-None for a symbol whose total return is UNKNOWN). ``price_only``
    are the bar closes (default: ``closes``, i.e. no distributions); bar gaps are
    recorded from them, once per symbol, and they feed the ``*_price_only``
    series computed exactly as before W-01a."""
    flags: list[str] = []
    gaps: list[SeriesGap] = []
    price = closes if price_only is None else price_only

    def complete(symbol: str, values: Sequence[float | None] | None,
                 record: bool = True) -> list[float] | None:
        """Carry the last observed value over interior gaps and record them; a
        missing base is UNKNOWN; a missing last mark is recorded as a terminal
        gap and makes the series UNKNOWN (its last value would be stale)."""
        if values is None or len(values) < 2 or values[0] is None or values[0] <= 0:
            return None
        result: list[float] = []
        missing: list[date] = []
        for day, value in zip(sessions, values, strict=True):
            if value is not None and value > 0:
                result.append(float(value))
            else:
                result.append(result[-1])
                missing.append(day)
        if not missing:
            return result
        terminal = missing[-1] == sessions[-1]
        if record:
            gaps.append(SeriesGap(symbol, len(missing), tuple(missing), terminal))
        return None if terminal else result

    paper = complete("Paper", equity)
    # Price-only (bar) series first: they record the bar gaps (W-01c) once.
    spy_p, qqq_p = complete("SPY", price.get("SPY")), complete("QQQ", price.get("QQQ"))
    ief_p, agg_p, bil_p = (complete(s, price.get(s)) for s in ("IEF", "AGG", "BIL"))
    # Primary (total-return) series: same gap pattern, nothing recorded twice.
    spy = complete("SPY", closes.get("SPY"), record=False)
    qqq = complete("QQQ", closes.get("QQQ"), record=False)
    ief, agg, bil = (complete(s, closes.get(s), record=False) for s in ("IEF", "AGG", "BIL"))
    bonds = ief or agg
    if ief is None and agg is not None:
        flags.append("60/40 uses AGG (IEF bars missing)" if ief_p is None
                     else "60/40 uses AGG (IEF total return UNKNOWN)")
    rf = daily_returns(bil) if bil is not None else None
    if bil is None:
        flags.append("BIL bars missing: T-bill UNKNOWN, Sharpe rf=0, ExpMatch cash 0%"
                     if bil_p is None else
                     "BIL total return UNKNOWN: T-bill UNKNOWN, Sharpe rf=0, ExpMatch cash 0%")
    blend = sixty_forty(sessions, spy, bonds) if spy is not None and bonds is not None else None
    fractions = (_invested_fractions(sessions, equity, invested, paper, gaps)
                 if paper is not None else None)
    matched = (exposure_matched(fractions, spy, bil)
               if spy is not None and fractions is not None else None)
    with_cash = (paper_plus_cash_yield(paper, fractions, bil)
                 if paper is not None and fractions is not None and bil is not None else None)
    rf_p = daily_returns(bil_p) if bil_p is not None else None
    bonds_p = ief_p or agg_p
    blend_p = (sixty_forty(sessions, spy_p, bonds_p)
               if spy_p is not None and bonds_p is not None else None)
    matched_p = (exposure_matched(fractions, spy_p, bil_p)
                 if spy_p is not None and fractions is not None else None)
    series = {
        "Paper": _metrics(paper, rf),
        "SPY": _metrics(spy, rf),
        "QQQ": _metrics(qqq, rf),
        "60/40": _metrics(blend, rf),
        "T-bill": _metrics(bil, None) if bil is not None else EMPTY_METRICS,
        "ExpMatch": _metrics(matched, rf),
        PAPER_CASH_YIELD: _metrics(with_cash, rf),
        f"SPY{PRICE_ONLY_SUFFIX}": _metrics(spy_p, rf_p),
        f"QQQ{PRICE_ONLY_SUFFIX}": _metrics(qqq_p, rf_p),
        f"60/40{PRICE_ONLY_SUFFIX}": _metrics(blend_p, rf_p),
        f"T-bill{PRICE_ONLY_SUFFIX}": _metrics(bil_p, None) if bil_p is not None
        else EMPTY_METRICS,
        f"ExpMatch{PRICE_ONLY_SUFFIX}": _metrics(matched_p, rf_p),
    }
    excess = excess_drawdown(paper, qqq) if paper is not None and qqq is not None else None
    window = WindowScore(label, sessions[0] if sessions else None,
                         sessions[-1] if sessions else None, series, tuple(gaps), excess)
    return window, tuple(flags)


def _invested_fractions(
    sessions: Sequence[date], equity: Sequence[float | None],
    invested: Sequence[float | None], paper: Sequence[float], gaps: list[SeriesGap],
) -> list[float] | None:
    """Prior-close invested fraction per session. A session with equity observed but
    no invested value is an "invested" gap: its weight is carried from the prior
    session (0.0 at the base); a terminal gap makes ExpMatch UNKNOWN (None)."""
    fractions: list[float] = []
    missing: list[date] = []
    for day, eq_observed, inv, eq in zip(sessions, equity, invested, paper, strict=True):
        if inv is not None:
            fractions.append(float(inv) / eq if eq else 0.0)
        else:
            fractions.append(fractions[-1] if fractions else 0.0)
            if eq_observed is not None:
                missing.append(day)
    if not missing:
        return fractions
    terminal = missing[-1] == sessions[-1]
    gaps.append(SeriesGap("invested", len(missing), tuple(missing), terminal))
    return None if terminal else fractions


def merge_gaps(windows: Sequence[WindowScore]) -> tuple[SeriesGap, ...]:
    """One ``SeriesGap`` per series over all windows (dates merged, terminal if any)."""
    dates: dict[str, set[date]] = {}
    terminal: dict[str, bool] = {}
    for window in windows:
        for gap in window.gaps:
            dates.setdefault(gap.symbol, set()).update(gap.dates)
            terminal[gap.symbol] = terminal.get(gap.symbol, False) or gap.terminal
    return tuple(
        SeriesGap(symbol, len(days), tuple(sorted(days)), terminal[symbol])
        for symbol, days in dates.items()
    )


# ---------------------------------------------------------------------------
# Output 1: performance (report only)


@dataclass(frozen=True, slots=True)
class Performance:
    """Paper vs QQQ, SPY, 60/40, T-bill (BIL) and ExpMatch; no verdict word.

    ``*_vs_qqq_pp`` is Paper minus QQQ total return in percentage points of the
    displayed (one-decimal) values; None when either side is UNKNOWN."""

    since_start: Mapping[str, SeriesMetrics]
    month: Mapping[str, SeriesMetrics]
    since_start_vs_qqq_pp: float | None
    month_vs_qqq_pp: float | None

    @classmethod
    def empty(cls) -> Performance:
        return cls({}, {}, None, None)


def _qqq_gap(series: Mapping[str, SeriesMetrics]) -> float | None:
    paper = series.get("Paper", EMPTY_METRICS).total_return
    qqq = series.get("QQQ", EMPTY_METRICS).total_return
    if paper is None or qqq is None:
        return None
    return round(round(paper * 100, 1) - round(qqq * 100, 1), 1)


def performance_from_windows(windows: Sequence[WindowScore]) -> Performance:
    """``windows[0]`` is since start, ``windows[1]`` the reported month (falls back
    to since start when there is only one window)."""
    if not windows:
        return Performance.empty()
    since = windows[0].series
    month = windows[1].series if len(windows) > 1 else since
    return Performance(since, month, _qqq_gap(since), _qqq_gap(month))


# ---------------------------------------------------------------------------
# Output 2: safety flags (docs/19 §6 kill conditions, independent, with inputs)


@dataclass(frozen=True, slots=True)
class CheckpointReading:
    """Rolling-6-month Paper vs QQQ total return ending at a pre-registered checkpoint
    (window clipped to the Paper start while less than 6 months of history exist)."""

    checkpoint: date
    start: date | None
    end: date | None
    paper_return: float | None
    qqq_return: float | None

    @property
    def gap_raw_pp(self) -> float | None:
        """Unrounded Paper minus QQQ, percentage points (the threshold input)."""
        if self.paper_return is None or self.qqq_return is None:
            return None
        return (self.paper_return - self.qqq_return) * 100

    @property
    def gap_pp(self) -> float | None:
        """Display rounding of ``gap_raw_pp`` (one decimal); never used for thresholds."""
        raw = self.gap_raw_pp
        return None if raw is None else round(raw, 1)


@dataclass(frozen=True, slots=True)
class SafetyFlag:
    name: str
    triggered: bool | None  # None = UNKNOWN: a required input is missing
    inputs: Mapping[str, Any]
    rule: str

    @property
    def status(self) -> str:
        if self.triggered is None:
            return UNKNOWN
        return "TRUE" if self.triggered else "FALSE"


@dataclass(frozen=True, slots=True)
class SafetyFlags:
    behind_qqq_two_checkpoints: SafetyFlag
    average_r_below_floor: SafetyFlag
    no_edge_after_many_trades: SafetyFlag
    drawdown_excess_vs_qqq: SafetyFlag

    def all(self) -> tuple[SafetyFlag, ...]:
        return (self.behind_qqq_two_checkpoints, self.average_r_below_floor,
                self.no_edge_after_many_trades, self.drawdown_excess_vs_qqq)

    @classmethod
    def unknown(cls) -> SafetyFlags:
        return safety_flags(None, (), None)


RULE_BEHIND = (f"rolling 6-month Paper < QQQ {ROLLING_BEHIND_POINTS:+.0f} pp at "
               f"{ROLLING_BEHIND_CHECKPOINTS} consecutive checkpoints")
RULE_AVERAGE_R = f"sleeve average R < {AVERAGE_R_FLOOR} after >= {AVERAGE_R_FLOOR_TRADES} trades"
RULE_NO_EDGE = f">= {NO_EDGE_TRADES} closed trades with average R <= 0"
RULE_DRAWDOWN = f"Paper drawdown > QQQ drawdown + {DRAWDOWN_EXCESS_POINTS * 100:.0f} pp at any time"


def _average_r(trades: Mapping[str, Any] | None) -> tuple[int | None, Decimal | None]:
    if trades is None:
        return None, None
    closed = int(trades["closed"])
    average = trades.get("average_r")
    return closed, (None if average is None else Decimal(str(average)))


def _trade_flag(
    name: str, rule: str, trades: Mapping[str, Any] | None, *, minimum: int,
    breach: Callable[[Decimal], bool],
) -> SafetyFlag:
    closed, average = _average_r(trades)
    inputs: dict[str, Any] = {"closed_trades": closed, "minimum_trades": minimum,
                              "average_r": None if average is None else str(average)}
    if closed is None:
        return SafetyFlag(name, None, inputs, rule)
    if closed < minimum:
        return SafetyFlag(name, False, inputs, rule)
    if average is None:
        return SafetyFlag(name, None, inputs, rule)
    return SafetyFlag(name, breach(average), inputs, rule)


def _stored_breach_flag(
    name: str, rule: str, trades: Mapping[str, Any] | None, *, minimum: int,
    breach: Callable[[Decimal], bool], breach_key: str, known_key: str,
) -> SafetyFlag:
    """A first breach, persisted or found in this walk, stays TRUE after the latest
    average recovers; otherwise the latest-average rule, with a gap or an unreadable
    breach record at or above ``minimum`` trades UNKNOWN (W-47, K3-8)."""
    first = None if trades is None else trades.get(breach_key)
    if isinstance(first, Mapping):
        inputs = {"closed_trades": int(first["n"]), "minimum_trades": minimum,
                  "average_r": str(first["average_r"]), "first_breach": dict(first),
                  "closed_trades_now": None if trades is None else trades.get("closed")}
        return SafetyFlag(name, True, inputs, rule)
    flag = _trade_flag(name, rule, trades, minimum=minimum, breach=breach)
    if (
        trades is not None and trades.get(known_key) is False
        and flag.triggered is False and int(trades["closed"]) >= minimum
    ):
        return SafetyFlag(flag.name, None, flag.inputs, flag.rule)
    return flag


def _kill2_flag(trades: Mapping[str, Any] | None) -> SafetyFlag:
    """Kill 2 (CP1-4): the stored or freshly found first breach, else the latest average."""
    return _stored_breach_flag(
        "average_r_below_floor", RULE_AVERAGE_R, trades, minimum=AVERAGE_R_FLOOR_TRADES,
        breach=lambda r: r < AVERAGE_R_FLOOR, breach_key="breach",
        known_key="breach_record_known",
    )


def _kill3_flag(trades: Mapping[str, Any] | None) -> SafetyFlag:
    """Kill 3 (K3-4, K3-8): its own stored or freshly found first breach, shown even
    after the average recovers; never inferred from Kill 2 or from an activation."""
    return _stored_breach_flag(
        "no_edge_after_many_trades", RULE_NO_EDGE, trades, minimum=NO_EDGE_TRADES,
        breach=lambda r: r <= 0, breach_key="kill3_breach",
        known_key="kill3_breach_record_known",
    )


def safety_flags(
    since: WindowScore | None,
    readings: Sequence[CheckpointReading],
    trades: Mapping[str, Any] | None,
) -> SafetyFlags:
    """``since`` is the since-start window (drawdown rule); ``readings`` the checkpoints
    reached so far in date order; ``trades`` the Kill 2 population summary
    (``closed``, ``average_r``, ``breach``; W-47, ``kill2_trade_summary``) or None when
    unavailable."""
    ordered = sorted(readings, key=lambda reading: reading.checkpoint)
    recent = ordered[-ROLLING_BEHIND_CHECKPOINTS:]
    behind_inputs: dict[str, Any] = {
        "checkpoints_reached": len(ordered),
        "checkpoints_required": ROLLING_BEHIND_CHECKPOINTS,
        "threshold_pp": ROLLING_BEHIND_POINTS,
        "readings": tuple(
            {"checkpoint": r.checkpoint.isoformat(), "start": r.start, "end": r.end,
             "paper_return": r.paper_return, "qqq_return": r.qqq_return,
             "gap_raw_pp": r.gap_raw_pp, "gap_pp": r.gap_pp}
            for r in ordered
        ),
    }
    if len(ordered) < ROLLING_BEHIND_CHECKPOINTS:
        behind: bool | None = False
    elif any(reading.gap_raw_pp is None for reading in recent):
        behind = None  # a reached checkpoint without data at its session
    else:
        behind = all(
            reading.gap_raw_pp is not None and reading.gap_raw_pp < ROLLING_BEHIND_POINTS
            for reading in recent
        )
    paper_dd = since.series.get("Paper", EMPTY_METRICS).max_drawdown if since else None
    qqq_dd = since.series.get("QQQ", EMPTY_METRICS).max_drawdown if since else None
    excess = since.excess_drawdown_vs_qqq if since is not None else None
    drawdown_inputs = {"paper_max_drawdown": paper_dd, "qqq_max_drawdown": qqq_dd,
                       "max_excess_drawdown": excess, "threshold": DRAWDOWN_EXCESS_POINTS}
    return SafetyFlags(
        SafetyFlag("behind_qqq_two_checkpoints", behind, behind_inputs, RULE_BEHIND),
        _kill2_flag(trades),
        _kill3_flag(trades),
        SafetyFlag("drawdown_excess_vs_qqq",
                   None if excess is None else excess > DRAWDOWN_EXCESS_POINTS,
                   drawdown_inputs, RULE_DRAWDOWN),
    )


# ---------------------------------------------------------------------------
# Output 3: eligibility (placeholders with fixed vocabulary; W-06 / W-10 fill in)


@dataclass(frozen=True, slots=True)
class Eligibility:
    paper_eligibility: str = PAPER_ELIGIBILITY_UNREGISTERED
    capital_eligibility: str = CAPITAL_ELIGIBILITY_UNKNOWN
    note: str = "no Shadow generation program registered"

    def __post_init__(self) -> None:
        if self.paper_eligibility not in PAPER_ELIGIBILITY_VOCABULARY:
            raise ValueError(f"unknown paper_eligibility {self.paper_eligibility!r}")
        if self.capital_eligibility not in CAPITAL_ELIGIBILITY_VOCABULARY:
            raise ValueError(f"unknown capital_eligibility {self.capital_eligibility!r}")


# ---------------------------------------------------------------------------
# Running costs (data only; never in the mail)


@dataclass(frozen=True, slots=True)
class CostInputs:
    """Host config for the costs block; every field absent means UNKNOWN."""

    fixed_usd_monthly: Decimal | None = None
    fixed_as_of: date | None = None
    price_table: Mapping[str, ModelPrice] | None = None

    @classmethod
    def from_settings(cls, settings: Settings) -> CostInputs:
        return cls(settings.running_cost_usd_monthly, settings.running_cost_as_of,
                   settings.model_price_table)


@dataclass(frozen=True, slots=True)
class Costs:
    """Monthly running cost (ledger M-07). ``None`` amounts are UNKNOWN, never 0."""

    total_monthly_usd: Decimal | None = None  # fixed + token; UNKNOWN if either is
    total_status: str = UNKNOWN  # KNOWN | PARTIAL (lower bound) | UNKNOWN
    fixed_usd: Decimal | None = None
    fixed_as_of: date | None = None
    token_usd: Decimal | None = None
    token_status: str = UNKNOWN  # KNOWN | PARTIAL | UNKNOWN (model_usage)
    token_price_as_of: Mapping[str, str] = field(default_factory=dict)  # model -> ISO date
    token_period: tuple[datetime, datetime] | None = None  # [month start, until], UTC
    unpriced_models: tuple[str, ...] = ()
    # Incremental cost per account. The Paper lab is the only account the platform
    # runs today, so it carries the whole total. T11 is charged the full platform
    # cost in its own gate under ledger N-05; that is a hurdle for T11, not a second
    # bill: a consolidated owner view counts shared cost once, never paper_lab + t11.
    # T11 stays UNKNOWN until it exists.
    incremental_by_account: Mapping[str, Decimal | None] = field(
        default_factory=lambda: {"paper_lab": None, "t11": None})

    def as_data(self) -> dict[str, Any]:
        """JSON-safe view: exact decimal text, ISO dates, ``"UNKNOWN"`` for missing."""
        def amount(value: Decimal | None) -> str:
            return UNKNOWN if value is None else str(value)
        return {
            "total_monthly_usd": amount(self.total_monthly_usd),
            "total_status": self.total_status,
            "fixed_usd": amount(self.fixed_usd),
            "fixed_as_of": UNKNOWN if self.fixed_as_of is None else self.fixed_as_of.isoformat(),
            "token_usd": amount(self.token_usd),
            "token_status": self.token_status,
            "token_price_as_of": dict(self.token_price_as_of),
            "token_period": (None if self.token_period is None
                             else [moment.isoformat() for moment in self.token_period]),
            "unpriced_models": list(self.unpriced_models),
            "incremental_by_account": {
                account: amount(value) for account, value in self.incremental_by_account.items()
            },
        }


def _month_start(year: int, month: int) -> datetime:
    return datetime(year, month, 1, tzinfo=UTC)


def collect_costs(run: QueryRunner, inputs: CostInputs | None, *, year: int, month: int,
                  as_of: datetime) -> Costs:
    """Fixed monthly figure plus token cost for the reported month up to ``as_of``.

    The usage query runs only when a price table is configured; without one the
    token part is UNKNOWN whatever the usage. A failed read degrades to UNKNOWN.
    """
    inputs = inputs or CostInputs()
    start = _month_start(year, month)
    next_start = _month_start(year + month // 12, month % 12 + 1)
    until = min(as_of.astimezone(UTC), next_start - timedelta(microseconds=1))
    token_usd: Decimal | None = None
    token_status = UNKNOWN
    price_as_of: dict[str, str] = {}
    unpriced: tuple[str, ...] = ()
    if inputs.price_table is not None:
        try:
            rows = run(MODEL_USAGE_BY_MODEL_SQL, {"action": RESERVED, "since": start,
                                                  "as_of": until})
        except Exception:  # cost data is informational: degrade, never fail the scorecard
            rows = None
        if rows is not None:
            priced = price_model_usage(rows, inputs.price_table)
            token_status = priced["cost_status"]
            token_usd = None if priced["cost_usd"] is None else Decimal(priced["cost_usd"])
            price_as_of = priced["price_as_of"]
            unpriced = tuple(priced["unpriced_models"])
    fixed = inputs.fixed_usd_monthly
    if fixed is None or token_usd is None:
        total, total_status = None, UNKNOWN
    else:
        total = fixed + token_usd
        total_status = COST_PARTIAL if token_status == COST_PARTIAL else COST_KNOWN
    return Costs(
        total_monthly_usd=total, total_status=total_status,
        fixed_usd=fixed, fixed_as_of=inputs.fixed_as_of if fixed is not None else None,
        token_usd=token_usd, token_status=token_status, token_price_as_of=price_as_of,
        token_period=(start, until), unpriced_models=unpriced,
        incremental_by_account={"paper_lab": total, "t11": None},
    )


# ---------------------------------------------------------------------------
# Facts


@dataclass(frozen=True, slots=True)
class ScorecardFacts:
    as_of: datetime
    windows: tuple[WindowScore, ...]  # (since start, reported month)
    performance: Performance = field(default_factory=Performance.empty)
    safety_flags: SafetyFlags = field(default_factory=SafetyFlags.unknown)
    eligibility: Eligibility = field(default_factory=Eligibility)
    flags: tuple[str, ...] = ()
    costs: Costs = field(default_factory=Costs)  # data only; not a fourth output, not mailed
    extra: Mapping[str, Any] = field(default_factory=dict)
    # W-01g data block (not mailed); None = ledger not readable.
    research_dispositions: ResearchDispositionSummary | None = None
    # W-01a: dividend source used for the total-return levels (None = not
    # configured) and the benchmarks whose total return was UNKNOWN in a window.
    dividend_source: str | None = None
    total_return_unknown: tuple[str, ...] = ()
    # W-23 hypothetical QQQ core plus the sleeve (scorecard_core_satellite). Mailed
    # as a labelled hypothetical line; never feeds performance, safety flags or
    # eligibility. None = not computed (rendered "not available yet").
    core_satellite: CoreSatelliteLine | None = None

    @property
    def data_gaps(self) -> tuple[SeriesGap, ...]:
        return merge_gaps(self.windows)


# ---------------------------------------------------------------------------
# Collection (read-only SQL; :name binds work through SQLAlchemy or psql)

SERIES_SQL = """
SELECT session.session_date,
  (SELECT observation.equity FROM paper_account_observations observation
   WHERE observation.is_complete = true
     AND observation.broker_observed_at <= session.close_at + interval '30 minutes'
     AND observation.broker_observed_at >= session.close_at - interval '20 hours'
   ORDER BY observation.broker_observed_at DESC LIMIT 1) AS equity,
  (SELECT coalesce(sum(abs(item.market_value)), 0)
   FROM paper_position_snapshot_items item
   WHERE item.snapshot_id = (
     SELECT snap.id FROM paper_position_snapshots snap
     WHERE snap.is_complete = true
       AND snap.broker_observed_at <= session.close_at + interval '30 minutes'
       AND snap.broker_observed_at >= session.close_at - interval '20 hours'
     ORDER BY snap.broker_observed_at DESC LIMIT 1)) AS invested
FROM market_sessions session
WHERE session.session_date >= CAST(:start_date AS date)
  AND session.session_date <= CAST(:end_date AS date)
  AND session.close_at <= CAST(:as_of AS timestamptz)
ORDER BY session.session_date
"""
BARS_SQL = """
SELECT instrument.symbol, bar.session_date, bar.close
FROM daily_bars bar JOIN instruments instrument ON instrument.id = bar.instrument_id
WHERE instrument.symbol IN ('SPY', 'QQQ', 'IEF', 'AGG', 'BIL')
  AND bar.quality_status = 'VALID' AND bar.is_complete = true
  AND bar.session_date >= CAST(:start_date AS date)
  AND bar.session_date <= CAST(:end_date AS date)
ORDER BY instrument.symbol, bar.session_date, bar.ingested_at
"""
# W-01a total-return inputs (migration 0045), configured source only.
DIVIDENDS_SQL = """
SELECT symbol, ex_date, split_adjusted_cash_amount
FROM benchmark_dividends
WHERE source = :source AND symbol IN ('SPY', 'QQQ', 'IEF', 'AGG', 'BIL')
  AND ex_date >= CAST(:start_date AS date)
  AND ex_date <= CAST(:end_date AS date)
ORDER BY symbol, ex_date
"""
DIVIDEND_COVERAGE_SQL = """
SELECT symbol, requested_start, requested_end
FROM benchmark_dividend_fetches
WHERE source = :source AND symbol IN ('SPY', 'QQQ', 'IEF', 'AGG', 'BIL')
ORDER BY symbol, requested_start, requested_end
"""


@dataclass(frozen=True, slots=True)
class DividendInputs:
    """Stored distributions of one source plus their fetched windows; ``error`` set
    when they could not be read (every total return is then UNKNOWN)."""

    source: str | None
    amounts: Mapping[str, Mapping[date, float]] = field(default_factory=dict)
    windows: Sequence[Mapping[str, Any]] = ()
    error: str | None = None

    def covered(self, symbol: str, first: date, last: date) -> bool:
        if self.source is None or self.error is not None:
            return False
        end = dividend_coverage([w for w in self.windows if w["symbol"] == symbol],
                                first).get(symbol)
        return end is not None and end >= last


def collect_dividend_inputs(run: QueryRunner, source: str | None, *, start: date,
                            end: date) -> DividendInputs:
    if source is None:
        return DividendInputs(None)
    params = {"source": source, "start_date": start, "end_date": end}
    try:
        rows = run(DIVIDENDS_SQL, params)
        windows = run(DIVIDEND_COVERAGE_SQL, {"source": source})
        amounts: dict[str, dict[date, float]] = {}
        for row in rows:
            day = row["ex_date"]
            day = day if isinstance(day, date) else date.fromisoformat(str(day))
            value = _float(row["split_adjusted_cash_amount"])
            if value is None or value <= 0:
                raise ValueError(f"invalid dividend {row['symbol']} {day}")
            amounts.setdefault(str(row["symbol"]), {})[day] = value
    except Exception as error:  # degrade to UNKNOWN (flagged), never fail the scorecard
        return DividendInputs(source, error=type(error).__name__)
    return DividendInputs(source, amounts, [dict(w) for w in windows])


def _float(value: object) -> float | None:
    if value is None:
        return None
    try:
        number = float(Decimal(str(value)))
    except (ArithmeticError, ValueError):
        return None
    return number if math.isfinite(number) else None


def last_session_on_or_before(day: date) -> date:
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return day


def six_months_before(day: date) -> date:
    month, year = day.month - 6, day.year
    if month < 1:
        month, year = month + 12, year - 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def collect_scorecard_facts(
    run: QueryRunner, *, month_end: datetime, generated_at: datetime,
    month: str | None = None, cost_inputs: CostInputs | None = None,
    dividend_source: str | None = None,
) -> ScorecardFacts:
    """Month-to-date (``month`` or the month of the last session <= ``month_end``)
    and since-start windows, all ending at the last completed session. Costs cover
    the same reported month (``cost_inputs`` absent: every cost is UNKNOWN).
    Benchmark levels are total return from ``dividend_source``'s stored
    distributions; without a source, or where its fetched windows do not cover a
    window, that benchmark's total return is UNKNOWN (flagged)."""
    as_of = month_end.astimezone(UTC)
    base_start = PAPER_START - timedelta(days=10)
    rows = run(SERIES_SQL, {
        "start_date": base_start, "end_date": as_of.date(), "as_of": as_of,
    })
    sessions_all = [
        row["session_date"] if isinstance(row["session_date"], date)
        else date.fromisoformat(str(row["session_date"]))
        for row in rows
    ]
    if month is not None:
        year, number = (int(part) for part in month.split("-"))
        sessions_all_filtered = [
            (s, r) for s, r in zip(sessions_all, rows, strict=True)
            if (s.year, s.month) <= (year, number)
        ]
        sessions_all = [s for s, _ in sessions_all_filtered]
        rows = [r for _, r in sessions_all_filtered]
    bars: dict[str, dict[date, float]] = {}
    for row in run(BARS_SQL, {"start_date": base_start, "end_date": as_of.date()}):
        day = row["session_date"]
        day = day if isinstance(day, date) else date.fromisoformat(str(day))
        value = _float(row["close"])
        if value is not None:
            bars.setdefault(str(row["symbol"]), {})[day] = value
    flags: list[str] = []
    windows: list[WindowScore] = []
    dividends = collect_dividend_inputs(run, dividend_source, start=base_start,
                                        end=as_of.date())
    if dividends.source is None:
        flags.append("BENCHMARK_DIVIDEND_SOURCE not configured: total-return benchmarks "
                     "UNKNOWN (price-only in *_price_only)")
    elif dividends.error is not None:
        flags.append(f"benchmark dividends unreadable ({dividends.error}): total-return "
                     "benchmarks UNKNOWN (price-only in *_price_only)")
    unknown_total_return: list[str] = []
    def costs_for(year: int, number: int) -> Costs:
        return collect_costs(run, cost_inputs, year=year, month=number, as_of=as_of)

    if not sessions_all:
        if month is not None:
            empty_year, empty_month = (int(part) for part in month.split("-"))
        else:
            empty_year, empty_month = as_of.year, as_of.month
        return ScorecardFacts(as_of, (), flags=("NO_SESSIONS",),
                              costs=costs_for(empty_year, empty_month),
                              dividend_source=dividend_source)
    last = sessions_all[-1]
    before_start = [s for s in sessions_all if s < PAPER_START]
    month_prior = [s for s in sessions_all if (s.year, s.month) < (last.year, last.month)]
    since_base = before_start[-1] if before_start else PAPER_START
    # Month-to-date never starts before the Paper baseline close.
    month_base = max(month_prior[-1] if month_prior else sessions_all[0], since_base)
    starts = {
        f"Since {PAPER_START.strftime('%m-%d')}": since_base,
        f"MTD {last.year}-{last.month:02d}": month_base,
    }

    def window_for(label: str, start: date, end: date) -> tuple[WindowScore, tuple[str, ...],
                                                              dict[str, list[float | None]],
                                                              list[float | None],
                                                              dict[str, list[float | None]]]:
        indexes = [i for i, s in enumerate(sessions_all) if start <= s <= end]
        sessions = [sessions_all[i] for i in indexes]
        equity = [_float(rows[i]["equity"]) for i in indexes]
        invested = [_float(rows[i]["invested"]) for i in indexes]
        closes = {
            symbol: [bars.get(symbol, {}).get(s) for s in sessions]
            for symbol in BENCHMARK_SYMBOLS
        }
        levels: dict[str, list[float | None]] = {}
        for symbol in BENCHMARK_SYMBOLS:
            levels[symbol] = [None] * len(sessions)
            if not sessions:
                continue
            if not dividends.covered(symbol, sessions[0], sessions[-1]):
                if dividends.source is not None and dividends.error is None:
                    message = (f"{symbol} dividends ({dividends.source}) not covered through "
                               f"{sessions[-1].isoformat()}: total return UNKNOWN in {label}")
                    if message not in flags:
                        flags.append(message)
                if symbol not in unknown_total_return:
                    unknown_total_return.append(symbol)
                continue
            try:
                levels[symbol] = total_return_closes(
                    sessions, closes[symbol], dividends.amounts.get(symbol, {}))
            except TotalReturnError as error:
                flags.append(f"{symbol} total return UNKNOWN in {label}: {error}")
                if symbol not in unknown_total_return:
                    unknown_total_return.append(symbol)
        window, window_flags = score_window(label, sessions, equity, invested, levels,
                                            price_only=closes)
        return window, window_flags, closes, equity, levels

    since_inputs: tuple[list[date], list[float | None], dict[str, list[float | None]]] | None = None
    for label, start in starts.items():
        window, window_flags, closes, equity, levels = window_for(label, start, last)
        if since_inputs is None:  # the since-start window comes first
            since_inputs = ([s for s in sessions_all if since_base <= s <= last], equity, levels)
        windows.append(window)
        flags.extend(flag for flag in window_flags if flag not in flags)
        for symbol in ("SPY", "QQQ"):
            if any(value is None for value in closes[symbol]):
                message = f"{symbol} bars incomplete in {label}"
                if message not in flags:
                    flags.append(message)
        if any(value is None for value in equity):
            flags.append(f"Paper equity missing on some sessions in {label}")
        if not any(closes["IEF"]) and not any(closes["AGG"]):
            message = "IEF and AGG bars missing: 60/40 UNKNOWN"
            if message not in flags:
                flags.append(message)
    readings: list[CheckpointReading] = []
    for checkpoint in CHECKPOINTS:
        if checkpoint > as_of.date():
            continue  # not reached yet (decided from the slot date, not the data)
        expected_end = last_session_on_or_before(checkpoint)
        available = [s for s in sessions_all if s <= checkpoint]
        if not available or available[-1] != expected_end:
            # Reached, but no data at the checkpoint session: UNKNOWN, never False.
            readings.append(CheckpointReading(
                checkpoint, None, available[-1] if available else None, None, None))
            continue
        lookback = [s for s in sessions_all if s <= six_months_before(checkpoint)]
        start = max(lookback[-1] if lookback else since_base, since_base)
        window, _, _, _, _ = window_for(f"6M to {checkpoint.isoformat()}", start, expected_end)
        readings.append(CheckpointReading(
            checkpoint, window.start, window.end,
            window.series["Paper"].total_return, window.series["QQQ"].total_return,
        ))
    exit_line, trade_summary = _exit_comparison(run, as_of)
    # W-47 (owner line of 2026-12-14): Kill 2 and Kill 3 read the Kill 2 population,
    # not the paired exit comparison, whose failed replays it does not drop.
    kill_trades = kill2_trade_summary(run, as_of)
    assert since_inputs is not None
    since_sessions, since_equity, since_levels = since_inputs
    core_satellite = core_satellite_line(
        since_sessions, month_base, since_levels["QQQ"], since_levels["BIL"],
        since_equity[0] if since_equity else None,
        collect_sleeve_rows(run, start=since_base, end=last, as_of=as_of),
    )
    return ScorecardFacts(
        as_of, tuple(windows),
        performance=performance_from_windows(windows),
        safety_flags=safety_flags(windows[0], readings, kill_trades),
        eligibility=Eligibility(),
        flags=tuple(flags),
        costs=costs_for(last.year, last.month),
        extra={"generated_at": generated_at.astimezone(UTC).isoformat(),
               "exit_comparison": exit_line,
               "closed_trades": trade_summary,
               "kill2_population": kill_trades},
        research_dispositions=_research_dispositions(run, as_of, last),
        dividend_source=dividend_source,
        total_return_unknown=tuple(unknown_total_return),
        core_satellite=core_satellite,
    )


def _exit_comparison(run: QueryRunner, as_of: datetime) -> tuple[str, dict[str, Any] | None]:
    """T6 paired fixed-10 vs conditional-hold line plus closed-trade counts and
    average realized R (the safety-flag inputs); never blocks the scorecard
    (``None`` = not available, which makes the trade flags UNKNOWN)."""
    from swing_trading_assistant.exit_comparison import collect_exit_comparison
    from swing_trading_assistant.strategy.exit_policy import (
        CONDITIONAL_EXIT_POLICY,
        FIXED_EXIT_POLICY,
    )

    try:
        comparison = collect_exit_comparison(run, as_of=as_of)
    except Exception:  # read-only research evidence: degrade, never fail the email
        return "Exit A/B: UNKNOWN", None
    trades = comparison.trades
    paired = [t for t in trades if t.counterfactual is not None]
    averages = {a.policy: a.average_r for a in comparison.aggregates}
    total_r = sum((t.actual.realized_r for t in trades), Decimal(0))
    summary: dict[str, Any] = {
        "closed": len(trades),
        "won": sum(t.actual.realized_r > 0 for t in trades),
        "average_r": str(total_r / len(trades)) if trades else None,
        "paired": len(paired),
        "fixed_actual": sum(t.actual_policy == FIXED_EXIT_POLICY for t in paired),
        "conditional_actual": sum(t.actual_policy == CONDITIONAL_EXIT_POLICY for t in paired),
        "fixed_average_r": _decimal_text(averages.get(FIXED_EXIT_POLICY)),
        "conditional_average_r": _decimal_text(averages.get(CONDITIONAL_EXIT_POLICY)),
    }
    return comparison.summary_line(), summary


KILL2_STORED_BREACH_SQL = """
SELECT triggering_trade_count, CAST(triggering_plan_id AS text) AS triggering_plan_id,
       triggering_closed_at, detected_at, cumulative_r, average_r, evidence_hash
FROM paper_checkpoint_kill_assessments
WHERE rule = 'DOCS19_KILL_2' AND kind = 'BREACH' AND detected_at <= CAST(:as_of AS timestamptz)
"""
KILL3_STORED_BREACH_SQL = """
SELECT triggering_trade_count, CAST(triggering_plan_id AS text) AS triggering_plan_id,
       triggering_closed_at, detected_at, cumulative_r, average_r, evidence_hash
FROM paper_checkpoint_kill_assessments
WHERE rule = 'DOCS19_KILL_3' AND kind = 'BREACH' AND detected_at <= CAST(:as_of AS timestamptz)
"""


def _stored_breach(
    run: QueryRunner, sql: str, as_of: datetime,
) -> tuple[dict[str, Any] | None, bool]:
    """(the persisted first breach or None, whether the record could be read)."""
    try:
        rows = run(sql, {"as_of": as_of})
        if not rows:
            return None, True
        row = rows[0]
        return {
            "n": int(row["triggering_trade_count"]),
            "plan_id": str(row["triggering_plan_id"]),
            "closed_at": str(row["triggering_closed_at"]),
            "detected_at": str(row["detected_at"]),
            "cumulative_r": str(row["cumulative_r"]),
            "average_r": str(row["average_r"]),
            "evidence_hash": str(row["evidence_hash"]),
            "recorded": True,
        }, True
    except Exception:  # an unreadable record is UNKNOWN, not "no breach"
        return None, False


def _fresh_breach(reading: Any) -> dict[str, Any] | None:
    if reading is None:
        return None
    return {
        "n": reading.n, "plan_id": reading.plan_id, "closed_at": reading.closed_at.isoformat(),
        "cumulative_r": str(reading.cumulative_r), "average_r": str(reading.average_r),
        "evidence_hash": reading.evidence_hash, "recorded": False,
    }


def kill2_trade_summary(run: QueryRunner, as_of: datetime) -> dict[str, Any] | None:
    """Kill 2 and Kill 3 inputs from the Kill 2 population (``closed``, ``average_r``).

    ``average_r`` is the latest complete cumulative mean, None from the first gap
    on (UNKNOWN, never PASS). ``breach`` (Kill 2) and ``kill3_breach`` (Kill 3) are
    each rule's persisted first breach, else the first breach of that rule's own
    walk: either one is shown even when the latest average has recovered (K3-8).
    None when the population cannot be read (UNKNOWN).
    """
    from swing_trading_assistant.strategy.checkpoint_kill import (
        assess_kill2,
        assess_kill3,
        load_kill2_population,
    )

    try:
        population = load_kill2_population(run, as_of=as_of)
    except Exception:  # read-only evidence: degrade to UNKNOWN, never fail the email
        return None
    assessment = assess_kill2(population.rows)
    kill3 = assess_kill3(population.rows)
    stored, stored_known = _stored_breach(run, KILL2_STORED_BREACH_SQL, as_of)
    stored3, stored3_known = _stored_breach(run, KILL3_STORED_BREACH_SQL, as_of)
    breach = stored or _fresh_breach(assessment.first_breach)
    kill3_breach = stored3 or _fresh_breach(kill3.first_breach)
    latest = assessment.latest
    return {
        "closed": assessment.closed_count,
        "average_r": (
            None if assessment.first_gap is not None or latest is None
            else str(latest.average_r)
        ),
        "gap_position": None if assessment.first_gap is None else assessment.first_gap.position,
        "missing_plan_ids": (
            [] if assessment.first_gap is None else list(assessment.first_gap.missing_plan_ids)
        ),
        "never_filled_excluded": len(population.never_filled),
        "breach": breach,
        "breach_record_known": stored_known,
        "kill3_breach": kill3_breach,
        "kill3_breach_record_known": stored3_known,
    }


def _research_dispositions(
    run: QueryRunner, as_of: datetime, last: date,
) -> ResearchDispositionSummary | None:
    """W-01g: dispositions recorded in the reported month (UTC calendar month of
    the last session) and proposals past the 7-day due window at ``as_of``.
    Data only, never mailed; degrades to None, never fails the scorecard."""
    start = datetime(last.year, last.month, 1, tzinfo=UTC)
    end = datetime(last.year + last.month // 12, last.month % 12 + 1, 1, tzinfo=UTC)
    try:
        return collect_disposition_summary(
            run, as_of=as_of, month_start=start, month_end=end,
            month=f"{last.year}-{last.month:02d}",
        )
    except Exception:  # read-only research evidence: degrade, never fail the email
        return None


def _decimal_text(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


# ---------------------------------------------------------------------------
# Rendering

NOT_AVAILABLE = "not available yet"
# Series whose terminal gap leaves a mailed number unavailable: Paper and QQQ are
# shown directly; SPY and invested feed the same-risk (ExpMatch) line.
DISPLAYED_GAP_SYMBOLS = frozenset({"Paper", "QQQ", "SPY", "invested"})
MISSING_DATA_SENTENCE = "Some numbers are not available yet because market data is missing."


def _signed(value: float | None) -> str:
    """Plain-English percent: '+3.3%', '-0.7%', '0.0%'; missing is 'not available yet'."""
    if value is None:
        return NOT_AVAILABLE
    rounded = round(value * 100, 1)
    return "0.0%" if rounded == 0 else f"{rounded:+.1f}%"


def _drop(value: float | None) -> str:
    return NOT_AVAILABLE if value is None else f"{value * 100:.1f}%"


def _day(value: date) -> str:
    return f"{value:%b} {value.day}"


def _span(start: date, end: date) -> str:
    days = (end - start).days + 1
    if days < 7:
        return f"{days} day{'s' if days != 1 else ''}"
    if days < 56:
        weeks = round(days / 7)
        return f"{weeks} week{'s' if weeks != 1 else ''}"
    return f"{round(days / 30.44)} months"


def _versus_qqq(gap: float | None) -> str:
    if gap is None:
        return "Paper vs QQQ not available yet"
    if gap == 0:
        return "Paper level with QQQ"
    return f"Paper {'ahead of' if gap > 0 else 'behind'} QQQ by {abs(gap):.1f} pts"


def _paper_qqq(series: Mapping[str, SeriesMetrics], gap: float | None) -> str:
    paper = _signed(series.get("Paper", EMPTY_METRICS).total_return)
    qqq = _signed(series.get("QQQ", EMPTY_METRICS).total_return)
    return f"Paper {paper}, QQQ {qqq}, {_versus_qqq(gap)}"


def _flag_line(flag: SafetyFlag) -> str:
    """One plain-English line for a TRUE safety flag (the stop rules of docs/19 §6)."""
    inputs = flag.inputs
    if flag.name == "behind_qqq_two_checkpoints":
        return ("Stop rule: Paper has trailed QQQ by more than 3 points over the past 6 months "
                "at two checkpoints in a row.")
    if flag.name == "average_r_below_floor" and "first_breach" in inputs:
        return (f"Stop rule: at closed trade {inputs['closed_trades']} the average trade had "
                f"lost {abs(Decimal(inputs['average_r'])):.2f} times its planned risk (worse "
                "than the 0.10 limit); later trades do not erase it.")
    if flag.name == "average_r_below_floor":
        return (f"Stop rule: after {inputs['closed_trades']} closed trades the average trade "
                f"lost {abs(Decimal(inputs['average_r'])):.2f} times its planned risk "
                "(worse than the 0.10 limit).")
    if flag.name == "no_edge_after_many_trades" and "first_breach" in inputs:
        return (f"Stop rule: at closed trade {inputs['closed_trades']} the average trade had "
                "not made money (average R at or below zero); later trades do not erase it.")
    if flag.name == "no_edge_after_many_trades":
        return (f"Stop rule: {inputs['closed_trades']} trades closed and the average trade "
                "has not made money.")
    excess = inputs["max_excess_drawdown"]
    return (f"Stop rule: Paper's drop from its high was {excess * 100:.1f} points worse than "
            f"QQQ's on the same day (limit 8); biggest drops Paper "
            f"{_drop(inputs['paper_max_drawdown'])}, QQQ {_drop(inputs['qqq_max_drawdown'])}.")


CASH_YIELD_LABEL = "If idle cash had earned T-bills"
CORE_SATELLITE_LABEL = "If the money not in trades had been held in QQQ"
HYPOTHETICAL_PREFIXES = (CASH_YIELD_LABEL + ":", CORE_SATELLITE_LABEL + ":")


def _cash_yield_line(performance: Performance) -> str:
    """W-23 line A: the W-01b "Paper + cash yield" series (hypothetical), both windows
    or nothing."""
    month = performance.month.get(PAPER_CASH_YIELD, EMPTY_METRICS).total_return
    since = performance.since_start.get(PAPER_CASH_YIELD, EMPTY_METRICS).total_return
    if month is None or since is None:
        return f"{CASH_YIELD_LABEL}: {NOT_AVAILABLE}"
    return (f"{CASH_YIELD_LABEL}: Paper {_signed(month)} this month, {_signed(since)} "
            "since start (hypothetical).")


def _core_satellite_line(line: CoreSatelliteLine | None) -> str:
    """W-23 line B: the self-financing QQQ core plus the Paper sleeve (hypothetical)."""
    values = (None if line is None else
              (line.month, line.qqq_month, line.since_start, line.qqq_since_start))
    if values is None or any(value is None for value in values):
        return f"{CORE_SATELLITE_LABEL}: {NOT_AVAILABLE}"
    month, qqq_month, since, qqq_since = values
    return (f"{CORE_SATELLITE_LABEL}: {_signed(month)} this month (QQQ alone "
            f"{_signed(qqq_month)}), {_signed(since)} since start (QQQ alone {_signed(qqq_since)}) "
            "(hypothetical, after 0.10% trading costs).")


def _status_line(facts: ScorecardFacts, end: date | None) -> str:
    upcoming = [c for c in CHECKPOINTS if end is None or c > end]
    review = (upcoming[0].isoformat() if upcoming
              else f"none pre-registered after {CHECKPOINTS[-1].isoformat()}")
    if facts.eligibility.paper_eligibility == PAPER_ELIGIBILITY_UNREGISTERED:
        status = "no Shadow generation registered yet"
    else:
        status = f"Paper eligibility {facts.eligibility.paper_eligibility}"
    return f"Lab status: {status}; next formal review {review}"


def _displayed_number_missing(gaps: Sequence[SeriesGap],
                              total_return_unknown: Sequence[str] = ()) -> bool:
    return (any(gap.terminal and gap.symbol in DISPLAYED_GAP_SYMBOLS for gap in gaps)
            or any(symbol in DISPLAYED_GAP_SYMBOLS for symbol in total_return_unknown))


def render_scorecard_email(facts: ScorecardFacts, *, month: str) -> tuple[str, str]:
    year, number = (int(part) for part in month.split("-"))
    since = facts.windows[0] if facts.windows else None
    performance = facts.performance
    subject = (f"{SUBJECT_PREFIX} Monthly scorecard {date(year, number, 1):%b} {year}: "
               f"{_versus_qqq(performance.since_start_vs_qqq_pp)}")
    lines: list[str] = []
    end = since.end if since is not None else None
    if since is not None and since.start is not None and end is not None:
        start = max(since.start, PAPER_START)
        lines.append(f"{date(year, number, 1):%b} {year}: "
                     + _paper_qqq(performance.month, performance.month_vs_qqq_pp))
        lines.append(f"Since {_day(start)} ({_span(start, end)}, simulated money): "
                     + _paper_qqq(performance.since_start, performance.since_start_vs_qqq_pp))
        lines.append("Same risk as Paper, in SPY: "
                     + _signed(performance.since_start.get("ExpMatch", EMPTY_METRICS).total_return))
        # W-23 hypothetical lines (labelled; never merged into the observed numbers).
        lines.append(_cash_yield_line(performance))
        lines.append(_core_satellite_line(facts.core_satellite))
    else:
        lines.append(f"Paper lab results: {NOT_AVAILABLE}.")
    lines.extend(_flag_line(flag) for flag in facts.safety_flags.all() if flag.triggered)
    lines.append(_status_line(facts, end))
    if _displayed_number_missing(facts.data_gaps, facts.total_return_unknown):
        lines.append(MISSING_DATA_SENTENCE)
    return subject, "\n".join(lines[:MAX_BODY_LINES])
