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
MAX_BODY_LINES = 12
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


COLUMNS = ("Paper", "SPY", "QQQ", "60/40", "T-bill", "ExpMatch")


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
    return ScorecardFacts(as_of, tuple(windows), code, note, tuple(flags),
                          extra={"generated_at": generated_at.astimezone(UTC).isoformat(),
                                 "exit_comparison": _exit_comparison_line(run, as_of)})


def _exit_comparison_line(run: QueryRunner, as_of: datetime) -> str:
    """T6 paired fixed-10 vs conditional-hold line; never blocks the scorecard."""
    from swing_trading_assistant.exit_comparison import collect_exit_comparison

    try:
        return collect_exit_comparison(run, as_of=as_of).summary_line()
    except Exception:  # read-only research evidence: degrade, never fail the email
        return "Exit A/B: UNKNOWN"


# ---------------------------------------------------------------------------
# Rendering


def _pct(value: float | None) -> str:
    return UNKNOWN if value is None else f"{value * 100:+.1f}%"


def _dd(value: float | None) -> str:
    return UNKNOWN if value is None else f"{value * 100:.1f}%"


def _sr(value: float | None) -> str:
    return UNKNOWN if value is None else f"{value:.2f}"


def render_scorecard_email(facts: ScorecardFacts, *, month: str) -> tuple[str, str]:
    subject = f"{SUBJECT_PREFIX} Monthly scorecard {month}: {facts.verdict}"
    lines = [f"Verdict: {facts.verdict} - {facts.verdict_note}"]
    header = f"{'':<12}" + "".join(f"{name:>9}" for name in COLUMNS)
    lines.append(header)
    for window in facts.windows:
        lines.append(f"{window.label:<12}" + "".join(
            f"{_pct(window.series[name].total_return):>9}" for name in COLUMNS))
    if facts.windows:
        since = facts.windows[0]
        lines.append(f"{'MaxDD since':<12}" + "".join(
            f"{_dd(since.series[name].max_drawdown):>9}" for name in COLUMNS))
        lines.append(f"{'Sharpe since':<12}" + "".join(
            f"{_sr(since.series[name].sharpe):>9}" for name in COLUMNS))
        lines.append(f"Window: {since.start} close -> {since.end} close; costs "
                     f"{facts.running_costs}.")
    exit_line = facts.extra.get("exit_comparison")
    if isinstance(exit_line, str) and exit_line:
        lines.append(exit_line[:200])
    if facts.flags:
        lines.append("Data: " + "; ".join(facts.flags)[:300])
    return subject, "\n".join(lines[:MAX_BODY_LINES])
