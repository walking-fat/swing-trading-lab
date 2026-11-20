"""History backfill selection, idempotency, shortfall tolerance and per-cycle cap."""

from __future__ import annotations

import os
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from swing_trading_assistant.history_backfill import (
    TRADED_SYMBOL_TARGETS_SQL,
    BackfillCandidate,
    BackfillStoreOutcome,
    HistoryBackfillConfig,
    HistoryBackfillRunner,
    run_history_backfill,
)
from swing_trading_assistant.ingestion import MarketSession, NormalizedDailyBar
from swing_trading_assistant.providers import MassiveDailyBarsResponse

NY = ZoneInfo("America/New_York")
# Saturday: outside market hours.
NOW = datetime(2026, 9, 26, 16, 0, tzinfo=UTC)
TARGET = 30


def _weekdays(end: date, count: int) -> list[date]:
    days: list[date] = []
    cursor = end
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    return sorted(days)


class Calendar:
    def __init__(self, count: int = 60) -> None:
        self.days = _weekdays(date(2026, 9, 25), count)
        self.calls: list[tuple[date, date]] = []

    def calendar(self, start: date, end: date) -> list[dict[str, Any]]:
        self.calls.append((start, end))
        return [
            {"date": day.isoformat(), "open": "09:30", "close": "16:00"}
            for day in self.days
            if start <= day <= end
        ]

    def close(self) -> None:
        pass


def _raw(day: date, close: float = 10.0) -> dict[str, Any]:
    stamp = datetime.combine(day, time(0, 0), NY).astimezone(UTC)
    return {"t": int(stamp.timestamp() * 1000), "o": close, "h": close + 1,
            "l": close - 1, "c": close, "v": 1000}


class Massive:
    def __init__(self, listed: dict[str, date] | None = None,
                 failing: set[str] | None = None) -> None:
        self.listed = listed or {}
        self.failing = failing or set()
        self.requests: list[tuple[str, date, date]] = []
        self.closed = 0

    def daily_bars_response(self, symbol: str, start: date, end: date) -> MassiveDailyBarsResponse:
        self.requests.append((symbol, start, end))
        if symbol in self.failing:
            raise RuntimeError("provider down")
        first = self.listed.get(symbol, date.min)
        results = tuple(
            _raw(day) for day in Calendar(200).days if start <= day <= end and day >= first
        )
        return MassiveDailyBarsResponse(symbol, "OK", results, {"status": "OK"})

    def close(self) -> None:
        self.closed += 1


class Repository:
    def __init__(self, stored: dict[str, set[date]], universe: Sequence[str] = (),
                 traded: dict[str, date] | None = None) -> None:
        self.stored = stored
        self.universe = tuple(universe)
        self.traded = traded or {}
        self.traded_error: Exception | None = None
        self.fetches: dict[str, date] = {}
        self.failures: set[tuple[str, date]] = set()
        self.store_calls = 0

    def universe_symbols(self) -> tuple[str, ...]:
        return self.universe

    def ensure_instruments(self, *, symbols: Sequence[str], recorded_at: datetime) -> None:
        self.ensured = tuple(symbols)

    def latest_stored(self, *, symbols: Sequence[str], window_end: date) -> dict[str, Any]:
        return {
            symbol: max((d for d in self.stored[symbol] if d <= window_end), default=None)
            for symbol in symbols if symbol in self.stored
        }

    def traded_symbol_targets(self, *, window_start: date,
                              window_end: date) -> dict[str, date]:
        if self.traded_error is not None:
            raise self.traded_error
        return dict(self.traded)

    def candidates(self, *, symbols: Sequence[str], window_start: date,
                   window_end: date) -> tuple[BackfillCandidate, ...]:
        return tuple(
            BackfillCandidate(
                symbol=symbol,
                earliest_stored=min(
                    (d for d in self.stored[symbol] if d <= window_end), default=None
                ),
                exhausted=symbol in self.fetches and self.fetches[symbol] <= window_start,
                failed_for_window_end=(symbol, window_end) in self.failures,
            )
            for symbol in symbols
            if symbol in self.stored
        )

    def store(self, *, symbol: str, sessions: tuple[MarketSession, ...],
              bars: tuple[NormalizedDailyBar, ...], provider_response: MassiveDailyBarsResponse,
              requested_start: date, requested_end: date,
              recorded_at: datetime) -> BackfillStoreOutcome:
        self.store_calls += 1
        before = len(self.stored[symbol])
        self.stored[symbol].update(bar.bar.session for bar in bars)
        return BackfillStoreOutcome(len(self.stored[symbol]) - before)

    def record_fetch(self, *, symbol: str, requested_start: date, requested_end: date,
                     first_stored: date | None, shortfall_sessions: int, status: str,
                     recorded_at: datetime) -> None:
        self.fetches[symbol] = requested_start

    def record_failure(self, *, symbol: str, window_end: date, reason: str,
                       recorded_at: datetime) -> None:
        self.failures.add((symbol, window_end))


def _recent(count: int) -> set[date]:
    return set(_weekdays(date(2026, 9, 25), count))


def _run(repository: Repository, massive: Massive, *, per_cycle: int = 15,
         calendar: Calendar | None = None, now: datetime = NOW) -> Any:
    return run_history_backfill(
        calendar_source=calendar or Calendar(),
        massive_factory=lambda: massive,
        repository=repository,
        now=now,
        config=HistoryBackfillConfig(symbols_per_cycle=per_cycle, target_sessions=TARGET),
    )


def test_selects_short_symbols_fetches_only_missing_range_and_is_idempotent() -> None:
    repository = Repository(
        {"AAA": _recent(10), "BBB": _recent(TARGET), "SPY": _recent(10)}, universe=("AAA", "BBB")
    )
    massive = Massive()
    result = _run(repository, massive)
    assert result.status == "COMPLETE"
    assert result.symbols_attempted == 2
    assert result.bars_inserted == 40
    assert result.remaining == 0 and result.shortfalls == ()
    window = _weekdays(date(2026, 9, 25), TARGET)
    assert massive.requests == [
        ("AAA", window[0], window[-11]),
        ("SPY", window[0], window[-11]),
    ]
    assert repository.stored["AAA"] == set(window)

    again = _run(repository, massive)
    assert again.symbols_attempted == 0 and again.bars_inserted == 0
    assert len(massive.requests) == 2


def test_listing_after_window_start_records_shortfall_without_failing_or_retrying() -> None:
    window = _weekdays(date(2026, 9, 25), TARGET)
    repository = Repository({"NEW": _recent(5), "OLD": _recent(5), "SPY": _recent(TARGET)},
                            universe=("NEW", "OLD"))
    massive = Massive(listed={"NEW": window[10]})
    result = _run(repository, massive)
    assert result.failures == ()
    assert result.shortfalls == ("NEW:10",)
    assert result.remaining == 0
    assert min(repository.stored["NEW"]) == window[10]
    assert repository.stored["OLD"] == set(window)
    again = _run(repository, massive)
    assert again.symbols_attempted == 0
    assert len(massive.requests) == 2


def test_per_cycle_cap_and_zero_disables() -> None:
    symbols = [f"S{index:02d}" for index in range(20)]
    repository = Repository({**{s: _recent(3) for s in symbols}, "SPY": _recent(TARGET)},
                            universe=symbols)
    massive = Massive()
    disabled = _run(repository, massive, per_cycle=0)
    assert disabled.status == "DISABLED" and massive.requests == []
    first = _run(repository, massive, per_cycle=15)
    assert first.symbols_attempted == 15 and first.remaining == 5
    assert first.status == "PARTIAL"
    second = _run(repository, massive, per_cycle=15)
    assert second.symbols_attempted == 5 and second.remaining == 0
    assert len(massive.requests) == 20


def test_one_symbol_failure_does_not_abort_others_and_backs_off_until_next_session() -> None:
    repository = Repository({"BAD": _recent(3), "GOOD": _recent(3), "SPY": _recent(TARGET)},
                            universe=("BAD", "GOOD"))
    massive = Massive(failing={"BAD"})
    result = _run(repository, massive)
    assert result.failures == ("BAD",)
    assert result.bars_inserted == TARGET - 3
    assert result.remaining == 1
    again = _run(repository, massive)
    assert again.symbols_attempted == 0 and again.remaining == 1


def test_skips_during_market_hours() -> None:
    calendar = Calendar()
    calendar.days.append(date(2026, 9, 28))
    during = datetime(2026, 9, 28, 15, 0, tzinfo=UTC)  # 11:00 New York
    repository = Repository({"AAA": _recent(3), "SPY": _recent(3)}, universe=("AAA",))
    massive = Massive()
    result = _run(repository, massive, calendar=calendar, now=during)
    assert result.status == "SKIPPED_MARKET_HOURS" and massive.requests == []


def test_runner_never_raises_and_closes_built_client() -> None:
    massive = Massive()

    def broken_repository() -> Repository:
        raise RuntimeError("db down")

    runner = HistoryBackfillRunner(repository_factory=broken_repository,
                                   config=HistoryBackfillConfig(target_sessions=TARGET))
    result = runner.run(calendar_source=Calendar(), massive=None,
                        massive_builder=lambda: massive, now=NOW)
    assert result.status == "FAILED"

    repository = Repository({"AAA": _recent(3), "SPY": _recent(TARGET)}, universe=("AAA",))
    runner = HistoryBackfillRunner(repository_factory=lambda: repository,
                                   config=HistoryBackfillConfig(target_sessions=TARGET))
    result = runner.run(calendar_source=Calendar(), massive=None,
                        massive_builder=lambda: massive, now=NOW)
    assert result.status == "COMPLETE" and massive.closed == 1


def test_config_from_env() -> None:
    assert HistoryBackfillConfig.from_env({}).symbols_per_cycle == 15
    assert not HistoryBackfillConfig.from_env(
        {"HISTORY_BACKFILL_SYMBOLS_PER_CYCLE": "0"}
    ).enabled
    assert HistoryBackfillConfig.from_env(
        {"HISTORY_BACKFILL_SYMBOLS_PER_CYCLE": "bogus"}
    ).symbols_per_cycle == 15


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires migrated isolated PostgreSQL integration database",
)
def test_postgres_backfill_stores_bars_and_second_run_is_noop() -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session, sessionmaker

    from swing_trading_assistant.history_backfill import PostgresHistoryBackfillRepository

    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            factory = sessionmaker(bind=connection, class_=Session,
                                   join_transaction_mode="create_savepoint")
            try:
                for symbol in ("HBFA", "HBFL", "SPY"):
                    connection.execute(text(
                        "INSERT INTO instruments (id, symbol, asset_type, exchange, currency,"
                        " is_active, created_at) VALUES (gen_random_uuid(), :s, 'EQUITY_OR_ETF',"
                        " 'US', 'USD', true, now()) ON CONFLICT (symbol) DO NOTHING"
                    ), {"s": symbol})
                window = _weekdays(date(2026, 9, 25), TARGET)
                repository = PostgresHistoryBackfillRepository(factory)
                massive = Massive(listed={"HBFL": window[20]})
                config = HistoryBackfillConfig(target_sessions=TARGET)

                def run() -> Any:
                    return run_history_backfill(
                        calendar_source=Calendar(), massive_factory=lambda: massive,
                        repository=repository, now=NOW, config=config,
                        extra_symbols=("HBFA", "HBFL"),
                    )

                first = run()
                assert first.failures == ()
                assert first.bars_inserted >= TARGET + 10
                assert "HBFL:20" in first.shortfalls
                counts = dict(connection.execute(text(
                    "SELECT i.symbol, count(*) FROM daily_bars b JOIN instruments i"
                    " ON i.id = b.instrument_id WHERE i.symbol IN ('HBFA','HBFL')"
                    " AND b.session_date >= :start GROUP BY i.symbol"
                ), {"start": window[0]}).all())
                assert counts == {"HBFA": TARGET, "HBFL": 10}
                requests = len(massive.requests)
                second = run()
                assert second.symbols_attempted == 0 and second.bars_inserted == 0
                assert len(massive.requests) == requests

                # After an un-freeze the Champion cut re-stores the same provider bars
                # through the same writer: a MATCH, never a duplicate, revision or conflict.
                from swing_trading_assistant.history_backfill import contiguous_tail
                from swing_trading_assistant.ingestion import (
                    normalize_market_calendar,
                    normalize_massive_daily_bars,
                )
                from swing_trading_assistant.persistence.champion import _store_bars

                sessions = tuple(normalize_market_calendar(Calendar().calendar(
                    window[0], window[-1])))
                response = massive.daily_bars_response("HBFA", window[0], window[-1])
                bars = normalize_massive_daily_bars(
                    response, expected_sessions=contiguous_tail(response, sessions),
                    ingested_at=NOW + timedelta(days=1))
                with factory() as session, session.begin():
                    instrument_id = session.execute(text(
                        "SELECT id FROM instruments WHERE symbol = 'HBFA'")).scalar_one()
                    result = _store_bars(session, instrument_id, uuid.uuid4(), bars)
                    assert result.conflict_session is None
                    assert result.revised_sessions == ()
                    assert session.execute(text(
                        "SELECT count(*) FROM daily_bar_revisions"
                        " WHERE instrument_id = :i"), {"i": instrument_id}).scalar_one() == 0
                assert connection.execute(text(
                    "SELECT count(*) FROM daily_bars b JOIN instruments i"
                    " ON i.id = b.instrument_id WHERE i.symbol = 'HBFA'"
                    " AND b.session_date >= :start"), {"start": window[0]}).scalar_one() == TARGET
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


def test_benchmark_etfs_are_ensured_and_kept_current_forward() -> None:
    # BIL stored up to 3 sessions ago -> forward fetch of exactly the missing sessions;
    # IEF fully current -> no forward request.
    recent = _weekdays(date(2026, 9, 25), TARGET)
    repository = Repository({
        "SPY": set(recent), "BIL": set(recent[:-3]), "IEF": set(recent),
    })
    massive = Massive()
    result = _run(repository, massive)
    assert repository.ensured == ("SPY", "QQQ", "IEF", "AGG", "BIL")
    assert ("BIL", recent[-3], recent[-1]) in massive.requests
    assert not any(symbol == "IEF" for symbol, _, _ in massive.requests)
    assert recent[-1] in repository.stored["BIL"]
    assert result.bars_inserted >= 3


def test_traded_symbols_outside_the_universe_are_kept_current_to_their_target() -> None:
    # MDT-style gap: OPEN left the universe while held (target = window end);
    # CLOSED was sold at recent[-5] (only through its last fill); CURRENT needs nothing.
    recent = _weekdays(date(2026, 9, 25), TARGET)
    repository = Repository(
        {
            "SPY": set(recent), "OPEN": set(recent[:-6]), "CLOSED": set(recent[:-10]),
            "CURRENT": set(recent),
        },
        traded={"OPEN": recent[-1], "CLOSED": recent[-5], "CURRENT": recent[-1],
                "UNSTORED": recent[-1]},
    )
    massive = Massive()
    result = _run(repository, massive)
    assert result.failures == ()
    assert ("OPEN", recent[-6], recent[-1]) in massive.requests
    assert ("CLOSED", recent[-10], recent[-5]) in massive.requests
    assert not any(symbol in {"CURRENT", "UNSTORED"} for symbol, _, _ in massive.requests)
    assert repository.stored["OPEN"] == set(recent)
    assert max(repository.stored["CLOSED"]) == recent[-5]
    assert result.bars_inserted >= 6 + 5

    requests = len(massive.requests)
    again = _run(repository, massive)
    assert again.bars_inserted == 0 and len(massive.requests) == requests


def test_traded_targets_never_reach_past_the_window_and_failures_are_labelled() -> None:
    recent = _weekdays(date(2026, 9, 25), TARGET)
    repository = Repository(
        {"SPY": set(recent), "LATE": set(recent[:-2]), "BAD": set(recent[:-2])},
        traded={"LATE": date(2026, 12, 31), "BAD": recent[-1]},
    )
    massive = Massive(failing={"BAD"})
    result = _run(repository, massive)
    assert ("LATE", recent[-2], recent[-1]) in massive.requests
    assert result.failures == ("traded:BAD",)


def test_traded_target_read_failure_keeps_benchmarks_current() -> None:
    recent = _weekdays(date(2026, 9, 25), TARGET)
    repository = Repository({"SPY": set(recent), "BIL": set(recent[:-3])})
    repository.traded_error = RuntimeError("db down")
    massive = Massive()
    result = _run(repository, massive)
    assert ("BIL", recent[-3], recent[-1]) in massive.requests
    assert result.failures == ()


def test_frozen_strategy_universe_bars_are_kept_current_without_refetching() -> None:
    """W-27: no Champion cut while frozen; the hook stores the universe's last session."""
    recent = _weekdays(date(2026, 9, 25), TARGET)
    repository = Repository(
        {"SPY": set(recent), "UNI": set(recent[:-1]), "CORE": set(recent[:-2]),
         "SOLD": set(recent[:-3])},
        universe=("UNI", "SOLD"),
        # A closed traded symbol still in the universe is kept current to the end.
        traded={"SOLD": recent[-5]},
    )
    massive = Massive()
    runner = HistoryBackfillRunner(repository_factory=lambda: repository,
                                   config=HistoryBackfillConfig(target_sessions=TARGET))

    def run(now: datetime = NOW) -> Any:
        return runner.run(calendar_source=Calendar(), massive=None,
                          massive_builder=lambda: massive, now=now, extra_symbols=("CORE",))

    result = run()
    assert result.failures == ()
    assert massive.requests == [
        ("SOLD", recent[-3], recent[-1]),
        ("UNI", recent[-1], recent[-1]),
        ("CORE", recent[-2], recent[-1]),
    ]
    assert all(max(repository.stored[s]) == recent[-1] for s in ("UNI", "CORE", "SOLD"))
    run(NOW + timedelta(minutes=15))
    assert len(massive.requests) == 3  # stored: no refetch until the next session


def test_universe_forward_refresh_is_skipped_during_market_hours() -> None:
    calendar = Calendar()
    calendar.days.append(date(2026, 9, 28))
    during = datetime(2026, 9, 28, 15, 0, tzinfo=UTC)  # 11:00 New York
    recent = _weekdays(date(2026, 9, 25), TARGET)
    repository = Repository({"SPY": set(recent), "UNI": set(recent[:-3])}, universe=("UNI",))
    massive = Massive()
    result = _run(repository, massive, calendar=calendar, now=during)
    assert result.status == "SKIPPED_MARKET_HOURS" and massive.requests == []


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires migrated isolated PostgreSQL integration database",
)
def test_postgres_traded_symbol_targets_scope_and_open_closed_rule() -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session, sessionmaker

    from swing_trading_assistant.history_backfill import PostgresHistoryBackfillRepository

    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                # Real schema first: every referenced column exists (empty result).
                assert connection.execute(text(TRADED_SYMBOL_TARGETS_SQL), {
                    "window_start": date(2026, 1, 1), "entry": "ENTRY",
                    "purposes": ["ENTRY"],
                }).all() == []
                for statement in (
                    "CREATE TEMP TABLE instruments (id text, symbol text)",
                    "CREATE TEMP TABLE signals (id text, instrument_id text)",
                    "CREATE TEMP TABLE trade_plans (id text, signal_id text, portfolio text)",
                    "CREATE TEMP TABLE order_intents (id text, trade_plan_id text,"
                    " purpose text)",
                    "CREATE TEMP TABLE paper_fill_observations (id text,"
                    " order_intent_id text, broker text, quantity numeric,"
                    " executed_at timestamptz)",
                    "INSERT INTO instruments VALUES ('io','OPEN'),('ic','CLOSED'),"
                    "('ix','OTHER'),('iy','OLD')",
                    "INSERT INTO signals VALUES ('so','io'),('sc','ic'),('sx','ix'),('sy','iy')",
                    "INSERT INTO trade_plans VALUES ('po','so','CHAMPION_PAPER'),"
                    "('pc','sc','CHAMPION_PAPER'),('px','sx','OTHER_PORTFOLIO'),"
                    "('py','sy','CHAMPION_PAPER')",
                    "INSERT INTO order_intents VALUES ('eo','po','ENTRY'),"
                    "('xo','po','EXIT_SUBMIT_STOP_SELL'),('ec','pc','ENTRY'),"
                    "('xc','pc','EXIT_SUBMIT_MARKET_SELL'),('ex','px','ENTRY'),"
                    "('ey','py','ENTRY'),('xy','py','EXIT_SUBMIT_MARKET_SELL')",
                    # OPEN: 60 bought, 20 sold -> open. CLOSED: sold at 21:30 New York on
                    # 11-09 (UTC already 11-10) -> target 11-09. OTHER: other portfolio.
                    # OLD: closed before the window start.
                    "INSERT INTO paper_fill_observations VALUES "
                    "('f1','eo','ALPACA_PAPER',60,'2026-10-21 14:00+00'),"
                    "('f2','xo','ALPACA_PAPER',20,'2026-11-03 15:00+00'),"
                    "('f3','ec','ALPACA_PAPER',10,'2026-10-21 14:00+00'),"
                    "('f4','xc','ALPACA_PAPER',10,'2026-11-10 02:30+00'),"
                    "('f5','ex','ALPACA_PAPER',5,'2026-10-21 14:00+00'),"
                    "('f6','ey','ALPACA_PAPER',5,'2026-08-01 14:00+00'),"
                    "('f7','xy','ALPACA_PAPER',5,'2026-08-05 14:00+00')",
                ):
                    connection.execute(text(statement))
                factory = sessionmaker(bind=connection, class_=Session,
                                       join_transaction_mode="create_savepoint")
                targets = PostgresHistoryBackfillRepository(factory).traded_symbol_targets(
                    window_start=date(2026, 9, 1), window_end=date(2026, 11, 16)
                )
                assert targets == {"OPEN": date(2026, 11, 16), "CLOSED": date(2026, 11, 9)}
            finally:
                transaction.rollback()
    finally:
        engine.dispose()
