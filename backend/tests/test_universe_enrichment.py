from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest

from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.providers import (
    MassiveDailyBarsResponse,
    MassiveTickerReferenceResponse,
)
from swing_trading_assistant.universe_enrichment import (
    UniverseEnrichmentWorkItem,
    assess_nomination_profile_and_history,
)


def _sources(ticker_type: str = "CS") -> tuple[
    UniverseEnrichmentWorkItem,
    MassiveTickerReferenceResponse,
    MassiveDailyBarsResponse,
    tuple[MarketSession, ...],
    datetime,
]:
    first = date(2025, 12, 25)
    sessions = tuple(
        MarketSession(
            session_date=first + timedelta(days=index),
            open_at=datetime.combine(
                first + timedelta(days=index), datetime.min.time(), tzinfo=UTC
            ).replace(hour=14, minute=30),
            close_at=datetime.combine(
                first + timedelta(days=index), datetime.min.time(), tzinfo=UTC
            ).replace(hour=21),
        )
        for index in range(252)
    )
    work = UniverseEnrichmentWorkItem(uuid4(), "TEST", sessions[-1].session_date)
    result = {
        "ticker": "TEST",
        "type": ticker_type,
        "active": True,
        "market": "stocks",
        "locale": "us",
        "currency_name": "USD",
    }
    profile = MassiveTickerReferenceResponse(
        "TEST", "OK", result, {"status": "OK", "results": result}
    )
    rows = tuple(
        {
            "t": int(
                datetime.combine(
                    session.session_date, datetime.min.time(), tzinfo=UTC
                ).replace(hour=20).timestamp()
                * 1000
            ),
            "o": 100,
            "h": 102,
            "l": 99,
            "c": 101,
            "v": 600_000,
        }
        for session in sessions
    )
    bars = MassiveDailyBarsResponse(
        "TEST", "OK", rows, {"status": "OK", "results": list(rows)}
    )
    now = sessions[-1].close_at + timedelta(hours=1)
    return work, profile, bars, sessions, now


def test_common_stock_with_complete_liquid_history_is_review_eligible() -> None:
    work, profile, bars, sessions, now = _sources()

    result = assess_nomination_profile_and_history(
        work,
        profile_response=profile,
        bars_response=bars,
        history_sessions=sessions,
        recorded_at=now,
    )

    assert result.eligible is True
    assert result.status == "ELIGIBLE_FOR_MANIFEST_REVIEW"
    assert result.reason_codes == ()
    assert result.executable is False
    assert result.listing_sessions == 252


def test_etf_requires_classification_before_manifest_review() -> None:
    work, profile, bars, sessions, now = _sources("ETF")

    result = assess_nomination_profile_and_history(
        work,
        profile_response=profile,
        bars_response=bars,
        history_sessions=sessions,
        recorded_at=now,
    )

    assert result.eligible is False
    assert result.status == "REQUIRES_INSTRUMENT_CLASSIFICATION"
    assert result.reason_codes == ("DYNAMIC_ETF_REQUIRES_CLASSIFICATION",)
    assert result.executable is False


def test_incomplete_history_is_rejected_without_partial_evidence() -> None:
    work, profile, bars, sessions, now = _sources()
    incomplete = MassiveDailyBarsResponse(
        bars.symbol, bars.status, bars.results[:-1], bars.raw_payload
    )

    result = assess_nomination_profile_and_history(
        work,
        profile_response=profile,
        bars_response=incomplete,
        history_sessions=sessions,
        recorded_at=now,
    )

    assert result.eligible is False
    assert result.status == "REJECTED_PROFILE_OR_HISTORY"
    assert result.reason_codes == ("HISTORY_INCOMPLETE_OR_INVALID",)
    assert result.listing_sessions is None


def test_source_identity_mismatch_is_never_assessed() -> None:
    work, profile, bars, sessions, now = _sources()
    wrong = MassiveDailyBarsResponse("WRONG", bars.status, bars.results, bars.raw_payload)

    with pytest.raises(ValueError, match="identity"):
        assess_nomination_profile_and_history(
            work,
            profile_response=profile,
            bars_response=wrong,
            history_sessions=sessions,
            recorded_at=now,
        )
