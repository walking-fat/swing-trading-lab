from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from swing_trading_assistant.execution_starvation import (
    CycleExecutionHealth,
    ExecutionStarvationWindow,
    PlanActivationObservation,
    PlanExecutionEvidenceCollector,
    PlanExecutionObservationBucket,
    classify_execution_starvation,
)

PLAN_ID = uuid.UUID("1d575aa4-4c65-49b7-b5b7-d37c5b073ffe")
HASH = "a" * 64
START = datetime(2026, 9, 4, 14, 30, tzinfo=UTC)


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
    expected_end: datetime = START + timedelta(minutes=5),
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
    expected_end: datetime = START + timedelta(minutes=5),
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
    for offset in range(120, 241, 30):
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


def test_failed_bucket_append_remains_retryable() -> None:
    sink = FailOnceSink()
    collector = PlanExecutionEvidenceCollector(sink)
    _record_cycle(collector, START)

    with pytest.raises(RuntimeError, match="transient"):
        collector.begin_cycle(started_at=START + timedelta(minutes=5))

    collector.begin_cycle(started_at=START + timedelta(minutes=5))
    assert len(sink.items) == 1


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
