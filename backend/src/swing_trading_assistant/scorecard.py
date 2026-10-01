"""Paper benchmark scorecard (T3c): Paper vs SPY, QQQ, 60/40 and T-bills.

Monthly email (IMMEDIATE class) on the first trading day of each month at
08:00 America/Los_Angeles, dedupe ``scorecard:{YYYY-MM}`` (the reported month),
and on demand via ``scripts/render_scorecard.py``.

Metrics per window (month-to-date and since Paper start):

* total return: last / first session close value - 1;
* 60/40: 60% SPY + 40% IEF, rebalanced at the first session close of each month
  (AGG if IEF bars are missing, UNKNOWN if both are missing);
* T-bills: BIL (UNKNOWN if missing);
* exposure-matched: each day, Paper's prior-close invested fraction in SPY and
  the rest in BIL (cash at 0% when BIL is missing, flagged);
* max drawdown (peak-to-trough on session closes);
* Sharpe: daily excess over BIL, annualized with sqrt(252) (rf = 0 when BIL is
  missing, flagged).

Running costs: field present, excluded (owner decision 2026-09-28).

T6: one extra line compares fixed-10-v1 vs conditional-hold-v1 on closed Paper
trades (actual vs replayed counterfactual; see ``exit_comparison.py``).

The email (2026-10-01 owner request) is plain English for a non-expert: since-start
returns of Paper vs QQQ (the owner's bar), SPY, 60/40, cash and the same-risk SPY
mix, the biggest drop, closed trades, the exit-rule comparison and a verdict worded
against QQQ in percentage points. Sharpe, flags and the raw exit line stay in the
computed facts only.

Pre-registered checkpoints: 3 and 6 months from the Paper start (first fill
2026-09-10). Before 6 months the verdict is ON_TRACK/BEHIND; from 6 months, if
Paper does not beat the better of SPY or 60/40 and its max drawdown is not
clearly lower, the verdict is STOP_OR_PIVOT.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from swing_trading_assistant.owner_advice import is_trading_day

LOS_ANGELES = ZoneInfo("America/Los_Angeles")
PAPER_START = date(2026, 9, 10)
CHECKPOINT_3M = date(2026, 12, 10)
CHECKPOINT_6M = date(2027, 3, 10)
BENCHMARK_SYMBOLS = ("SPY", "QQQ", "IEF", "AGG", "BIL")
SCORECARD_LOCAL_TIME = time(8, 0)
SCORECARD_GRACE = timedelta(days=3)
SCORECARD_NAMESPACE = uuid.UUID("0c4f3b7e-6f39-4a55-9d0e-3b1e2a7c5d11")
TRADING_DAYS = 252
# "Clearly lower" risk: at least 25% lower max drawdown and at least 2pp lower.
CLEARLY_LOWER_RATIO = 0.75
CLEARLY_LOWER_POINTS = 0.02
MAX_BODY_LINES = 14
SUBJECT_PREFIX = "[Swing]"
UNKNOWN = "UNKNOWN"
ON_TRACK, BEHIND, STOP_OR_PIVOT = "ON_TRACK", "BEHIND", "STOP_OR_PIVOT"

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


# ---------------------------------------------------------------------------
# Window metrics and verdict


@dataclass(frozen=True, slots=True)
class SeriesMetrics:
    total_return: float | None
    max_drawdown: float | None
    sharpe: float | None


@dataclass(frozen=True, slots=True)
class WindowScore:
    label: str
    start: date | None
    end: date | None
    series: Mapping[str, SeriesMetrics]


@dataclass(frozen=True, slots=True)
class ScorecardFacts:
    as_of: datetime
    windows: tuple[WindowScore, ...]
    verdict: str
    verdict_note: str
    flags: tuple[str, ...] = ()
    running_costs: str = "EXCLUDED (owner decision 2026-09-28)"
    extra: Mapping[str, Any] = field(default_factory=dict)


def _metrics(path: Sequence[float] | None, rf: Sequence[float] | None) -> SeriesMetrics:
    if path is None or len(path) < 2:
        return SeriesMetrics(None, None, None)
    return SeriesMetrics(total_return(path), max_drawdown(path), sharpe(daily_returns(path), rf))


def score_window(
    label: str,
    sessions: Sequence[date],
    equity: Sequence[float | None],
    invested: Sequence[float | None],
    closes: Mapping[str, Sequence[float | None]],
) -> tuple[WindowScore, tuple[str, ...]]:
    """All inputs aligned on ``sessions``; the first session is the base close."""
    flags: list[str] = []

    def complete(values: Sequence[float | None] | None) -> list[float] | None:
        """Carry the last known value over interior gaps; a missing base is UNKNOWN."""
        if values is None or len(values) < 2 or values[0] is None or values[0] <= 0:
            return None
        result: list[float] = []
        for value in values:
            result.append(float(value) if value is not None and value > 0 else result[-1])
        return result

    paper = complete(equity)
    spy, qqq = complete(closes.get("SPY")), complete(closes.get("QQQ"))
    ief, agg, bil = (complete(closes.get(s)) for s in ("IEF", "AGG", "BIL"))
    bonds = ief or agg
    if ief is None and agg is not None:
        flags.append("60/40 uses AGG (IEF bars missing)")
    rf = daily_returns(bil) if bil is not None else None
    if bil is None:
        flags.append("BIL bars missing: T-bill UNKNOWN, Sharpe rf=0, ExpMatch cash 0%")
    blend = sixty_forty(sessions, spy, bonds) if spy is not None and bonds is not None else None
    matched = None
    if spy is not None and paper is not None:
        fractions = [
            (float(inv) / eq if inv is not None and eq else 0.0)
            for inv, eq in zip(invested, paper, strict=True)
        ]
        matched = exposure_matched(fractions, spy, bil)
    series = {
        "Paper": _metrics(paper, rf),
        "SPY": _metrics(spy, rf),
        "QQQ": _metrics(qqq, rf),
        "60/40": _metrics(blend, rf),
        "T-bill": _metrics(bil, None) if bil is not None else SeriesMetrics(None, None, None),
        "ExpMatch": _metrics(matched, rf),
    }
    window = WindowScore(label, sessions[0] if sessions else None,
                         sessions[-1] if sessions else None, series)
    return window, tuple(flags)


def verdict(since_start: WindowScore, *, as_of: date) -> tuple[str, str]:
    paper = since_start.series["Paper"]
    candidates = [
        (name, since_start.series[name]) for name in ("SPY", "60/40")
        if since_start.series[name].total_return is not None
    ]
    if paper.total_return is None or not candidates:
        return UNKNOWN, "Paper or SPY history missing"
    best_name, best = max(candidates, key=lambda item: item[1].total_return or 0.0)
    assert best.total_return is not None
    beats = paper.total_return > best.total_return
    clearly_lower = (
        paper.max_drawdown is not None and best.max_drawdown is not None
        and paper.max_drawdown <= best.max_drawdown * CLEARLY_LOWER_RATIO
        and best.max_drawdown - paper.max_drawdown >= CLEARLY_LOWER_POINTS
    )
    comparison = f"vs {best_name} {_pct(best.total_return)}"
    if as_of >= CHECKPOINT_6M:
        if not beats and not clearly_lower:
            return STOP_OR_PIVOT, (
                f"6-month checkpoint: no excess return, risk not lower ({comparison})"
            )
        return (ON_TRACK if beats else BEHIND), f"6-month checkpoint passed ({comparison})"
    stage = (
        "3-month checkpoint reached; 6-month decision " + CHECKPOINT_6M.isoformat()
        if as_of >= CHECKPOINT_3M
        else f"insufficient time; checkpoints {CHECKPOINT_3M.isoformat()} / "
        f"{CHECKPOINT_6M.isoformat()}"
    )
    return (ON_TRACK if beats else BEHIND), f"{stage} ({comparison})"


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


def _float(value: object) -> float | None:
    if value is None:
        return None
    try:
        number = float(Decimal(str(value)))
    except (ArithmeticError, ValueError):
        return None
    return number if math.isfinite(number) else None


def collect_scorecard_facts(
    run: QueryRunner, *, month_end: datetime, generated_at: datetime,
    month: str | None = None,
) -> ScorecardFacts:
    """Month-to-date (``month`` or the month of the last session <= ``month_end``)
    and since-start windows, all ending at the last completed session."""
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
    if not sessions_all:
        return ScorecardFacts(as_of, (), UNKNOWN, "no completed sessions", ("NO_SESSIONS",))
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
    for label, start in starts.items():
        indexes = [i for i, s in enumerate(sessions_all) if start <= s <= last]
        sessions = [sessions_all[i] for i in indexes]
        equity = [_float(rows[i]["equity"]) for i in indexes]
        invested = [_float(rows[i]["invested"]) for i in indexes]
        closes = {
            symbol: [bars.get(symbol, {}).get(s) for s in sessions]
            for symbol in BENCHMARK_SYMBOLS
        }
        window, window_flags = score_window(label, sessions, equity, invested, closes)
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
    code, note = verdict(windows[0], as_of=last)
    exit_line, trade_summary = _exit_comparison(run, as_of)
    return ScorecardFacts(as_of, tuple(windows), code, note, tuple(flags),
                          extra={"generated_at": generated_at.astimezone(UTC).isoformat(),
                                 "exit_comparison": exit_line,
                                 "closed_trades": trade_summary})


def _exit_comparison(run: QueryRunner, as_of: datetime) -> tuple[str, dict[str, Any] | None]:
    """T6 paired fixed-10 vs conditional-hold line plus closed-trade counts for the
    email; never blocks the scorecard (``None`` = not available)."""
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


def _decimal_text(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


# ---------------------------------------------------------------------------
# Rendering

NOT_AVAILABLE = "not available yet"
EMAIL_ROWS = (  # (series, label, note)
    ("Paper", "Paper", ""),
    ("QQQ", "QQQ", "(the bar to beat)"),
    ("SPY", "SPY", ""),
    ("60/40", "60/40", "(60% SPY, 40% bonds)"),
    ("T-bill", "Cash", "(T-bills)"),
)


def _pct(value: float | None) -> str:
    return UNKNOWN if value is None else f"{value * 100:+.1f}%"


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


def _long_day(value: date) -> str:
    return f"{_day(value)}, {value.year}"


def _span(start: date, end: date) -> str:
    days = (end - start).days + 1
    if days < 7:
        return f"{days} day{'s' if days != 1 else ''}"
    if days < 56:
        weeks = round(days / 7)
        return f"{weeks} week{'s' if weeks != 1 else ''}"
    return f"{round(days / 30.44)} months"


def _qqq_gap(window: WindowScore | None) -> float | None:
    """Paper minus QQQ since start, in percentage points of the displayed values."""
    if window is None:
        return None
    paper = window.series["Paper"].total_return
    qqq = window.series["QQQ"].total_return
    if paper is None or qqq is None:
        return None
    return round(round(paper * 100, 1) - round(qqq * 100, 1), 1)


def _versus_qqq(gap: float | None) -> str:
    if gap is None:
        return "Paper vs QQQ not available yet"
    if gap == 0:
        return "Paper level with QQQ"
    return f"Paper {'ahead of' if gap > 0 else 'behind'} QQQ by {abs(gap):.1f} pts"


def _stage(facts: ScorecardFacts, end: date | None) -> str:
    if facts.verdict == STOP_OR_PIVOT:
        return ("6-month checkpoint: Paper did not beat SPY or 60/40 and was not clearly "
                "safer. Stop or change the strategy.")
    if end is None or end < CHECKPOINT_3M:
        return f"Too early to judge; first checkpoint {_long_day(CHECKPOINT_3M)}."
    if end < CHECKPOINT_6M:
        return f"3-month checkpoint reached; decision at 6 months, {_long_day(CHECKPOINT_6M)}."
    return "6-month checkpoint passed."


def _trades_line(summary: Mapping[str, Any] | None) -> str:
    if summary is None:
        return f"Trades closed: {NOT_AVAILABLE}"
    closed, won = int(summary["closed"]), int(summary["won"])
    if closed == 0:
        return "Trades closed: none yet"
    average = Decimal(str(summary["average_r"]))
    return (f"Trades closed: {closed}, won {won} ({won / closed:.0%}), average "
            f"{average:+.2f}R (R = the planned loss per trade)")


def _exit_rules_line(summary: Mapping[str, Any] | None) -> str:
    if summary is None:
        return f"Exit rules: {NOT_AVAILABLE}"
    paired = int(summary["paired"])
    if paired == 0:
        return "Exit rules: no finished trades to compare yet"
    fixed, flexible = int(summary["fixed_actual"]), int(summary["conditional_actual"])
    if flexible == 0:
        used = f"all {paired} trades used the 10-day exit"
    elif fixed == 0:
        used = f"all {paired} trades used the flexible exit"
    else:
        used = f"{fixed} used the 10-day exit, {flexible} the flexible exit"
    fixed_r, flexible_r = summary["fixed_average_r"], summary["conditional_average_r"]
    if fixed_r is None or flexible_r is None:
        return f"Exit rules: {NOT_AVAILABLE}"
    fixed_value, flexible_value = Decimal(str(fixed_r)), Decimal(str(flexible_r))
    if round(fixed_value, 2) == round(flexible_value, 2):
        return f"Exit rules: no difference yet ({used})"
    return (f"Exit rules: 10-day exit {fixed_value:+.2f}R vs flexible exit (may hold "
            f"past day 10) {flexible_value:+.2f}R per trade ({used}; the other is replayed)")


def render_scorecard_email(facts: ScorecardFacts, *, month: str) -> tuple[str, str]:
    year, number = (int(part) for part in month.split("-"))
    since = facts.windows[0] if facts.windows else None
    gap = _qqq_gap(since)
    subject = (f"{SUBJECT_PREFIX} Monthly scorecard {date(year, number, 1):%b} {year}: "
               f"{_versus_qqq(gap)}")
    lines: list[str] = []
    end = since.end if since is not None else None
    if since is not None and since.start is not None and end is not None:
        start = max(since.start, PAPER_START)
        lines.append(f"Paper lab, {_day(start)} \u2013 {_day(end)} "
                     f"({_span(start, end)}, simulated money):")
        for key, label, note in EMAIL_ROWS:
            value = _signed(since.series[key].total_return)
            lines.append(f"  {label:<10}{value:>7}" + (f"   {note}" if note else ""))
        lines.append("  Same risk as Paper, in SPY: "
                     + _signed(since.series["ExpMatch"].total_return))
        lines.append(f"Biggest drop: Paper {_drop(since.series['Paper'].max_drawdown)}, "
                     f"QQQ {_drop(since.series['QQQ'].max_drawdown)}")
        month_window = facts.windows[1] if len(facts.windows) > 1 else None
        if month_window is not None and month_window.start != since.start:
            lines.append(
                f"This month: Paper {_signed(month_window.series['Paper'].total_return)}, "
                f"QQQ {_signed(month_window.series['QQQ'].total_return)}")
    else:
        lines.append(f"Paper lab results: {NOT_AVAILABLE}.")
    summary = facts.extra.get("closed_trades")
    summary = summary if isinstance(summary, Mapping) else None
    lines.append(_trades_line(summary))
    lines.append(_exit_rules_line(summary))
    if gap is None:
        position = "QQQ comparison not available yet."
    elif gap == 0:
        position = "LEVEL with QQQ."
    else:
        position = f"{'AHEAD of' if gap > 0 else 'BEHIND'} QQQ by {abs(gap):.1f} pts."
    lines.append(f"Verdict: {position} {_stage(facts, end)}")
    lines.append(str(facts.extra.get("live_account_line") or "Real account: not connected yet."))
    if facts.flags:
        lines.append("Note: some market data was missing; those numbers may be rough.")
    return subject, "\n".join(lines[:MAX_BODY_LINES])
