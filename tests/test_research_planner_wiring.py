"""Real default planner wiring must persist the activated release, not baseline."""

from __future__ import annotations

import os
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from test_champion_workflow import _candidate_response, _sensor_response
from test_paper_research_activation import NOW, REQUEST, _seed_checkpoint
from test_plan_only_runtime import _settings

from swing_trading_assistant import plan_only_runtime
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

    history, _ = _calendar_windows(Calendar(), NOW)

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
            # A cold process must consult the research-scoped persisted marker.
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
            outer.rollback()
    finally:
        engine.dispose()
