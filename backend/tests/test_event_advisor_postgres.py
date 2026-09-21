"""Saved event assessments start at publication, never the older signal cutoff."""
import os
from dataclasses import replace
from datetime import datetime

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from test_advisor import _source
from test_event_advisor import _context, _run
from test_weekly_advisor import Budget

from swing_trading_assistant.advisor import PROMPT_VERSION, PostgresAdvisorRepository, _hash_json


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="isolated PG required",
)
def test_event_publication_anchor_and_context_survive_immutable_report_persistence():
    engine = create_engine(os.environ["DATABASE_URL"])
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(bind=connection, class_=Session, expire_on_commit=False,
                           join_transaction_mode="create_savepoint")
    try:
        source = _source()
        shadow = {key: value for key, value in source.facts["shadow_outcome_summary"].items()
                  if key != "content_hash"}
        shadow["scope"] = {**shadow["scope"], "strategy_id": "event_publication_test"}
        shadow["content_hash"] = _hash_json(shadow)
        facts = {**source.facts, "event_context": _context(), "shadow_outcome_summary": shadow}
        source = replace(source, strategy_id="event_publication_test",
                         facts=facts, source_set_hash=_hash_json(facts))
        report, _ = _run(Budget(), {"assessments": [], "coverage_note": "Limited coverage."})
        repository = PostgresAdvisorRepository(factory, event_context_enabled=True)
        before = connection.execute(text("SELECT clock_timestamp()")).scalar_one()
        assert repository.persist(source=source, report=report, reasoning_effort="medium",
                                  prompt_version=PROMPT_VERSION, created_at=source.as_of)
        row = connection.execute(text(
            "SELECT as_of,created_at,report FROM advisor_reports "
            "WHERE strategy_id='event_publication_test'",
        )).mappings().one()
        assert row["as_of"] == source.as_of
        assert row["created_at"] >= before
        assert datetime.fromisoformat(row["report"]["event_assessment_published_at"]) == (
            row["created_at"]
        )
        assert row["report"]["event_context"] == _context()
        assert row["report"]["event_analysis"] == report.event_analysis
        # A model/prompt cutover is never permission for a second billed report.
        assert not repository.persist(source=source, report=replace(report, model="other"),
                                      reasoning_effort="low", prompt_version="next",
                                      created_at=source.as_of)
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()
