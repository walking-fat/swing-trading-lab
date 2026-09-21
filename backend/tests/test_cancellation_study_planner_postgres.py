"""Exercise real production publication through prospective study enrollment."""

import os
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from test_champion_workflow import FakeSource, _candidate_response, _sensor_response, _sessions

from swing_trading_assistant.persistence import PostgresChampionRepository
from swing_trading_assistant.planning import PortfolioSnapshot
from swing_trading_assistant.strategy.cancellation_study_runtime import CancellationStudyPlanner
from swing_trading_assistant.strategy.release import BASELINE_RELEASE
from swing_trading_assistant.workflows.champion_daily import ChampionDailyWorkflow

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires isolated migrated PostgreSQL",
)


def test_real_publication_enrolls_once_with_verified_lineage_and_fixed_reference():
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection, connection.begin() as transaction:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            planner = CancellationStudyPlanner(factory)
            sessions = _sessions(267)
            history = sessions[:252]
            enabled = history[-1].open_at - timedelta(minutes=1)
            published = history[-1].close_at + timedelta(minutes=20)
            planner.calendar_received(sessions=sessions, now=enabled, release=BASELINE_RELEASE)
            manifest = planner.repository.active_manifest()
            assert manifest is not None
            assert manifest.expected_sessions == tuple(s.session_date for s in sessions[251:266])
            # A restart cannot silently slide the frozen 15-session study window.
            planner.calendar_received(sessions=sessions, now=published, release=BASELINE_RELEASE)
            assert planner.repository.active_manifest() == manifest
            repository = PostgresChampionRepository(factory)
            source = FakeSource(
                {symbol: _sensor_response(symbol, history) for symbol in ("SPY", "QQQ", "XLK")}
            )
            source.responses["XYZ"] = _candidate_response("XYZ", history)
            summary = ChampionDailyWorkflow(source, repository).run(
                symbols=("XYZ",),
                universe_version="test-study",
                universe_buckets={"XYZ": "core_technology"},
                history_sessions=history,
                activation_sessions=(sessions[252], sessions[253]),
                portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
                now=published,
            )
            assert summary.published_plan_hash is not None
            assert (
                planner.enroll_published_session(
                    signal_session=history[-1].session_date, now=published, release=BASELINE_RELEASE
                )
                == 1
            )
            restarted = CancellationStudyPlanner(factory)
            assert (
                restarted.enroll_published_session(
                    signal_session=history[-1].session_date,
                    now=published + timedelta(minutes=1),
                    release=BASELINE_RELEASE,
                )
                == 0
            )
            rows = (
                connection.execute(
                    text(
                        "SELECT cohort,plan FROM cancellation_study_plans "
                        "WHERE study_id=:study ORDER BY cohort"
                    ),
                    {"study": manifest.id},
                )
                .mappings()
                .all()
            )
            assert len(rows) == 2
            assert rows[0]["plan"]["paper_plan"] == rows[1]["plan"]["paper_plan"]
            assert Decimal(rows[0]["plan"]["paper_plan"]["portfolio_equity"]) == Decimal("100000")
            assert rows[0]["plan"]["paper_plan"]["decision_hash"] != summary.published_plan_hash
            assert connection.execute(text("SELECT count(*) FROM order_intents")).scalar_one() == 0
            transaction.rollback()
    finally:
        engine.dispose()
