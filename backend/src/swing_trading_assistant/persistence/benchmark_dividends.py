"""Append-only store for benchmark distributions (W-01a; migration 0045).

``benchmark_dividends`` holds one row per (symbol, ex-date, source); a later
fetch that returns the same row is a no-op and one that returns a different
amount is a ``DividendConflictError`` (the run stops visibly, nothing is
overwritten). ``benchmark_dividend_fetches`` records every stored fetch with its
requested ex-date window: that window is what makes "no dividend on this date"
distinguishable from "not fetched". The scorecard treats a symbol as covered
only through the end of the contiguous fetched windows of the configured source.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.ingestion.dividends import DividendFetch, FetchPurpose

QueryRunner = Callable[[str, Mapping[str, Any]], list[dict[str, Any]]]
DIVIDEND_NAMESPACE = uuid.UUID("8f1c2d3e-4b5a-4c6d-9e8f-0a1b2c3d4e5f")


class DividendConflictError(RuntimeError):
    """A stored distribution differs from the newly fetched one."""


@dataclass(frozen=True, slots=True)
class StoreOutcome:
    inserted: int
    unchanged: int
    fetch_id: uuid.UUID


INSERT_DIVIDEND_SQL = """
INSERT INTO benchmark_dividends
  (id, symbol, ex_date, pay_date, cash_amount, split_adjusted_cash_amount, amount_basis,
   components, source, fetched_at, raw_payload_sha256)
VALUES (:id, :symbol, :ex_date, :pay_date, :cash_amount, :split_adjusted_cash_amount,
        :amount_basis, :components, :source, :fetched_at, :raw_payload_sha256)
ON CONFLICT (symbol, ex_date, source) DO NOTHING
RETURNING id
"""
EXISTING_DIVIDEND_SQL = """
SELECT cash_amount, split_adjusted_cash_amount FROM benchmark_dividends
WHERE symbol = :symbol AND ex_date = :ex_date AND source = :source
"""
INSERT_FETCH_SQL = """
INSERT INTO benchmark_dividend_fetches
  (id, symbol, source, purpose, requested_start, requested_end, record_count, split_count,
   fetched_at, raw_payload_sha256)
VALUES (:id, :symbol, :source, :purpose, :requested_start, :requested_end, :record_count,
        :split_count, :fetched_at, :raw_payload_sha256)
"""
# Read side for one symbol (the scorecard has its own five-symbol reads).
DIVIDENDS_SQL = """
SELECT symbol, ex_date, split_adjusted_cash_amount
FROM benchmark_dividends
WHERE source = :source AND symbol = :symbol
  AND ex_date >= CAST(:start_date AS date) AND ex_date <= CAST(:end_date AS date)
ORDER BY ex_date
"""
COVERAGE_SQL = """
SELECT symbol, requested_start, requested_end
FROM benchmark_dividend_fetches
WHERE source = :source AND symbol = :symbol
ORDER BY requested_start, requested_end
"""
STORED_CLOSES_SQL = """
SELECT bar.session_date, bar.close
FROM daily_bars bar JOIN instruments instrument ON instrument.id = bar.instrument_id
WHERE instrument.symbol = :symbol
  AND bar.quality_status = 'VALID' AND bar.is_complete = true
  AND bar.session_date >= CAST(:start_date AS date)
  AND bar.session_date <= CAST(:end_date AS date)
ORDER BY bar.session_date, bar.ingested_at
"""


def covered_through(windows: Iterable[tuple[date, date]], start: date) -> date | None:
    """End of the contiguous union of fetched windows that contains ``start``.

    Windows that touch or overlap (``next.start <= current.end + 1 day``) join;
    ``None`` when no window contains ``start``."""
    ordered = sorted(windows)
    end: date | None = None
    for window_start, window_end in ordered:
        if end is None:
            if window_start <= start <= window_end:
                end = window_end
            continue
        if window_start.toordinal() <= end.toordinal() + 1:
            end = max(end, window_end)
    return end


def dividend_coverage(rows: Sequence[Mapping[str, Any]], start: date) -> dict[str, date | None]:
    windows: dict[str, list[tuple[date, date]]] = {}
    for row in rows:
        windows.setdefault(str(row["symbol"]), []).append(
            (_day(row["requested_start"]), _day(row["requested_end"])))
    return {symbol: covered_through(spans, start) for symbol, spans in windows.items()}


def _day(value: object) -> date:
    return value if isinstance(value, date) else date.fromisoformat(str(value))


def store_fetch(session: Session, fetch: DividendFetch, purpose: FetchPurpose) -> StoreOutcome:
    """Insert every record (idempotent) and the fetch window, in the caller's transaction."""
    inserted = unchanged = 0
    for record in fetch.records:
        row_id = uuid.uuid5(DIVIDEND_NAMESPACE,
                            f"{record.symbol}|{record.ex_date.isoformat()}|{fetch.source}")
        created = session.execute(text(INSERT_DIVIDEND_SQL), {
            "id": row_id, "symbol": record.symbol, "ex_date": record.ex_date,
            "pay_date": record.pay_date, "cash_amount": record.cash_amount,
            "split_adjusted_cash_amount": record.split_adjusted_cash_amount,
            "amount_basis": record.amount_basis, "components": record.components,
            "source": fetch.source, "fetched_at": fetch.fetched_at,
            "raw_payload_sha256": fetch.raw_payload_sha256,
        }).first()
        if created is not None:
            inserted += 1
            continue
        existing = session.execute(text(EXISTING_DIVIDEND_SQL), {
            "symbol": record.symbol, "ex_date": record.ex_date, "source": fetch.source,
        }).one()
        if (Decimal(existing[0]) != record.cash_amount
                or Decimal(existing[1]) != record.split_adjusted_cash_amount):
            raise DividendConflictError(
                f"{record.symbol} {record.ex_date} ({fetch.source}): stored "
                f"{existing[0]}/{existing[1]}, fetched {record.cash_amount}/"
                f"{record.split_adjusted_cash_amount}")
        unchanged += 1
    fetch_id = uuid.uuid4()
    session.execute(text(INSERT_FETCH_SQL), {
        "id": fetch_id, "symbol": fetch.symbol, "source": fetch.source,
        "purpose": purpose.value, "requested_start": fetch.start,
        "requested_end": fetch.end, "record_count": len(fetch.records),
        "split_count": len(fetch.splits), "fetched_at": fetch.fetched_at,
        "raw_payload_sha256": fetch.raw_payload_sha256,
    })
    return StoreOutcome(inserted, unchanged, fetch_id)


class PostgresBenchmarkDividendRepository:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def store(self, fetch: DividendFetch, purpose: FetchPurpose) -> StoreOutcome:
        with self._factory.begin() as session:
            return store_fetch(session, fetch, purpose)

    def stored_closes(self, symbol: str, start: date, end: date) -> dict[date, float]:
        with self._factory() as session:
            rows = session.execute(text(STORED_CLOSES_SQL), {
                "symbol": symbol, "start_date": start, "end_date": end}).mappings().all()
        closes: dict[date, float] = {}
        for row in rows:  # ordered by ingested_at: the latest revision wins
            closes[_day(row["session_date"])] = float(row["close"])
        return closes

    def stored_dividends(self, symbol: str, source: str, start: date,
                         end: date) -> dict[date, float]:
        with self._factory() as session:
            rows = session.execute(text(DIVIDENDS_SQL), {
                "source": source, "symbol": symbol, "start_date": start,
                "end_date": end}).mappings().all()
        return {_day(row["ex_date"]): float(row["split_adjusted_cash_amount"]) for row in rows}

    def coverage(self, symbol: str, source: str, start: date) -> date | None:
        with self._factory() as session:
            rows = session.execute(text(COVERAGE_SQL), {
                "source": source, "symbol": symbol}).mappings().all()
        return dividend_coverage([dict(row) for row in rows], start).get(symbol)

