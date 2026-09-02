"""Strict normalization of exchange sessions and Massive daily bars."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from swing_trading_assistant.providers.massive import MassiveDailyBarsResponse
from swing_trading_assistant.strategy.champion_v1 import DailyBar

NEW_YORK = ZoneInfo("America/New_York")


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
    for raw in response.results:
        try:
            provider_timestamp = datetime.fromtimestamp(
                int(raw["t"]) / 1000,
                tz=UTC,
            )
            session_date = provider_timestamp.astimezone(NEW_YORK).date()
            values = {
                key: Decimal(str(raw[key])) for key in ("o", "h", "l", "c", "v")
            }
        except (KeyError, TypeError, ValueError, InvalidOperation) as error:
            raise BarIngestionError("Invalid Massive daily bar.") from error
        if session_date not in expected_by_date:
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
