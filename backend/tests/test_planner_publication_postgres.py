"""Real Champion publication against the stored instrument type and holdings."""

import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from test_champion_workflow import FakeSource, _candidate_response, _sensor_response, _sessions

from swing_trading_assistant.persistence import PostgresChampionRepository
from swing_trading_assistant.persistence.champion import _id
from swing_trading_assistant.planning import PortfolioSnapshot
from swing_trading_assistant.workflows.champion_daily import ChampionDailyWorkflow

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires isolated migrated PostgreSQL",
)


def _run(repository, sessions, *, symbol="XYZ", now=None, **values):
    history = sessions[:252]
    source = FakeSource(
        {name: _sensor_response(name, history) for name in ("SPY", "QQQ", "XLK")}
    )
    source.responses[symbol] = _candidate_response(symbol, history)
    return ChampionDailyWorkflow(source, repository).run(
        symbols=(symbol,),
        universe_version="test-publication",
        universe_buckets={symbol: "core_technology"},
        history_sessions=history,
        activation_sessions=(sessions[252], sessions[253]),
        portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
        now=now or history[-1].close_at + timedelta(minutes=20),
        **values,
    )


def test_ps_080_plan_on_a_non_executable_instrument_is_published_and_recorded():
    """QQQ/XLK were first stored as MARKET_SENSOR; the worker can never execute them."""
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection, connection.begin() as transaction:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            connection.execute(
                text(
                    "INSERT INTO instruments "
                    "(id, symbol, asset_type, exchange, currency, is_active, created_at) "
                    "VALUES (:id, 'XYZ', 'MARKET_SENSOR', 'US', 'USD', true, :at)"
                ),
                {"id": _id("instrument:XYZ"), "at": datetime(2020, 1, 1, tzinfo=UTC)},
            )
            repository = PostgresChampionRepository(factory)
            summary = _run(repository, _sessions(267))

            # Publication and the decision hash are unchanged; the mismatch is recorded.
            assert summary.published_plan_symbols == ("XYZ",)
            assert summary.non_executable_plan_symbols == ("XYZ",)
            audit = connection.execute(
                text(
                    "SELECT event_data FROM audit_events "
                    "WHERE action = 'CHAMPION_PLAN_NOT_EXECUTABLE'"
                )
            ).scalars().all()
            assert len(audit) == 1
            assert audit[0]["symbol"] == "XYZ"
            assert audit[0]["asset_type"] == "MARKET_SENSOR"
            assert audit[0]["decision_hash"] == summary.published_plan_hash
            assert audit[0]["reason"] == "INSTRUMENT_ASSET_TYPE_NOT_EXECUTABLE"
            transaction.rollback()
    finally:
        engine.dispose()


def test_ps_080_executable_instrument_plan_has_no_not_executable_record():
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection, connection.begin() as transaction:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            summary = _run(PostgresChampionRepository(factory), _sessions(267))
            assert summary.published_plan_symbols == ("XYZ",)
            assert summary.non_executable_plan_symbols == ()
            assert connection.execute(
                text(
                    "SELECT count(*) FROM audit_events "
                    "WHERE action = 'CHAMPION_PLAN_NOT_EXECUTABLE'"
                )
            ).scalar_one() == 0
            transaction.rollback()
    finally:
        engine.dispose()
