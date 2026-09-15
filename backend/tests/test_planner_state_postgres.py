"""Planner failure survives process recreation without rewriting audit evidence."""

import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.persistence.champion import PostgresChampionRepository
from swing_trading_assistant.plan_only_state import PlanOnlyRuntimeState
from swing_trading_assistant.strategy.release import BASELINE_RELEASE

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires migrated isolated PostgreSQL integration database",
)


def test_planner_state_is_durable_release_scoped_and_rejects_backward_writes() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as connection:
        transaction = connection.begin()
        factory = sessionmaker(bind=connection, class_=Session,
                               join_transaction_mode="create_savepoint")
        release = replace(BASELINE_RELEASE, version="planner-durability-test")
        repository = PostgresChampionRepository(factory, release=release)
        now = datetime(2053, 1, 7, 22, tzinfo=UTC)
        try:
            assert repository.get_plan_only_runtime_state() is None
            failed = PlanOnlyRuntimeState("FAILURE", now, now + timedelta(minutes=15))
            repository.persist_plan_only_runtime_state(state=failed)
            repository.persist_plan_only_runtime_state(state=failed)
            restarted = PostgresChampionRepository(factory, release=release)
            assert restarted.get_plan_only_runtime_state() == failed
            other = PostgresChampionRepository(factory, release=replace(release, version="other"))
            assert other.get_plan_only_runtime_state() is None
            with pytest.raises(ValueError, match="backward"):
                restarted.persist_plan_only_runtime_state(state=replace(
                    failed, updated_at=now - timedelta(seconds=1),
                ))
            assert restarted.get_plan_only_runtime_state() == failed
            complete = PlanOnlyRuntimeState(
                "SUCCESS", now + timedelta(minutes=15), now + timedelta(hours=4),
                signal_session=now.date(), nomination_coverage_complete=False,
            )
            restarted.persist_plan_only_runtime_state(state=complete)
            assert repository.get_plan_only_runtime_state() == complete
        finally:
            transaction.rollback()
    engine.dispose()
