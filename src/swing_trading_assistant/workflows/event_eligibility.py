"""Deterministic Champion earnings-event eligibility; unknown data fails closed."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum

from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.providers import (
    AlphaVantageEarningsEvent,
    MassiveCorporateEvent,
    MassiveCorporateEventStatus,
    MassiveTickerProfile,
    MassiveTickerType,
)

_PROFILE_MAX_AGE = timedelta(days=7)
_CALENDAR_MAX_AGE = timedelta(hours=36)


class SupportedAssetType(StrEnum):
    COMMON_STOCK = "COMMON_STOCK"
    ETF = "ETF"


class EarningsEventStatus(StrEnum):
    CONFIRMED = "CONFIRMED"
    APPROVED = "APPROVED"
    PENDING = "PENDING"
    UNCONFIRMED = "UNCONFIRMED"
    CANCELED = "CANCELED"
    POSTPONED = "POSTPONED"


class EarningsReleaseTiming(StrEnum):
    BEFORE_OPEN = "BEFORE_OPEN"
    AFTER_CLOSE = "AFTER_CLOSE"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class InstrumentEventProfile:
    symbol: str
    asset_type: SupportedAssetType
    source: str
    complete: bool
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class EarningsEvent:
    symbol: str
    event_date: date
    status: EarningsEventStatus
    release_timing: EarningsReleaseTiming


@dataclass(frozen=True, slots=True)
class EarningsCalendarSnapshot:
    symbol: str
    source: str
    complete: bool
    observed_at: datetime
    events: tuple[EarningsEvent, ...]


@dataclass(frozen=True, slots=True)
class EventEligibility:
    eligible: bool
    reason_codes: tuple[str, ...]
    nearest_blocking_event: date | None = None


def instrument_event_profile_from_massive(
    profile: MassiveTickerProfile, *, observed_at: datetime
) -> InstrumentEventProfile:
    _require_aware(observed_at)
    return InstrumentEventProfile(
        symbol=profile.symbol,
        asset_type=(
            SupportedAssetType.ETF
            if profile.ticker_type is MassiveTickerType.ETF
            else SupportedAssetType.COMMON_STOCK
        ),
        source="MASSIVE_REFERENCE",
        complete=True,
        observed_at=observed_at,
    )


def earnings_calendar_from_massive(
    symbol: str,
    events: tuple[MassiveCorporateEvent, ...],
    *,
    observed_at: datetime,
) -> EarningsCalendarSnapshot:
    _require_aware(observed_at)
    status_map = {
        MassiveCorporateEventStatus.APPROVED: EarningsEventStatus.APPROVED,
        MassiveCorporateEventStatus.CANCELED: EarningsEventStatus.CANCELED,
        MassiveCorporateEventStatus.CONFIRMED: EarningsEventStatus.CONFIRMED,
        MassiveCorporateEventStatus.HISTORICAL: EarningsEventStatus.UNCONFIRMED,
        MassiveCorporateEventStatus.PENDING_APPROVAL: EarningsEventStatus.PENDING,
        MassiveCorporateEventStatus.POSTPONED: EarningsEventStatus.POSTPONED,
        MassiveCorporateEventStatus.UNCONFIRMED: EarningsEventStatus.UNCONFIRMED,
    }
    normalized = symbol.strip().upper()
    return EarningsCalendarSnapshot(
        symbol=normalized,
        source="MASSIVE_TMX_CORPORATE_EVENTS",
        complete=True,
        observed_at=observed_at,
        events=tuple(
            EarningsEvent(
                symbol=event.symbol,
                event_date=event.event_date,
                status=status_map[event.status],
                release_timing=EarningsReleaseTiming.UNKNOWN,
            )
            for event in events
        ),
    )


def earnings_calendar_from_alpha_vantage(
    symbol: str,
    events: tuple[AlphaVantageEarningsEvent, ...],
    *,
    observed_at: datetime,
) -> EarningsCalendarSnapshot:
    """Map a complete Alpha Vantage calendar into the deterministic event gate."""
    _require_aware(observed_at)
    normalized = symbol.strip().upper()
    return EarningsCalendarSnapshot(
        symbol=normalized,
        source="ALPHA_VANTAGE_EARNINGS_CALENDAR",
        complete=True,
        observed_at=observed_at,
        events=tuple(
            EarningsEvent(
                symbol=event.symbol,
                event_date=event.report_date,
                status=EarningsEventStatus.UNCONFIRMED,
                release_timing=EarningsReleaseTiming.UNKNOWN,
            )
            for event in events
        ),
    )


def evaluate_event_eligibility(
    *,
    symbol: str,
    profile: InstrumentEventProfile | None,
    earnings: EarningsCalendarSnapshot | None,
    next_sessions: tuple[MarketSession, ...],
    now: datetime,
) -> EventEligibility:
    """Apply the five-session Champion earnings gate without inference."""
    _require_aware(now)
    normalized_symbol = symbol.strip().upper()
    if not normalized_symbol:
        raise ValueError("symbol must not be empty.")
    if len(next_sessions) < 5:
        return EventEligibility(False, ("EVENT_SESSION_WINDOW_INCOMPLETE",))
    sessions = next_sessions[:5]
    if (
        tuple(sorted(session.session_date for session in sessions))
        != tuple(session.session_date for session in sessions)
        or len({session.session_date for session in sessions}) != 5
    ):
        return EventEligibility(False, ("EVENT_SESSION_WINDOW_INVALID",))

    profile_codes = _profile_codes(normalized_symbol, profile, now)
    if profile_codes:
        return EventEligibility(False, tuple(profile_codes))
    assert profile is not None
    if profile.asset_type is SupportedAssetType.ETF:
        return EventEligibility(True, ("ETF_EARNINGS_GATE_NOT_APPLICABLE",))

    calendar_codes = _calendar_codes(normalized_symbol, earnings, now)
    if calendar_codes:
        return EventEligibility(False, tuple(calendar_codes))
    assert earnings is not None
    session_dates = {session.session_date for session in sessions}
    blocking = sorted(
        event.event_date
        for event in earnings.events
        if event.event_date in session_dates and event.status is not EarningsEventStatus.CANCELED
    )
    if blocking:
        return EventEligibility(False, ("EARNINGS_WITHIN_FIVE_SESSIONS",), blocking[0])
    return EventEligibility(True, ())


def _profile_codes(symbol: str, profile: InstrumentEventProfile | None, now: datetime) -> list[str]:
    if profile is None:
        return ["ASSET_CLASSIFICATION_MISSING"]
    _require_aware(profile.observed_at)
    codes: list[str] = []
    if profile.symbol != symbol:
        codes.append("ASSET_CLASSIFICATION_SYMBOL_MISMATCH")
    if profile.source != "MASSIVE_REFERENCE":
        codes.append("ASSET_CLASSIFICATION_SOURCE_UNTRUSTED")
    if not profile.complete:
        codes.append("ASSET_CLASSIFICATION_INCOMPLETE")
    age = now - profile.observed_at
    if not timedelta(0) <= age <= _PROFILE_MAX_AGE:
        codes.append("ASSET_CLASSIFICATION_STALE")
    return codes


def _calendar_codes(
    symbol: str, snapshot: EarningsCalendarSnapshot | None, now: datetime
) -> list[str]:
    if snapshot is None:
        return ["EARNINGS_CALENDAR_MISSING"]
    _require_aware(snapshot.observed_at)
    codes: list[str] = []
    if snapshot.symbol != symbol:
        codes.append("EARNINGS_CALENDAR_SYMBOL_MISMATCH")
    if snapshot.source not in {
        "ALPHA_VANTAGE_EARNINGS_CALENDAR",
        "MASSIVE_TMX_CORPORATE_EVENTS",
    }:
        codes.append("EARNINGS_CALENDAR_SOURCE_UNTRUSTED")
    if not snapshot.complete:
        codes.append("EARNINGS_CALENDAR_INCOMPLETE")
    age = now - snapshot.observed_at
    if not timedelta(0) <= age <= _CALENDAR_MAX_AGE:
        codes.append("EARNINGS_CALENDAR_STALE")
    for event in snapshot.events:
        if event.symbol != symbol:
            codes.append("EARNINGS_EVENT_SYMBOL_MISMATCH")
    return list(dict.fromkeys(codes))


def _require_aware(value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Event snapshot timestamps must be timezone-aware.")
