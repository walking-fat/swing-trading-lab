"""Hypothetical "If the money not in trades had been held in QQQ" scorecard line (W-23).

Reporting only. It re-runs the Paper sleeve's actual fills through the W-06
self-financing core+satellite reconstruction (``strategy.core_satellite``,
ledger N-03): everything not in the sleeve sits in QQQ, entries are funded by
selling QQQ at the previous close, exit cash goes back to QQQ after T+1
settlement, 0.10 % per side. It never changes observed Paper equity and never
feeds ``Performance``, the safety flags or eligibility.

Inputs (read-only SQL, no schema change):

* fills: every ALPACA_PAPER fill of a CHAMPION_PAPER plan with an ENTRY or exit
  purpose (the W-15 execution-evidence fill scope), one ``SleeveFill`` per fill:
  session = America/New_York date of ``executed_at``, position id = plan id,
  raw fill price, ``funding_price`` = the plan's ``maximum_entry`` for buys;
* marks: the daily-bar close of each traded plan's symbol per session;
* QQQ: the scorecard's own total-return QQQ levels (W-01a) on the since-start
  calendar;
* cash factors: the scorecard's total-return BIL level ratio per session
  (``CASH_FACTOR_SOURCE``). DTB3 (P-01) is only a CSV input of the research
  scripts; nothing on the host stores it where the scorecard can read it;
* initial equity: observed Paper equity at the since-start base session.

Any missing input makes the line UNAVAILABLE with the reasons kept in the data;
there is never a partial number.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from swing_trading_assistant.strategy.core_satellite import (
    AVAILABLE,
    UNAVAILABLE,
    CoreSatelliteInputs,
    CoreSatelliteResult,
    FillSide,
    FundingInvariantError,
    SleeveFill,
    qqq_comparator_curve,
    reconstruct_core_satellite,
)

_LOGGER = logging.getLogger(__name__)

QueryRunner = Callable[[str, Mapping[str, Any]], list[dict[str, Any]]]

CASH_FACTOR_SOURCE = "BIL_TOTAL_RETURN_RATIO"
CASH_FACTOR_SOURCE_NOTE = (
    "daily ratio of the scorecard's total-return BIL level (DTB3 is not readable by the "
    "scorecard)")
MAX_LISTED_REASONS = 10

ENTRY_PURPOSE = "ENTRY"
# Same exit purposes as the W-15 execution-evidence ledger (execution_evidence.EXIT_PURPOSES).
EXIT_PURPOSES = ("ENSURE_PROTECTIVE_STOP", "EXIT_SUBMIT_MARKET_SELL",
                 "EXIT_SUBMIT_STOP_SELL", "EXIT_REPLACE_STOP_SELL")
_PURPOSES_SQL = ", ".join(f"'{purpose}'" for purpose in (ENTRY_PURPOSE, *EXIT_PURPOSES))

_FILL_SCOPE = f"""
  p.portfolio = 'CHAMPION_PAPER'
  AND f.broker = 'ALPACA_PAPER'
  AND oi.purpose IN ({_PURPOSES_SQL})
  AND CAST(timezone('America/New_York', f.executed_at) AS date)
      BETWEEN CAST(:start_date AS date) AND CAST(:end_date AS date)
  AND f.executed_at <= CAST(:as_of AS timestamptz)
  AND f.observed_at <= CAST(:as_of AS timestamptz)
"""

SLEEVE_FILLS_SQL = f"""
SELECT CAST(oi.trade_plan_id AS text) AS plan_id, i.symbol, oi.purpose,
       p.maximum_entry, f.quantity, f.price, f.executed_at,
       CAST(timezone('America/New_York', f.executed_at) AS date) AS fill_session
FROM paper_fill_observations f
JOIN order_intents oi ON oi.id = f.order_intent_id
JOIN trade_plans p ON p.id = oi.trade_plan_id
JOIN signals s ON s.id = p.signal_id
JOIN instruments i ON i.id = s.instrument_id
WHERE {_FILL_SCOPE}
ORDER BY f.executed_at, f.id
"""

SLEEVE_MARKS_SQL = f"""
SELECT instrument.symbol, bar.session_date, bar.close
FROM daily_bars bar JOIN instruments instrument ON instrument.id = bar.instrument_id
WHERE instrument.id IN (
    SELECT s.instrument_id
    FROM paper_fill_observations f
    JOIN order_intents oi ON oi.id = f.order_intent_id
    JOIN trade_plans p ON p.id = oi.trade_plan_id
    JOIN signals s ON s.id = p.signal_id
    WHERE {_FILL_SCOPE})
  AND bar.quality_status = 'VALID' AND bar.is_complete = true
  AND bar.session_date >= CAST(:start_date AS date)
  AND bar.session_date <= CAST(:end_date AS date)
ORDER BY instrument.symbol, bar.session_date, bar.ingested_at
"""


@dataclass(frozen=True, slots=True)
class SleeveRows:
    """Raw fills and bar marks as read; ``error`` set when a read failed."""

    fills: tuple[Mapping[str, Any], ...] = ()
    marks: tuple[Mapping[str, Any], ...] = ()
    error: str | None = None


def collect_sleeve_rows(run: QueryRunner, *, start: date, end: date,
                        as_of: datetime) -> SleeveRows:
    """SELECT only; a failed read degrades to ``error`` (the line is then UNAVAILABLE)."""
    params = {"start_date": start, "end_date": end, "as_of": as_of}
    try:
        fills = run(SLEEVE_FILLS_SQL, params)
        marks = run(SLEEVE_MARKS_SQL, params) if fills else []
    except Exception as error:  # informational line: degrade, never fail the scorecard
        return SleeveRows(error=type(error).__name__)
    return SleeveRows(tuple(dict(row) for row in fills), tuple(dict(row) for row in marks))


@dataclass(frozen=True, slots=True)
class CoreSatelliteLine:
    """Data behind the mailed hypothetical line. Returns are fractions; ``None`` = UNKNOWN.

    ``status`` is AVAILABLE only when the reconstruction and the QQQ comparator
    are both AVAILABLE on the whole since-start calendar; otherwise ``reasons``
    says why and every return is None (never a partial number)."""

    status: str
    since_start: float | None = None
    month: float | None = None
    qqq_since_start: float | None = None
    qqq_month: float | None = None
    start: date | None = None
    month_start: date | None = None
    end: date | None = None
    initial_equity: Decimal | None = None
    fills: int = 0
    funding_shortfalls: int = 0
    costs_usd: Decimal | None = None
    cash_factor_source: str = CASH_FACTOR_SOURCE
    reasons: tuple[str, ...] = ()

    @classmethod
    def unavailable(cls, *reasons: str) -> CoreSatelliteLine:
        return cls(UNAVAILABLE, reasons=tuple(reasons))

    def as_data(self) -> dict[str, Any]:
        def text(value: object) -> Any:
            if value is None:
                return "UNKNOWN"
            if isinstance(value, (date, Decimal)):
                return value.isoformat() if isinstance(value, date) else str(value)
            return value
        return {
            "status": self.status, "hypothetical": True,
            "since_start": text(self.since_start), "month": text(self.month),
            "qqq_since_start": text(self.qqq_since_start), "qqq_month": text(self.qqq_month),
            "start": text(self.start), "month_start": text(self.month_start),
            "end": text(self.end), "initial_equity": text(self.initial_equity),
            "fills": self.fills, "funding_shortfalls": self.funding_shortfalls,
            "costs_usd": text(self.costs_usd),
            "cash_factor_source": self.cash_factor_source,
            "cash_factor_source_note": CASH_FACTOR_SOURCE_NOTE,
            "reasons": list(self.reasons),
        }


def _decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _level(value: float | None) -> Decimal | None:
    if value is None or not math.isfinite(value) or value <= 0:
        return None
    return Decimal(repr(float(value)))


def _session(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def cash_factors_from_bil(sessions: Sequence[date],
                          bil: Sequence[float | None]) -> dict[date, Decimal | None]:
    """Factor for cash held from session i-1 to i: BIL total-return level ratio."""
    factors: dict[date, Decimal | None] = {}
    for index in range(1, len(sessions)):
        before, after = _level(bil[index - 1]), _level(bil[index])
        factors[sessions[index]] = (after / before if before is not None and after is not None
                                    else None)
    return factors


def build_inputs(
    sessions: Sequence[date], qqq: Sequence[float | None], bil: Sequence[float | None],
    initial_equity: float | None, rows: SleeveRows,
) -> tuple[CoreSatelliteInputs | None, tuple[str, ...], int]:
    """Assemble ``CoreSatelliteInputs`` on the since-start calendar.

    Returns (inputs or None, reasons it cannot be built, fills used). Fills dated
    after the last calendar session belong to a later report and are left out."""
    reasons: list[str] = []
    if rows.error is not None:
        reasons.append(f"sleeve fills unreadable ({rows.error})")
    if len(sessions) < 2:
        reasons.append("fewer than two sessions")
    equity = _level(initial_equity)
    if equity is None:
        reasons.append("Paper equity missing at the base session")
    if reasons or equity is None:
        return None, tuple(reasons), 0
    calendar = tuple(sessions)
    known = set(calendar)
    fills: list[SleeveFill] = []
    symbols: dict[str, str] = {}
    for row in rows.fills:
        session = _session(row.get("fill_session"))
        plan_id = str(row.get("plan_id"))
        purpose = str(row.get("purpose"))
        quantity, price = _decimal(row.get("quantity")), _decimal(row.get("price"))
        if session is None:
            reasons.append(f"fill of plan {plan_id} without a session")
            continue
        if session > calendar[-1]:
            continue
        if session < calendar[0] or session not in known:
            reasons.append(f"fill of plan {plan_id} on {session} is off the calendar")
            continue
        if quantity is None or quantity <= 0 or price is None or price <= 0:
            reasons.append(f"fill of plan {plan_id} on {session} without quantity or price")
            continue
        if purpose == ENTRY_PURPOSE:
            limit = _decimal(row.get("maximum_entry"))
            if limit is None or limit <= 0:
                reasons.append(f"entry fill of plan {plan_id} without a plan maximum entry")
                continue
            fills.append(SleeveFill(session, plan_id, FillSide.BUY, quantity, price, limit))
        elif purpose in EXIT_PURPOSES:
            fills.append(SleeveFill(session, plan_id, FillSide.SELL, quantity, price))
        else:
            reasons.append(f"fill of plan {plan_id} with purpose {purpose}")
            continue
        symbols[plan_id] = str(row.get("symbol"))
    if reasons:
        return None, tuple(reasons), 0
    closes: dict[str, dict[date, Decimal]] = {}
    for row in rows.marks:
        day, close = _session(row.get("session_date")), _decimal(row.get("close"))
        if day is not None and close is not None and close > 0:
            closes.setdefault(str(row.get("symbol")), {})[day] = close  # later ingest wins
    marks: dict[date, dict[str, Decimal]] = {}
    for session in calendar:
        for plan_id, symbol in symbols.items():
            close = closes.get(symbol, {}).get(session)
            if close is not None:
                marks.setdefault(session, {})[plan_id] = close
    inputs = CoreSatelliteInputs(
        calendar=calendar,
        qqq_levels={day: _level(value) for day, value in zip(calendar, qqq, strict=True)},
        cash_factors=cash_factors_from_bil(calendar, bil),
        fills=tuple(fills), marks=marks, initial_equity=equity,
    )
    return inputs, (), len(fills)


def _capped(reasons: Sequence[str]) -> tuple[str, ...]:
    listed = list(reasons[:MAX_LISTED_REASONS])
    if len(reasons) > MAX_LISTED_REASONS:
        listed.append(f"... {len(reasons) - MAX_LISTED_REASONS} more")
    return tuple(listed)


def _missing_reasons(missing: Sequence[tuple[date, str]]) -> tuple[str, ...]:
    return _capped([f"{day.isoformat()} {what}" for day, what in missing])


def _ratio(curve: Mapping[date, Decimal | None], start: date, end: date) -> float | None:
    first, last = curve.get(start), curve.get(end)
    if first is None or last is None or first <= 0:
        return None
    return float(last / first) - 1


def core_satellite_line(
    sessions: Sequence[date], month_start: date, qqq: Sequence[float | None],
    bil: Sequence[float | None], initial_equity: float | None, rows: SleeveRows,
) -> CoreSatelliteLine:
    """Run the reconstruction and the same-calendar QQQ comparator; all or nothing.
    Any unexpected error degrades to UNAVAILABLE (logged), never fails the scorecard."""
    try:
        return _core_satellite_line(sessions, month_start, qqq, bil, initial_equity, rows)
    except Exception as error:  # informational line: degrade, never fail the scorecard
        _LOGGER.exception("W-23 core+satellite line failed; rendered as not available")
        return CoreSatelliteLine.unavailable(f"calculation failed: {type(error).__name__}")


def _core_satellite_line(
    sessions: Sequence[date], month_start: date, qqq: Sequence[float | None],
    bil: Sequence[float | None], initial_equity: float | None, rows: SleeveRows,
) -> CoreSatelliteLine:
    inputs, reasons, used = build_inputs(sessions, qqq, bil, initial_equity, rows)
    if inputs is None:
        return CoreSatelliteLine.unavailable(*_capped(reasons))
    try:
        result: CoreSatelliteResult = reconstruct_core_satellite(inputs)
    except (ValueError, FundingInvariantError) as error:
        return CoreSatelliteLine.unavailable(f"reconstruction refused the inputs: {error}")
    if result.status != AVAILABLE:
        return CoreSatelliteLine.unavailable(*_missing_reasons(result.missing))
    comparator = qqq_comparator_curve(inputs.calendar, inputs.qqq_levels, inputs.initial_equity)
    if comparator.status != AVAILABLE:
        return CoreSatelliteLine.unavailable(*_missing_reasons(comparator.missing))
    curve = result.curve()
    start, end = inputs.calendar[0], inputs.calendar[-1]
    if month_start not in curve:
        return CoreSatelliteLine.unavailable(f"month base {month_start} is off the calendar")
    values = (_ratio(curve, start, end), _ratio(curve, month_start, end),
              _ratio(comparator.curve, start, end), _ratio(comparator.curve, month_start, end))
    if any(value is None for value in values):
        return CoreSatelliteLine.unavailable("curve value missing")
    since, month, qqq_since, qqq_month = values
    return CoreSatelliteLine(
        AVAILABLE, since, month, qqq_since, qqq_month, start, month_start, end,
        inputs.initial_equity, used, len(result.funding_shortfalls), result.costs(),
    )
