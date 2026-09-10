from __future__ import annotations

import os
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.execution_starvation import (
    EXECUTION_STARVATION_NAMESPACE,
    CycleExecutionHealth,
    ExecutionStarvationWindow,
    PlanActivationObservation,
    PlanExecutionEvidenceCollector,
    PlanExecutionObservationBucket,
    PostgresExecutionStarvationAssessor,
    PostgresPlanExecutionBucketSink,
    _canonical_hash,
    _MarketSession,
    _StrategyIdentity,
    classify_execution_starvation,
)

PLAN_ID = uuid.UUID("1d575aa4-4c65-49b7-b5b7-d37c5b073ffe")
HASH = "a" * 64
START = datetime(2026, 9, 4, 14, 30, tzinfo=UTC)


@pytest.mark.parametrize("defect", [None, "hash", "id", "identity", "parameters", "authority"])
def test_persisted_assessment_validates_original_snapshot(defect: str | None) -> None:
    identity = _StrategyIdentity(uuid.uuid4(), "strategy", "v1", HASH)
    market = _MarketSession(START.date(), START, START + timedelta(hours=1))
    payload = {
        "strategy_version_id": str(identity.strategy_version_id),
        "strategy_id": identity.strategy_id,
        "strategy_version": identity.strategy_version,
        "parameter_hash": identity.parameter_hash,
        "window_ended_on": market.session_date.isoformat(),
        "window_sessions": 5,
        "status": "NOT_ASSESSABLE",
        "reason_codes": ["EXECUTION_SESSION_COVERAGE_INCOMPLETE"],
        "metrics": {"sessions": 5, "complete_sessions": 0},
        "source_plan_hashes": [],
        "source_bucket_hashes": [],
        "source_activity_hashes": [],
        "complete": False,
        "promotable": False,
        "paper_authority": False,
        "live_authority": False,
    }
    if defect == "identity":
        payload["strategy_version_id"] = str(uuid.uuid4())
    if defect == "parameters":
        payload["parameter_hash"] = "b" * 64
    if defect == "authority":
        payload["paper_authority"] = True
    evidence_hash = _canonical_hash(payload)
    row = {
        **payload,
        "strategy_version_id": uuid.UUID(str(payload["strategy_version_id"])),
        "window_ended_on": market.session_date,
        "evidence_hash": "c" * 64 if defect == "hash" else evidence_hash,
        "id": uuid.uuid4() if defect == "id" else uuid.uuid5(
            EXECUTION_STARVATION_NAMESPACE, evidence_hash
        ),
    }
    session = MagicMock(spec=Session)
    session.execute.return_value.mappings.return_value.one_or_none.return_value = row
    if defect is None:
        assert PostgresExecutionStarvationAssessor._persisted_window_exists(
            session, identity=identity, sessions=(market,) * 5
        )
    else:
        with pytest.raises(RuntimeError, match="assessment is inconsistent"):
            PostgresExecutionStarvationAssessor._persisted_window_exists(
                session, identity=identity, sessions=(market,) * 5
            )


class RecordingSink:
    def __init__(self) -> None:
        self.items: list[PlanExecutionObservationBucket] = []

    def append_bucket(self, bucket: PlanExecutionObservationBucket) -> None:
        self.items.append(bucket)


class FailOnceSink(RecordingSink):
    def __init__(self) -> None:
        super().__init__()
        self.failed = False

    def append_bucket(self, bucket: PlanExecutionObservationBucket) -> None:
        if not self.failed:
            self.failed = True
            raise RuntimeError("transient database failure")
        super().append_bucket(bucket)


def _observation(
    received_at: datetime,
    *,
    cycle_started_at: datetime | None = None,
    expected_start: datetime = START,
    expected_end: datetime = START + timedelta(hours=1),
) -> PlanActivationObservation:
    return PlanActivationObservation(
        trade_plan_id=PLAN_ID,
        plan_decision_hash=HASH,
        strategy_id="champion_trend_pullback",
        strategy_version="1.3.0",
        symbol="AMZN",
        market_session=date(2026, 9, 4),
        expected_window_started_at=expected_start,
        expected_window_ended_at=expected_end,
        cycle_started_at=cycle_started_at or received_at,
        cycle_received_at=received_at,
        provider_quote_at=received_at - timedelta(seconds=1),
        provider_trade_at=received_at - timedelta(seconds=1),
        feed="iex",
        bid=Decimal("100"),
        ask=Decimal("100.05"),
        last_trade=Decimal("100.02"),
        outcome="WAIT",
        reason_codes=("ENTRY_TRIGGER_NOT_REACHED",),
        market_session_open=True,
        data_eligible=True,
        event_eligible=True,
        research_eligible=True,
        exposure_eligible=True,
        kill_switch_disengaged=True,
    )


def _record_cycle(
    collector: PlanExecutionEvidenceCollector,
    received_at: datetime,
    *,
    expected_start: datetime = START,
    expected_end: datetime = START + timedelta(hours=1),
) -> None:
    collector.begin_cycle(started_at=received_at)
    collector.observe(
        _observation(
            received_at,
            expected_start=expected_start,
            expected_end=expected_end,
        )
    )
    collector.mark_cycle_health(
        CycleExecutionHealth(
            worker_healthy=True,
            broker_healthy=True,
            reconciliation_healthy=True,
            checkpoint_hash="b" * 64,
        )
    )


def test_complete_bucket_requires_bounded_boundary_and_internal_coverage() -> None:
    sink = RecordingSink()
    collector = PlanExecutionEvidenceCollector(sink)
    for offset in range(0, 300, 30):
        _record_cycle(collector, START + timedelta(seconds=offset))

    collector.begin_cycle(started_at=START + timedelta(minutes=5))

    assert len(sink.items) == 1
    bucket = sink.items[0]
    assert bucket.complete is True
    assert bucket.observation_count == 10
    assert bucket.reason_codes == ()


def test_crash_during_first_four_minutes_cannot_look_complete() -> None:
    sink = RecordingSink()
    collector = PlanExecutionEvidenceCollector(sink)
    _record_cycle(collector, START + timedelta(minutes=4))

    collector.begin_cycle(started_at=START + timedelta(minutes=5))

    assert sink.items[0].complete is False
    assert "WORKER_BUCKET_BOUNDARY_GAP" in sink.items[0].reason_codes


def test_partial_plan_bucket_uses_clipped_expected_boundaries() -> None:
    sink = RecordingSink()
    collector = PlanExecutionEvidenceCollector(sink)
    expected_start = START + timedelta(minutes=2)
    expected_end = START + timedelta(minutes=4)
    for offset in range(120, 240, 30):
        _record_cycle(
            collector,
            START + timedelta(seconds=offset),
            expected_start=expected_start,
            expected_end=expected_end,
        )

    collector.begin_cycle(started_at=START + timedelta(minutes=5))

    bucket = sink.items[0]
    assert bucket.complete is True
    assert bucket.expected_window_started_at == expected_start
    assert bucket.expected_window_ended_at == expected_end


def test_cycle_health_cannot_be_rewritten_from_failure_to_success() -> None:
    collector = PlanExecutionEvidenceCollector(RecordingSink())
    collector.begin_cycle(started_at=START)
    collector.observe(_observation(START))
    collector.mark_cycle_health(CycleExecutionHealth(worker_healthy=False))

    with pytest.raises(ValueError, match="cannot be rewritten"):
        collector.mark_cycle_health(CycleExecutionHealth(worker_healthy=True))


def test_healthy_broker_reconciliation_requires_exact_checkpoint_hash() -> None:
    with pytest.raises(ValueError, match="requires a checkpoint hash"):
        CycleExecutionHealth(broker_healthy=True, reconciliation_healthy=True)
    with pytest.raises(ValueError, match="lowercase SHA-256"):
        CycleExecutionHealth(
            broker_healthy=True,
            reconciliation_healthy=True,
            checkpoint_hash="NOT-A-HASH",
        )


def test_authoritative_quote_crossing_bucket_boundary_keeps_correct_window() -> None:
    """PS-060: final receipt time determines the persisted evidence bucket."""
    sink = RecordingSink()
    _assert_authoritative_bucket_boundary(sink)


def _assert_authoritative_bucket_boundary(sink: RecordingSink) -> None:
    collector = PlanExecutionEvidenceCollector(sink)
    _record_cycle(collector, START + timedelta(minutes=4, seconds=30))
    _record_cycle(collector, START + timedelta(minutes=4, seconds=59))
    received = START + timedelta(minutes=5, seconds=1)
    collector.replace_with_authoritative(
        plan_decision_hash=HASH, cycle_received_at=received,
        provider_quote_at=received, provider_trade_at=received, feed="iex",
        bid=Decimal("100"), ask=Decimal("100.05"), last_trade=Decimal("100.02"),
        outcome="WAIT", reason_codes=("ENTRY_TRIGGER_NOT_REACHED",),
    )
    _record_cycle(
        collector, START + timedelta(minutes=5, seconds=30),
        expected_start=START + timedelta(minutes=5),
        expected_end=START + timedelta(minutes=10),
    )
    collector.begin_cycle(started_at=START + timedelta(minutes=10))
    assert len(sink.items) == 2
    bucket = sink.items[1]
    assert bucket.expected_window_started_at == START + timedelta(minutes=5)
    assert bucket.expected_window_ended_at == START + timedelta(minutes=10)
    assert bucket.observation_count == 2
    assert bucket.first_cycle_received_at == received
    assert bucket.complete is False  # Missing coverage is never backfilled.


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="Requires the isolated PostgreSQL integration database",
)
def test_authoritative_bucket_boundary_persists_and_retries_idempotently_in_postgres() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                values = {
                    "instrument_id": uuid.uuid4(), "strategy_id": uuid.uuid4(),
                    "signal_id": uuid.uuid4(), "plan_id": PLAN_ID, "hash": HASH,
                    "at": START, "end": START + timedelta(hours=1), "day": START.date(),
                }
                connection.execute(text("""
                    INSERT INTO instruments
                        (id, symbol, asset_type, exchange, currency, is_active, created_at)
                    VALUES (:instrument_id, 'AMZN', 'EQUITY_OR_ETF', 'NASDAQ', 'USD', true, :at)
                    ON CONFLICT (symbol) DO NOTHING
                """), values)
                connection.execute(text("""
                    INSERT INTO strategy_versions
                        (id, strategy_id, version, parameter_hash, code_hash, status)
                    VALUES (:strategy_id, 'champion_trend_pullback', '1.3.0', :hash, :hash, 'DRAFT')
                    ON CONFLICT (strategy_id, version) DO NOTHING
                """), values)
                connection.execute(text("""
                    INSERT INTO signals
                        (id, instrument_id, strategy_version_id, signal_session, pivot_session,
                         decision_snapshot, created_at, setup_key, decision_hash)
                    SELECT :signal_id, i.id, s.id, :day, :day, '{}', :at, :hash, :hash
                    FROM instruments i CROSS JOIN strategy_versions s
                    WHERE i.symbol='AMZN' AND s.strategy_id='champion_trend_pullback'
                      AND s.version='1.3.0'
                """), values)
                connection.execute(text("""
                    INSERT INTO trade_plans
                        (id, signal_id, portfolio, revision, state, entry_trigger, maximum_entry,
                         initial_stop, quantity, valid_from, expires_at,
                         published_at, decision_hash)
                    VALUES (:plan_id, :signal_id, 'CHAMPION_PAPER', 1, 'PUBLISHED_NO_SUBMISSION',
                            100, 101, 95, 1, :at, :end, :at, :hash)
                """), values)
                factory = sessionmaker(
                    bind=connection, class_=Session, expire_on_commit=False,
                    join_transaction_mode="create_savepoint",
                )
                postgres_sink = PostgresPlanExecutionBucketSink(factory)

                class DurableRecordingSink(RecordingSink):
                    def append_bucket(self, bucket: PlanExecutionObservationBucket) -> None:
                        postgres_sink.append_bucket(bucket)
                        super().append_bucket(bucket)

                sink = DurableRecordingSink()
                _assert_authoritative_bucket_boundary(sink)
                # A retry with identical immutable content must not duplicate a row.
                for bucket in sink.items:
                    postgres_sink.append_bucket(bucket)
                rows = connection.execute(text("""
                    SELECT bucket_hash, expected_window_started_at, expected_window_ended_at,
                           first_cycle_received_at, observation_count, complete
                    FROM paper_plan_execution_observation_buckets
                    WHERE trade_plan_id=:plan_id ORDER BY bucket_started_at
                """), values).mappings().all()
                assert len(rows) == 2
                for row, bucket in zip(rows, sink.items, strict=True):
                    assert row["bucket_hash"] == bucket.bucket_hash
                    assert row["expected_window_started_at"] == bucket.expected_window_started_at
                    assert row["expected_window_ended_at"] == bucket.expected_window_ended_at
                    assert row["first_cycle_received_at"] == bucket.first_cycle_received_at
                    assert row["observation_count"] == bucket.observation_count
                    assert row["complete"] is False
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


def test_failed_bucket_append_remains_retryable() -> None:
    sink = FailOnceSink()
    collector = PlanExecutionEvidenceCollector(sink)
    _record_cycle(collector, START)

    with pytest.raises(RuntimeError, match="transient"):
        collector.begin_cycle(started_at=START + timedelta(minutes=5))

    collector.begin_cycle(started_at=START + timedelta(minutes=5))
    assert len(sink.items) == 1


@pytest.mark.parametrize("late_seconds", [0, 1, 300])
def test_late_authoritative_quote_does_not_extend_plan_or_early_close_window(late_seconds) -> None:
    sink = RecordingSink()
    collector = PlanExecutionEvidenceCollector(sink)
    end = START + timedelta(minutes=4)
    _record_cycle(collector, end - timedelta(seconds=1), expected_end=end)
    received = end + timedelta(seconds=late_seconds)
    collector.replace_with_authoritative(
        plan_decision_hash=HASH, cycle_received_at=received,
        provider_quote_at=received, provider_trade_at=received, feed="iex",
        bid=Decimal("100"), ask=Decimal("100.05"), last_trade=Decimal("100.02"),
        outcome="CANCEL", reason_codes=("PLAN_EXPIRED",),
    )
    collector.begin_cycle(started_at=START + timedelta(minutes=10))
    assert sink.items[0].last_cycle_received_at == end - timedelta(seconds=1)
    assert sink.items[0].expected_window_ended_at == end
    assert sink.items[0].outcome_counts == {"WAIT": 1}


def test_invalid_bucket_cannot_starve_other_plans_or_later_buckets() -> None:
    sink = RecordingSink()
    collector = PlanExecutionEvidenceCollector(sink)
    _record_cycle(collector, START)
    # Simulate an inconsistent recorded window. Never repair it by inventing data.
    _record_cycle(
        collector, START + timedelta(seconds=30),
        expected_start=START + timedelta(seconds=1),
    )
    other = replace(_observation(START + timedelta(seconds=30)), trade_plan_id=uuid.uuid4())
    collector.observe(other)
    with pytest.raises(ValueError, match="changed its expected"):
        collector.begin_cycle(started_at=START + timedelta(minutes=5))
    assert [item.trade_plan_id for item in sink.items] == [other.trade_plan_id]
    collector.observe(_observation(START + timedelta(minutes=5)))
    with pytest.raises(ValueError, match="changed its expected"):
        collector.begin_cycle(started_at=START + timedelta(minutes=10))
    assert len(sink.items) == 2
    assert sink.items[1].bucket_started_at == START + timedelta(minutes=5)
    # The failed bucket remains detectable on retry rather than silently disappearing.
    with pytest.raises(ValueError, match="changed its expected"):
        collector.begin_cycle(started_at=START + timedelta(minutes=15))
    assert len(sink.items) == 2


def test_process_restart_does_not_freeze_a_partial_bucket_or_conflict() -> None:
    sink = RecordingSink()
    first_process = PlanExecutionEvidenceCollector(sink)
    for offset in range(0, 61, 30):
        _record_cycle(first_process, START + timedelta(seconds=offset))
    first_process.abandon_open_buckets()

    second_process = PlanExecutionEvidenceCollector(sink)
    for offset in range(120, 300, 30):
        _record_cycle(second_process, START + timedelta(seconds=offset))
    second_process.begin_cycle(started_at=START + timedelta(minutes=5))

    assert len(sink.items) == 1
    assert sink.items[0].complete is False
    assert "WORKER_BUCKET_BOUNDARY_GAP" in sink.items[0].reason_codes


def test_cycle_health_components_merge_without_erasing_failure() -> None:
    sink = RecordingSink()
    collector = PlanExecutionEvidenceCollector(sink)
    collector.begin_cycle(started_at=START)
    collector.observe(_observation(START))
    collector.mark_cycle_health(
        CycleExecutionHealth(
            broker_healthy=True,
            reconciliation_healthy=True,
            checkpoint_hash="b" * 64,
        )
    )
    collector.mark_cycle_health(CycleExecutionHealth(worker_healthy=True))
    collector.flush()

    assert "EXECUTION_GATE_COVERAGE_INCOMPLETE" not in sink.items[0].reason_codes


@pytest.mark.parametrize(
    ("sessions", "status"),
    [(5, "DAY5_DIAGNOSTIC"), (10, "DAY10_STARVATION")],
)
def test_starvation_classification_never_grants_authority(sessions: int, status: str) -> None:
    assert classify_execution_starvation(
        ExecutionStarvationWindow(
            sessions=sessions,
            complete_sessions=sessions,
            published_plans=sessions,
            entry_intents=0,
            fills=0,
            executable_observations=0,
            terminal_observations=0,
            incomplete_buckets=0,
        )
    ) == (status, ("PLAN_ACTIVATION_NOT_REACHED",))


def test_executable_observation_without_intent_is_a_defect_not_starvation() -> None:
    assert classify_execution_starvation(
        ExecutionStarvationWindow(
            sessions=5,
            complete_sessions=5,
            published_plans=5,
            entry_intents=0,
            fills=0,
            executable_observations=1,
            terminal_observations=0,
            incomplete_buckets=0,
        )
    ) == ("NOT_ASSESSABLE", ("EXECUTABLE_QUOTE_WITHOUT_ENTRY_INTENT",))
