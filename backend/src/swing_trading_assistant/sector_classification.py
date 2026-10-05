"""Canonical sector classification from free, dated SPDR sector-ETF holdings files.

Adopted rule N-05 / R-05 (docs/reviews/2026-10-strategy-plan-consolidated.md):
every Paper-universe stock gets exactly one canonical sector, the lower-case
ticker of the one SPDR sector ETF whose dated issuer holdings file lists it.
A name listed in no file, or in more than one, is UNKNOWN (a conflict is
recorded); membership is never inferred. ETFs in the reviewed list keep their
``technology_etf`` bucket and are not sector-classified.

The planner fetches the eleven files once per signal session at universe
admission, archives each one (raw bytes, sha256, fetch date) and freezes the
resulting classification for that session. A missing file leaves names that
already had a classification unchanged and makes every other name UNKNOWN.
"""

from __future__ import annotations

import hashlib
import io
import re
import time
import xml.etree.ElementTree as ElementTree
import zipfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import httpx

from swing_trading_assistant.http_retry import read_with_retry

SECTOR_CLASSIFICATION_POLICY = "spdr-sector-holdings-v1"
SECTOR_ETFS: tuple[str, ...] = (
    "XLK", "XLF", "XLV", "XLE", "XLY", "XLP", "XLI", "XLB", "XLU", "XLRE", "XLC",
)
CANONICAL_SECTORS = frozenset(etf.lower() for etf in SECTOR_ETFS)
UNKNOWN_SECTOR = "unknown"
TECHNOLOGY_ETF_BUCKET = "technology_etf"

CLASSIFIED = "CLASSIFIED"
UNKNOWN = "UNKNOWN"
CONFLICT = "CONFLICT"
NOT_CLASSIFIED_ETF = "NOT_CLASSIFIED_ETF"
CLASSIFICATION_STATUSES = frozenset({CLASSIFIED, UNKNOWN, CONFLICT, NOT_CLASSIFIED_ETF})

# Free public issuer files (State Street Global Advisors daily holdings).
SPDR_HOLDINGS_BASE_URL = "https://www.ssga.com"
SPDR_HOLDINGS_PATH = (
    "/us/en/intermediary/library-content/products/fund-data/etfs/us/"
    "holdings-daily-us-en-{ticker}.xlsx"
)
HOLDINGS_REQUEST_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
HOLDINGS_FETCH_BUDGET_SECONDS = 120.0
MAX_HOLDINGS_FILE_BYTES = 5 * 1024 * 1024
_MAX_UNCOMPRESSED_PART_BYTES = 20 * 1024 * 1024
# Every SPDR sector ETF holds well over this many stocks; fewer means a bad file.
MIN_HOLDINGS_MEMBERS = 15
_NEW_YORK = ZoneInfo("America/New_York")
_TICKER = re.compile(r"[A-Z][A-Z0-9.]{0,9}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


def holdings_url(etf: str) -> str:
    """Exact issuer URL of one sector ETF's daily holdings file."""
    if etf not in SECTOR_ETFS:
        raise ValueError("Not an SPDR sector ETF.")
    return SPDR_HOLDINGS_BASE_URL + SPDR_HOLDINGS_PATH.format(ticker=etf.lower())


def normalize_ticker(value: str) -> str:
    """Issuer and market-data spellings of a share class compare equal (BRK.B)."""
    return value.strip().upper().replace("/", ".").replace(" ", ".")


class SectorHoldingsUnavailable(RuntimeError):
    """One holdings file could not be fetched or verified; never a membership fact."""

    def __init__(self, etf: str, reason: str) -> None:
        super().__init__(f"{etf} holdings unavailable: {reason}")
        self.etf = etf
        self.reason = reason


@dataclass(frozen=True, slots=True)
class SectorHoldingsFile:
    """One fetched, parsed and hash-identified issuer holdings file."""

    etf: str
    source_url: str
    fetched_at: datetime
    sha256: str
    members: frozenset[str]
    as_of_date: date | None = None
    content: bytes = field(default=b"", repr=False)

    def __post_init__(self) -> None:
        if (
            self.etf not in SECTOR_ETFS
            or self.fetched_at.tzinfo is None
            or self.fetched_at.utcoffset() is None
            or _SHA256.fullmatch(self.sha256) is None
            or len(self.members) < MIN_HOLDINGS_MEMBERS
            or any(_TICKER.fullmatch(member) is None for member in self.members)
        ):
            raise ValueError("Sector holdings file identity is invalid.")

    @property
    def canonical_sector(self) -> str:
        return self.etf.lower()

    @property
    def fetch_date(self) -> date:
        return self.fetched_at.astimezone(_NEW_YORK).date()


@dataclass(frozen=True, slots=True)
class SectorHoldingsFetchFailure:
    etf: str
    source_url: str
    reason: str
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class SectorHoldingsFetch:
    """All eleven attempts of one admission; ``complete`` only if every file verified."""

    files: tuple[SectorHoldingsFile, ...]
    failures: tuple[SectorHoldingsFetchFailure, ...]

    @property
    def complete(self) -> bool:
        return {item.etf for item in self.files} == set(SECTOR_ETFS) and not self.failures


@dataclass(frozen=True, slots=True)
class SectorClassification:
    """Frozen per-session classification of one universe member."""

    symbol: str
    legacy_bucket: str
    canonical_sector: str | None
    status: str
    source_sha256: str | None = None
    fetch_date: date | None = None
    conflict_sectors: tuple[str, ...] = ()
    # Session whose complete file set produced a CLASSIFIED result (carried forward
    # unchanged while a later session's file set is incomplete).
    classified_session: date | None = None

    def __post_init__(self) -> None:
        if self.status not in CLASSIFICATION_STATUSES:
            raise ValueError("Sector classification status is invalid.")
        if self.status == NOT_CLASSIFIED_ETF:
            valid = self.canonical_sector is None and self.legacy_bucket == TECHNOLOGY_ETF_BUCKET
        elif self.status == CLASSIFIED:
            valid = (
                self.canonical_sector in CANONICAL_SECTORS
                and self.source_sha256 is not None
                and _SHA256.fullmatch(self.source_sha256) is not None
                and self.fetch_date is not None
                and self.classified_session is not None
                and not self.conflict_sectors
            )
        elif self.status == CONFLICT:
            valid = (
                self.canonical_sector == UNKNOWN_SECTOR
                and len(self.conflict_sectors) >= 2
                and all(item in CANONICAL_SECTORS for item in self.conflict_sectors)
            )
        else:
            valid = self.canonical_sector == UNKNOWN_SECTOR and not self.conflict_sectors
        if not valid or not self.symbol or self.symbol != self.symbol.strip().upper():
            raise ValueError("Sector classification is inconsistent with its status.")

    def snapshot(self) -> dict[str, object]:
        """Exact evidence recorded in the evaluation snapshot and per-plan row."""
        return {
            "policy_version": SECTOR_CLASSIFICATION_POLICY,
            "canonical_sector": self.canonical_sector,
            "status": self.status,
            "source_sha256": self.source_sha256,
            "fetch_date": None if self.fetch_date is None else self.fetch_date.isoformat(),
            "conflict_sectors": list(self.conflict_sectors),
            "classified_session": (
                None if self.classified_session is None
                else self.classified_session.isoformat()
            ),
        }


def classify_universe_members(
    members: Iterable[tuple[str, str]],
    *,
    signal_session: date,
    fetch: SectorHoldingsFetch,
    previous: Mapping[str, SectorClassification],
) -> tuple[SectorClassification, ...]:
    """Classify ``(symbol, legacy_bucket)`` members; never infer membership.

    With all eleven files verified, a stock listed in exactly one file gets that
    ETF's id, in none UNKNOWN, in several CONFLICT (counted as UNKNOWN). With
    any file missing, a stock whose latest earlier classification was CLASSIFIED
    keeps it unchanged and every other stock is UNKNOWN.
    """
    files = {item.etf: item for item in fetch.files}
    complete = fetch.complete
    result: list[SectorClassification] = []
    seen: set[str] = set()
    for raw_symbol, bucket in members:
        symbol = raw_symbol.strip().upper()
        if symbol in seen:
            raise ValueError("Universe members must be unique.")
        seen.add(symbol)
        if bucket == TECHNOLOGY_ETF_BUCKET:
            result.append(SectorClassification(symbol, bucket, None, NOT_CLASSIFIED_ETF))
            continue
        if not complete:
            prior = previous.get(symbol)
            if prior is not None and prior.status == CLASSIFIED:
                result.append(
                    SectorClassification(
                        symbol, bucket, prior.canonical_sector, CLASSIFIED,
                        source_sha256=prior.source_sha256, fetch_date=prior.fetch_date,
                        classified_session=prior.classified_session,
                    )
                )
            else:
                result.append(SectorClassification(symbol, bucket, UNKNOWN_SECTOR, UNKNOWN))
            continue
        key = normalize_ticker(symbol)
        matches = tuple(etf for etf in SECTOR_ETFS if key in files[etf].members)
        if len(matches) == 1:
            source = files[matches[0]]
            result.append(
                SectorClassification(
                    symbol, bucket, source.canonical_sector, CLASSIFIED,
                    source_sha256=source.sha256, fetch_date=source.fetch_date,
                    classified_session=signal_session,
                )
            )
        elif matches:
            result.append(
                SectorClassification(
                    symbol, bucket, UNKNOWN_SECTOR, CONFLICT,
                    conflict_sectors=tuple(sorted(etf.lower() for etf in matches)),
                )
            )
        else:
            result.append(SectorClassification(symbol, bucket, UNKNOWN_SECTOR, UNKNOWN))
    return tuple(result)


def parse_spdr_holdings_xlsx(content: bytes) -> tuple[date | None, frozenset[str]]:
    """Return (as-of date, normalized tickers) from an issuer holdings workbook.

    Only the first worksheet's table under the ``Ticker`` header is read, up to
    the first blank row; non-ticker lines (cash, futures) are skipped.
    """
    if not content.startswith(b"PK\x03\x04"):
        raise ValueError("Holdings file is not an xlsx workbook.")
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        names = set(archive.namelist())
        sheet = _first_sheet_name(archive, names)
        shared = (
            _shared_strings(_read_part(archive, "xl/sharedStrings.xml"))
            if "xl/sharedStrings.xml" in names
            else ()
        )
        rows = _sheet_rows(_read_part(archive, sheet), shared)
    header_index = None
    ticker_column = 0
    as_of: date | None = None
    for index, row in enumerate(rows):
        for column, value in row.items():
            text = value.strip()
            if text.lower() == "ticker":
                header_index, ticker_column = index, column
                break
            if as_of is None and text.lower().startswith("as of"):
                as_of = _as_of_date(text[5:].strip())
        if header_index is not None:
            break
    if header_index is None:
        raise ValueError("Holdings file has no Ticker header.")
    members: set[str] = set()
    for row in rows[header_index + 1:]:
        if not any(value.strip() for value in row.values()):
            break
        ticker = normalize_ticker(row.get(ticker_column, ""))
        if _TICKER.fullmatch(ticker) is not None:
            members.add(ticker)
    if len(members) < MIN_HOLDINGS_MEMBERS:
        raise ValueError("Holdings file lists too few members.")
    return as_of, frozenset(members)


class SpdrHoldingsClient:
    """Read-only fetcher for the eleven issuer files, bounded per file and in total."""

    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        now: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        budget_seconds: float = HOLDINGS_FETCH_BUDGET_SECONDS,
    ) -> None:
        if not 0 < budget_seconds <= 600:
            raise ValueError("Holdings fetch budget is invalid.")
        self._client = httpx.Client(
            base_url=SPDR_HOLDINGS_BASE_URL,
            timeout=HOLDINGS_REQUEST_TIMEOUT,
            transport=transport,
            follow_redirects=True,
            headers={"Accept": "application/vnd.openxmlformats-officedocument."
                               "spreadsheetml.sheet, application/octet-stream"},
        )
        self._now = now or (lambda: datetime.now(UTC))
        self._monotonic = monotonic
        self._budget = budget_seconds

    def close(self) -> None:
        self._client.close()

    def fetch_all(self) -> SectorHoldingsFetch:
        """Fetch every file; each failure is recorded, never raised or inferred."""
        started = self._monotonic()
        files: list[SectorHoldingsFile] = []
        failures: list[SectorHoldingsFetchFailure] = []
        for etf in SECTOR_ETFS:
            if self._monotonic() - started >= self._budget:
                failures.append(SectorHoldingsFetchFailure(
                    etf, holdings_url(etf), "FETCH_BUDGET_EXHAUSTED", self._now(),
                ))
                continue
            try:
                files.append(self.fetch(etf))
            except SectorHoldingsUnavailable as error:
                failures.append(SectorHoldingsFetchFailure(
                    etf, holdings_url(etf), error.reason, self._now(),
                ))
        return SectorHoldingsFetch(files=tuple(files), failures=tuple(failures))

    def fetch(self, etf: str) -> SectorHoldingsFile:
        url = holdings_url(etf)
        path = url.removeprefix(SPDR_HOLDINGS_BASE_URL)
        try:
            response = read_with_retry("GET", lambda: self._client.get(path))
        except httpx.HTTPError as error:
            raise SectorHoldingsUnavailable(etf, f"TRANSPORT_{type(error).__name__}") from None
        try:
            if response.status_code != 200:
                raise SectorHoldingsUnavailable(etf, f"HTTP_{response.status_code}")
            host = response.url.host
            if response.url.scheme != "https" or not (
                host == "ssga.com" or host.endswith(".ssga.com")
            ):
                raise SectorHoldingsUnavailable(etf, "REDIRECTED_OFF_ISSUER")
            declared = response.headers.get("content-length")
            if declared is not None and (
                not declared.isdigit() or int(declared) > MAX_HOLDINGS_FILE_BYTES
            ):
                raise SectorHoldingsUnavailable(etf, "RESPONSE_TOO_LARGE")
            content = response.content
        finally:
            response.close()
        if len(content) > MAX_HOLDINGS_FILE_BYTES:
            raise SectorHoldingsUnavailable(etf, "RESPONSE_TOO_LARGE")
        try:
            as_of, members = parse_spdr_holdings_xlsx(content)
        except (IndexError, KeyError, ValueError, zipfile.BadZipFile, ElementTree.ParseError):
            raise SectorHoldingsUnavailable(etf, "HOLDINGS_FILE_MALFORMED") from None
        return SectorHoldingsFile(
            etf=etf,
            source_url=url,
            fetched_at=self._now(),
            sha256=hashlib.sha256(content).hexdigest(),
            members=members,
            as_of_date=as_of,
            content=content,
        )


def _read_part(archive: zipfile.ZipFile, name: str) -> bytes:
    info = archive.getinfo(name)
    if info.file_size > _MAX_UNCOMPRESSED_PART_BYTES:
        raise ValueError("Holdings workbook part is too large.")
    data = archive.read(name)
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise ValueError("Holdings workbook declares a DTD.")
    return data


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _first_sheet_name(archive: zipfile.ZipFile, names: set[str]) -> str:
    if "xl/workbook.xml" in names and "xl/_rels/workbook.xml.rels" in names:
        workbook = ElementTree.fromstring(_read_part(archive, "xl/workbook.xml"))
        relations = ElementTree.fromstring(_read_part(archive, "xl/_rels/workbook.xml.rels"))
        targets = {
            item.get("Id"): item.get("Target", "")
            for item in relations.iter()
            if _local(item.tag) == "Relationship"
        }
        for sheet in workbook.iter():
            if _local(sheet.tag) != "sheet":
                continue
            relation = next(
                (value for key, value in sheet.attrib.items() if _local(key) == "id"), None,
            )
            target = targets.get(relation, "")
            name = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
            if name in names:
                return name
            break
    if "xl/worksheets/sheet1.xml" in names:
        return "xl/worksheets/sheet1.xml"
    raise ValueError("Holdings workbook has no worksheet.")


def _shared_strings(data: bytes) -> tuple[str, ...]:
    root = ElementTree.fromstring(data)
    return tuple(
        "".join(node.text or "" for node in item.iter() if _local(node.tag) == "t")
        for item in root
        if _local(item.tag) == "si"
    )


def _column_index(reference: str) -> int:
    index = 0
    for character in reference:
        if not character.isalpha():
            break
        index = index * 26 + (ord(character.upper()) - ord("A") + 1)
    return index - 1


def _sheet_rows(data: bytes, shared: tuple[str, ...]) -> list[dict[int, str]]:
    root = ElementTree.fromstring(data)
    rows: list[dict[int, str]] = []
    for row in root.iter():
        if _local(row.tag) != "row":
            continue
        cells: dict[int, str] = {}
        for position, cell in enumerate(item for item in row if _local(item.tag) == "c"):
            reference = cell.get("r")
            column = position if not reference else _column_index(reference)
            kind = cell.get("t")
            if kind == "inlineStr":
                value = "".join(
                    node.text or "" for node in cell.iter() if _local(node.tag) == "t"
                )
            else:
                raw = next(
                    (node.text or "" for node in cell if _local(node.tag) == "v"), "",
                )
                value = shared[int(raw)] if kind == "s" and raw else raw
            cells[column] = value
        rows.append(cells)
    return rows


def _as_of_date(text: str) -> date | None:
    for pattern in ("%d-%b-%Y", "%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    return None
