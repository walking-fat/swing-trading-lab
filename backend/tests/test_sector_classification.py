"""W-03: SPDR holdings-file parsing, bounded fetch and never-inferred classification."""

from __future__ import annotations

import hashlib
import io
import itertools
import zipfile
from datetime import UTC, date, datetime
from xml.sax.saxutils import escape

import httpx
import pytest

from swing_trading_assistant import http_retry
from swing_trading_assistant.paper_universe import classified_universe_members
from swing_trading_assistant.sector_classification import (
    CLASSIFIED,
    CONFLICT,
    NOT_CLASSIFIED_ETF,
    SECTOR_ETFS,
    UNKNOWN,
    SectorClassification,
    SectorHoldingsFetch,
    SectorHoldingsFetchFailure,
    SectorHoldingsFile,
    SpdrHoldingsClient,
    classify_universe_members,
    holdings_url,
    parse_spdr_holdings_xlsx,
)

FETCHED_AT = datetime(2026, 10, 19, 21, 0, tzinfo=UTC)
SESSION = date(2026, 10, 19)


def _column(index: int) -> str:
    return chr(ord("A") + index)


def _workbook(rows: list[list[str]], *, inline: bool = False) -> bytes:
    """Minimal xlsx in the issuer's layout (shared strings or inline strings)."""
    strings: list[str] = []
    xml_rows = []
    for row_index, row in enumerate(rows, start=1):
        cells = []
        for column, value in enumerate(row):
            if not value:
                continue
            reference = f"{_column(column)}{row_index}"
            if inline:
                cells.append(
                    f'<c r="{reference}" t="inlineStr"><is><t>{escape(value)}</t></is></c>'
                )
            else:
                strings.append(value)
                cells.append(f'<c r="{reference}" t="s"><v>{len(strings) - 1}</v></c>')
        xml_rows.append(f'<row r="{row_index}">{"".join(cells)}</row>')
    namespace = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    sheet = f"<worksheet {namespace}><sheetData>{''.join(xml_rows)}</sheetData></worksheet>"
    shared = (
        f"<sst {namespace}>"
        + "".join(f"<si><t>{escape(value)}</t></si>" for value in strings)
        + "</sst>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("xl/worksheets/sheet1.xml", sheet)
        if not inline:
            archive.writestr("xl/sharedStrings.xml", shared)
    return buffer.getvalue()


def _holdings_rows(tickers: list[str]) -> list[list[str]]:
    return [
        ["Fund Name:", "The Technology Select Sector SPDR Fund"],
        ["Ticker Symbol:", "XLK"],
        ["Holdings:", "As of 17-Oct-2026"],
        [],
        ["Name", "Ticker", "Identifier", "SEDOL", "Weight", "Sector"],
        *([f"{ticker} INC", ticker, "X", "Y", "1.0", "-"] for ticker in tickers),
        ["US DOLLAR", "-", "", "", "0.1", "-"],
        [],
        ["Past performance is not a reliable indicator of future performance."],
    ]


def _tickers(prefix: str, count: int = 20) -> list[str]:
    return [f"{prefix}{chr(ord('A') + index)}" for index in range(count)]


def test_parser_reads_the_ticker_table_and_as_of_date() -> None:
    tickers = ["NVDA", "AAPL", "BRK.B", *_tickers("Q", 17)]
    for inline in (False, True):
        as_of, members = parse_spdr_holdings_xlsx(
            _workbook(_holdings_rows(tickers), inline=inline)
        )
        assert as_of == date(2026, 10, 17)
        assert members == frozenset(tickers)  # cash line and disclaimer skipped


@pytest.mark.parametrize(
    "content",
    [
        b"<html>blocked</html>",
        _workbook(_holdings_rows(["NVDA", "AAPL"])),  # too few members: a bad file
        _workbook([["Name", "Symbol"], ["Apple", "AAPL"]]),  # no Ticker header
    ],
)
def test_parser_rejects_files_it_cannot_verify(content: bytes) -> None:
    with pytest.raises((ValueError, zipfile.BadZipFile)):
        parse_spdr_holdings_xlsx(content)


def test_parser_rejects_a_dtd() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("xl/worksheets/sheet1.xml", '<!DOCTYPE x [<!ENTITY a "b">]><x/>')
    with pytest.raises(ValueError):
        parse_spdr_holdings_xlsx(buffer.getvalue())


def test_client_fetches_eleven_issuer_urls_and_records_each_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(http_retry, "_sleep", lambda _: None)
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        if request.url.path.endswith("-xlf.xlsx"):
            return httpx.Response(503)
        if request.url.path.endswith("-xlu.xlsx"):
            return httpx.Response(200, content=b"<html>not a workbook</html>")
        etf = request.url.path.rsplit("-", 1)[1].removesuffix(".xlsx").upper()
        return httpx.Response(200, content=_workbook(_holdings_rows(_tickers(etf))))

    client = SpdrHoldingsClient(
        transport=httpx.MockTransport(handler), now=lambda: FETCHED_AT,
    )
    try:
        fetch = client.fetch_all()
    finally:
        client.close()
    assert set(requested) == {holdings_url(etf) for etf in SECTOR_ETFS}
    assert holdings_url("XLK") == (
        "https://www.ssga.com/us/en/intermediary/library-content/products/fund-data/"
        "etfs/us/holdings-daily-us-en-xlk.xlsx"
    )
    assert not fetch.complete
    assert {(item.etf, item.reason) for item in fetch.failures} == {
        ("XLF", "HTTP_503"), ("XLU", "HOLDINGS_FILE_MALFORMED"),
    }
    xlk = next(item for item in fetch.files if item.etf == "XLK")
    assert xlk.sha256 == hashlib.sha256(xlk.content).hexdigest()
    assert xlk.fetch_date == date(2026, 10, 19)


def test_client_budget_marks_remaining_files_unavailable() -> None:
    clock = (100.0 * step for step in itertools.count())
    client = SpdrHoldingsClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(404)),
        now=lambda: FETCHED_AT, monotonic=lambda: next(clock), budget_seconds=150,
    )
    try:
        fetch = client.fetch_all()
    finally:
        client.close()
    reasons = [item.reason for item in fetch.failures]
    assert len(reasons) == 11 and reasons[0] == "HTTP_404"
    assert reasons[-1] == "FETCH_BUDGET_EXHAUSTED"


def _file(etf: str, members: list[str]) -> SectorHoldingsFile:
    padded = [*members, *_tickers(f"Z{etf}", 15)]
    return SectorHoldingsFile(
        etf=etf, source_url=holdings_url(etf), fetched_at=FETCHED_AT,
        sha256=hashlib.sha256(etf.encode()).hexdigest(), members=frozenset(padded),
    )


def _complete(**extra: list[str]) -> SectorHoldingsFetch:
    return SectorHoldingsFetch(
        files=tuple(_file(etf, extra.get(etf, [])) for etf in SECTOR_ETFS), failures=(),
    )


MEMBERS = (
    ("NVDA", "core_technology"), ("XLK", "technology_etf"), ("JPM", "dynamic_candidate"),
    ("GOOGL", "dynamic_candidate"), ("TSM", "supply_chain"),
)


def test_complete_files_classify_once_and_never_infer() -> None:
    result = {
        item.symbol: item
        for item in classify_universe_members(
            MEMBERS, signal_session=SESSION,
            fetch=_complete(XLK=["NVDA"], XLF=["JPM"], XLC=["GOOGL"], XLY=["GOOGL"]),
            previous={},
        )
    }
    assert (result["NVDA"].canonical_sector, result["NVDA"].status) == ("xlk", CLASSIFIED)
    assert result["NVDA"].source_sha256 == hashlib.sha256(b"XLK").hexdigest()
    assert result["NVDA"].fetch_date == date(2026, 10, 19)
    assert (result["JPM"].canonical_sector, result["JPM"].status) == ("xlf", CLASSIFIED)
    assert (result["GOOGL"].canonical_sector, result["GOOGL"].status) == ("unknown", CONFLICT)
    assert result["GOOGL"].conflict_sectors == ("xlc", "xly")
    assert (result["TSM"].canonical_sector, result["TSM"].status) == ("unknown", UNKNOWN)
    assert (result["XLK"].canonical_sector, result["XLK"].status) == (None, NOT_CLASSIFIED_ETF)
    members = classified_universe_members(MEMBERS, result)
    assert [(item.symbol, item.legacy_bucket, item.canonical_sector) for item in members] == [
        ("NVDA", "core_technology", "xlk"), ("XLK", "technology_etf", None),
        ("JPM", "dynamic_candidate", "xlf"), ("GOOGL", "dynamic_candidate", "unknown"),
        ("TSM", "supply_chain", "unknown"),
    ]


def test_missing_file_keeps_existing_classifications_and_new_names_unknown() -> None:
    earlier = SectorClassification(
        "NVDA", "core_technology", "xlk", CLASSIFIED,
        source_sha256=hashlib.sha256(b"old").hexdigest(), fetch_date=date(2026, 10, 16),
        classified_session=date(2026, 10, 16),
    )
    partial = _complete(XLK=["NVDA", "AMD"], XLF=["JPM"])
    partial = SectorHoldingsFetch(
        files=tuple(item for item in partial.files if item.etf != "XLV"),
        failures=(SectorHoldingsFetchFailure("XLV", holdings_url("XLV"), "HTTP_503",
                                             FETCHED_AT),),
    )
    result = {
        item.symbol: item
        for item in classify_universe_members(
            (("NVDA", "core_technology"), ("AMD", "core_technology"),
             ("JPM", "dynamic_candidate")),
            signal_session=SESSION, fetch=partial, previous={"NVDA": earlier},
        )
    }
    assert result["NVDA"] == earlier  # unchanged, with its original source and date
    # AMD and JPM appear in available files, but membership is never inferred
    # from an incomplete set (a missing file could hold a conflicting listing).
    assert result["AMD"].status == UNKNOWN and result["JPM"].status == UNKNOWN


def test_classification_must_cover_the_universe_exactly() -> None:
    result = {
        item.symbol: item
        for item in classify_universe_members(
            MEMBERS, signal_session=SESSION, fetch=_complete(), previous={},
        )
    }
    with pytest.raises(ValueError):
        classified_universe_members((*MEMBERS, ("AMD", "core_technology")), result)
    with pytest.raises(ValueError):
        classified_universe_members((("NVDA", "dynamic_candidate"), *MEMBERS[1:]), result)
