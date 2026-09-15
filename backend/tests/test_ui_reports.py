import base64
import json
import os
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import MetaData, create_engine, text
from sqlalchemy.orm import sessionmaker

from swing_trading_assistant.advisor import _hash_json
from swing_trading_assistant.ui_api.reports import (
    PostgresReportsRepository,
    decode_cursor,
    project_report,
)

NOW = datetime(2065, 1, 3, 18, tzinfo=UTC)


def report_row(session=date(2065, 1, 2), created=NOW):
    body = dict(
        signal_session=session.isoformat(),
        as_of=(created - timedelta(hours=1)).isoformat(),
        executive_summary='<script>alert("x")</script> 中文原文',
        paper_activity_summary="No paper fills.",
        strategy_observations=["Research only."],
        risk_observations=[],
        data_quality_observations=[],
        next_review_actions=[],
        strategy_change_rationale="Insufficient sample.",
        candidate_notes=[],
        notification_facts={"private": "must not leave"},
        strategy_trial_evidence={"internal": "must not leave"},
    )
    return dict(
        id=uuid4(),
        signal_session=session,
        as_of=created - timedelta(hours=1),
        strategy_id="champion_trend_pullback",
        strategy_version="test",
        source_set_hash="a" * 64,
        report_hash=_hash_json(body),
        report=body,
        created_at=created,
        model="test",
        prompt_version=uuid4().hex,
        reasoning_effort="high",
        response_id=uuid4().hex,
        input_tokens=0,
        output_tokens=0,
    )


def test_report_preserves_prose_and_evidence_without_exposing_internal_facts():
    view = project_report(report_row(), now=NOW, detail=True)
    assert view.summary.startswith("<script>")  # Transport text; React must escape it.
    assert view.language == "und" and view.historical and not view.execution_authority
    assert view.evidence_as_of == NOW - timedelta(hours=1)
    assert "must not leave" not in view.model_dump_json()
    assert "notification_facts" not in view.model_dump_json()
    assert len(view.sections) == 7


def test_report_hash_and_cutoff_fail_closed():
    row = report_row()
    row["report"]["executive_summary"] = "tampered"
    with pytest.raises(ValueError):
        project_report(row, now=NOW, detail=True)
    with pytest.raises(ValueError):
        project_report(report_row(created=NOW + timedelta(minutes=1)), now=NOW, detail=True)


def test_learning_and_weekly_critique_reach_existing_ui_sections_without_raw_facts():
    row = report_row()
    row["report"]["learning_activity"] = {
        "schema_version": "learning-activity-v1", "as_of": row["as_of"].isoformat(),
        "strategy_id": row["strategy_id"], "strategy_version": row["strategy_version"],
        "week_start": "2064-12-29", "weekly_counts": {"persisted_replay_attempts": 4},
        "private": "must not leave",
    }
    row["report"]["weekly_critique"] = {
        "verdict": "INCONCLUSIVE", "assessment": "Coverage incomplete; test cancellation.",
        "supporting_evidence": ["Two classified cancellations."],
        "counterevidence": ["Market-data gaps prevent attribution."],
        "limitations": ["No profitability endorsement."], "next_experiment": None,
    }
    row["report_hash"] = _hash_json(row["report"])
    view = project_report(row, now=NOW, detail=True)
    content = view.model_dump_json()
    assert len(view.sections) == 7
    assert "Persisted replay attempts: 4" in content
    assert "Paid calls: UNKNOWN" in content
    assert "Weekly strategy critique" in content
    assert "Market-data gaps prevent attribution" in content
    assert "must not leave" not in content


@pytest.mark.parametrize(
    "cursor",
    [
        "garbage",
        "e30=",
        base64.urlsafe_b64encode(
            json.dumps(
                [
                    (NOW + timedelta(days=1)).isoformat(),
                    "2065-01-02",
                    str(uuid4()),
                ]
            ).encode()
        ).decode(),
    ],
)
def test_invalid_or_future_cursor_is_rejected(cursor):
    with pytest.raises(ValueError):
        decode_cursor(cursor, NOW)


@pytest.mark.skipif(
    os.environ.get("RUN_UI_POSTGRES_INTEGRATION") != "1",
    reason="requires isolated UI PostgreSQL database",
)
def test_report_pagination_is_stable_across_new_report_and_independent_of_mail():
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    metadata = MetaData()
    metadata.reflect(engine, only=["advisor_reports"])
    table = metadata.tables["advisor_reports"]
    with engine.begin() as connection:
        latest = connection.execute(
            text("SELECT max(created_at) FROM advisor_reports")
        ).scalar_one()
        now = max(latest or NOW, NOW) + timedelta(days=3)
        first = report_row(session=now.date() - timedelta(days=1), created=now)
        second = report_row(session=now.date() - timedelta(days=2), created=now)
        connection.execute(table.insert(), [first, second])
    repository = PostgresReportsRepository(sessionmaker(bind=engine))
    page = repository.read(now=now, limit=1)
    assert page.items[0].report_id == first["id"] and page.next_cursor
    with engine.begin() as connection:
        connection.execute(
            table.insert(),
            report_row(
                session=first["signal_session"],
                created=now + timedelta(seconds=1),
            ),
        )
    next_page = repository.read(now=now + timedelta(seconds=2), limit=1, cursor=page.next_cursor)
    assert next_page.items[0].report_id == second["id"]
    detail = repository.read(
        now=now + timedelta(seconds=2),
        session_date=first["signal_session"],
        report_id=first["id"],
        limit=1,
        detail=True,
    )
    assert detail.items[0].report_id == first["id"] and detail.items[0].sections
    engine.dispose()


@pytest.mark.parametrize("change", [{"as_of": None}, {"candidate_notes": [42]}])
def test_malformed_persisted_prose_is_unavailable(change):
    row = report_row()
    row["report"].update(change)
    row["report_hash"] = _hash_json(row["report"])
    with pytest.raises(ValueError):
        project_report(row, now=NOW, detail=True)
