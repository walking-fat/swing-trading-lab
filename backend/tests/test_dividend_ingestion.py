"""W-01a dividend sources: Massive reference reads, Yahoo chart, split basis, caps."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest

from swing_trading_assistant.ingestion import dividends as dv
from swing_trading_assistant.providers.massive import MassiveClient, MassiveError
from swing_trading_assistant.total_return import Split, split_adjusted_amount, split_factor_after

NOW = datetime(2026, 10, 5, 16, tzinfo=UTC)


def _massive(handler: Any) -> MassiveClient:
    return MassiveClient("unused", transport=httpx.MockTransport(handler), max_attempts=1)


def _dividend(ticker: str, ex: str, amount: float, **extra: Any) -> dict[str, Any]:
    return {"ticker": ticker, "ex_dividend_date": ex, "cash_amount": amount,
            "currency": "USD", "pay_date": "2026-01-30", "dividend_type": "CD", **extra}


def test_massive_dividends_follow_cursor_pages_and_stay_read_only() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.method == "GET" and request.url.host == "api.massive.com"
        if request.url.path == "/v3/reference/splits":
            return httpx.Response(200, json={"status": "OK", "results": []})
        if "cursor" not in request.url.params:
            assert request.url.params["ticker"] == "SPY"
            assert request.url.params["ex_dividend_date.lte"] == "2026-09-25"
            return httpx.Response(200, json={
                "status": "OK", "results": [_dividend("SPY", "2025-12-19", 1.99)],
                "next_url": "https://api.massive.com/v3/reference/dividends?cursor=abc"})
        assert request.url.params["cursor"] == "abc"
        return httpx.Response(200, json={
            "status": "OK", "results": [_dividend("SPY", "2026-03-20", 1.80)]})

    source = dv.MassiveDividendSource(_massive(handler), now=lambda: NOW)
    fetch = dv.fetch_dividends(source, "SPY", date(2025, 1, 1), date(2026, 9, 25),
                               dv.FetchPurpose.BACKFILL, today=NOW.date())
    assert [r.ex_date for r in fetch.records] == [date(2025, 12, 19), date(2026, 3, 20)]
    assert fetch.records[0].cash_amount == Decimal("1.99")
    assert fetch.records[0].amount_basis == dv.BASIS_DECLARED
    assert fetch.source == "massive" and len(fetch.raw_payload_sha256) == 64
    assert len(seen) == 3


def test_massive_pagination_link_to_another_host_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "status": "OK", "results": [],
            "next_url": "https://evil.example/v3/reference/dividends?cursor=x"})

    with pytest.raises(MassiveError, match="pagination link"):
        _massive(handler).reference_dividends(
            "SPY", ex_date_gte=date(2025, 1, 1), ex_date_lte=date(2025, 2, 1))


def test_massive_invalid_or_foreign_rows_fail_visibly() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "OK",
                                         "results": [_dividend("QQQ", "2025-03-01", 1.0)]})

    with pytest.raises(MassiveError, match="invalid"):
        _massive(handler).reference_dividends(
            "SPY", ex_date_gte=date(2025, 1, 1), ex_date_lte=date(2025, 6, 1))

    def http_error(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"status": "NOT_AUTHORIZED"})

    source = dv.MassiveDividendSource(_massive(http_error), now=lambda: NOW)
    with pytest.raises(dv.DividendSourceError, match="HTTP 403"):
        source.fetch("SPY", date(2025, 1, 1), date(2025, 6, 1))


def test_massive_amounts_are_restated_on_the_split_adjusted_basis() -> None:
    splits = (Split(date(2024, 6, 10), Decimal(1), Decimal(10)),
              Split(date(2021, 7, 20), Decimal(1), Decimal(4)))
    rows = [_dividend("NVDA", "2021-06-09", 0.16), _dividend("NVDA", "2024-03-05", 0.04),
            _dividend("NVDA", "2024-06-11", 0.01)]
    records = dv.parse_massive_dividends("NVDA", rows, splits)
    adjusted = {r.ex_date: r.split_adjusted_cash_amount for r in records}
    # Before both splits: / (4 x 10); between them: / 10; after both: unchanged.
    assert adjusted[date(2021, 6, 9)] == Decimal("0.004")
    assert adjusted[date(2024, 3, 5)] == Decimal("0.004")
    assert adjusted[date(2024, 6, 11)] == Decimal("0.01")
    # A split executed on the ex-date itself does not restate that dividend.
    assert split_factor_after(date(2024, 6, 10), splits) == Decimal(1)
    assert split_adjusted_amount(Decimal("0.5"), date(2020, 1, 1), splits) == Decimal("0.0125")


def test_same_day_distributions_are_summed_into_one_record() -> None:
    rows = [_dividend("QQQ", "2025-12-22", 0.70), _dividend("QQQ", "2025-12-22", 0.05,
                                                              dividend_type="SC")]
    (record,) = dv.parse_massive_dividends("QQQ", rows, ())
    assert record.cash_amount == Decimal("0.75") and record.components == 2


def test_backfill_cap_and_forward_window_are_hard() -> None:
    class Never:
        name = "massive"

        def fetch(self, symbol: str, start: date, end: date) -> dv.DividendFetch:
            raise AssertionError("the cap must be checked before any read")

    with pytest.raises(dv.DividendCapError, match="after the cap"):
        dv.fetch_dividends(Never(), "SPY", date(2021, 9, 29), date(2026, 9, 26),
                           dv.FetchPurpose.BACKFILL, today=NOW.date())
    with pytest.raises(dv.DividendCapError, match="cannot start before"):
        dv.fetch_dividends(Never(), "SPY", date(2026, 8, 1), date(2026, 10, 1),
                           dv.FetchPurpose.SCORECARD_FORWARD, today=NOW.date())
    with pytest.raises(dv.DividendCapError, match="benchmarks only"):
        dv.fetch_dividends(Never(), "NVDA", date(2026, 9, 1), date(2026, 10, 1),
                           dv.FetchPurpose.SCORECARD_FORWARD, today=NOW.date())
    with pytest.raises(dv.DividendCapError, match="future"):
        dv.fetch_dividends(Never(), "SPY", date(2026, 9, 1), date(2026, 10, 6),
                           dv.FetchPurpose.SCORECARD_FORWARD, today=NOW.date())


def _yahoo_payload(symbol: str = "BIL") -> dict[str, Any]:
    stamps = [int(datetime(2026, 9, d, 13, 30, tzinfo=UTC).timestamp()) for d in (1, 2, 3)]
    return {"chart": {"result": [{
        "meta": {"symbol": symbol},
        "timestamp": stamps,
        "indicators": {"quote": [{"close": [91.5, 91.2, None]}],
                       "adjclose": [{"adjclose": [91.2, 91.2, 91.3]}]},
        "events": {"dividends": {str(stamps[1]): {"amount": 0.3, "date": stamps[1]}},
                   "splits": {}},
    }], "error": None}}


def test_yahoo_chart_parses_like_docs22_and_its_dividends_are_split_adjusted() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "query1.finance.yahoo.com"
        assert request.url.path == "/v8/finance/chart/BIL"
        assert request.url.params["events"] == "div,split"
        return httpx.Response(200, content=json.dumps(_yahoo_payload()))

    client = dv.YahooChartClient(transport=httpx.MockTransport(handler))
    chart = client.chart("BIL", date(2026, 9, 1), date(2026, 9, 3))
    assert chart.dates == (date(2026, 9, 1), date(2026, 9, 2))  # None close skipped
    assert chart.dividends == {date(2026, 9, 2): 0.3}
    fetch = dv.YahooDividendSource(client, now=lambda: NOW).fetch(
        "BIL", date(2026, 9, 1), date(2026, 9, 3))
    (record,) = fetch.records
    assert record.amount_basis == dv.BASIS_SPLIT_ADJUSTED
    assert record.split_adjusted_cash_amount == record.cash_amount == Decimal("0.3")


def test_yahoo_unreachable_or_malformed_is_a_visible_failure() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    with pytest.raises(dv.DividendSourceError, match="request failed"):
        dv.YahooChartClient(transport=httpx.MockTransport(down)).chart(
            "SPY", date(2026, 9, 1), date(2026, 9, 3))
    with pytest.raises(dv.DividendSourceError, match="invalid"):
        dv.parse_yahoo_chart({"chart": {"result": []}})


def test_source_selection_is_explicit() -> None:
    with pytest.raises(dv.DividendSourceError, match="unknown dividend source"):
        dv.source_for("polygon")
    with pytest.raises(dv.DividendSourceError, match="no Massive client"):
        dv.source_for("massive")
    assert dv.source_for("yahoo").name == "yahoo"


def test_validation_passes_on_a_consistent_reference_and_fails_on_a_missing_dividend() -> None:
    days = [date(2026, 9, d) for d in (1, 2, 3, 4)]
    closes = {days[0]: 100.0, days[1]: 99.0, days[2]: 99.5, days[3]: 100.0}
    dividends = {days[1]: 1.0}
    # Reference: Yahoo-style multiplicative adjustment, consistent with reinvestment.
    tr = [100.0, 100.0, 100.0 * 99.5 / 99.0, 100.0 * 100.0 / 99.0]
    chart = dv.YahooChart("XYZ", tuple(days), tuple(closes[d] for d in days), tuple(tr),
                          dividends, ())
    report = dv.validate_total_return("XYZ", "massive", closes, dividends, chart)
    assert report.passed, report.as_data()
    assert report.tr_vs_adjclose.max_relative_discrepancy == pytest.approx(0.0, abs=1e-12)
    missing = dv.validate_total_return("XYZ", "massive", closes, {}, chart)
    assert not missing.passed
    assert missing.tr_vs_adjclose.max_relative_discrepancy == pytest.approx(1 / 100.0, rel=0.02)
    assert missing.years_missing_dividends == (2026,)
    assert missing.ex_dates_only_in_yahoo == (days[1],)
