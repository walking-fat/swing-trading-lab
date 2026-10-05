"""Short owner emails (T3b) and ASSUMED exit advice for sent owner opportunities.

Owner policy 2026-09-28: every owner email is short and actionable.

* ``BUY`` email per qualified owner opportunity (<= 10 body lines).
* Withdrawal/expiry: one line.
* Signed strategy plan 2026-10-02 (ledger N-05/R-01): BUY and withdrawal/expiry
  subjects carry ``LAB_SIGNAL_PREFIX`` and the BUY body opens with
  ``LAB_SIGNAL_NOTICE``; the Paper strategy has no demonstrated edge on clean data.
* ``EXIT`` email when the recommended position (ASSUMED filled at the
  recommended entry; no account data exists until T10) hits its stop, reaches
  the partial-profit level, or reaches its time exit, using the same exit rules
  as the plan the opportunity came from (``fixed-10-v1`` or
  ``conditional-hold-v1``: reduce half at +1.5R, then ratchet the runner stop to
  at least entry using highest close minus 2 x signal ATR14; time exit on
  holding session 10, or conditional extension to at most 15).

Lifecycle rows live in ``owner_position_advice_events`` (append-only, one row
per allocation/basis/event) so T10 can append ``ACTUAL`` rows for real holdings.
Advice only: nothing here has execution authority.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from swing_trading_assistant.strategy.exit_policy import extension_conditions_met

SUBJECT_PREFIX = "[Swing]"
LAB_SIGNAL_PREFIX = f"{SUBJECT_PREFIX} LAB signal (unproven):"
LAB_SIGNAL_NOTICE = (
    "Lab signal from the Paper strategy, which has no demonstrated edge on clean data "
    "(strategy plan 2026-10-02). Executing it is your choice; the caps below are unchanged."
)
NEW_YORK = ZoneInfo("America/New_York")
LOS_ANGELES = ZoneInfo("America/Los_Angeles")
PARTIAL_R = Decimal("1.5")
RUNNER_ATR_MULTIPLE = Decimal("2")
BUY_MAX_LINES = 10
EXIT_MAX_LINES = 6
ASSUMED = "ASSUMED"
EXIT_EVENTS = ("PARTIAL_PROFIT", "STOP_HIT", "TIME_EXIT")
# NYSE full-day closures; weekday arithmetic is used for forward-looking dates only.
NYSE_HOLIDAYS = frozenset(date.fromisoformat(value) for value in (
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19",
    "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18",
    "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
))


def is_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in NYSE_HOLIDAYS


def nth_session(start: date, n: int) -> date:
    """The n-th trading session counting ``start`` (a trading day) as session 1."""
    day, count = start, 1
    while count < n:
        day += timedelta(days=1)
        if is_trading_day(day):
            count += 1
    return day


def is_conditional(policy: object) -> bool:
    return policy == "conditional-hold-v1"


def _d(value: object) -> Decimal:
    return Decimal(str(value))


def _money(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.01'))}"


def _pt(value: datetime) -> str:
    return value.astimezone(LOS_ANGELES).strftime("%a %m-%d %H:%M PT")


def partial_price(entry: Decimal, stop: Decimal) -> Decimal:
    return entry + PARTIAL_R * (entry - stop)


def _windows(opportunity: Mapping[str, Any]) -> list[tuple[datetime, datetime]]:
    result = []
    for window in opportunity.get("entry_windows") or ():
        opens = datetime.fromisoformat(str(window["opens_at"]).replace("Z", "+00:00"))
        closes = datetime.fromisoformat(str(window["closes_at"]).replace("Z", "+00:00"))
        result.append((opens, closes))
    return result


def render_buy_email(allocation: Mapping[str, Any]) -> tuple[str, str]:
    source = allocation["source"]
    item = source["opportunity"]
    symbol = str(item["symbol"])
    trigger, maximum = _d(item["entry_trigger"]), _d(item["maximum_entry"])
    stop = _d(item["initial_stop"])
    quantity = int(source["quantity"])
    windows = _windows(item)
    first_day = windows[0][0].astimezone(NEW_YORK).date() if windows else None
    expires = datetime.fromisoformat(str(item["expires_at"]).replace("Z", "+00:00"))
    if first_day is not None:
        day10 = nth_session(first_day, 10).isoformat()
        exit_line = (
            f"Reassess {day10} (session 10); hard exit {nth_session(first_day, 15).isoformat()} "
            "15:45 ET unless trend/progress extends"
            if is_conditional(item.get("exit_policy"))
            else f"Exit date: {day10} by 15:45 ET (session 10) if still held"
        )
    else:
        exit_line = "Exit date: session 10 after entry (15:45 ET)"
    lines = [
        LAB_SIGNAL_NOTICE,
        f"Entry: {trigger}-{maximum} USD (buy-stop at {trigger}; never above {maximum})"
        + (f", from {_pt(windows[0][0])}" if windows else ""),
        f"Size: {quantity} shares = ${_money(quantity * maximum)} at max, planned risk "
        f"${_money(_d(allocation['reserved_risk']))} (USD 100k basis; $5,000/$100 each, "
        "$15,000/$300 total, 3 slots)",
        f"Stop: {stop} - place immediately as a GTC stop at Robinhood after the fill",
        f"Partial profit: sell half at {_money(partial_price(trigger, stop))} "
        "(+1.5R from entry), then stop to at least entry",
        exit_line,
        f"Recommendation expires {_pt(expires)}; skip if above {maximum}, below "
        f"pullback low {item['pullback_low']}, or close < SMA50",
        f"Ref {str(allocation['id'])[:8]}; {item['strategy_version']} Paper signal "
        f"{item['signal_session']}. Exit alerts follow (assumed fill at {trigger}).",
    ]
    return f"{LAB_SIGNAL_PREFIX} BUY {symbol} ≤ {maximum}", "\n".join(lines[:BUY_MAX_LINES])


def render_withdrawal_email(allocation: Any, status: str) -> tuple[str, str]:
    symbol = str(allocation["symbol"])
    word = "EXPIRED" if status.startswith("EXPIRED") else "WITHDRAWN"
    return (
        f"{LAB_SIGNAL_PREFIX} {word} {symbol}",
        f"{symbol} recommendation (ref {str(allocation['id'])[:8]}) {word.lower()}: "
        "do not enter from the earlier email.",
    )


@dataclass(frozen=True, slots=True)
class Bar:
    session: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass(frozen=True, slots=True)
class AdviceEvent:
    code: str
    session: date
    price: Decimal
    quantity: int
    remaining: int
    stop_after: Decimal | None
    reason: str


def simulate_assumed_position(
    opportunity: Mapping[str, Any], quantity: int, bars: Sequence[Bar], *, today: date,
) -> list[AdviceEvent]:
    """Replay completed daily bars for the ASSUMED recommended position.

    Assumed fill: first entry-window session whose bar reaches the trigger
    (at the open if it gapped above the trigger but not above the maximum).
    Stop and partial-profit use completed bars (stop checked first; a gap
    through the stop is priced at the open). The time exit is advised on the
    exit session itself (``today``), so the owner can act before 15:45 ET.
    """
    trigger, maximum = _d(opportunity["entry_trigger"]), _d(opportunity["maximum_entry"])
    stop = _d(opportunity["initial_stop"])
    atr = _d(opportunity.get("fixed_signal_atr14") or 0)
    windows = {opens.astimezone(NEW_YORK).date() for opens, _ in _windows(opportunity)}
    events: list[AdviceEvent] = []
    ordered = sorted(bars, key=lambda bar: bar.session)
    entry: Decimal | None = None
    entry_index = 0
    for index, bar in enumerate(ordered):
        if bar.session not in windows or bar.open > maximum:
            continue
        if bar.open >= trigger:
            entry = bar.open
        elif bar.high >= trigger:
            entry = trigger
        else:
            continue
        entry_index = index
        break
    if entry is None:
        last_window = max(windows) if windows else None
        if last_window is not None and any(bar.session >= last_window for bar in ordered):
            events.append(AdviceEvent("NOT_FILLED", last_window, trigger, 0, 0, None,
                                      "entry range not reached"))
        return events
    held = ordered[entry_index:]
    events.append(AdviceEvent("ENTERED", held[0].session, entry, quantity, quantity, stop,
                              "ASSUMED fill at recommended entry"))
    risk = entry - stop
    target = entry + PARTIAL_R * risk
    remaining = quantity
    partial_done = False
    highest_close = entry
    conditional = is_conditional(opportunity.get("exit_policy"))
    maximum_day = 15 if conditional else 10
    closes: list[Decimal] = []
    for day_number, bar in enumerate(held, start=1):
        if bar.low <= stop:
            price = min(bar.open, stop) if day_number > 1 else stop
            events.append(AdviceEvent("STOP_HIT", bar.session, price, remaining, 0, None,
                                      f"low {bar.low} <= stop {stop}"))
            return events
        if not partial_done and bar.high >= target:
            sold = remaining // 2 if remaining >= 2 else remaining
            remaining -= sold
            partial_done = True
            stop = max(stop, entry)
            events.append(AdviceEvent("PARTIAL_PROFIT", bar.session, target, sold, remaining,
                                      stop, f"high {bar.high} >= +1.5R {target}"))
            if remaining == 0:
                return events
        closes.append(bar.close)
        highest_close = max(highest_close, bar.close)
        if partial_done and atr > 0:
            stop = max(stop, entry, highest_close - RUNNER_ATR_MULTIPLE * atr)
    # Time exit, evaluated for the current session (holding day counts today).
    last = held[-1].session
    holding_today = len(held) + 1 if is_trading_day(today) and today > last else len(held)
    if holding_today >= 10:
        due = holding_today >= maximum_day or not (
            conditional and extension_conditions_met(tuple(closes[-6:]), entry, risk)
        )
        if due:
            session = today if holding_today > len(held) else last
            events.append(AdviceEvent(
                "TIME_EXIT", session, held[-1].close, remaining, 0, None,
                f"holding session {min(holding_today, maximum_day)} time exit",
            ))
    return events


def render_exit_email(
    symbol: str, event: AdviceEvent, *, current_price: Decimal, allocation_id: object,
) -> tuple[str, str]:
    if event.code == "STOP_HIT":
        reason, action = "stop hit", f"Sell all remaining shares ({event.quantity}) if the " \
            "GTC stop did not already fill."
    elif event.code == "PARTIAL_PROFIT":
        reason = "partial-profit level reached"
        action = (f"Sell half ({event.quantity} shares) and move the GTC stop to "
                  f"{_money(event.stop_after or Decimal(0))}.")
    else:
        reason = "exit date reached"
        action = f"Sell all remaining shares ({event.quantity}) today before 15:45 ET."
    lines = [
        f"Action: {action}",
        f"Current price: {_money(current_price)} (last close); trigger: {event.reason}",
        f"Position ASSUMED (recommended entry, ref {str(allocation_id)[:8]}); "
        "ignore if you didn't buy.",
    ]
    return f"{SUBJECT_PREFIX} EXIT {symbol}: {reason}", "\n".join(lines[:EXIT_MAX_LINES])


SENT_ALLOCATIONS_SQL = """
SELECT allocation.* FROM owner_reference_allocations allocation
WHERE EXISTS (
  SELECT 1 FROM notification_outbox n
  WHERE n.source_id = allocation.id AND n.source_type = 'OWNER_REFERENCE'
    AND n.dedupe_key LIKE 'owner-reference:%' AND n.state = 'SENT'
)
AND NOT EXISTS (
  SELECT 1 FROM owner_position_advice_events done
  WHERE done.allocation_id = allocation.id AND done.basis = 'ASSUMED'
    AND done.event_code IN ('STOP_HIT', 'TIME_EXIT', 'NOT_FILLED')
)
ORDER BY allocation.created_at, allocation.id
"""
BARS_SQL = """
SELECT bar.session_date, bar.open, bar.high, bar.low, bar.close
FROM daily_bars bar JOIN instruments instrument ON instrument.id = bar.instrument_id
WHERE instrument.symbol = :symbol AND bar.quality_status = 'VALID' AND bar.is_complete = true
  AND bar.session_date >= :start AND bar.session_date < :today
ORDER BY bar.session_date
"""


def record_assumed_advice(
    session: Session, *, now: datetime,
) -> list[tuple[Mapping[str, Any], AdviceEvent, Decimal]]:
    """Append new ASSUMED lifecycle rows; return the new exit events to email."""
    today = now.astimezone(NEW_YORK).date()
    fresh: list[tuple[Mapping[str, Any], AdviceEvent, Decimal]] = []
    allocations = [dict(row) for row in session.execute(text(SENT_ALLOCATIONS_SQL)).mappings()]
    for allocation in allocations:
        item = allocation["source"]["opportunity"]
        windows = _windows(item)
        if not windows:
            continue
        start = windows[0][0].astimezone(NEW_YORK).date()
        bars = [
            Bar(row["session_date"], _d(row["open"]), _d(row["high"]), _d(row["low"]),
                _d(row["close"]))
            for row in session.execute(
                text(BARS_SQL), {"symbol": allocation["symbol"], "start": start, "today": today}
            ).mappings()
        ]
        events = simulate_assumed_position(
            item, int(allocation["source"]["quantity"]), bars, today=today
        )
        current = bars[-1].close if bars else _d(item["entry_trigger"])
        for event in events:
            inserted = session.execute(text("""
                INSERT INTO owner_position_advice_events
                  (id, allocation_id, basis, event_code, session_date, price, quantity,
                   remaining_quantity, stop_after, detail, created_at)
                VALUES (:id, :allocation, 'ASSUMED', :code, :session, :price, :quantity,
                        :remaining, :stop_after, CAST(:detail AS jsonb), :now)
                ON CONFLICT (allocation_id, basis, event_code) DO NOTHING
                RETURNING id
            """), {
                "id": uuid.uuid4(), "allocation": allocation["id"], "code": event.code,
                "session": event.session, "price": event.price, "quantity": event.quantity,
                "remaining": event.remaining, "stop_after": event.stop_after,
                "detail": json.dumps({"reason": event.reason, "basis_note": "ASSUMED"}),
                "now": now.astimezone(UTC),
            }).scalar_one_or_none()
            if inserted is not None and event.code in EXIT_EVENTS:
                fresh.append((allocation, event, current))
    return fresh

