"""Real paired planner transactions must survive computation, write and retry failures."""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from test_champion_workflow import (
    FakeSource,
    _candidate_response,
    _sensor_response,
    _sessions,
)
from test_shadow_postgres_integration import _seed_plan
from test_shadow_qualification import _execution_fixture

from swing_trading_assistant.planning import PortfolioSnapshot
from swing_trading_assistant.strategy import shadow_repository as repository_module
from swing_trading_assistant.strategy.release import BASELINE_RELEASE
from swing_trading_assistant.strategy.shadow_challenger import ShadowCohort
from swing_trading_assistant.strategy.shadow_repository import PostgresShadowChallengerRepository
from swing_trading_assistant.strategy.shadow_runtime import (
    ShadowClosePlanInputs,
    ShadowClosePlanner,
    ShadowSourceEvaluation,
)
from swing_trading_assistant.workflows.champion_daily import ChampionDailyWorkflow

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)


@pytest.mark.parametrize("failure_stage", ("compute", "persist", "none"))
def test_paired_planning_is_atomic_and_retries_with_original_sources(monkeypatch, failure_stage):
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as connection, connection.begin() as transaction:
        plan, _ = _execution_fixture()
        evaluation = _seed_plan(connection, plan)
        repository = PostgresShadowChallengerRepository(
            sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
        )
        # Select this isolated generation; computation, ledger reads, every
        # persistence statement, transaction rollback and retry read remain real.
        monkeypatch.setattr(repository, "active_program", lambda: plan.program)
        days = tuple(
            replace(
                session,
                session_date=session.session_date + timedelta(days=365),
                open_at=session.open_at + timedelta(days=365),
                close_at=session.close_at + timedelta(days=365),
            )
            for session in _sessions()
        )
        history = days[:252]
        source = FakeSource({
            symbol: _sensor_response(symbol, history) for symbol in ("SPY", "QQQ", "XLK")
        })
        source.responses["XYZ"] = _candidate_response("XYZ", history)
        inputs = ShadowClosePlanInputs(
            source=source,
            base_release=replace(
                BASELINE_RELEASE, strategy_id=plan.program.strategy_id,
                version=plan.program.base_strategy_version,
            ),
            symbols=("XYZ",), universe_version="test",
            universe_buckets={"XYZ": "core_technology"},
            universe_release_hash=plan.universe_release_hash,
            source_evaluations={"XYZ": ShadowSourceEvaluation(
                evaluation_id=evaluation.id, instrument_id=evaluation.instrument_id,
                decision_hash=evaluation.decision_hash,
            )},
            history_sessions=history, activation_sessions=(days[252], days[253]),
            portfolio=PortfolioSnapshot(plan.program.initial_equity, plan.program.initial_cash),
            now=history[-1].close_at + timedelta(minutes=20),
        )

        def counts():
            return tuple(connection.execute(text(
                f"SELECT count(*) FROM paper_shadow_challenger_{table} WHERE program_id=:id"
            ), {"id": plan.program.id}).scalar_one() for table in (
                "evaluations", "plans", "session_runs"
            ))

        if failure_stage == "compute":
            original = ChampionDailyWorkflow.run
            calls = 0

            def fail_second(self, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise RuntimeError("injected second cohort computation failure")
                return original(self, **kwargs)

            monkeypatch.setattr(ChampionDailyWorkflow, "run", fail_second)
        elif failure_stage == "persist":
            original_append = repository_module._append_planning_run_row
            failed = False

            def fail_second_write(session, run, *, created_at):
                nonlocal failed
                if run.cohort is ShadowCohort.CHALLENGER and not failed:
                    failed = True
                    # The first run really exists inside this transaction; the
                    # exception must remove it as well as both groups' records.
                    assert counts()[2] == 1
                    raise RuntimeError("injected second cohort database failure")
                return original_append(session, run, created_at=created_at)

            monkeypatch.setattr(repository_module, "_append_planning_run_row", fail_second_write)
        if failure_stage != "none":
            with pytest.raises(RuntimeError, match="injected second cohort"):
                ShadowClosePlanner(repository).run(inputs)
            assert counts() == (0, 0, 0)

        completed = ShadowClosePlanner(repository).run(
            replace(inputs, now=inputs.now + timedelta(minutes=1))
        )
        assert completed.status == "COMPLETE"
        assert completed.base_plans == completed.challenger_plans == 1
        assert counts() == (2, 2, 2)
        # New planner instance, different time: no recalculation, changed ledger,
        # duplicate records or conflict after a successful transaction.
        assert ShadowClosePlanner(repository).run(
            replace(inputs, now=inputs.now + timedelta(minutes=2))
        ) == completed
        assert counts() == (2, 2, 2)
        with pytest.raises(RuntimeError, match="different.*source"):
            ShadowClosePlanner(repository).run(replace(
                inputs, now=inputs.now + timedelta(minutes=3),
                source_evaluations={"XYZ": replace(
                    inputs.source_evaluations["XYZ"], decision_hash="f" * 64
                )},
            ))
        assert counts() == (2, 2, 2)
        transaction.rollback()
    engine.dispose()


def test_ps_072_program_frozen_after_signal_close_plans_nothing_for_that_session(monkeypatch):
    """Production 2026-10-02: the first program froze after the 2026-10-01 close
    (holdout from 2026-10-02) while the planner cut was still 2026-10-01. The real
    planner path raised ValueError in ShadowPlan; the session must be IDLE instead."""
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as connection, connection.begin() as transaction:
        plan, _ = _execution_fixture()
        evaluation = _seed_plan(connection, plan)
        repository = PostgresShadowChallengerRepository(
            sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
        )
        days = tuple(
            replace(
                session,
                session_date=session.session_date + timedelta(days=365),
                open_at=session.open_at + timedelta(days=365),
                close_at=session.close_at + timedelta(days=365),
            )
            for session in _sessions()
        )
        history = days[:252]
        program = replace(
            plan.program,
            holdout_started_on=days[252].session_date,
            holdout_planning_ends_on=days[252].session_date + timedelta(days=20),
            frozen_at=history[-1].close_at + timedelta(hours=4, minutes=17),
        )
        monkeypatch.setattr(repository, "active_program", lambda: program)
        source = FakeSource({
            symbol: _sensor_response(symbol, history) for symbol in ("SPY", "QQQ", "XLK")
        })
        source.responses["XYZ"] = _candidate_response("XYZ", history)
        inputs = ShadowClosePlanInputs(
            source=source,
            base_release=replace(
                BASELINE_RELEASE, strategy_id=program.strategy_id,
                version=program.base_strategy_version,
            ),
            symbols=("XYZ",), universe_version="test",
            universe_buckets={"XYZ": "core_technology"},
            universe_release_hash=plan.universe_release_hash,
            source_evaluations={"XYZ": ShadowSourceEvaluation(
                evaluation_id=evaluation.id, instrument_id=evaluation.instrument_id,
                decision_hash=evaluation.decision_hash,
            )},
            history_sessions=history, activation_sessions=(days[252], days[253]),
            portfolio=PortfolioSnapshot(program.initial_equity, program.initial_cash),
            now=history[-1].close_at + timedelta(hours=4, minutes=19),
        )

        result = ShadowClosePlanner(repository).run(inputs)

        assert result.status == "IDLE"
        assert tuple(connection.execute(text(
            f"SELECT count(*) FROM paper_shadow_challenger_{table} WHERE program_id=:id"
        ), {"id": program.id}).scalar_one() for table in (
            "evaluations", "plans", "session_runs"
        )) == (0, 0, 0)
        transaction.rollback()
    engine.dispose()
