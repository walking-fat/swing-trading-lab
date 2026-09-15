"""Learning summaries separate persisted work from inferred runtime activity."""

import json
import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from swing_trading_assistant.learning_activity import collect_learning_activity


def test_naive_cutoff_rejected_before_query():
    with pytest.raises(ValueError, match="timezone-aware"):
        collect_learning_activity(None, as_of=datetime(2026, 9, 14),  # type: ignore[arg-type]
                                  strategy_id="test", strategy_version="v1")


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
                    reason="requires isolated PostgreSQL integration database")
def test_saved_counts_are_versioned_asof_and_not_duplicate_experiments():
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as connection:
        transaction = connection.begin()
        for table in ("advisor_reports", "strategy_hypotheses", "strategy_trials",
                      "paper_shadow_challenger_programs", "paper_shadow_challenger_assessments"):
            # Temporary copies retain real column types, not application fixtures.
            connection.execute(text(f"CREATE TEMP TABLE {table} ON COMMIT DROP AS "
                                    f"SELECT * FROM public.{table} WITH NO DATA"))
        report, hypothesis = uuid4(), uuid4()
        connection.execute(text("""
            INSERT INTO advisor_reports
            (id,strategy_id,strategy_version,signal_session,as_of,created_at,model,reasoning_effort)
            VALUES (:id,'test','v1','2026-09-11','2026-09-11 21:00Z',
                    '2026-09-11 21:01Z','daily','medium')
        """), {"id": report})
        connection.execute(text("""
            INSERT INTO strategy_hypotheses
            (id,source_report_id,base_strategy_id,base_strategy_version,created_at,model,
             reasoning_effort)
            VALUES (:id,:report,'test','v1','2026-09-14 05:00Z','hypothesis','low')
        """), {"id": hypothesis, "report": report})
        trials = []
        for hour, status in ((6, "INCOMPLETE"), (7, "REJECTED"), (9, "QUALIFIED")):
            trial_id = uuid4()
            trials.append(trial_id)
            connection.execute(text("""
                INSERT INTO strategy_trials
                (id,hypothesis_id,created_at,data_cutoff,status,reason_codes)
                VALUES (:id,:h,:created,'2026-09-11',:status,'[]')
            """), {"id": trial_id, "h": hypothesis,
                    "created": datetime(2026, 9, 14, hour, tzinfo=UTC), "status": status})
        program = uuid4()
        connection.execute(text("""
            INSERT INTO paper_shadow_challenger_programs
            (id,hypothesis_id,source_trial_id,strategy_id,base_strategy_version,created_at,frozen_at)
            VALUES (:id,:h,:t,'test','v1','2026-09-14 06:30Z','2026-09-14 06:30Z')
        """), {"id": program, "h": hypothesis, "t": trials[0]})
        # Repeated terminal assessments are one completed program, not two experiments.
        for minute in (10, 20):
            connection.execute(text("""
                INSERT INTO paper_shadow_challenger_assessments
                (id,program_id,created_at,evidence_cutoff,complete,status)
                VALUES (:id,:p,:at,:at,true,'REJECTED')
            """), {"id": uuid4(), "p": program,
                    "at": datetime(2026, 9, 14, 7, minute, tzinfo=UTC)})
        with Session(bind=connection) as session:
            kwargs = dict(as_of=datetime(2026, 9, 14, 8, tzinfo=UTC),
                          strategy_id="test", strategy_version="v1")
            facts = collect_learning_activity(session, **kwargs)
            assert facts["week_start"] == "2026-09-14T04:00:00+00:00"
            assert facts["weekly_counts"] == {
                "new_saved_hypotheses": 1, "unique_hypotheses_replayed": 1,
                "persisted_replay_attempts": 2, "terminal_replay_attempts": 1,
                "new_prospective_programs": 1, "first_completed_prospective_programs": 1,
            }
            assert len(facts["recent_replay_dispositions"]) == 2
            assert facts["eligibility"]["status"] == "UNKNOWN"
            assert facts["paid_call_count"] is None
            assert facts["cancellation_floor_experiment"]["capture_active"] is False
            json.dumps(facts)
            other = collect_learning_activity(session, **{**kwargs, "strategy_version": "v2"})
            assert other["last_saved_hypothesis"] is None
            assert other["last_saved_daily_report"] is None
            assert all(value == 0 for value in other["weekly_counts"].values())
            before = collect_learning_activity(session, **{
                **kwargs, "as_of": datetime(2026, 9, 14, 4, tzinfo=UTC)})
            assert before["last_saved_hypothesis"] is None
            pre_verdict = collect_learning_activity(session, **{
                **kwargs, "as_of": datetime(2026, 9, 14, 7, tzinfo=UTC)})
            assert pre_verdict["weekly_counts"]["first_completed_prospective_programs"] == 0
            # A record with evidence from the future cannot supply any dependent facts.
            connection.execute(text("UPDATE advisor_reports SET as_of='2026-09-15 00:00Z'"))
            future = collect_learning_activity(session, **kwargs)
            assert future["last_saved_daily_report"] is None
            assert all(value == 0 for value in future["weekly_counts"].values())
        transaction.rollback()
    engine.dispose()
