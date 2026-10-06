"""0045: benchmark dividends and fetch windows (W-01a; M-01, P-01). Chain 0043 -> 0044 -> 0045."""

from __future__ import annotations

import io
import os
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.ingestion.dividends import (
    BASIS_DECLARED,
    DividendFetch,
    DividendRecord,
    FetchPurpose,
)
from swing_trading_assistant.persistence.benchmark_dividends import (
    DividendConflictError,
    PostgresBenchmarkDividendRepository,
    covered_through,
)
from swing_trading_assistant.readiness import ALEMBIC_HEAD

REVISION = "0045_benchmark_dividends"
PREVIOUS = "0044_shadow_generation"


def _offline(args: str, *, downgrade: bool = False) -> str:
    output = io.StringIO()
    config = Config("alembic.ini", output_buffer=output)
    if downgrade:
        command.downgrade(config, args, sql=True)
    else:
        command.upgrade(config, args, sql=True)
    return output.getvalue()


def test_0045_follows_0044_and_precedes_the_readiness_head() -> None:
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert script.get_revision(REVISION).down_revision == PREVIOUS
    # W-05b's 0046_generation_closures follows 0045 and is now the head.
    chain = [revision.revision for revision in script.iterate_revisions(ALEMBIC_HEAD, PREVIOUS)]
    assert REVISION in chain
    assert script.get_current_head() == ALEMBIC_HEAD
    assert len(REVISION) <= 32  # alembic_version.version_num is varchar(32)


def test_0045_creates_append_only_tables_with_the_caps_as_constraints() -> None:
    sql = _offline(f"{PREVIOUS}:{REVISION}")
    for fragment in (
        "CREATE TABLE benchmark_dividends",
        "UNIQUE (symbol, ex_date, source)",
        "CREATE TABLE benchmark_dividend_fetches",
        "purpose <> 'BACKFILL' OR requested_end <= DATE '2026-09-25'",
        "purpose <> 'SCORECARD_FORWARD' OR requested_start >= DATE '2026-08-31'",
        "symbol IN ('SPY', 'QQQ', 'IEF', 'AGG', 'BIL')",
        "benchmark_dividends_append_only",
        "benchmark_dividend_fetches_no_truncate",
    ):
        assert fragment in sql, fragment
    # No existing table is touched.
    assert "ALTER TABLE" not in sql and "UPDATE daily_bars" not in sql
    down = _offline(f"{REVISION}:{PREVIOUS}", downgrade=True)
    assert "0045 downgrade refused" in down
    assert down.index("DROP TABLE benchmark_dividend_fetches") < down.index(
        "DROP TABLE benchmark_dividends")


def test_coverage_is_the_contiguous_union_containing_the_start() -> None:
    windows = [(date(2021, 9, 29), date(2026, 9, 25)), (date(2026, 8, 31), date(2026, 10, 31))]
    assert covered_through(windows, date(2026, 8, 31)) == date(2026, 10, 31)
    assert covered_through(windows, date(2021, 9, 29)) == date(2026, 10, 31)
    # A hole breaks coverage: nothing after the hole counts.
    gap = [(date(2026, 8, 31), date(2026, 9, 25)), (date(2026, 9, 30), date(2026, 10, 31))]
    assert covered_through(gap, date(2026, 9, 1)) == date(2026, 9, 25)
    # Adjacent windows join; a start outside every window is uncovered.
    adjacent = [(date(2026, 8, 31), date(2026, 9, 25)), (date(2026, 9, 26), date(2026, 10, 2))]
    assert covered_through(adjacent, date(2026, 9, 1)) == date(2026, 10, 2)
    assert covered_through(windows, date(2020, 1, 1)) is None


def _fetch(amount: str, *, end: date = date(2026, 9, 25)) -> DividendFetch:
    record = DividendRecord("BIL", date(2026, 9, 1), date(2026, 9, 5), Decimal(amount),
                            Decimal(amount), BASIS_DECLARED)
    return DividendFetch("BIL", "massive", date(2026, 8, 31), end, (record,), (),
                         "a" * 64, datetime(2026, 10, 5, tzinfo=UTC))


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)
def test_0045_store_is_idempotent_conflicts_stop_and_rows_are_append_only() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    connection = engine.connect()
    outer = connection.begin()  # rolled back at the end: later migration round-trip
    try:  # tests must still be able to downgrade through 0045 (refused once rows exist)
        factory = sessionmaker(bind=connection, class_=Session, expire_on_commit=False,
                               join_transaction_mode="create_savepoint")
        repository = PostgresBenchmarkDividendRepository(factory)
        first = repository.store(_fetch("0.3141"), FetchPurpose.BACKFILL)
        again = repository.store(_fetch("0.3141"), FetchPurpose.BACKFILL)
        assert (first.inserted, first.unchanged) == (1, 0)
        assert (again.inserted, again.unchanged) == (0, 1)
        with pytest.raises(DividendConflictError):
            repository.store(_fetch("0.3142"), FetchPurpose.BACKFILL)
        assert repository.stored_dividends("BIL", "massive", date(2026, 8, 1),
                                           date(2026, 9, 30)) == {date(2026, 9, 1): 0.3141}
        assert repository.coverage("BIL", "massive", date(2026, 8, 31)) == date(2026, 9, 25)
        for statement in (
            "UPDATE benchmark_dividends SET cash_amount = 1",
            "DELETE FROM benchmark_dividend_fetches",
            # The backfill cap is a schema constraint as well as a loader check.
            "INSERT INTO benchmark_dividend_fetches (id, symbol, source, purpose, "
            "requested_start, requested_end, record_count, split_count, fetched_at, "
            f"raw_payload_sha256) VALUES ('{uuid.uuid4()}', 'SPY', 'massive', 'BACKFILL', "
            f"'2026-01-01', '2026-09-26', 0, 0, now(), '{'b' * 64}')",
            "INSERT INTO benchmark_dividends (id, symbol, ex_date, cash_amount, "
            "split_adjusted_cash_amount, amount_basis, source, fetched_at, "
            f"raw_payload_sha256) VALUES ('{uuid.uuid4()}', 'NVDA', '2026-01-02', 1, 1, "
            f"'split-adjusted', 'yahoo', now(), '{'c' * 64}')",
        ):
            nested = connection.begin_nested()
            with pytest.raises(DBAPIError):
                connection.execute(text(statement))
            nested.rollback()
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()
