"""Real default planner wiring must persist the activated release, not baseline."""

from __future__ import annotations

import os
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from test_champion_workflow import _candidate_response, _sensor_response
from test_entry_claim_postgres import assert_real_research_plan_claim
from test_paper_research_activation import NOW, REQUEST, _seed_checkpoint
from test_plan_only_runtime import _settings

from swing_trading_assistant import paper_worker_runtime, plan_only_runtime
from swing_trading_assistant.plan_only_runtime import DefaultWorkerRuntimeFactory, _calendar_windows
from swing_trading_assistant.strategy.promotion import (
    RESEARCH_VERSION,
    PostgresPaperStrategyGovernor,
)
from swing_trading_assistant.strategy.release import BASELINE_RELEASE


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL")
def test_default_factory_processes_activated_research_after_same_session_baseline(
    monkeypatch,
) -> None:
    class Calendar:
        def calendar(self, *_):
            return [
                {
                    "date": (NOW.date() + timedelta(days=index)).isoformat(),
                    "open": "09:30",
                    "close": "16:00",
                }
                for index in range(-252, 2)
            ]

        def close(self):
            pass

    history, activation = _calendar_windows(Calendar(), NOW)

    class Market:
        def daily_bars_response(self, symbol, *_):
            return (
                _candidate_response(symbol, history)
                if symbol == "WIRINGTEST"
                else _sensor_response(symbol, history)
            )

        def close(self):
            pass

    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection, connection.begin() as outer:
            database_factory = sessionmaker(
                bind=connection,
                join_transaction_mode="create_savepoint",
            )
            monkeypatch.setattr(
                plan_only_runtime, "build_session_factory", lambda _: database_factory
            )
            runtime_factory = DefaultWorkerRuntimeFactory(
                env={
                    "CORE_UNIVERSE_SYMBOLS": "WIRINGTEST",
                    "CHAMPION_PAPER_EQUITY": "100000",
                    "CHAMPION_PAPER_SETTLED_CASH": "100000",
                },
                massive_builder=lambda *_: Market(),
                alpaca_builder=lambda *_, **__: Calendar(),
                # Shadow scheduling is separate; authority, repository and
                # workflow builders remain the actual production defaults.
                shadow_coordinator_builder=lambda _: None,
            )
            baseline = runtime_factory.create_plan_only(_settings()).run_cycle(now=NOW)
            assert baseline.evaluated == 1
            assert baseline.published == 1
            def stored_activation_calendar():
                return connection.execute(text(
                    "SELECT session_date, open_at, close_at, source, calendar_version "
                    "FROM market_sessions WHERE session_date IN (:first,:second) "
                    "ORDER BY session_date"
                ), {"first": activation[0].session_date,
                    "second": activation[1].session_date}).all()

            expected_calendar = [
                (day.session_date, day.open_at, day.close_at, day.source, day.calendar_version)
                for day in activation
            ]
            assert stored_activation_calendar() == expected_calendar
            with database_factory.begin() as session:
                _seed_checkpoint(session, NOW)
            activated = PostgresPaperStrategyGovernor(database_factory).activate_owner_research(
                now=NOW + timedelta(seconds=1),
                execute=True,
                **REQUEST,
            )
            assert activated.action == "EXPERIMENTAL"
            # Same process and session, well inside the previous four-hour
            # cadence window. Both process memory and durable lookups must be
            # keyed to the newly resolved release.
            research = runtime_factory.create_plan_only(_settings()).run_cycle(
                now=NOW + timedelta(seconds=2),
            )
            assert research.evaluated == 1
            assert research.published == 1
            assert not research.already_processed
            rows = connection.execute(
                text(
                    "SELECT strategy.version,evaluation.status,signal.strategy_version_id,"
                    "strategy.id,plan.state FROM strategy_evaluations evaluation "
                    "JOIN strategy_versions strategy ON strategy.id=evaluation.strategy_version_id "
                    "JOIN instruments instrument ON instrument.id=evaluation.instrument_id "
                    "JOIN signals signal ON signal.instrument_id=instrument.id "
                    "AND signal.strategy_version_id=strategy.id "
                    "JOIN trade_plans plan ON plan.signal_id=signal.id "
                    "WHERE instrument.symbol='WIRINGTEST' ORDER BY strategy.version"
                )
            ).all()
            assert len(rows) == 2
            by_version = {row.version: row for row in rows}
            assert by_version[BASELINE_RELEASE.version].state == "CANCELED"
            assert by_version[RESEARCH_VERSION].state == "PUBLISHED_NO_SUBMISSION"
            assert by_version[RESEARCH_VERSION].status == "ACCEPTED"
            assert (
                by_version[RESEARCH_VERSION].strategy_version_id == by_version[RESEARCH_VERSION].id
            )
            assert (
                runtime_factory.create_plan_only(_settings())
                .run_cycle(
                    now=NOW + timedelta(seconds=3),
                )
                .already_processed
            )
            # Consume exact worker SQL through its real verifier. The outer
            # rollback transaction owns this test snapshot; a nested reader
            # must not reset its isolation level or require committed fixtures.
            decision_hash = connection.execute(text(
                "SELECT plan.decision_hash FROM trade_plans plan "
                "JOIN signals signal ON signal.id=plan.signal_id "
                "WHERE signal.strategy_version_id=:version"
            ), {"version": by_version[RESEARCH_VERSION].id}).scalar_one()
            plan_row = connection.execute(
                text(paper_worker_runtime.CANDIDATE_PLAN_CONTEXT_SQL),
                {"decision_hash": decision_hash},
            ).mappings().one()
            assert plan_row["evaluation_snapshot"]["portfolio_selection"]["selection_rank"] == 1
            worker_context = paper_worker_runtime._candidate_context_from_rows(
                decision_hash=decision_hash, symbol="WIRINGTEST",
                evaluated_at=NOW + timedelta(seconds=3), plan=plan_row,
                instruments=tuple(connection.execute(text(
                    paper_worker_runtime.CANDIDATE_ACTIVE_INSTRUMENTS_SQL,
                )).mappings()),
                bars=tuple(connection.execute(text(
                    paper_worker_runtime.CANDIDATE_BAR_LINEAGE_SQL,
                ), {"instrument_id": plan_row["instrument_id"],
                    "signal_session": plan_row["signal_session"]}).mappings()),
                lifecycle=connection.execute(text(
                    paper_worker_runtime.CANDIDATE_LIFECYCLE_SQL,
                ), {"decision_hash": decision_hash}).mappings().one(),
                breakers=tuple(connection.execute(text(
                    paper_worker_runtime.CANDIDATE_BREAKER_CHAIN_SQL,
                )).mappings()),
            )
            assert worker_context is not None
            assert worker_context.data_lineage_complete
            assert worker_context.data_lineage_fresh
            assert worker_context.research_policy_complete and worker_context.research_eligible
            assert worker_context.exposure_snapshot_complete and worker_context.exposure_eligible
            assert worker_context.aggregate_breaker_state_complete
            # A cold process must consult the research-scoped persisted marker.
            # Model the pre-fix cloud state: complete strategy evaluations and
            # historical bars, but missing both returned activation sessions.
            # These two isolated fixture rows are restored by the real runner;
            # the enclosing test transaction is rolled back at the end.
            connection.execute(text(
                "DELETE FROM market_sessions WHERE session_date IN (:first,:second)"
            ), {"first": activation[0].session_date, "second": activation[1].session_date})
            assert stored_activation_calendar() == []
            cold_factory = DefaultWorkerRuntimeFactory(
                env=runtime_factory._env,
                massive_builder=lambda *_: Market(),
                alpaca_builder=lambda *_, **__: Calendar(),
                shadow_coordinator_builder=lambda _: None,
            )
            assert (
                cold_factory.create_plan_only(_settings())
                .run_cycle(
                    now=NOW + timedelta(seconds=4),
                )
                .already_processed
            )
            assert stored_activation_calendar() == expected_calendar
            assert_real_research_plan_claim(
                database_factory, connection, decision_hash,
                NOW + timedelta(minutes=1),
            )
            outer.rollback()
    finally:
        engine.dispose()
