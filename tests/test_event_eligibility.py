from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.providers import (
    AlphaVantageEarningsEvent,
    MassiveCorporateEvent,
    MassiveCorporateEventStatus,
    MassiveTickerProfile,
    MassiveTickerType,
)
from swing_trading_assistant.workflows import (
    EarningsCalendarSnapshot,
    EarningsEvent,
    EarningsEventStatus,
    EarningsReleaseTiming,
    InstrumentEventProfile,
    SupportedAssetType,
    earnings_calendar_from_alpha_vantage,
    earnings_calendar_from_massive,
    evaluate_event_eligibility,
    instrument_event_profile_from_massive,
)

NOW = datetime(2026, 9, 2, 17, 0, tzinfo=UTC)


def _sessions() -> tuple[MarketSession, ...]:
    return tuple(
        MarketSession(
            date(2026, 9, day),
            datetime(2026, 9, day, 13, 30, tzinfo=UTC),
            datetime(2026, 9, day, 20, 0, tzinfo=UTC),
        )
        for day in (3, 4, 8, 9, 10)
    )


def _profile(asset_type: SupportedAssetType) -> InstrumentEventProfile:
    return InstrumentEventProfile(
        symbol="AAPL",
        asset_type=asset_type,
        source="MASSIVE_REFERENCE",
        complete=True,
        observed_at=NOW,
    )


def _calendar(*events: EarningsEvent) -> EarningsCalendarSnapshot:
    return EarningsCalendarSnapshot(
        symbol="AAPL",
        source="MASSIVE_TMX_CORPORATE_EVENTS",
        complete=True,
        observed_at=NOW,
        events=tuple(events),
    )


def test_ps_017_unknown_or_stale_company_earnings_data_blocks_entry() -> None:
    missing = evaluate_event_eligibility(
        symbol="AAPL",
        profile=_profile(SupportedAssetType.COMMON_STOCK),
        earnings=None,
        next_sessions=_sessions(),
        now=NOW,
    )
    stale = evaluate_event_eligibility(
        symbol="AAPL",
        profile=_profile(SupportedAssetType.COMMON_STOCK),
        earnings=EarningsCalendarSnapshot(
            symbol="AAPL",
            source="MASSIVE_TMX_CORPORATE_EVENTS",
            complete=True,
            observed_at=NOW - timedelta(days=2),
            events=(),
        ),
        next_sessions=_sessions(),
        now=NOW,
    )
    assert missing.reason_codes == ("EARNINGS_CALENDAR_MISSING",)
    assert stale.reason_codes == ("EARNINGS_CALENDAR_STALE",)
    assert not missing.eligible and not stale.eligible


def test_company_earnings_inside_five_sessions_blocks_entry() -> None:
    event = EarningsEvent(
        symbol="AAPL",
        event_date=date(2026, 9, 8),
        status=EarningsEventStatus.CONFIRMED,
        release_timing=EarningsReleaseTiming.AFTER_CLOSE,
    )
    result = evaluate_event_eligibility(
        symbol="AAPL",
        profile=_profile(SupportedAssetType.COMMON_STOCK),
        earnings=_calendar(event),
        next_sessions=_sessions(),
        now=NOW,
    )
    assert not result.eligible
    assert result.nearest_blocking_event == date(2026, 9, 8)
    assert result.reason_codes == ("EARNINGS_WITHIN_FIVE_SESSIONS",)


def test_complete_clear_company_calendar_passes() -> None:
    result = evaluate_event_eligibility(
        symbol="AAPL",
        profile=_profile(SupportedAssetType.COMMON_STOCK),
        earnings=_calendar(),
        next_sessions=_sessions(),
        now=NOW,
    )
    assert result.eligible
    assert result.reason_codes == ()


def test_verified_etf_does_not_require_a_company_earnings_calendar() -> None:
    result = evaluate_event_eligibility(
        symbol="AAPL",
        profile=_profile(SupportedAssetType.ETF),
        earnings=None,
        next_sessions=_sessions(),
        now=NOW,
    )
    assert result.eligible
    assert result.reason_codes == ("ETF_EARNINGS_GATE_NOT_APPLICABLE",)


def test_unknown_timing_outside_window_does_not_invent_a_near_term_event() -> None:
    event = EarningsEvent(
        symbol="AAPL",
        event_date=date(2026, 9, 20),
        status=EarningsEventStatus.PENDING,
        release_timing=EarningsReleaseTiming.UNKNOWN,
    )
    timing = evaluate_event_eligibility(
        symbol="AAPL",
        profile=_profile(SupportedAssetType.COMMON_STOCK),
        earnings=_calendar(event),
        next_sessions=_sessions(),
        now=NOW,
    )
    window = evaluate_event_eligibility(
        symbol="AAPL",
        profile=_profile(SupportedAssetType.COMMON_STOCK),
        earnings=_calendar(),
        next_sessions=_sessions()[:4],
        now=NOW,
    )
    assert timing.eligible
    assert timing.reason_codes == ()
    assert window.reason_codes == ("EVENT_SESSION_WINDOW_INCOMPLETE",)
    assert not window.eligible


def test_massive_reference_profile_maps_only_supported_asset_types() -> None:
    profile = instrument_event_profile_from_massive(
        MassiveTickerProfile(
            symbol="QQQ",
            ticker_type=MassiveTickerType.ETF,
            active=True,
            market="stocks",
            locale="us",
            currency="USD",
        ),
        observed_at=NOW,
    )
    assert profile.asset_type is SupportedAssetType.ETF
    assert profile.source == "MASSIVE_REFERENCE"


def test_massive_tmx_event_maps_to_a_complete_gate_snapshot() -> None:
    snapshot = earnings_calendar_from_massive(
        "AAPL",
        (
            MassiveCorporateEvent(
                symbol="AAPL",
                event_date=date(2026, 9, 8),
                event_type="earnings_announcement_date",
                status=MassiveCorporateEventStatus.CONFIRMED,
            ),
        ),
        observed_at=NOW,
    )
    result = evaluate_event_eligibility(
        symbol="AAPL",
        profile=_profile(SupportedAssetType.COMMON_STOCK),
        earnings=snapshot,
        next_sessions=_sessions(),
        now=NOW,
    )
    assert not result.eligible
    assert result.reason_codes == ("EARNINGS_WITHIN_FIVE_SESSIONS",)


def test_alpha_vantage_event_maps_to_a_complete_fail_closed_gate_snapshot() -> None:
    snapshot = earnings_calendar_from_alpha_vantage(
        "AAPL",
        (AlphaVantageEarningsEvent("AAPL", date(2026, 9, 8)),),
        observed_at=NOW,
    )
    result = evaluate_event_eligibility(
        symbol="AAPL",
        profile=_profile(SupportedAssetType.COMMON_STOCK),
        earnings=snapshot,
        next_sessions=_sessions(),
        now=NOW,
    )
    assert snapshot.source == "ALPHA_VANTAGE_EARNINGS_CALENDAR"
    assert not result.eligible
    assert result.reason_codes == ("EARNINGS_WITHIN_FIVE_SESSIONS",)
