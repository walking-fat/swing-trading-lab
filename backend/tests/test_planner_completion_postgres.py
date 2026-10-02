"""Existing evaluation rows do not by themselves prove planner recovery."""

import json
import os
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.ingestion import MarketSession, normalize_massive_daily_bars
from swing_trading_assistant.persistence.champion import PostgresChampionRepository, _append_audit
from swing_trading_assistant.providers import MassiveDailyBarsResponse
from swing_trading_assistant.strategy.champion_v1 import Evaluation, Regime

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires migrated isolated PostgreSQL integration database",
)


@pytest.fixture
def completed_output():  # type: ignore[no-untyped-def]
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as connection:
        transaction = connection.begin()
        factory = sessionmaker(bind=connection, class_=Session,
                               join_transaction_mode="create_savepoint")
        repository = PostgresChampionRepository(factory)
        first = date(2055, 1, 1)
        sessions = tuple(
            MarketSession(
                session_date=first + timedelta(days=index),
                open_at=datetime(2055, 1, 1, 14, 30, tzinfo=UTC) + timedelta(days=index),
                close_at=datetime(2055, 1, 1, 21, tzinfo=UTC) + timedelta(days=index),
            ) for index in range(252)
        )
        observed = sessions[-1].close_at + timedelta(hours=1)
        raw = tuple({
            "t": int(item.close_at.timestamp() * 1000),
            "o": 99, "h": 101, "l": 98, "c": 100, "v": 1_000_000,
        } for item in sessions)
        response = MassiveDailyBarsResponse(
            "PCOMP", "OK", raw, {"status": "OK", "results": list(raw)},
        )
        bars = normalize_massive_daily_bars(response, expected_sessions=sessions,
                                            ingested_at=observed)
        values = dict(
            symbol="PCOMP", sessions=sessions, bars=bars, provider_response=response,
            evaluation=Evaluation(None, ("NO_SETUP",), {}), regime=Regime.GREEN,
            evaluation_status="REJECTED", plan=None, recorded_at=observed,
        )
        result = repository.persist_outcome(**values)
        assert result.created_evaluation and not result.quarantined
        try:
            yield repository, factory, connection, result.evaluation_id, values
        finally:
            transaction.rollback()
    engine.dispose()


def _assert_complete(repository, values, expected):  # type: ignore[no-untyped-def]
    assert repository.has_processed_signal_session(
        signal_session=values["sessions"][-1].session_date, symbols=("PCOMP",),
    ) is expected


def test_intact_output_reconstructs_after_repository_restart_and_requires_every_member(
    completed_output,
):  # type: ignore[no-untyped-def]
    repository, factory, _, _, values = completed_output
    _assert_complete(repository, values, True)
    _assert_complete(PostgresChampionRepository(factory), values, True)
    assert not repository.has_processed_signal_session(
        signal_session=values["sessions"][-1].session_date, symbols=("PCOMP", "MISSING"),
    )
    _assert_complete(PostgresChampionRepository(
        factory, release=replace(repository.release, code_hash="f" * 64),
    ), values, False)


@pytest.mark.parametrize("column", ["decision_hash", "input_hash"])
def test_corrupt_evaluation_lineage_never_counts_as_completion(
    completed_output, column,
):  # type: ignore[no-untyped-def]
    repository, factory, connection, evaluation_id, values = completed_output
    connection.execute(text(f"UPDATE strategy_evaluations SET {column}=:bad WHERE id=:id"),
                       {"bad": "e" * 64, "id": evaluation_id})
    _assert_complete(repository, values, False)
    _assert_complete(PostgresChampionRepository(factory), values, False)


@pytest.mark.parametrize("change", ["code_hash", "parameter_hash", "status", "bar_count"])
def test_malformed_or_wrong_release_snapshot_is_not_completed(
    completed_output, change,
):  # type: ignore[no-untyped-def]
    repository, _, connection, evaluation_id, values = completed_output
    snapshot = connection.execute(text(
        "SELECT decision_snapshot FROM strategy_evaluations WHERE id=:id"
    ), {"id": evaluation_id}).scalar_one()
    if change == "bar_count":
        snapshot["bar_content_hashes"] = snapshot["bar_content_hashes"][:-1]
    else:
        snapshot[change] = "UNKNOWN" if change == "status" else "0" * 64
    connection.execute(text("""
        UPDATE strategy_evaluations SET decision_snapshot=CAST(:snapshot AS jsonb) WHERE id=:id
    """), {"snapshot": json.dumps(snapshot), "id": evaluation_id})
    _assert_complete(repository, values, False)


def test_real_evaluation_conflict_keeps_old_output_but_blocks_recovery(completed_output):
    repository, factory, _, _, values = completed_output
    conflict = repository.persist_outcome(**{
        **values, "evaluation": Evaluation(None, ("CHANGED_INPUT",), {}),
        "recorded_at": values["recorded_at"] + timedelta(minutes=1),
    })
    assert conflict.quarantined
    clean_retry = repository.persist_outcome(**{
        **values, "recorded_at": values["recorded_at"] + timedelta(minutes=2),
    })
    assert not clean_retry.quarantined
    _assert_complete(repository, values, False)
    _assert_complete(PostgresChampionRepository(factory), values, False)


def _status(repository, values):  # type: ignore[no-untyped-def]
    return repository.champion_output_status(
        signal_session=values["sessions"][-1].session_date, symbols=("PCOMP",),
    )


def test_ps_073_conflict_recorded_after_publication_keeps_output_published(completed_output):
    """Production 2026-10-02: verified 2026-10-01 output, then a forced recompute met
    revised bars and appended EVALUATION_INPUT_CONFLICT_QUARANTINED. The published row
    stays the one output; the status is degraded, never complete or recomputable."""
    repository, factory, connection, evaluation_id, values = completed_output
    assert _status(repository, values) == "VERIFIED"
    original = connection.execute(text(
        "SELECT decision_hash FROM strategy_evaluations WHERE id=:id"
    ), {"id": evaluation_id}).scalar_one()
    conflict = repository.persist_outcome(**{
        **values, "evaluation": Evaluation(None, ("CHANGED_INPUT",), {}),
        "recorded_at": values["recorded_at"] + timedelta(hours=2),
    })
    assert conflict.quarantined
    assert _status(repository, values) == "PUBLISHED_WITH_LATER_INPUT_CONFLICT"
    assert _status(PostgresChampionRepository(factory), values) == (
        "PUBLISHED_WITH_LATER_INPUT_CONFLICT"
    )
    _assert_complete(repository, values, False)
    # Audit visible, published row unchanged, no second evaluation for the session.
    assert connection.execute(text(
        "SELECT count(*) FROM audit_events WHERE action='EVALUATION_INPUT_CONFLICT_QUARANTINED' "
        "AND event_data->>'evaluation_key' LIKE '%:PCOMP:' || :day"
    ), {"day": values["sessions"][-1].session_date.isoformat()}).scalar_one() == 1
    assert connection.execute(text(
        "SELECT decision_hash FROM strategy_evaluations WHERE id=:id"
    ), {"id": evaluation_id}).scalar_one() == original


def test_ps_073_conflict_at_publication_time_is_never_published(completed_output):
    """A partial-crash recompute inserts missing rows and conflicts in the same cycle
    (same timestamp): that population was never verified, so it stays INCOMPLETE."""
    repository, _, _, _, values = completed_output
    conflict = repository.persist_outcome(**{
        **values, "evaluation": Evaluation(None, ("CHANGED_INPUT",), {}),
    })
    assert conflict.quarantined
    assert _status(repository, values) == "INCOMPLETE"


def test_ps_073_daily_bar_conflict_is_never_tolerated_after_publication(completed_output):
    repository, factory, connection, evaluation_id, values = completed_output
    instrument_id = connection.execute(text(
        "SELECT instrument_id FROM strategy_evaluations WHERE id=:id"
    ), {"id": evaluation_id}).scalar_one()
    with factory.begin() as session:
        _append_audit(
            session, action="DAILY_BAR_CONFLICT_QUARANTINED", entity_type="instrument",
            entity_id=instrument_id, idempotency_key=f"completion-test:{uuid4()}",
            data={"symbol": "PCOMP", "session": values["sessions"][0].session_date.isoformat()},
            occurred_at=values["recorded_at"] + timedelta(hours=2),
        )
    assert _status(repository, values) == "INCOMPLETE"


@pytest.mark.parametrize("inside_window", [True, False])
def test_daily_bar_quarantine_is_scoped_to_used_history(completed_output, inside_window):
    repository, factory, connection, evaluation_id, values = completed_output
    instrument_id = connection.execute(text(
        "SELECT instrument_id FROM strategy_evaluations WHERE id=:id"
    ), {"id": evaluation_id}).scalar_one()
    day = values["sessions"][0].session_date
    if not inside_window:
        day -= timedelta(days=1)
    with factory.begin() as session:
        _append_audit(
            session, action="DAILY_BAR_CONFLICT_QUARANTINED", entity_type="instrument",
            entity_id=instrument_id, idempotency_key=f"completion-test:{uuid4()}",
            data={"symbol": "PCOMP", "session": day.isoformat()},
            occurred_at=values["recorded_at"],
        )
    _assert_complete(repository, values, not inside_window)


@pytest.mark.parametrize("change", ["missing_raw", "raw_tamper", "invalid_quality", "incomplete"])
def test_missing_or_invalid_bar_evidence_never_counts_as_completed(completed_output, change):
    repository, _, connection, evaluation_id, values = completed_output
    instrument_id = connection.execute(text(
        "SELECT instrument_id FROM strategy_evaluations WHERE id=:id"
    ), {"id": evaluation_id}).scalar_one()
    if change in {"missing_raw", "raw_tamper"}:
        payload = {} if change == "missing_raw" else {"request": {"symbol": "WRONG"}}
        connection.execute(text("""
            UPDATE raw_provider_payloads SET payload=CAST(:payload AS jsonb)
            WHERE id IN (SELECT raw_payload_id FROM daily_bars WHERE instrument_id=:instrument)
        """), {"payload": json.dumps(payload), "instrument": instrument_id})
    else:
        assignment = (
            "quality_status='QUARANTINED'" if change == "invalid_quality" else "is_complete=false"
        )
        connection.execute(text(f"""
            UPDATE daily_bars SET {assignment}
            WHERE instrument_id=:instrument AND session_date=:day
        """), {"instrument": instrument_id, "day": values["sessions"][0].session_date})
    _assert_complete(repository, values, False)


def test_ps_075_shadow_planning_progress_is_durable_append_only_and_release_scoped(
    completed_output,
):  # type: ignore[no-untyped-def]
    repository, factory, connection, _, values = completed_output
    day = values["sessions"][-1].session_date
    at = values["recorded_at"]
    assert repository.shadow_planning_progress(signal_session=day) == (0, None)
    for attempt in (1, 2, 2):  # A replayed reservation is idempotent.
        repository.record_shadow_planning_event(
            signal_session=day, event="STARTED", attempt=attempt, reason=None, occurred_at=at,
        )
    restarted = PostgresChampionRepository(factory)
    assert restarted.shadow_planning_progress(signal_session=day) == (2, None)
    restarted.record_shadow_planning_event(
        signal_session=day, event="CLOSED", attempt=2, reason="RETRY_LIMIT", occurred_at=at,
    )
    assert repository.shadow_planning_progress(signal_session=day) == (2, "FAILED_CLOSED")
    assert repository.shadow_planning_progress(
        signal_session=day - timedelta(days=1),
    ) == (0, None)
    other = PostgresChampionRepository(
        factory, release=replace(repository.release, code_hash="f" * 64),
    )
    assert other.shadow_planning_progress(signal_session=day) == (0, None)
    with pytest.raises(ValueError):
        repository.record_shadow_planning_event(
            signal_session=day, event="UPDATED", attempt=1, reason=None, occurred_at=at,
        )
    with pytest.raises(Exception, match="append-only"), connection.begin_nested():
        connection.execute(text(
            "UPDATE audit_events SET event_data='{}' WHERE entity_type='planner_shadow_session'"
        ))
