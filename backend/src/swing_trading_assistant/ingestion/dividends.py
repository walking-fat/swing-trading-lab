"""Benchmark and sleeve-symbol cash distributions (W-01a; ledger M-01, P-01).

One interface (``DividendSource.fetch``), two sources, chosen explicitly by
config (``BENCHMARK_DIVIDEND_SOURCE``) or the command line, never by fallback:

* ``massive``: ``GET /v3/reference/dividends`` through the existing
  ``MassiveClient`` (current subscription, no tier change). ``cash_amount`` is the
  declared per-share amount; it is restated on the split-adjusted basis of the
  bars with ``GET /v3/reference/splits`` (every split executed after the
  ex-date divides the amount by its ratio).
* ``yahoo``: the docs/22 public chart endpoint
  (``query1.finance.yahoo.com/v8/finance/chart/<symbol>``, interval 1d, events
  div+split). Yahoo already reports dividends on the split-adjusted basis; its
  ``adjclose`` is used only as a cross-check, never as data.

Every distribution type is kept (regular, special, fund capital-gain
distributions): all are cash paid to holders. Several distributions on one
ex-date are summed into one record (unique per symbol, ex-date and source).
A malformed or incomplete response raises ``DividendSourceError``: the run stops
visibly and nothing is filled in.

Caps (hard, in this loader):

* ``BACKFILL`` (history and validation): ex-dates up to ``DIVIDEND_HISTORY_CAP``
  (2026-09-25, the T9 holdout boundary, docs/21 section 2) and never later.
* ``SCORECARD_FORWARD``: only the five scorecard benchmarks, ex-dates from
  ``SCORECARD_FORWARD_START`` (the scorecard's first base session window) up to
  the run date. This feeds the live monthly scorecard; it is not research
  history and cannot reach back before the Paper lab.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, Protocol

import httpx

from swing_trading_assistant.providers.massive import MassiveClient, MassiveError
from swing_trading_assistant.total_return import (
    MAX_TR_VS_ADJCLOSE,
    MAX_YAHOO_INTERNAL_DISCREPANCY,
    CrossCheck,
    Split,
    TotalReturnError,
    adjclose_cross_check,
    split_adjusted_amount,
    total_return_closes,
    total_return_index,
)

DIVIDEND_HISTORY_CAP = date(2026, 9, 25)
SCORECARD_FORWARD_START = date(2026, 8, 31)  # scorecard.PAPER_START - 10 days
BENCHMARK_SYMBOLS = ("SPY", "QQQ", "IEF", "AGG", "BIL")
MASSIVE = "massive"
YAHOO = "yahoo"
SOURCES = (MASSIVE, YAHOO)
# How ``cash_amount`` was reported by the source.
BASIS_DECLARED = "declared-per-share"  # Massive: restated with its split list
BASIS_SPLIT_ADJUSTED = "split-adjusted"  # Yahoo: already on the current-share basis
YAHOO_BASE_URL = "https://query1.finance.yahoo.com"
YAHOO_USER_AGENT = "Mozilla/5.0 (compatible; swing-trading-assistant research)"


class DividendSourceError(RuntimeError):
    """A source read failed or returned something unusable; stop, never fill."""


class DividendCapError(ValueError):
    """A request reaches past the hard cap of its purpose."""


class FetchPurpose(StrEnum):
    BACKFILL = "BACKFILL"
    SCORECARD_FORWARD = "SCORECARD_FORWARD"


@dataclass(frozen=True, slots=True)
class DividendRecord:
    symbol: str
    ex_date: date
    pay_date: date | None
    cash_amount: Decimal  # as reported by the source (summed per ex-date)
    split_adjusted_cash_amount: Decimal  # on the bars' split-adjusted basis
    amount_basis: str
    components: int = 1  # distributions summed into this ex-date


@dataclass(frozen=True, slots=True)
class DividendFetch:
    symbol: str
    source: str
    start: date
    end: date
    records: tuple[DividendRecord, ...]
    splits: tuple[Split, ...]
    raw_payload_sha256: str
    fetched_at: datetime
    raw_payload: Mapping[str, Any] = field(default_factory=dict, repr=False)

    def amounts(self) -> dict[date, float]:
        """Split-adjusted amount per ex-date, as floats for curve math."""
        return {r.ex_date: float(r.split_adjusted_cash_amount) for r in self.records}


class DividendSource(Protocol):
    name: str

    def fetch(self, symbol: str, start: date, end: date) -> DividendFetch: ...


def payload_sha256(payload: object) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def check_request(symbol: str, start: date, end: date, purpose: FetchPurpose,
                  *, today: date) -> None:
    """Hard caps; raises ``DividendCapError``."""
    if start > end:
        raise DividendCapError(f"{symbol}: start {start} after end {end}")
    if purpose is FetchPurpose.BACKFILL:
        if end > DIVIDEND_HISTORY_CAP:
            raise DividendCapError(
                f"{symbol}: backfill end {end} is after the cap {DIVIDEND_HISTORY_CAP}")
        return
    if symbol not in BENCHMARK_SYMBOLS:
        raise DividendCapError(f"{symbol}: forward refresh is for the scorecard benchmarks only")
    if start < SCORECARD_FORWARD_START:
        raise DividendCapError(
            f"{symbol}: forward refresh cannot start before {SCORECARD_FORWARD_START}")
    if end > today:
        raise DividendCapError(f"{symbol}: forward refresh end {end} is in the future")


def fetch_dividends(source: DividendSource, symbol: str, start: date, end: date,
                    purpose: FetchPurpose, *, today: date | None = None) -> DividendFetch:
    """The only entry point that callers use: caps first, then one source read."""
    check_request(symbol, start, end, purpose, today=today or datetime.now(UTC).date())
    result = source.fetch(symbol, start, end)
    late = [r.ex_date for r in result.records if not start <= r.ex_date <= end]
    if late:
        raise DividendSourceError(f"{symbol}: source returned ex-dates outside the request {late}")
    return result


def _decimal(value: object, what: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise DividendSourceError(f"invalid {what}: {value!r}") from None
    if not number.is_finite():
        raise DividendSourceError(f"invalid {what}: {value!r}")
    return number


def _iso(value: object, what: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise DividendSourceError(f"invalid {what}: {value!r}") from None


def _merge(symbol: str, items: Sequence[tuple[date, date | None, Decimal, Decimal]],
           basis: str) -> tuple[DividendRecord, ...]:
    """Sum distributions sharing an ex-date; keep the latest pay date."""
    by_date: dict[date, list[tuple[date | None, Decimal, Decimal]]] = {}
    for ex_date, pay_date, amount, adjusted in items:
        by_date.setdefault(ex_date, []).append((pay_date, amount, adjusted))
    records = []
    for ex_date in sorted(by_date):
        parts = by_date[ex_date]
        pays = [p for p, _, _ in parts if p is not None]
        records.append(DividendRecord(
            symbol, ex_date, max(pays) if pays else None,
            sum((a for _, a, _ in parts), Decimal(0)),
            sum((s for _, _, s in parts), Decimal(0)), basis, len(parts)))
    return tuple(records)


# ---------------------------------------------------------------------------
# Massive


def parse_massive_splits(rows: Sequence[Mapping[str, Any]]) -> tuple[Split, ...]:
    splits = []
    for row in rows:
        try:
            splits.append(Split(_iso(row["execution_date"], "split date"),
                                _decimal(row["split_from"], "split_from"),
                                _decimal(row["split_to"], "split_to")))
        except KeyError as error:
            raise DividendSourceError(f"split row without {error}") from None
        except ValueError as error:
            raise DividendSourceError(str(error)) from None
    return tuple(sorted(splits, key=lambda split: split.execution_date))


def parse_massive_dividends(symbol: str, rows: Sequence[Mapping[str, Any]],
                            splits: Sequence[Split]) -> tuple[DividendRecord, ...]:
    items = []
    for row in rows:
        try:
            if str(row["ticker"]).upper() != symbol:
                raise DividendSourceError(f"{symbol}: dividend row for {row['ticker']}")
            currency = str(row.get("currency") or "USD").upper()
            if currency != "USD":
                raise DividendSourceError(f"{symbol}: dividend in {currency}")
            ex_date = _iso(row["ex_dividend_date"], "ex_dividend_date")
            pay = row.get("pay_date")
            amount = _decimal(row["cash_amount"], "cash_amount")
        except KeyError as error:
            raise DividendSourceError(f"{symbol}: dividend row without {error}") from None
        if amount <= 0:
            raise DividendSourceError(f"{symbol}: non-positive dividend on {ex_date}")
        items.append((ex_date, _iso(pay, "pay_date") if pay else None, amount,
                      split_adjusted_amount(amount, ex_date, splits)))
    return _merge(symbol, items, BASIS_DECLARED)


@dataclass
class MassiveDividendSource:
    client: MassiveClient
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    name: str = MASSIVE

    def fetch(self, symbol: str, start: date, end: date) -> DividendFetch:
        symbol = symbol.strip().upper()
        try:
            dividends = self.client.reference_dividends(symbol, ex_date_gte=start,
                                                        ex_date_lte=end)
            split_pages = self.client.reference_splits(symbol)
        except MassiveError as error:
            raise DividendSourceError(f"{symbol}: {error}") from None
        splits = parse_massive_splits(split_pages.results)
        records = parse_massive_dividends(symbol, dividends.results, splits)
        raw = {"dividends": list(dividends.raw_pages), "splits": list(split_pages.raw_pages)}
        return DividendFetch(symbol, MASSIVE, start, end, records, splits,
                             payload_sha256(raw), self.now(), raw)


# ---------------------------------------------------------------------------
# Yahoo chart (docs/22 section 3)


@dataclass(frozen=True, slots=True)
class YahooChart:
    symbol: str
    dates: tuple[date, ...]
    close: tuple[float, ...]  # split-adjusted
    adjclose: tuple[float, ...]  # split + dividend adjusted (cross-check only)
    dividends: Mapping[date, float]  # split-adjusted amounts
    splits: tuple[tuple[date, str], ...]

    def adjclose_by_date(self) -> dict[date, float]:
        return dict(zip(self.dates, self.adjclose, strict=True))


def parse_yahoo_chart(raw: Mapping[str, Any]) -> YahooChart:
    """The docs/22 loader's parsing: sessions without a close or adjclose are skipped."""
    try:
        result = raw["chart"]["result"][0]
        symbol = str(result["meta"]["symbol"])
        quote = result["indicators"]["quote"][0]
        adj = result["indicators"]["adjclose"][0]["adjclose"]
        events = result.get("events") or {}
        dates: list[date] = []
        close: list[float] = []
        adjclose: list[float] = []
        for ts, c, a in zip(result["timestamp"], quote["close"], adj, strict=True):
            if c is None or a is None:
                continue
            dates.append(datetime.fromtimestamp(ts, tz=UTC).date())
            close.append(float(c))
            adjclose.append(float(a))
        dividends = {
            datetime.fromtimestamp(v["date"], tz=UTC).date(): float(v["amount"])
            for v in (events.get("dividends") or {}).values()
        }
        splits = tuple(sorted(
            (datetime.fromtimestamp(v["date"], tz=UTC).date(), str(v["splitRatio"]))
            for v in (events.get("splits") or {}).values()
        ))
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise DividendSourceError(f"Yahoo chart payload is invalid ({error!r})") from None
    return YahooChart(symbol, tuple(dates), tuple(close), tuple(adjclose), dividends, splits)


def _epoch(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())


@dataclass
class YahooChartClient:
    """Read-only, keyless docs/22 chart endpoint; the host is fixed."""

    transport: httpx.BaseTransport | None = None
    timeout: float = 30.0

    def chart_payload(self, symbol: str, start: date, end: date) -> dict[str, Any]:
        params: dict[str, str | int] = {
            "interval": "1d", "events": "div,split", "includeAdjustedClose": "true",
            "period1": _epoch(start), "period2": _epoch(end + timedelta(days=1)),
        }
        with httpx.Client(base_url=YAHOO_BASE_URL, transport=self.transport,
                          timeout=self.timeout,
                          headers={"User-Agent": YAHOO_USER_AGENT}) as client:
            try:
                response = client.get(f"/v8/finance/chart/{symbol}", params=params)
            except httpx.RequestError as error:
                raise DividendSourceError(f"{symbol}: Yahoo chart request failed "
                                          f"({type(error).__name__})") from None
        if response.is_error:
            raise DividendSourceError(f"{symbol}: Yahoo chart HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            raise DividendSourceError(f"{symbol}: Yahoo chart response is not JSON") from None
        if not isinstance(payload, dict):
            raise DividendSourceError(f"{symbol}: Yahoo chart response is invalid")
        return payload

    def chart(self, symbol: str, start: date, end: date) -> YahooChart:
        chart = parse_yahoo_chart(self.chart_payload(symbol, start, end))
        if chart.symbol.upper() != symbol.upper():
            raise DividendSourceError(f"{symbol}: Yahoo returned {chart.symbol}")
        return chart


def chart_within(chart: YahooChart, start: date, end: date) -> YahooChart:
    """Drop every session, dividend and split outside [start, end] (the hard cap)."""
    keep = [i for i, d in enumerate(chart.dates) if start <= d <= end]
    return YahooChart(
        chart.symbol, tuple(chart.dates[i] for i in keep), tuple(chart.close[i] for i in keep),
        tuple(chart.adjclose[i] for i in keep),
        {d: v for d, v in chart.dividends.items() if start <= d <= end},
        tuple((d, r) for d, r in chart.splits if start <= d <= end),
    )


@dataclass
class YahooDividendSource:
    client: YahooChartClient = field(default_factory=YahooChartClient)
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    name: str = YAHOO

    def fetch(self, symbol: str, start: date, end: date) -> DividendFetch:
        symbol = symbol.strip().upper()
        raw = self.client.chart_payload(symbol, start, end)
        chart = chart_within(parse_yahoo_chart(raw), start, end)
        if chart.symbol.upper() != symbol:
            raise DividendSourceError(f"{symbol}: Yahoo returned {chart.symbol}")
        items = []
        for ex_date, amount in sorted(chart.dividends.items()):
            value = _decimal(amount, "dividend amount")
            if value <= 0:
                raise DividendSourceError(f"{symbol}: non-positive dividend on {ex_date}")
            items.append((ex_date, None, value, value))
        return DividendFetch(symbol, YAHOO, start, end,
                             _merge(symbol, items, BASIS_SPLIT_ADJUSTED), (),
                             payload_sha256(raw), self.now(), raw)


def source_for(name: str, *, massive_client: MassiveClient | None = None,
               yahoo_client: YahooChartClient | None = None) -> DividendSource:
    """Explicit selection; an unknown or unconfigured source is an error, never a default."""
    if name == MASSIVE:
        if massive_client is None:
            raise DividendSourceError("massive source selected but no Massive client/key")
        return MassiveDividendSource(massive_client)
    if name == YAHOO:
        return YahooDividendSource(yahoo_client or YahooChartClient())
    raise DividendSourceError(f"unknown dividend source {name!r}; expected one of {SOURCES}")


# ---------------------------------------------------------------------------
# Validation (completion test: TR vs Yahoo adjclose within 0.1 % at every date)

# Reference lag: Yahoo can miss a recent distribution for weeks (bond ETFs paying on
# the first business day of the month) while staying internally consistent. A
# source-only ex-date at most this many calendar days before the last validated
# session is accepted as ``unconfirmed_recent`` when it fits the symbol's own
# history; older source-only ex-dates are never excused.
REFERENCE_LAG_DAYS = 45
UNCONFIRMED_PRIOR_EVENTS = 3
UNCONFIRMED_AMOUNT_TOLERANCE = 0.25  # relative to the median of the prior events
UNCONFIRMED_MAX_YIELD = 0.01  # amount / last stored close before the ex-date
CADENCE_GAP_DAYS = {"monthly": (20, 40), "quarterly": (75, 105)}


@dataclass(frozen=True, slots=True)
class UnconfirmedEvent:
    """A recent source-only ex-date and whether it fits the symbol's own history."""

    ex_date: date
    amount: float
    accepted: bool
    reasons: tuple[str, ...]

    def as_data(self) -> dict[str, Any]:
        return {"ex_date": self.ex_date.isoformat(), "amount": self.amount,
                "reasons": list(self.reasons)}


def _cadence(gap_days: int) -> str | None:
    for name, (low, high) in CADENCE_GAP_DAYS.items():
        if low <= gap_days <= high:
            return name
    return None


def assess_unconfirmed(ex_date: date, history: Mapping[date, float],
                       closes: Mapping[date, float]) -> UnconfirmedEvent:
    """Cadence, amount and yield of one source-only event against the symbol's prior
    events from the same source (``history`` must contain ``ex_date``)."""
    amount = history[ex_date]
    prior = sorted(day for day in history if day < ex_date)[-UNCONFIRMED_PRIOR_EVENTS:]
    if len(prior) < UNCONFIRMED_PRIOR_EVENTS:
        return UnconfirmedEvent(ex_date, amount, False, (
            f"only {len(prior)} prior events (need {UNCONFIRMED_PRIOR_EVENTS})",))
    reasons: list[str] = []
    problems: list[str] = []
    cadences = {_cadence((later - earlier).days)
                for earlier, later in zip(prior, prior[1:], strict=False)}
    cadence = cadences.pop() if len(cadences) == 1 else None
    gap = (ex_date - prior[-1]).days
    if cadence is None:
        problems.append("prior events have no regular monthly or quarterly cadence")
    elif _cadence(gap) != cadence:
        problems.append(f"{gap} days after the previous event breaks the {cadence} cadence")
    else:
        reasons.append(f"{cadence} cadence ({gap} days after {prior[-1].isoformat()})")
    amounts = sorted(history[day] for day in prior)
    median = amounts[len(amounts) // 2]
    deviation = abs(amount / median - 1)
    if deviation > UNCONFIRMED_AMOUNT_TOLERANCE:
        problems.append(f"amount {amount} is {deviation:.0%} from the prior median {median}")
    else:
        reasons.append(f"amount within {deviation:.0%} of the prior median {median}")
    before = [day for day in closes if day < ex_date]
    if not before:
        problems.append("no stored close before the ex-date")
    else:
        close = closes[max(before)]
        dividend_yield = amount / close
        if dividend_yield >= UNCONFIRMED_MAX_YIELD:
            problems.append(f"yield {dividend_yield:.2%} of the close {close}")
        else:
            reasons.append(f"yield {dividend_yield:.2%}")
    if problems:
        return UnconfirmedEvent(ex_date, amount, False, tuple(problems))
    return UnconfirmedEvent(ex_date, amount, True, ("not in the Yahoo reference", *reasons))


@dataclass(frozen=True, slots=True)
class ValidationReport:
    symbol: str
    source: str
    tr_vs_adjclose: CrossCheck
    yahoo_internal: CrossCheck
    dividend_events: int
    yahoo_dividend_events: int
    ex_dates_only_in_source: tuple[date, ...]
    ex_dates_only_in_yahoo: tuple[date, ...]
    years_missing_dividends: tuple[int, ...]
    splits_in_window: tuple[tuple[date, str], ...]
    unconfirmed: tuple[UnconfirmedEvent, ...] = ()
    # The comparison with every source event, kept when ``tr_vs_adjclose`` left out
    # the accepted unconfirmed ones.
    tr_vs_adjclose_all_events: CrossCheck | None = None

    @property
    def passed(self) -> bool:
        return (self.tr_vs_adjclose.passed and self.yahoo_internal.passed
                and not self.years_missing_dividends)

    @property
    def unconfirmed_recent(self) -> tuple[UnconfirmedEvent, ...]:
        return tuple(event for event in self.unconfirmed if event.accepted)

    def as_data(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol, "source": self.source, "passed": self.passed,
            "tr_vs_adjclose": self.tr_vs_adjclose.as_data(),
            "tr_vs_adjclose_all_events": (None if self.tr_vs_adjclose_all_events is None
                                          else self.tr_vs_adjclose_all_events.as_data()),
            "yahoo_internal": self.yahoo_internal.as_data(),
            "dividend_events": self.dividend_events,
            "yahoo_dividend_events": self.yahoo_dividend_events,
            "ex_dates_only_in_source": [d.isoformat() for d in self.ex_dates_only_in_source],
            "ex_dates_only_in_yahoo": [d.isoformat() for d in self.ex_dates_only_in_yahoo],
            "unconfirmed_recent": [e.as_data() for e in self.unconfirmed if e.accepted],
            "unconfirmed_rejected": [e.as_data() for e in self.unconfirmed if not e.accepted],
            "years_missing_dividends": list(self.years_missing_dividends),
            "splits_in_window": [[d.isoformat(), r] for d, r in self.splits_in_window],
        }


def _tr_check(symbol: str, sessions: Sequence[date], closes: Mapping[date, float],
              dividends: Mapping[date, float], chart: YahooChart,
              threshold: float) -> CrossCheck:
    levels = total_return_closes(sessions, [closes[d] for d in sessions], dividends)
    if any(level is None for level in levels):
        raise TotalReturnError(f"{symbol}: non-positive stored close")
    return adjclose_cross_check(symbol, "tr_vs_adjclose", sessions,
                                [float(level or 0.0) for level in levels],
                                chart.adjclose_by_date(), threshold)


def validate_total_return(
    symbol: str, source: str, closes: Mapping[date, float], dividends: Mapping[date, float],
    chart: YahooChart, *, threshold: float = MAX_TR_VS_ADJCLOSE,
    reference_lag_days: int = 0, history: Mapping[date, float] | None = None,
) -> ValidationReport:
    """Our TR level (stored closes + source dividends) vs Yahoo adjclose on every stored
    session, plus the docs/22 Yahoo-internal check and a missing-dividend-year check.

    With ``reference_lag_days`` and a passing Yahoo-internal check, each source-only
    ex-date within that many days of the last session is assessed against the
    symbol's prior events (``history`` from the same source, plus ``dividends``).
    Accepted ones are left out of the TR comparison: Yahoo's adjclose lacks them
    too, so the comparison still checks every other event and close through the
    last session (and fails if Yahoo's adjclose did include them).
    ``chart`` must already be cut to the same window (``chart_within``)."""
    sessions = sorted(closes)
    ours = _tr_check(symbol, sessions, closes, dividends, chart, threshold)
    yahoo_levels = total_return_index(list(chart.dates), list(chart.close),
                                      dict(chart.dividends))
    internal = adjclose_cross_check(symbol, "yahoo_internal", list(chart.dates), yahoo_levels,
                                    chart.adjclose_by_date(), MAX_YAHOO_INTERNAL_DISCREPANCY)
    ours_dates, yahoo_dates = set(dividends), set(chart.dividends)
    missing_years = tuple(sorted({d.year for d in yahoo_dates} - {d.year for d in ours_dates}))
    only_source = tuple(sorted(ours_dates - yahoo_dates))
    unconfirmed: tuple[UnconfirmedEvent, ...] = ()
    all_events: CrossCheck | None = None
    if reference_lag_days > 0 and internal.passed and sessions:
        horizon = sessions[-1] - timedelta(days=reference_lag_days)
        known = {**(history or {}), **dividends}
        unconfirmed = tuple(assess_unconfirmed(day, known, closes)
                            for day in only_source if day >= horizon)
        accepted = {event.ex_date for event in unconfirmed if event.accepted}
        if accepted:
            all_events = ours
            ours = _tr_check(symbol, sessions, closes,
                             {d: a for d, a in dividends.items() if d not in accepted},
                             chart, threshold)
    return ValidationReport(
        symbol, source, ours, internal, len(ours_dates), len(yahoo_dates),
        only_source, tuple(sorted(yahoo_dates - ours_dates)),
        missing_years, chart.splits, unconfirmed, all_events)
