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
    assert "no manifest for the current strategy version" in cancellation_study_lines({
        "schema_version": "cancellation-activity-v1", "status": "NOT_REGISTERED",
    })[0]


def test_current_version_window_status_replaces_stale_global_failure():
    lines = cancellation_study_lines({
        "schema_version": "cancellation-activity-v1", "status": "NOT_REGISTERED",
        "latest_enrollment_notice": {"reason": "STUDY_NO_MANIFEST_FOR_LIVE_VERSION"},
    })
    assert "Latest enrollment notice: STUDY_NO_MANIFEST_FOR_LIVE_VERSION." in lines
    assert not any("historical global" in line for line in lines)
    joined = " ".join(cancellation_study_lines({
        "schema_version": "cancellation-activity-v1", "status": "STUDY_REGISTERED",
        "window_status": "ENROLLING", "minimum_pairs": 30,
        "expected_sessions": ["2026-12-14", "2027-01-05"],
        "session_coverage": {"expected": 15, "elapsed": 4, "with_pairs": 2,
                             "expected_empty": 1, "published_not_enrolled": 1},
        "exclusions_by_reason": {"STUDY_REFERENCE_UNDER_TWO_SHARES": 2, "bad code": -1},
        "counts": {"enrolled_pairs": 5},
    }))
    assert "window 2026-12-14..2027-01-05: ENROLLING; 4 of 15 sessions elapsed" in joined
    assert "2 with pairs, 1 expected-empty with no published plans" in joined
    assert "1 with plans but none enrolled" in joined
    assert "too-thin below 30 pairs" in joined
    assert "STUDY_REFERENCE_UNDER_TWO_SHARES=2" in joined and "UNKNOWN=UNKNOWN" in joined


@pytest.mark.parametrize(("coverage", "minimum", "pairs", "status"), [
    ({"expected": 15, "elapsed": 0}, 30, 0, "WAITING_FOR_FIRST_SESSION"),
    ({"expected": 15, "elapsed": 9}, 30, 3, "ENROLLING"),
    ({"expected": 15, "elapsed": 15}, 30, 29, "COMPLETE_TOO_THIN"),
    ({"expected": 15, "elapsed": 15}, 30, 30, "COMPLETE"),
    ({"expected": 15, "elapsed": 15}, None, 99, "COMPLETE_THRESHOLD_UNSTATED"),
])
def test_window_status_uses_the_manifest_floor_not_results(coverage, minimum, pairs, status):
    from swing_trading_assistant.learning_activity import _window_status

    assert _window_status({"session_coverage": coverage, "minimum_pairs": minimum,
                           "counts": {"enrolled_pairs": pairs}}) == status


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
                # W-45: this window only; a pre-window global failure is not shown.
                assert report["window_status"] == "WAITING_FOR_FIRST_SESSION"
                assert report["session_coverage"]["expected"] == 1
                assert report["minimum_pairs"] is None
                assert report["latest_runtime_failure"] is None
                for stage, reason, observed in (
                    ("ENROLLMENT", "STUDY_PLANNING_EVIDENCE_UNAVAILABLE", "2026-09-20 13:00Z"),
                    (f"EXCLUDED:{study}", "STUDY_REFERENCE_UNDER_TWO_SHARES", "2026-09-21 13:10Z"),
                    (f"EXCLUDED:{uuid4()}", "STUDY_REFERENCE_UNDER_TWO_SHARES",
                     "2026-09-21 13:10Z"),
                    ("SKIPPED:v1", "STUDY_SESSION_AFTER_WINDOW", "2026-09-21 13:20Z"),
                ):
                    connection.execute(text("""
                        INSERT INTO cancellation_study_runtime_failures
                        (id,stage,observed_at,signal_session,reason,recorded_at)
                        VALUES (:id,:stage,:at,'2026-09-21',:reason,:at)
                    """), {"id": uuid4(), "stage": stage, "reason": reason, "at": observed})
                later = collect_cancellation_activity(session, **{
                    **kwargs, "as_of": datetime(2026, 9, 22, 15, tzinfo=UTC),
                })
                assert later["latest_runtime_failure"] is None  # Stale 09-20 row hidden.
                assert later["exclusions_by_reason"] == {"STUDY_REFERENCE_UNDER_TWO_SHARES": 1}
                assert later["latest_enrollment_notice"]["reason"] == "STUDY_SESSION_AFTER_WINDOW"
                assert later["session_coverage"] == {
                    "expected": 1, "elapsed": 1, "with_pairs": 1, "expected_empty": 0,
                    "published_not_enrolled": 0,
                }
                assert later["window_status"] == "COMPLETE_THRESHOLD_UNSTATED"
                unregistered = collect_cancellation_activity(session, **{
                    **kwargs, "strategy_version": "v2",
                    "as_of": datetime(2026, 9, 22, 15, tzinfo=UTC),
                })
                assert unregistered["window_status"] == "NO_MANIFEST_FOR_VERSION"
                assert unregistered["latest_runtime_failure"] is None  # Older than 2 days.
                assert unregistered["latest_enrollment_notice"] is None  # v1's, not v2's.
            transaction.rollback()
    finally:
        engine.dispose()
