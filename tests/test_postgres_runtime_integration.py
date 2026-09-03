from __future__ import annotations

import os
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.ingestion import MarketSession, NormalizedDailyBar
from swing_trading_assistant.persistence.champion import PostgresChampionRepository
from swing_trading_assistant.persistence.paper_exit import PostgresPaperExitJournal
from swing_trading_assistant.providers import MassiveDailyBarsResponse
from swing_trading_assistant.strategy.champion_v1 import DailyBar


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
def test_ps_037_empty_exit_recovery_query_is_typed_for_postgresql() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    factory = sessionmaker(engine, class_=Session, expire_on_commit=False)
    try:
        recovered = PostgresPaperExitJournal(factory).list_recoverable_exits()
    finally:
        engine.dispose()

    assert isinstance(recovered, tuple)


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
def test_ps_038_ps_043_daily_bar_revisions_are_append_only_and_replayable() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(
        bind=connection,
        class_=Session,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    repository = PostgresChampionRepository(factory)
    session_date = date(2040, 1, 3)
    provider_timestamp = datetime(2040, 1, 3, 5, tzinfo=UTC)
    recorded_at = datetime(2040, 1, 4, 1, tzinfo=UTC)
    market_session = MarketSession(
        session_date=session_date,
        open_at=datetime(2040, 1, 3, 14, 30, tzinfo=UTC),
        close_at=datetime(2040, 1, 3, 21, tzinfo=UTC),
    )

    def normalized(volume: str, raw_hash: str) -> NormalizedDailyBar:
        return NormalizedDailyBar(
            bar=DailyBar(
                session=session_date,
                open=Decimal("100"),
                high=Decimal("102"),
                low=Decimal("99"),
                close=Decimal("101"),
                volume=Decimal(volume),
            ),
            provider_timestamp=provider_timestamp,
            ingested_at=recorded_at,
            raw_content_hash=raw_hash,
        )

    try:
        assert repository.persist_sensor_data(
            symbol="PS038",
            sessions=(market_session,),
            bars=(normalized("1000.123456", "a" * 64),),
            provider_response=MassiveDailyBarsResponse(
                symbol="PS038",
                status="OK",
                results=(),
                raw_payload={"version": 1},
            ),
            recorded_at=recorded_at,
        )
        # PostgreSQL's declared NUMERIC scale may round a provider fact. An
        # identical raw hash must compare against the canonical stored scale,
        # not quarantine a healthy replay forever.
        assert repository.persist_sensor_data(
            symbol="PS038",
            sessions=(market_session,),
            bars=(normalized("1000.123456", "a" * 64),),
            provider_response=MassiveDailyBarsResponse(
                symbol="PS038",
                status="OK",
                results=(),
                raw_payload={"version": 1},
            ),
            recorded_at=recorded_at,
        )
        assert repository.persist_sensor_data(
            symbol="PS038",
            sessions=(market_session,),
            bars=(normalized("1001", "b" * 64),),
            provider_response=MassiveDailyBarsResponse(
                symbol="PS038",
                status="OK",
                results=(),
                raw_payload={"version": 2},
            ),
            recorded_at=recorded_at,
        )
        base_volume = connection.execute(
            text(
                """
                SELECT bar.volume
                FROM daily_bars AS bar
                JOIN instruments AS instrument ON instrument.id = bar.instrument_id
                WHERE instrument.symbol = 'PS038' AND bar.session_date = :session_date
                """
            ),
            {"session_date": session_date},
        ).scalar_one()
        revisions = connection.execute(
            text(
                """
                SELECT revision.volume, revision.raw_content_hash
                FROM daily_bar_revisions AS revision
                JOIN instruments AS instrument
                  ON instrument.id = revision.instrument_id
                WHERE instrument.symbol = 'PS038'
                  AND revision.session_date = :session_date
                """
            ),
            {"session_date": session_date},
        ).one()
        assert base_volume == Decimal("1000.1235")
        assert revisions == (Decimal("1001"), "b" * 64)

        with pytest.raises(DBAPIError):
            connection.execute(
                text(
                    """
                    UPDATE daily_bar_revisions SET volume = 1002
                    WHERE instrument_id = (
                      SELECT id FROM instruments WHERE symbol = 'PS038'
                    )
                    """
                )
            )
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()
