"""Order-time market-data freshness (owner decision 2, 2026-09-27).

Quote age <= 5s is the only freshness gate for submitting an order in the
current cycle. A last trade is optional evidence: when it is older than the
bound (IEX prints can be sparse), a fresh, well-formed quote supplies the
reference price instead. Stale data is never an incident; the cycle records a
``SKIPPED_STALE_DATA`` outcome and retries on the next poll.

The process-local ledger below only counts deferrals for the 2-week review
(entries/exits deferred per day and the longest deferral). It grants no
authority and never changes an execution decision.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

QUOTE_MAX_AGE = timedelta(seconds=5)
TRADE_MAX_AGE = timedelta(seconds=5)
# Entry and exit share one bound: a quote-derived reference price needs a
# spread <= 0.25% of the midpoint.
QUOTE_REFERENCE_MAX_SPREAD = Decimal("0.0025")
SKIPPED_STALE_DATA = "SKIPPED_STALE_DATA"
STALE_KINDS = frozenset({"ENTRY", "EXIT"})
STALE_REASONS = frozenset({
    "QUOTE_STALE",
    "BROKER_SNAPSHOT_STALE",
    "CLOSED_SESSION_FACTS_STALE",
})
_NEW_YORK = ZoneInfo("America/New_York")
_MAX_OPEN_DEFERRALS = 256


def _aware(value: object) -> bool:
    return (
        isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None
    )


def quote_is_fresh(
    *, bid: object, ask: object, quote_at: object, now: datetime,
) -> bool:
    """Only this bound gates an order submitted in the current cycle."""
    return bool(
        isinstance(bid, Decimal) and isinstance(ask, Decimal)
        and bid.is_finite() and ask.is_finite() and 0 < bid < ask
        and _aware(quote_at) and _aware(now)
        and isinstance(quote_at, datetime)
        and timedelta(0) <= now - quote_at <= QUOTE_MAX_AGE
    )


def trade_is_fresh(*, last_trade: object, trade_at: object, now: datetime) -> bool:
    return bool(
        isinstance(last_trade, Decimal) and last_trade.is_finite() and last_trade > 0
        and _aware(trade_at) and _aware(now) and isinstance(trade_at, datetime)
        and timedelta(0) <= now - trade_at <= TRADE_MAX_AGE
    )


def quote_midpoint(bid: Decimal, ask: Decimal) -> Decimal:
    return (bid + ask) / Decimal(2)


def quote_spread_ok(bid: Decimal, ask: Decimal) -> bool:
    """Executable-quality spread required before a midpoint may stand in for a trade."""
    return (ask - bid) / quote_midpoint(bid, ask) <= QUOTE_REFERENCE_MAX_SPREAD


@dataclass
class _Deferral:
    started_at: datetime
    last_at: datetime
    reason: str


@dataclass
class _Day:
    day: date
    deferred: dict[str, set[str]] = field(default_factory=lambda: {"ENTRY": set(), "EXIT": set()})
    skipped_cycles: dict[str, int] = field(default_factory=lambda: {"ENTRY": 0, "EXIT": 0})
    by_reason: dict[str, int] = field(default_factory=dict)
    max_deferral_seconds: dict[str, float] = field(
        default_factory=lambda: {"ENTRY": 0.0, "EXIT": 0.0}
    )


class StaleDataLedger:
    """Bounded, process-local counters; lost on restart by design."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._open: dict[tuple[str, str], _Deferral] = {}
        self._cycle: list[dict[str, str]] = []
        self._day: _Day | None = None

    def _roll(self, now: datetime) -> _Day:
        today = now.astimezone(_NEW_YORK).date()
        if self._day is None or self._day.day != today:
            self._day = _Day(today)
        return self._day

    def begin_cycle(self) -> None:
        with self._lock:
            self._cycle = []

    def record_skip(self, kind: str, symbol: str, reason: str, now: datetime) -> None:
        if kind not in STALE_KINDS or reason not in STALE_REASONS or not _aware(now):
            return
        symbol = symbol if isinstance(symbol, str) and 0 < len(symbol) <= 15 else "UNKNOWN"
        with self._lock:
            day = self._roll(now)
            key = (kind, symbol)
            deferral = self._open.get(key)
            if deferral is None:
                if len(self._open) >= _MAX_OPEN_DEFERRALS:
                    return
                deferral = self._open[key] = _Deferral(now, now, reason)
            deferral.last_at = max(deferral.last_at, now)
            deferral.reason = reason
            day.deferred[kind].add(symbol)
            day.skipped_cycles[kind] += 1
            day.by_reason[reason] = day.by_reason.get(reason, 0) + 1
            duration = (deferral.last_at - deferral.started_at).total_seconds()
            day.max_deferral_seconds[kind] = max(day.max_deferral_seconds[kind], duration)
            entry = {"kind": kind, "symbol": symbol, "reason": reason}
            if entry not in self._cycle and len(self._cycle) < 64:
                self._cycle.append(entry)

    def record_fresh(self, kind: str, symbol: str, now: datetime) -> None:
        """Close a deferral: the symbol was evaluated with fresh data again."""
        if kind not in STALE_KINDS or not _aware(now):
            return
        with self._lock:
            deferral = self._open.pop((kind, symbol), None)
            if deferral is None:
                return
            day = self._roll(now)
            duration = (now - deferral.started_at).total_seconds()
            day.max_deferral_seconds[kind] = max(day.max_deferral_seconds[kind], duration)

    def cycle_skips(self) -> tuple[dict[str, str], ...]:
        with self._lock:
            return tuple(dict(item) for item in self._cycle)

    def snapshot(self, now: datetime) -> dict[str, object]:
        with self._lock:
            day = self._roll(now)
            open_max = {"ENTRY": 0.0, "EXIT": 0.0}
            for (kind, _symbol), deferral in self._open.items():
                open_max[kind] = max(open_max[kind], (now - deferral.started_at).total_seconds())
            return {
                "schema_version": 1,
                "day": day.day.isoformat(),
                "entries_deferred": len(day.deferred["ENTRY"]),
                "exits_deferred": len(day.deferred["EXIT"]),
                "entry_skipped_cycles": day.skipped_cycles["ENTRY"],
                "exit_skipped_cycles": day.skipped_cycles["EXIT"],
                "max_entry_deferral_seconds": round(
                    max(day.max_deferral_seconds["ENTRY"], open_max["ENTRY"]), 3),
                "max_exit_deferral_seconds": round(
                    max(day.max_deferral_seconds["EXIT"], open_max["EXIT"]), 3),
                "by_reason": dict(sorted(day.by_reason.items())),
                "open_deferrals": sorted(
                    f"{kind}:{symbol}" for kind, symbol in self._open
                )[:24],
            }


LEDGER = StaleDataLedger()


def record_skip(kind: str, symbol: str, reason: str, now: datetime | None = None) -> None:
    try:
        LEDGER.record_skip(kind, symbol, reason, now or datetime.now(UTC))
    except Exception:
        # Counting must never change an execution decision.
        return


def record_fresh(kind: str, symbol: str, now: datetime | None = None) -> None:
    try:
        LEDGER.record_fresh(kind, symbol, now or datetime.now(UTC))
    except Exception:
        return
