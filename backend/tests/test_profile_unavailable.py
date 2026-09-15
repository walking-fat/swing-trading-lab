from dataclasses import FrozenInstanceError, asdict, replace
from datetime import UTC, date, datetime
from uuid import uuid4

import httpx
import pytest

from swing_trading_assistant.providers import (
    MassiveClient,
    MassiveError,
    MassiveTickerProfileUnavailable,
    MassiveTickerProfileUnavailableEvidence,
)
from swing_trading_assistant.universe_enrichment import (
    ASSESSMENT_VERSION,
    UniverseEnrichmentWorkItem,
    UniverseNominationAssessment,
    unavailable_nomination_profile,
)

SESSION = date(2026, 9, 14)
OBSERVED = datetime(2026, 9, 14, 23, 25, tzinfo=UTC)


def test_reference_404_has_immutable_sanitized_request_identity_without_retry() -> None:
    requests: list[httpx.Request] = []
    delays: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(404, json={"secret": "private-payload"})

    client = MassiveClient(
        "private-token", transport=httpx.MockTransport(handler), sleep=delays.append,
        now=lambda: OBSERVED,
    )
    try:
        with pytest.raises(MassiveTickerProfileUnavailable) as caught:
            client.ticker_reference_response(" zzzts ", as_of=SESSION)
    finally:
        client.close()
    evidence = caught.value.evidence
    assert len(requests) == 1
    assert delays == []
    assert evidence.symbol == "ZZZTS"
    assert evidence.as_of == SESSION
    assert evidence.observed_at == OBSERVED
    assert evidence.provider == "massive"
    assert evidence.operation == "ticker-profile"
    assert evidence.endpoint == "/v3/reference/tickers/{ticker}"
    assert evidence.http_status == 404
    assert "private" not in str(caught.value) + repr(asdict(evidence))
    assert not hasattr(evidence, "raw_payload")
    with pytest.raises(FrozenInstanceError):
        evidence.symbol = "AAPL"  # type: ignore[misc]


@pytest.mark.parametrize("status", [400, 401, 403, 408, 429, 500, 502, 503, 504])
def test_other_http_failures_never_become_terminal_unavailability(status: int) -> None:
    client = MassiveClient(
        "unused", max_attempts=1,
        transport=httpx.MockTransport(lambda _: httpx.Response(status)),
    )
    try:
        with pytest.raises(MassiveError) as caught:
            client.ticker_reference_response("ZZZTS", as_of=SESSION)
    finally:
        client.close()
    assert not isinstance(caught.value, MassiveTickerProfileUnavailable)


@pytest.mark.parametrize("content", [b"not-json", b"null", b"[]", b'{}',
                                     b'{"status":"OK","results":{"ticker":"WRONG"}}'])
def test_malformed_success_is_not_profile_unavailability(content: bytes) -> None:
    client = MassiveClient(
        "unused", transport=httpx.MockTransport(lambda _: httpx.Response(200, content=content)),
    )
    try:
        with pytest.raises(MassiveError) as caught:
            client.ticker_reference_response("ZZZTS", as_of=SESSION)
    finally:
        client.close()
    assert not isinstance(caught.value, MassiveTickerProfileUnavailable)


def test_transport_failure_is_not_profile_unavailability() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("private-payload", request=request)

    client = MassiveClient("unused", max_attempts=1, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(MassiveError) as caught:
            client.ticker_reference_response("ZZZTS", as_of=SESSION)
    finally:
        client.close()
    assert not isinstance(caught.value, MassiveTickerProfileUnavailable)
    assert "private-payload" not in str(caught.value)


def test_other_endpoint_404_is_not_profile_unavailability() -> None:
    client = MassiveClient(
        "unused", transport=httpx.MockTransport(lambda _: httpx.Response(404)),
    )
    try:
        with pytest.raises(MassiveError) as caught:
            client.daily_bars_response("ZZZTS", SESSION, SESSION)
    finally:
        client.close()
    assert not isinstance(caught.value, MassiveTickerProfileUnavailable)


@pytest.mark.parametrize("url", [
    "https://api.massive.com/v3/reference/tickers/WRONG?date=2026-09-14",
    "https://api.massive.com/v3/reference/tickers/ZZZTS?date=2026-09-13",
    "https://api.massive.com/wrong/ZZZTS?date=2026-09-14",
    "https://other.example/v3/reference/tickers/ZZZTS?date=2026-09-14",
])
def test_wrong_error_request_identity_never_becomes_terminal(url: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        request.url = httpx.URL(url)
        return httpx.Response(404)

    client = MassiveClient(
        "unused", transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(MassiveError) as caught:
            client.ticker_reference_response("ZZZTS", as_of=SESSION)
    finally:
        client.close()
    assert not isinstance(caught.value, MassiveTickerProfileUnavailable)


@pytest.mark.parametrize("symbol", ["", "../ZZZTS", "ZZZTS?date=2020-01-01", "é", "."])
def test_invalid_symbol_cannot_create_provider_unavailability(symbol: str) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        pytest.fail("Invalid symbol must fail before transport")

    client = MassiveClient("unused", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ValueError):
            client.ticker_reference_response(symbol, as_of=SESSION)
    finally:
        client.close()


def test_unavailable_is_terminal_processing_not_complete_assessment_or_eligibility() -> None:
    work = UniverseEnrichmentWorkItem(uuid4(), "ZZZTS", SESSION)
    evidence = MassiveTickerProfileUnavailableEvidence("ZZZTS", SESSION, OBSERVED)
    result = unavailable_nomination_profile(work, evidence=evidence)
    assert not isinstance(result, UniverseNominationAssessment)
    assert result.nomination_id == work.nomination_id
    assert result.status == "PROFILE_UNAVAILABLE"
    assert result.reason_codes == ("PROFILE_UNAVAILABLE",)
    assert result.assessment_version == ASSESSMENT_VERSION
    assert result.disposition_policy_version == "profile-unavailable-v1"
    assert result.processing_complete is True
    assert result.evidence_complete is False
    assert result.eligible is False
    assert result.executable is False
    assert result.evidence is evidence
    assert not hasattr(result, "listing_sessions")
    with pytest.raises(FrozenInstanceError):
        result.executable = True  # type: ignore[misc]


def test_unavailability_cannot_be_applied_to_other_nomination_session_or_symbol() -> None:
    evidence = MassiveTickerProfileUnavailableEvidence("ZZZTS", SESSION, OBSERVED)
    work = UniverseEnrichmentWorkItem(uuid4(), "ZZZTS", SESSION)
    for other in (replace(work, symbol="IREN"), replace(work, signal_session=date(2026, 9, 15))):
        with pytest.raises(ValueError, match="identity"):
            unavailable_nomination_profile(other, evidence=evidence)


def test_unavailability_requires_aware_observation_time() -> None:
    with pytest.raises(ValueError, match="identity"):
        MassiveTickerProfileUnavailableEvidence("ZZZTS", SESSION, OBSERVED.replace(tzinfo=None))
