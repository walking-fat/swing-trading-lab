"""Strict normalization of exchange sessions and Massive daily bars."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from swing_trading_assistant import execution_diagnostics as diagnostics
from swing_trading_assistant.providers.massive import MassiveDailyBarsResponse
from swing_trading_assistant.strategy.champion_v1 import DailyBar

NEW_YORK = ZoneInfo("America/New_York")
_LOGGER = logging.getLogger(__name__)

# Massive stamps a daily bar at New York midnight of its session. On 2026-12-07
# it stamped that session 02:00Z (21:00 ET the evening before) instead of
# 05:00Z. A stamp within this window of a New York midnight maps to that
# midnight's date. Six hours never reaches a prior session's close (16:00 ET at
# the latest) or a session's own open (09:30 ET at the earliest).
MASSIVE_BAR_STAMP_TOLERANCE = timedelta(hours=6)
_LOGGED_TOLERANCE_KEYS: set[tuple[str, int]] = set()


@dataclass(frozen=True, slots=True)
class MassiveBarStamp:
    provider_timestamp: datetime
    session_date: date
    tolerance_mapped: bool
    offset: timedelta


def massive_bar_stamp(raw_timestamp: object) -> MassiveBarStamp:
    """Map a Massive daily-bar ``t`` (epoch milliseconds) to its session date.

    The one shared rule for turning a Massive daily-bar stamp into a New York
    session date. An exact New York midnight keeps its date. A stamp within
    ``MASSIVE_BAR_STAMP_TOLERANCE`` of the nearest New York midnight maps to
    that midnight's date and is marked ``tolerance_mapped``; callers must still
    require the date to be an expected session. Any other stamp keeps the
    legacy rule (its New York calendar date). ``provider_timestamp`` is always
    the raw provider time. Raises ``TypeError``, ``ValueError`` or
    ``OverflowError`` for an unreadable stamp.
    """
    if isinstance(raw_timestamp, bool) or not isinstance(raw_timestamp, (int, float, str)):
        raise TypeError("Massive bar timestamp must be numeric.")
    provider_timestamp = datetime.fromtimestamp(int(raw_timestamp) / 1000, tz=UTC)
    local_date = provider_timestamp.astimezone(NEW_YORK).date()
    for candidate in (local_date, local_date + timedelta(days=1)):
        midnight = datetime.combine(candidate, time(0), NEW_YORK).astimezone(UTC)
        offset = provider_timestamp - midnight
        if offset == timedelta(0):
            return MassiveBarStamp(provider_timestamp, candidate, False, offset)
        if abs(offset) <= MASSIVE_BAR_STAMP_TOLERANCE:
            return MassiveBarStamp(provider_timestamp, candidate, True, offset)
    return MassiveBarStamp(provider_timestamp, local_date, False, timedelta(0))


def _report_tolerance_mapped(sessions: list[date], max_offset: timedelta) -> None:
    """Symbol-free record that non-midnight Massive stamps were accepted."""
    diagnostics.event("BAR_STAMP_TOLERANCE_MAPPED", provider="massive")
    minutes = int(max_offset.total_seconds() // 60)
    key = (max(sessions).isoformat(), minutes)
    if key in _LOGGED_TOLERANCE_KEYS:
        return
    if len(_LOGGED_TOLERANCE_KEYS) < 256:
        _LOGGED_TOLERANCE_KEYS.add(key)
    _LOGGER.warning(
        "MASSIVE_BAR_STAMP_TOLERANCE_MAPPED bars=%d latest_session=%s max_offset_minutes=%d; "
        "non-midnight provider stamps mapped to the nearest New York midnight session.",
        len(sessions), key[0], minutes,
    )


class BarIngestionError(ValueError):
    """Raised when a provider response cannot become strategy input."""


@dataclass(frozen=True, slots=True)
class MarketSession:
    session_date: date
    open_at: datetime
    close_at: datetime
    source: str = "alpaca"
    calendar_version: str = "alpaca-v2"


@dataclass(frozen=True, slots=True)
class NormalizedDailyBar:
    bar: DailyBar
    provider_timestamp: datetime
    ingested_at: datetime
    raw_content_hash: str
    provider: str = "massive"
    adjustment_basis: str = "split-adjusted-dividend-unadjusted"


def normalize_market_calendar(payload: list[dict[str, Any]]) -> tuple[MarketSession, ...]:
    sessions: list[MarketSession] = []
    seen: set[date] = set()
    for item in payload:
        try:
            session_date = date.fromisoformat(str(item["date"]))
            open_time = time.fromisoformat(str(item["open"]))
            close_time = time.fromisoformat(str(item["close"]))
        except (KeyError, TypeError, ValueError) as error:
            raise BarIngestionError("Invalid Alpaca calendar row.") from error
        if session_date in seen:
            raise BarIngestionError(f"Duplicate market session: {session_date.isoformat()}")
        seen.add(session_date)
        open_at = datetime.combine(session_date, open_time, NEW_YORK).astimezone(UTC)
        close_at = datetime.combine(session_date, close_time, NEW_YORK).astimezone(UTC)
        if close_at <= open_at:
            raise BarIngestionError("Market session close must be after open.")
        sessions.append(MarketSession(session_date, open_at, close_at))
    sessions.sort(key=lambda value: value.session_date)
    return tuple(sessions)


def normalize_massive_daily_bars(
    response: MassiveDailyBarsResponse,
    *,
    expected_sessions: tuple[MarketSession, ...],
    ingested_at: datetime,
    enforce_close_delay: bool = True,
) -> tuple[NormalizedDailyBar, ...]:
    """Return complete, gap-free strategy bars or fail the entire batch closed."""
    if ingested_at.tzinfo is None:
        raise BarIngestionError("ingested_at must be timezone-aware.")
    if response.status not in {"OK", "DELAYED"}:
        raise BarIngestionError("Massive response status is not usable.")
    expected_by_date = {session.session_date: session for session in expected_sessions}
    if len(expected_by_date) != len(expected_sessions):
        raise BarIngestionError("Expected market sessions contain duplicates.")
    if any(
        expected_sessions[index - 1].session_date >= expected_sessions[index].session_date
        for index in range(1, len(expected_sessions))
    ):
        raise BarIngestionError("Expected market sessions must be strictly ordered.")

    normalized_by_date: dict[date, NormalizedDailyBar] = {}
    tolerance_sessions: list[date] = []
    max_offset = timedelta(0)
    for raw in response.results:
        try:
            stamp = massive_bar_stamp(raw["t"])
            values = {
                key: Decimal(str(raw[key])) for key in ("o", "h", "l", "c", "v")
            }
        except (KeyError, TypeError, ValueError, OverflowError, InvalidOperation) as error:
            raise BarIngestionError("Invalid Massive daily bar.") from error
        provider_timestamp = stamp.provider_timestamp
        session_date = stamp.session_date
        if session_date not in expected_by_date:
            continue
        if stamp.tolerance_mapped and provider_timestamp >= expected_by_date[session_date].open_at:
            # Defensive: a tolerated stamp must precede its own session's open.
            continue
        if session_date in normalized_by_date:
            raise BarIngestionError(f"Duplicate Massive bar: {session_date.isoformat()}")
        open_, high, low, close, volume = (
            values["o"],
            values["h"],
            values["l"],
            values["c"],
            values["v"],
        )
        if not all(value.is_finite() for value in (open_, high, low, close, volume)):
            raise BarIngestionError("Massive OHLCV values must be finite.")
        if min(open_, high, low, close) <= 0 or volume < 0:
            raise BarIngestionError("Massive OHLC values must be positive and volume non-negative.")
        if high < max(open_, close, low) or low > min(open_, close, high):
            raise BarIngestionError("Massive OHLC range is inconsistent.")
        session = expected_by_date[session_date]
        if enforce_close_delay and ingested_at < session.close_at + timedelta(minutes=20):
            raise BarIngestionError(
                f"Session {session_date.isoformat()} is not complete plus the required delay."
            )
        canonical_raw = json.dumps(raw, sort_keys=True, separators=(",", ":"))
        normalized_by_date[session_date] = NormalizedDailyBar(
            bar=DailyBar(session_date, open_, high, low, close, volume),
            provider_timestamp=provider_timestamp,
            ingested_at=ingested_at.astimezone(UTC),
            raw_content_hash=hashlib.sha256(canonical_raw.encode()).hexdigest(),
        )
        if stamp.tolerance_mapped:
            tolerance_sessions.append(session_date)
            max_offset = max(max_offset, abs(stamp.offset))

    if tolerance_sessions:
        _report_tolerance_mapped(tolerance_sessions, max_offset)
    missing = [
        session.session_date.isoformat()
        for session in expected_sessions
        if session.session_date not in normalized_by_date
    ]
    if missing:
        raise BarIngestionError(
            f"Missing {len(missing)} complete session bars; first missing session: {missing[0]}"
        )
    return tuple(normalized_by_date[session.session_date] for session in expected_sessions)
