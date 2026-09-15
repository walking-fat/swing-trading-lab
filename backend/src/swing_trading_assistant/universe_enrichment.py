"""Deterministic profile/history assessment for non-executable nominations."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from statistics import median
from uuid import UUID

from swing_trading_assistant.ingestion import (
    BarIngestionError,
    MarketSession,
    normalize_massive_daily_bars,
)
from swing_trading_assistant.providers import (
    MassiveDailyBarsResponse,
    MassiveTickerProfileUnavailableEvidence,
    MassiveTickerReferenceResponse,
)

ASSESSMENT_VERSION = "profile-history-v1"
ENRICHMENT_BATCH_SIZE = 10
MIN_LISTING_SESSIONS = 252
MIN_PRICE = Decimal("10")
MIN_MEDIAN_DOLLAR_VOLUME_20 = Decimal("50000000")


@dataclass(frozen=True, slots=True)
class UniverseEnrichmentWorkItem:
    nomination_id: UUID
    symbol: str
    signal_session: date


@dataclass(frozen=True, slots=True)
class UniverseNominationAssessment:
    assessment_version: str
    nomination_id: UUID
    symbol: str
    signal_session: date
    ticker_type: str | None
    listing_sessions: int | None
    latest_close: Decimal | None
    median_dollar_volume_20: Decimal | None
    eligible: bool
    status: str
    reason_codes: tuple[str, ...]
    executable: bool = False


@dataclass(frozen=True, slots=True)
class UniverseNominationProfileUnavailable:
    """Terminal processing disposition with unknown, not admitted eligibility."""

    nomination_id: UUID
    symbol: str
    signal_session: date
    evidence: MassiveTickerProfileUnavailableEvidence
    assessment_version: str = field(default=ASSESSMENT_VERSION, init=False)
    disposition_policy_version: str = field(default="profile-unavailable-v1", init=False)
    status: str = field(default="PROFILE_UNAVAILABLE", init=False)
    reason_codes: tuple[str, ...] = field(default=("PROFILE_UNAVAILABLE",), init=False)
    eligible: bool = field(default=False, init=False)
    executable: bool = field(default=False, init=False)
    evidence_complete: bool = field(default=False, init=False)
    processing_complete: bool = field(default=True, init=False)

    def __post_init__(self) -> None:
        if self.symbol != self.evidence.symbol or self.signal_session != self.evidence.as_of:
            raise ValueError("Universe unavailable-profile source identity is inconsistent.")


def unavailable_nomination_profile(
    work: UniverseEnrichmentWorkItem,
    *,
    evidence: MassiveTickerProfileUnavailableEvidence,
) -> UniverseNominationProfileUnavailable:
    return UniverseNominationProfileUnavailable(
        nomination_id=work.nomination_id,
        symbol=work.symbol,
        signal_session=work.signal_session,
        evidence=evidence,
    )


def assess_nomination_profile_and_history(
    work: UniverseEnrichmentWorkItem,
    *,
    profile_response: MassiveTickerReferenceResponse,
    bars_response: MassiveDailyBarsResponse,
    history_sessions: tuple[MarketSession, ...],
    recorded_at: datetime,
) -> UniverseNominationAssessment:
    """Assess one nomination without creating universe or execution authority."""
    if (
        not work.symbol
        or work.symbol != work.symbol.strip().upper()
        or profile_response.symbol != work.symbol
        or bars_response.symbol != work.symbol
        or not history_sessions
        or history_sessions[-1].session_date != work.signal_session
    ):
        raise ValueError("Universe enrichment source identity is inconsistent.")

    result = profile_response.result
    ticker_type_value = result.get("type")
    ticker_type = (
        ticker_type_value.strip().upper()
        if isinstance(ticker_type_value, str) and ticker_type_value.strip()
        else None
    )
    reasons: list[str] = []
    if result.get("active") is not True:
        reasons.append("PROFILE_NOT_ACTIVE")
    if str(result.get("market", "")).strip().lower() != "stocks":
        reasons.append("PROFILE_MARKET_INELIGIBLE")
    if str(result.get("locale", "")).strip().lower() != "us":
        reasons.append("PROFILE_LOCALE_INELIGIBLE")
    if str(result.get("currency_name", "")).strip().upper() != "USD":
        reasons.append("PROFILE_CURRENCY_INELIGIBLE")
    if ticker_type == "ETF":
        reasons.append("DYNAMIC_ETF_REQUIRES_CLASSIFICATION")
    elif ticker_type != "CS":
        reasons.append("INSTRUMENT_TYPE_INELIGIBLE")

    listing_sessions: int | None = None
    latest_close: Decimal | None = None
    median_dollar_volume_20: Decimal | None = None
    try:
        normalized = normalize_massive_daily_bars(
            bars_response,
            expected_sessions=history_sessions,
            ingested_at=recorded_at,
        )
    except BarIngestionError:
        reasons.append("HISTORY_INCOMPLETE_OR_INVALID")
    else:
        listing_sessions = len(normalized)
        if listing_sessions != MIN_LISTING_SESSIONS:
            reasons.append("LISTING_HISTORY_BELOW_MINIMUM")
        raw_latest_close = normalized[-1].bar.close
        raw_median_dollar_volume_20 = Decimal(
            median(item.bar.close * item.bar.volume for item in normalized[-20:])
        )
        latest_close = raw_latest_close.quantize(
            Decimal("0.00000001"), rounding=ROUND_HALF_UP
        )
        median_dollar_volume_20 = raw_median_dollar_volume_20.quantize(
            Decimal("0.00000001"), rounding=ROUND_HALF_UP
        )
        if raw_latest_close < MIN_PRICE:
            reasons.append("PRICE_BELOW_MINIMUM")
        if raw_median_dollar_volume_20 < MIN_MEDIAN_DOLLAR_VOLUME_20:
            reasons.append("MEDIAN_DOLLAR_VOLUME_BELOW_MINIMUM")

    reason_codes = tuple(dict.fromkeys(reasons))
    eligible = not reason_codes
    status = "REJECTED_PROFILE_OR_HISTORY"
    if eligible:
        status = "ELIGIBLE_FOR_MANIFEST_REVIEW"
    elif reason_codes == ("DYNAMIC_ETF_REQUIRES_CLASSIFICATION",):
        status = "REQUIRES_INSTRUMENT_CLASSIFICATION"
    return UniverseNominationAssessment(
        assessment_version=ASSESSMENT_VERSION,
        nomination_id=work.nomination_id,
        symbol=work.symbol,
        signal_session=work.signal_session,
        ticker_type=ticker_type,
        listing_sessions=listing_sessions,
        latest_close=latest_close,
        median_dollar_volume_20=median_dollar_volume_20,
        eligible=eligible,
        status=status,
        reason_codes=reason_codes,
    )
