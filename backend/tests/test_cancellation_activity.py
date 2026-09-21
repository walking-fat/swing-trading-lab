"""Research activity is not a claim of fills, coverage or execution authority."""

import json
import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from swing_trading_assistant.learning_activity import (
    cancellation_study_lines,
    collect_cancellation_activity,
)


def test_missing_or_legacy_study_summary_never_implies_active_capture():
    assert "no dated" in cancellation_study_lines(None)[0]
    assert "no dated" in cancellation_study_lines({"status": "NOT_IMPLEMENTED"})[0]
    assert "no registration" in cancellation_study_lines({
        "schema_version": "cancellation-activity-v1", "status": "NOT_REGISTERED",
    })[0]


def test_activity_displays_only_valid_counts_and_no_execution_endorsement():
    lines = cancellation_study_lines({
        "schema_version": "cancellation-activity-v1", "status": "CAPTURE_ENABLED",
        "counts": {"enrolled_pairs": 3, "observed_pairs": 2, "capacity_skipped_plans": 2,
                   "baseline_canceled": 1, "extra_eligible_alternatives": True,
                   "alternative_waiting": -1, "hypothetical_filled_plans": "2",
                   "unresolved_plans": 4, "plans_with_gaps": 2},
    })
    joined = " ".join(lines)
    assert "enrolled=3; observed=2; capacity-skipped plans=2" in joined
    assert "alternatives=UNKNOWN" in joined and "WAIT plans=UNKNOWN" in joined
    assert "fill proxies=UNKNOWN" in joined and "unresolved outcomes=4" in joined
    assert "not promotion evidence" in joined
    assert "do not prove continuous coverage" in joined
    assert "not broker executions" in joined


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
                    reason="requires isolated PostgreSQL")
def test_study_counts_respect_recording_time_version_pairing_and_gaps():
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    try:
        with engine.connect() as connection, connection.begin() as transaction:
            for suffix in ("manifests", "plans", "raw_cycles", "events", "gaps",
                           "runtime_failures"):
                table = "cancellation_study_" + suffix
                connection.execute(text(f"CREATE TEMP TABLE {table} ON COMMIT DROP AS "
                                        f"SELECT * FROM public.{table} WITH NO DATA"))
            study, original_a, original_b = uuid4(), uuid4(), uuid4()
            ids = [uuid4() for _ in range(4)]
            connection.execute(text("""
                INSERT INTO cancellation_study_manifests(id,manifest,enabled_at,recorded_at)
                VALUES (:id,CAST(:manifest AS jsonb),'2026-09-21 13:00Z','2026-09-21 13:01Z')
            """), {"id": study, "manifest": json.dumps({
                "strategy_id": "test", "strategy_version": "v1",
                "frozen_at": "2026-09-21T13:00:00Z", "expected_sessions": ["2026-09-21"],
            })})
            for index, plan_id in enumerate(ids):
                connection.execute(text("""
                    INSERT INTO cancellation_study_plans
                    (id,study_id,production_plan_id,cohort,signal_session,enrolled_at,recorded_at)
                    VALUES (:id,:study,:original,:cohort,'2026-09-21',
                            '2026-09-21 13:05Z','2026-09-21 13:06Z')
                """), {"id": plan_id, "study": study,
                        "original": original_a if index < 2 else original_b,
                        "cohort": "BASE" if index % 2 == 0 else "CHALLENGER"})
            for index, plan_id in enumerate(ids[:2]):
                connection.execute(text("""
                    INSERT INTO cancellation_study_raw_cycles(plan_id,cutoff_at,facts,recorded_at)
                    VALUES (:id,'2026-09-21 14:10Z',
                            '{"received_at":"2026-09-21T14:10:00Z"}','2026-09-21 14:11Z')
                """), {"id": plan_id})
                connection.execute(text("""
                    INSERT INTO cancellation_study_events
                    (plan_id,sequence,lifecycle,created_at,recorded_at)
                    VALUES (:id,1,CAST(:life AS jsonb),'2026-09-21 14:10Z','2026-09-21 14:11Z')
                """), {"id": plan_id, "life": json.dumps({
                    "state": "CANCELED" if index == 0 else "ENTRY_PENDING",
                    "entry_decided_at": None if index == 0 else "2026-09-21T14:10:00Z",
                })})
            with Session(bind=connection) as session:
                kwargs = dict(as_of=datetime(2026, 9, 21, 15, tzinfo=UTC),
                              strategy_id="test", strategy_version="v1")
                report = collect_cancellation_activity(session, **kwargs)
                counts = report["counts"]
                assert report["capture_active"] is None
                assert counts["enrolled_pairs"] == 2 and counts["observed_pairs"] == 1
                assert counts["baseline_canceled"] == counts["extra_eligible_alternatives"] == 1
                assert counts["hypothetical_filled_plans"] == 0
                assert counts["unresolved_plans"] == 3
                early = collect_cancellation_activity(session, **{
                    **kwargs, "as_of": datetime(2026, 9, 21, 14, 10, tzinfo=UTC),
                })
                assert early["counts"]["observed_pairs"] == 0  # Receipt is not recording time.
                connection.execute(text("""
                    INSERT INTO cancellation_study_gaps(plan_id,observed_at,reason,recorded_at)
                    VALUES (:id,'2026-09-21 14:20Z','STUDY_CAPACITY_GAP','2026-09-21 14:21Z')
                """), {"id": ids[1]})
                missing = collect_cancellation_activity(session, **kwargs)
                assert missing["counts"]["capacity_skipped_plans"] == 1
                assert missing["counts"]["extra_eligible_alternatives"] == 0
                other = collect_cancellation_activity(
                    session, **{**kwargs, "strategy_version": "v2"},
                )
                assert other["status"] == "NOT_REGISTERED" and other["capture_active"] is False
                assert all(value == 0 for value in other["counts"].values())
                json.dumps(report)
            transaction.rollback()
    finally:
        engine.dispose()
