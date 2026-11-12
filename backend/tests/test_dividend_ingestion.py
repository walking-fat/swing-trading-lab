"""W-01a dividend sources: Massive reference reads, Yahoo chart, split basis, caps."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest

from scripts import benchmark_dividends as bd
from swing_trading_assistant.ingestion import dividends as dv
from swing_trading_assistant.persistence.benchmark_dividends import StoreOutcome
from swing_trading_assistant.providers.massive import MassiveClient, MassiveError
from swing_trading_assistant.total_return import (
    Split,
    split_adjusted_amount,
    split_factor_after,
    total_return_closes,
)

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


# Reference lag: an AGG-like monthly payer, ex-date on the first business day.
# Massive has 09-01, 10-01 and 11-02; Yahoo (internally consistent) may still lack
# the recent ones.
LAG_END = date(2026, 11, 6)
LAG_SESSIONS = [date.fromordinal(n) for n in range(date(2026, 8, 31).toordinal(),
                                                   LAG_END.toordinal() + 1)
                if date.fromordinal(n).weekday() < 5]
LAG_CLOSES = {day: 100.0 + 0.01 * i for i, day in enumerate(LAG_SESSIONS)}
LAG_SOURCE = {date(2026, 9, 1): 0.35, date(2026, 10, 1): 0.36, date(2026, 11, 2): 0.35}
LAG_HISTORY = {date(2026, 6, 1): 0.34, date(2026, 7, 1): 0.35, date(2026, 8, 3): 0.35}


def _lag_chart(listed: dict[date, float], in_adjclose: dict[date, float] | None = None,
               symbol: str = "AGG") -> dv.YahooChart:
    """Yahoo chart listing ``listed``; its adjclose reflects ``in_adjclose`` (default
    ``listed``)."""
    closes = [LAG_CLOSES[d] for d in LAG_SESSIONS]
    adjclose = total_return_closes(LAG_SESSIONS, closes,
                                   listed if in_adjclose is None else in_adjclose)
    return dv.YahooChart(symbol, tuple(LAG_SESSIONS), tuple(closes),
                         tuple(float(a or 0.0) for a in adjclose), listed, ())


def _lag_validate(dividends: dict[date, float], chart: dv.YahooChart,
                  lag_days: int = dv.REFERENCE_LAG_DAYS) -> dv.ValidationReport:
    return dv.validate_total_return("AGG", "massive", LAG_CLOSES, dividends, chart,
                                    reference_lag_days=lag_days, history=LAG_HISTORY)


def test_recent_source_only_monthly_events_are_accepted_as_unconfirmed_recent() -> None:
    chart = _lag_chart({date(2026, 9, 1): 0.35})
    strict = _lag_validate(LAG_SOURCE, chart, lag_days=0)
    assert not strict.passed  # unchanged without the tolerance (backfill, validate)
    report = _lag_validate(LAG_SOURCE, chart)
    assert report.passed, report.as_data()
    assert report.yahoo_internal.passed
    assert [e.ex_date for e in report.unconfirmed_recent] == [date(2026, 10, 1),
                                                               date(2026, 11, 2)]
    assert report.tr_vs_adjclose.max_relative_discrepancy == pytest.approx(0.0, abs=1e-12)
    assert report.tr_vs_adjclose_all_events is not None
    assert not report.tr_vs_adjclose_all_events.passed
    data = report.as_data()
    assert [e["ex_date"] for e in data["unconfirmed_recent"]] == ["2026-10-01", "2026-11-02"]
    assert any("monthly cadence" in r for r in data["unconfirmed_recent"][0]["reasons"])
    assert data["unconfirmed_rejected"] == []
    assert data["ex_dates_only_in_source"] == ["2026-10-01", "2026-11-02"]


def test_when_yahoo_catches_up_the_events_validate_normally() -> None:
    report = _lag_validate(LAG_SOURCE, _lag_chart(dict(LAG_SOURCE)))
    assert report.passed
    assert report.unconfirmed == ()
    assert report.tr_vs_adjclose_all_events is None
    assert report.ex_dates_only_in_source == ()


def test_a_recent_amount_outlier_still_fails() -> None:
    outlier = {**LAG_SOURCE, date(2026, 11, 2): 0.6}
    report = _lag_validate(outlier, _lag_chart({date(2026, 9, 1): 0.35}))
    assert not report.passed
    assert [e.ex_date for e in report.unconfirmed_recent] == [date(2026, 10, 1)]
    (rejected,) = report.as_data()["unconfirmed_rejected"]
    assert rejected["ex_date"] == "2026-11-02"
    assert "from the prior median" in rejected["reasons"][0]


def test_an_old_source_only_ex_date_still_fails() -> None:
    report = _lag_validate(LAG_SOURCE, _lag_chart({}))
    assert not report.passed
    assert date(2026, 9, 1) in report.ex_dates_only_in_source
    assert date(2026, 9, 1) not in {e.ex_date for e in report.unconfirmed}


def test_a_failing_yahoo_internal_check_disables_the_tolerance() -> None:
    chart = _lag_chart({date(2026, 9, 1): 0.35})
    broken = dv.YahooChart(chart.symbol, chart.dates, chart.close,
                           chart.adjclose[:-3] + tuple(a * 1.02 for a in chart.adjclose[-3:]),
                           chart.dividends, ())
    report = _lag_validate(LAG_SOURCE, broken)
    assert not report.passed
    assert not report.yahoo_internal.passed
    assert report.unconfirmed == ()


def test_an_event_already_in_yahoo_adjclose_but_not_listed_still_fails() -> None:
    chart = _lag_chart({date(2026, 9, 1): 0.35, date(2026, 10, 1): 0.36},
                       in_adjclose=dict(LAG_SOURCE))
    report = _lag_validate(LAG_SOURCE, chart)
    assert report.yahoo_internal.passed  # 0.35 % is inside the 1 % internal threshold
    assert [e.ex_date for e in report.unconfirmed_recent] == [date(2026, 11, 2)]
    assert not report.passed


def test_unconfirmed_needs_history_cadence_and_a_small_yield() -> None:
    day = date(2026, 11, 2)
    short = dv.assess_unconfirmed(day, {date(2026, 10, 1): 0.35, day: 0.35}, LAG_CLOSES)
    assert not short.accepted and "prior events" in short.reasons[0]
    off_cycle = dv.assess_unconfirmed(
        date(2026, 10, 15), {**LAG_HISTORY, date(2026, 9, 1): 0.35, date(2026, 10, 15): 0.35},
        LAG_CLOSES)
    assert not off_cycle.accepted and "cadence" in off_cycle.reasons[0]
    rich = {d: 3.0 for d in (*LAG_HISTORY, date(2026, 9, 1), date(2026, 10, 1), day)}
    high_yield = dv.assess_unconfirmed(day, rich, LAG_CLOSES)
    assert not high_yield.accepted and "yield" in high_yield.reasons[0]


class _FakeRepository:
    def __init__(self) -> None:
        self.stored: list[str] = []

    def stored_closes(self, symbol: str, start: date, end: date) -> dict[date, float]:
        return dict(LAG_CLOSES)

    def stored_dividends(self, symbol: str, source: str, start: date,
                         end: date) -> dict[date, float]:
        return dict(LAG_HISTORY)

    def coverage(self, symbol: str, source: str, start: date) -> date | None:
        return LAG_END

    def store(self, fetch: dv.DividendFetch, purpose: dv.FetchPurpose) -> StoreOutcome:
        self.stored.append(fetch.symbol)
        return StoreOutcome(len(fetch.records), 0, uuid.uuid4())


class _FakeSource:
    name = "massive"

    def fetch(self, symbol: str, start: date, end: date) -> dv.DividendFetch:
        if symbol == "BIL":
            raise dv.DividendSourceError("BIL: source down")
        records = tuple(dv.DividendRecord(symbol, d, None, Decimal(str(a)), Decimal(str(a)),
                                          dv.BASIS_DECLARED) for d, a in LAG_SOURCE.items())
        return dv.DividendFetch(symbol, "massive", start, end, records, (), "sha", NOW)


class _FakeYahoo:
    def chart(self, symbol: str, start: date, end: date) -> dv.YahooChart:
        if symbol == "SPY":
            return _lag_chart({date(2026, 9, 1): 0.35}, symbol=symbol)  # lags: tolerated
        return _lag_chart({}, symbol=symbol)  # 09-01 missing too: fails


def test_refresh_stores_each_passing_symbol_and_still_exits_non_zero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repository = _FakeRepository()

    class Engine:
        def dispose(self) -> None:
            return None

    monkeypatch.setattr(bd, "create_engine", lambda url: Engine())
    monkeypatch.setattr(bd, "PostgresBenchmarkDividendRepository", lambda factory: repository)
    monkeypatch.setattr(bd, "source_for", lambda name, massive_client=None: _FakeSource())
    monkeypatch.setattr(bd, "YahooChartClient", _FakeYahoo)
    code = bd.run(["--database-url", "postgresql+psycopg://unused/unused", "refresh",
                   "--source", "yahoo", "--through", LAG_END.isoformat(),
                   "--symbols", "SPY", "AGG", "BIL"],
                  now=datetime(2026, 11, 7, 11, tzinfo=UTC))
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["passed"] is False
    assert repository.stored == ["SPY"]
    assert report["stored"] == {"SPY": {"inserted": 3, "unchanged": 0}}
    assert report["not_stored"] == ["AGG", "BIL"]
    assert report["symbols"]["SPY"]["passed"] is True
    assert [e["ex_date"] for e in report["symbols"]["SPY"]["unconfirmed_recent"]] == [
        "2026-10-01", "2026-11-02"]
    assert report["symbols"]["AGG"]["passed"] is False
    assert "source down" in report["symbols"]["BIL"]["error"]
