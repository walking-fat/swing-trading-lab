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


def test_w19_cut_times_survive_probes_and_are_idempotent_per_session() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as connection:
        transaction = connection.begin()
        factory = sessionmaker(bind=connection, class_=Session,
                               join_transaction_mode="create_savepoint")
        release = replace(BASELINE_RELEASE, version="planner-cut-times-test")
        repository = PostgresChampionRepository(factory, release=release)
        start = datetime(2053, 1, 7, 21, 20, tzinfo=UTC)
        session_date = start.date()
        try:
            assert repository.get_plan_only_cut_times() is None
            repository.persist_plan_only_runtime_state(state=PlanOnlyRuntimeState(
                "FAILURE", start, start + timedelta(minutes=15)))
            repository.record_plan_only_cut_started(signal_session=session_date,
                                                    started_at=start)
            # A later cycle of the same cut keeps the first start.
            repository.record_plan_only_cut_started(
                signal_session=session_date, started_at=start + timedelta(minutes=5))
            assert repository.get_plan_only_cut_times() == (session_date, start, None)
            finished = start + timedelta(minutes=31)
            repository.record_plan_only_cut_finished(signal_session=session_date,
                                                     finished_at=finished)
            repository.record_plan_only_cut_finished(
                signal_session=session_date, finished_at=finished + timedelta(hours=4))
            # Probes rewrite the task state; the cut times stay.
            for hours in (4, 8):
                probe = start + timedelta(hours=hours)
                repository.persist_plan_only_runtime_state(state=PlanOnlyRuntimeState(
                    "FAILURE", probe, probe + timedelta(minutes=15)))
                repository.persist_plan_only_runtime_state(state=PlanOnlyRuntimeState(
                    "SUCCESS", probe, probe + timedelta(hours=4), signal_session=session_date))
            assert repository.get_plan_only_cut_times() == (session_date, start, finished)
            assert repository.get_plan_only_runtime_state().updated_at == start + timedelta(
                hours=8)
            # The next session's cut replaces them.
            following = start + timedelta(days=1)
            repository.record_plan_only_cut_started(
                signal_session=following.date(), started_at=following)
            assert repository.get_plan_only_cut_times() == (following.date(), following, None)
        finally:
            transaction.rollback()
    engine.dispose()
