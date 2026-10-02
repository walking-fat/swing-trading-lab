"""Real Champion publication against the stored instrument type and holdings."""

import json
import os
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from test_champion_workflow import (
    FakeSource,
    _candidate_response,
    _sensor_response,
    _sessions,
    _sessions_ending,
)

from swing_trading_assistant.paper_worker_runtime import PostgresPendingPlanInputSource
from swing_trading_assistant.persistence import (
    PostgresChampionRepository,
    PostgresPaperExecutionRepository,
)
from swing_trading_assistant.persistence.champion import _id
from swing_trading_assistant.planning import PortfolioSnapshot
from swing_trading_assistant.strategy.release import BASELINE_RELEASE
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


def _count(connection, action):
    return connection.execute(
        text("SELECT count(*) FROM audit_events WHERE action = :action"), {"action": action}
    ).scalar_one()


def test_ps_081_recompute_after_holdings_changed_reuses_the_frozen_decision():
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection, connection.begin() as transaction:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            repository = PostgresChampionRepository(factory)
            sessions = _sessions(267)
            first = _run(repository, sessions, holdings_policy=repository)
            assert first.published_plan_symbols == ("XYZ",)
            # A partial-crash recompute after the plan was claimed (XYZ now held).
            again = _run(
                repository, sessions, held_symbols=frozenset({"XYZ"}),
                holdings_policy=repository,
            )
            assert again.published_plan_hashes == first.published_plan_hashes
            assert again.quarantined == 0
            assert _count(connection, "EVALUATION_INPUT_CONFLICT_QUARANTINED") == 0
            assert _count(connection, "CHAMPION_HOLDINGS_POLICY_FROZEN") == 1
            transaction.rollback()
    finally:
        engine.dispose()


def test_ps_081_frozen_block_withholds_the_plan_with_a_recorded_reason():
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection, connection.begin() as transaction:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            repository = PostgresChampionRepository(factory)
            sessions = _sessions(267)
            session = sessions[251].session_date
            key = (
                f"champion-holdings-policy:{BASELINE_RELEASE.strategy_id}:"
                f"{BASELINE_RELEASE.version}:{session.isoformat()}"
            )
            connection.execute(
                text(
                    "INSERT INTO audit_events (id, actor, action, entity_type, entity_id, "
                    "event_data, occurred_at, idempotency_key) VALUES (:id, 'test', "
                    "'CHAMPION_HOLDINGS_POLICY_FROZEN', 'champion_signal_session', :id, "
                    "CAST(:data AS jsonb), :at, :key)"
                ),
                {
                    "id": _id(key),
                    "key": key,
                    "at": sessions[251].close_at,
                    "data": json.dumps({
                        "held_symbols": [],
                        "assessed_symbols": ["XYZ"],
                        "blocked": {"XYZ": ["PORTFOLIO_BUCKET_CONCENTRATION_LIMIT"]},
                    }),
                },
            )
            summary = _run(repository, sessions, holdings_policy=repository)
            assert summary.published_plan_symbols == ()
            evaluation = connection.execute(
                text(
                    "SELECT evaluation.status, evaluation.decision_snapshot "
                    "FROM strategy_evaluations evaluation "
                    "JOIN instruments instrument ON instrument.id = evaluation.instrument_id "
                    "WHERE instrument.symbol = 'XYZ'"
                )
            ).one()
            assert evaluation.status == "CAPACITY_SKIPPED"
            assert evaluation.decision_snapshot["portfolio_selection"]["reason_codes"] == [
                "PORTFOLIO_HOLDINGS_POLICY_BLOCKED", "PORTFOLIO_BUCKET_CONCENTRATION_LIMIT",
            ]
            skipped = connection.execute(
                text(
                    "SELECT event_data FROM audit_events "
                    "WHERE action = 'PAPER_TRADE_PLAN_NOT_PUBLISHED' "
                    "AND event_data->>'symbol' = 'XYZ'"
                )
            ).scalar_one()
            assert skipped["selection_reason_codes"] == [
                "PORTFOLIO_HOLDINGS_POLICY_BLOCKED", "PORTFOLIO_BUCKET_CONCENTRATION_LIMIT",
            ]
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


def test_ps_084_excluded_symbol_is_rejected_at_admission_from_the_effective_session():
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection, connection.begin() as transaction:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            repository = PostgresChampionRepository(factory)
            sessions = _sessions_ending(date(2026, 10, 5))
            summary = _run(repository, sessions, symbol="IEF")

            assert summary.published_plan_symbols == ()
            assert summary.excluded_candidate_symbols == ("IEF",)
            row = connection.execute(
                text(
                    "SELECT evaluation.status, evaluation.rejection_reasons, "
                    "evaluation.decision_snapshot "
                    "FROM strategy_evaluations evaluation "
                    "JOIN instruments instrument ON instrument.id = evaluation.instrument_id "
                    "WHERE instrument.symbol = 'IEF'"
                )
            ).mappings().one()
            assert row["status"] == "REJECTED"
            assert row["rejection_reasons"] == ["BENCHMARK_OR_SENSOR_SYMBOL_EXCLUDED"]
            assert "BENCHMARK_OR_SENSOR_SYMBOL_EXCLUDED" in json.dumps(row["decision_snapshot"])
            assert connection.execute(text("SELECT count(*) FROM trade_plans")).scalar_one() == 0
            transaction.rollback()
    finally:
        engine.dispose()


def test_ps_084_worker_retires_a_published_excluded_plan_with_an_audit_row():
    """The 2026-10-01 QQQ case: a plan published before the exclusion is retired."""
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection, connection.begin() as transaction:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            sessions = _sessions(267)
            # Before the effective session the symbol is still published.
            summary = _run(PostgresChampionRepository(factory), sessions, symbol="IEF")
            assert summary.published_plan_symbols == ("IEF",)
            decision_hash = summary.published_plan_hash

            class NeverAsked:
                def inputs_for_candidate(self, *, plan, now):
                    raise AssertionError("An excluded plan is never verified.")

            source = PostgresPendingPlanInputSource(
                repository=PostgresPaperExecutionRepository(factory),
                context=NeverAsked(),
            )
            now = sessions[252].open_at + timedelta(hours=1)
            assert source.inputs_for_cycle(now=now) is None
            assert source.inputs_for_cycle(now=now + timedelta(minutes=1)) is None

            state = connection.execute(
                text("SELECT state FROM trade_plans WHERE decision_hash = :hash"),
                {"hash": decision_hash},
            ).scalar_one()
            assert state == "CANCELED"
            audit = connection.execute(
                text(
                    "SELECT event_data FROM audit_events "
                    "WHERE action = 'PAPER_TRADE_PLAN_CANCELED_BEFORE_SUBMISSION'"
                )
            ).scalars().all()
            assert len(audit) == 1  # The second cycle appends nothing.
            assert audit[0]["decision_hash"] == decision_hash
            assert audit[0]["reason_codes"] == ["BENCHMARK_OR_SENSOR_SYMBOL_EXCLUDED"]
            assert audit[0]["activation_evidence"]["source"] == "CHAMPION_CANDIDATE_EXCLUSION"
            assert audit[0]["activation_evidence"]["symbol"] == "IEF"
            assert connection.execute(
                text("SELECT count(*) FROM order_intents")
            ).scalar_one() == 0
            transaction.rollback()
    finally:
        engine.dispose()
