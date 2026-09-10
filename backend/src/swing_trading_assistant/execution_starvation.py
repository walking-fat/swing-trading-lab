"""Low-write, fail-closed evidence for Paper plan activation coverage."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Protocol, cast

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.entry_window import entry_session_window

BUCKET_DURATION = timedelta(minutes=5)
POLL_INTERVAL_SECONDS = 30
MAX_BUCKET_RECEIVE_GAP_SECONDS = 90
ASSESSMENT_SETTLEMENT_DELAY = timedelta(minutes=15)
EXECUTION_STARVATION_NAMESPACE = uuid.UUID("ee8faf06-fbf7-4db0-a8e4-684c377d13d8")


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _canonical_hash(value: object) -> str:
    return hashlib.sha256(_canonical_json(value).encode()).hexdigest()


def _aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware.")
    return value.astimezone(UTC)


def _bucket_start(value: datetime) -> datetime:
    observed = _aware(value, "cycle_received_at")
    minute = observed.minute - observed.minute % 5
    return observed.replace(minute=minute, second=0, microsecond=0)


@dataclass(frozen=True, slots=True)
class PlanActivationObservation:
    trade_plan_id: uuid.UUID
    plan_decision_hash: str
    strategy_id: str
    strategy_version: str
    symbol: str
    market_session: date
    # Full plan/session intersection, not a pre-clipped five-minute bucket.
    # Final quote receipt can move an observation across a bucket boundary.
    expected_window_started_at: datetime
    expected_window_ended_at: datetime
    cycle_started_at: datetime
    cycle_received_at: datetime
    provider_quote_at: datetime | None
    provider_trade_at: datetime | None
    feed: str | None
    bid: Decimal | None
    ask: Decimal | None
    last_trade: Decimal | None
    outcome: str
    reason_codes: tuple[str, ...]
    market_session_open: bool
    data_eligible: bool
    event_eligible: bool
    research_eligible: bool
    exposure_eligible: bool
    kill_switch_disengaged: bool

    def __post_init__(self) -> None:
        _aware(self.cycle_started_at, "cycle_started_at")
        _aware(self.cycle_received_at, "cycle_received_at")
        expected_start = _aware(self.expected_window_started_at, "expected_window_started_at")
        expected_end = _aware(self.expected_window_ended_at, "expected_window_ended_at")
        if expected_start >= expected_end:
            raise ValueError("Expected plan observation window must be non-empty.")
        if self.provider_quote_at is not None:
            _aware(self.provider_quote_at, "provider_quote_at")
        if self.provider_trade_at is not None:
            _aware(self.provider_trade_at, "provider_trade_at")
        if (
            self.trade_plan_id.int == 0
            or len(self.plan_decision_hash) != 64
            or not self.strategy_id
            or not self.strategy_version
            or not self.symbol
            or self.outcome not in {"WAIT", "ELIGIBLE", "CANCEL", "BLOCKED", "ERROR"}
            or any(not code or not code.isascii() for code in self.reason_codes)
        ):
            raise ValueError("Plan activation observation identity is invalid.")
        prices = (self.bid, self.ask, self.last_trade)
        if any(value is not None and (not value.is_finite() or value <= 0) for value in prices):
            raise ValueError("Plan activation observation prices are invalid.")
        quote_complete = all(value is not None for value in prices) and all(
            value is not None
            for value in (self.provider_quote_at, self.provider_trade_at, self.feed)
        )
        if any(value is not None for value in prices) and not quote_complete:
            raise ValueError("Plan activation quote must be complete or absent.")

    @property
    def valid_quote(self) -> bool:
        return bool(
            self.feed in {"iex", "sip"}
            and self.bid is not None
            and self.ask is not None
            and self.ask > self.bid
            and self.last_trade is not None
            and self.provider_quote_at is not None
            and self.provider_trade_at is not None
            and timedelta(0)
            <= self.cycle_received_at - self.provider_quote_at
            <= timedelta(seconds=5)
            and timedelta(0)
            <= self.cycle_received_at - self.provider_trade_at
            <= timedelta(seconds=5)
        )


@dataclass(frozen=True, slots=True)
class CycleExecutionHealth:
    worker_healthy: bool | None = None
    broker_healthy: bool | None = None
    reconciliation_healthy: bool | None = None
    checkpoint_hash: str | None = None

    def __post_init__(self) -> None:
        if self.checkpoint_hash is not None and (
            len(self.checkpoint_hash) != 64
            or any(character not in "0123456789abcdef" for character in self.checkpoint_hash)
        ):
            raise ValueError("Cycle checkpoint hash must be lowercase SHA-256.")
        if (
            self.broker_healthy is True or self.reconciliation_healthy is True
        ) and self.checkpoint_hash is None:
            raise ValueError("Healthy broker reconciliation requires a checkpoint hash.")


@dataclass(frozen=True, slots=True)
class PlanExecutionObservationBucket:
    trade_plan_id: uuid.UUID
    plan_decision_hash: str
    strategy_id: str
    strategy_version: str
    symbol: str
    market_session: date
    bucket_started_at: datetime
    bucket_ended_at: datetime
    expected_window_started_at: datetime
    expected_window_ended_at: datetime
    first_cycle_received_at: datetime
    last_cycle_received_at: datetime
    first_provider_quote_at: datetime | None
    last_provider_quote_at: datetime | None
    observation_count: int
    valid_quote_count: int
    max_receive_gap_seconds: Decimal
    minimum_bid: Decimal | None
    maximum_ask: Decimal | None
    minimum_last: Decimal | None
    maximum_last: Decimal | None
    outcome_counts: Mapping[str, int]
    reason_counts: Mapping[str, int]
    gate_healthy_counts: Mapping[str, int]
    checkpoint_hashes: tuple[str, ...]
    observation_chain_hash: str
    complete: bool
    reason_codes: tuple[str, ...]
    bucket_hash: str


class PlanExecutionBucketSink(Protocol):
    def append_bucket(self, bucket: PlanExecutionObservationBucket) -> None: ...


@dataclass(slots=True)
class _Cycle:
    started_at: datetime
    observations: list[PlanActivationObservation] = field(default_factory=list)
    health: CycleExecutionHealth = field(default_factory=CycleExecutionHealth)


@dataclass(slots=True)
class _Aggregate:
    identity: PlanActivationObservation
    started_at: datetime
    ended_at: datetime
    observations: list[tuple[PlanActivationObservation, CycleExecutionHealth]] = field(
        default_factory=list
    )


class PlanExecutionEvidenceCollector:
    """Aggregate 30-second reads into one immutable row per plan/5-minute bucket."""

    def __init__(self, sink: PlanExecutionBucketSink) -> None:
        self._sink = sink
        self._cycle: _Cycle | None = None
        self._buckets: dict[tuple[uuid.UUID, date, datetime], _Aggregate] = {}

    def begin_cycle(self, *, started_at: datetime) -> None:
        started = _aware(started_at, "started_at")
        self._finish_cycle()
        self._cycle = _Cycle(started)
        self._flush_before(_bucket_start(started))

    def observe(self, observation: PlanActivationObservation) -> None:
        if self._cycle is None or observation.cycle_started_at != self._cycle.started_at:
            raise ValueError("Plan observation does not belong to the active worker cycle.")
        if any(
            item.trade_plan_id == observation.trade_plan_id for item in self._cycle.observations
        ):
            raise ValueError("A plan may have only one bounded observation per cycle.")
        self._cycle.observations.append(observation)

    def replace_with_authoritative(
        self,
        *,
        plan_decision_hash: str,
        cycle_received_at: datetime,
        provider_quote_at: datetime,
        provider_trade_at: datetime,
        feed: str,
        bid: Decimal,
        ask: Decimal,
        last_trade: Decimal,
        outcome: str,
        reason_codes: tuple[str, ...],
    ) -> None:
        if self._cycle is None:
            raise ValueError("Authoritative observation has no active worker cycle.")
        for index, item in enumerate(self._cycle.observations):
            if item.plan_decision_hash == plan_decision_hash:
                received = _aware(cycle_received_at, "cycle_received_at")
                if received < item.cycle_received_at:
                    raise ValueError("Authoritative receipt precedes the pending observation.")
                if not item.expected_window_started_at <= received < item.expected_window_ended_at:
                    # A late quote cannot extend the recorded plan/session window.
                    # Keep the actual pending read; terminal outcomes are still
                    # recorded separately by the execution journal.
                    return
                self._cycle.observations[index] = replace(
                    item,
                    cycle_received_at=cycle_received_at,
                    provider_quote_at=provider_quote_at,
                    provider_trade_at=provider_trade_at,
                    feed=feed,
                    bid=bid,
                    ask=ask,
                    last_trade=last_trade,
                    outcome=outcome,
                    reason_codes=reason_codes,
                )
                return
        raise ValueError("Authoritative observation was not present in pending-plan coverage.")

    def mark_cycle_health(self, health: CycleExecutionHealth) -> None:
        if self._cycle is None:
            raise ValueError("No active worker cycle exists.")
        prior = self._cycle.health
        if (
            prior.checkpoint_hash is not None
            and health.checkpoint_hash is not None
            and prior.checkpoint_hash != health.checkpoint_hash
        ):
            raise ValueError("A worker cycle cannot bind two broker checkpoints.")

        def merge(name: str, old: bool | None, new: bool | None) -> bool | None:
            if old is not None and new is not None and old != new:
                raise ValueError(f"Worker cycle {name} health cannot be rewritten.")
            return old if old is not None else new

        self._cycle.health = CycleExecutionHealth(
            worker_healthy=merge("worker", prior.worker_healthy, health.worker_healthy),
            broker_healthy=merge("broker", prior.broker_healthy, health.broker_healthy),
            reconciliation_healthy=merge(
                "reconciliation",
                prior.reconciliation_healthy,
                health.reconciliation_healthy,
            ),
            checkpoint_hash=prior.checkpoint_hash or health.checkpoint_hash,
        )

    def flush(self) -> None:
        self._finish_cycle()
        self._flush_before(datetime.max.replace(tzinfo=UTC))

    def abandon_open_buckets(self) -> None:
        """Drop process-local fragments; never freeze partial evidence on shutdown."""
        self._cycle = None
        self._buckets.clear()

    def _finish_cycle(self) -> None:
        cycle = self._cycle
        self._cycle = None
        if cycle is None:
            return
        for observation in cycle.observations:
            if not (
                observation.expected_window_started_at <= observation.cycle_received_at
                < observation.expected_window_ended_at
            ):
                # Monitoring can cancel a setup outside entry hours. Keep it
                # available for the authoritative recheck within this cycle,
                # but never count it as entry-window coverage.
                continue
            started = _bucket_start(observation.cycle_received_at)
            key = (observation.trade_plan_id, observation.market_session, started)
            aggregate = self._buckets.get(key)
            if aggregate is None:
                aggregate = _Aggregate(
                    identity=observation,
                    started_at=started,
                    ended_at=started + BUCKET_DURATION,
                )
                self._buckets[key] = aggregate
            aggregate.observations.append((observation, cycle.health))

    def _flush_before(self, boundary: datetime) -> None:
        keys = sorted(
            (key for key, aggregate in self._buckets.items() if aggregate.ended_at <= boundary),
            key=lambda item: (item[2], str(item[0])),
        )
        failure: SQLAlchemyError | RuntimeError | ValueError | None = None
        for key in keys:
            aggregate = self._buckets[key]
            try:
                self._sink.append_bucket(_build_bucket(aggregate))
            except (SQLAlchemyError, RuntimeError, ValueError) as error:
                # Preserve failed evidence for retry, but do not let one bucket
                # prevent independent, valid buckets from being persisted.
                if failure is None:
                    failure = error
                continue
            del self._buckets[key]
        if failure is not None:
            raise failure


def _build_bucket(aggregate: _Aggregate) -> PlanExecutionObservationBucket:
    items = sorted(aggregate.observations, key=lambda item: item[0].cycle_received_at)
    observations = [item[0] for item in items]
    health = [item[1] for item in items]
    identity = aggregate.identity
    if any(
        (
            item.trade_plan_id,
            item.plan_decision_hash,
            item.strategy_id,
            item.strategy_version,
            item.symbol,
            item.market_session,
        )
        != (
            identity.trade_plan_id,
            identity.plan_decision_hash,
            identity.strategy_id,
            identity.strategy_version,
            identity.symbol,
            identity.market_session,
        )
        for item in observations
    ):
        raise ValueError("A bucket cannot combine different plan identities.")
    received = [item.cycle_received_at for item in observations]
    expected_starts = {
        max(item.expected_window_started_at, aggregate.started_at) for item in observations
    }
    expected_ends = {
        min(item.expected_window_ended_at, aggregate.ended_at) for item in observations
    }
    if len(expected_starts) != 1 or len(expected_ends) != 1:
        raise ValueError("A bucket changed its expected plan/session boundary.")
    expected_start = expected_starts.pop()
    expected_end = expected_ends.pop()
    if expected_start >= expected_end or any(
        not expected_start <= item.cycle_received_at < expected_end for item in observations
    ):
        raise ValueError("Observation is outside its expected plan/session bucket.")
    gaps = [
        (later - earlier).total_seconds()
        for earlier, later in zip(received, received[1:], strict=False)
    ]
    valid = [item for item in observations if item.valid_quote]
    quotes = [item.provider_quote_at for item in valid if item.provider_quote_at is not None]
    outcome_counts = Counter(item.outcome for item in observations)
    reason_counts = Counter(code for item in observations for code in item.reason_codes)
    gate_values = {
        "market_session_open": [item.market_session_open for item in observations],
        "data_eligible": [item.data_eligible for item in observations],
        "event_eligible": [item.event_eligible for item in observations],
        "research_eligible": [item.research_eligible for item in observations],
        "exposure_eligible": [item.exposure_eligible for item in observations],
        "kill_switch_disengaged": [item.kill_switch_disengaged for item in observations],
        "worker_healthy": [item.worker_healthy is True for item in health],
        "broker_healthy": [item.broker_healthy is True for item in health],
        "reconciliation_healthy": [item.reconciliation_healthy is True for item in health],
    }
    gate_counts = {name: sum(values) for name, values in gate_values.items()}
    reasons: list[str] = []
    if len(valid) != len(observations):
        reasons.append("QUOTE_COVERAGE_INCOMPLETE")
    if any(count != len(observations) for count in gate_counts.values()):
        reasons.append("EXECUTION_GATE_COVERAGE_INCOMPLETE")
    max_gap = max(gaps, default=0.0)
    if max_gap > MAX_BUCKET_RECEIVE_GAP_SECONDS:
        reasons.append("WORKER_OBSERVATION_GAP")
    if received[0] - expected_start > timedelta(
        seconds=MAX_BUCKET_RECEIVE_GAP_SECONDS
    ) or expected_end - received[-1] > timedelta(seconds=MAX_BUCKET_RECEIVE_GAP_SECONDS):
        reasons.append("WORKER_BUCKET_BOUNDARY_GAP")
    checkpoint_hashes = tuple(
        sorted({item.checkpoint_hash for item in health if item.checkpoint_hash is not None})
    )
    chain = "0" * 64
    for observation, item_health in items:
        chain = _canonical_hash(
            {
                "prior": chain,
                "observation": asdict(observation),
                "health": asdict(item_health),
            }
        )
    payload = {
        "trade_plan_id": str(identity.trade_plan_id),
        "plan_decision_hash": identity.plan_decision_hash,
        "strategy_id": identity.strategy_id,
        "strategy_version": identity.strategy_version,
        "symbol": identity.symbol,
        "market_session": identity.market_session.isoformat(),
        "bucket_started_at": aggregate.started_at.isoformat(),
        "bucket_ended_at": aggregate.ended_at.isoformat(),
        "expected_window_started_at": expected_start.isoformat(),
        "expected_window_ended_at": expected_end.isoformat(),
        "first_cycle_received_at": received[0].isoformat(),
        "last_cycle_received_at": received[-1].isoformat(),
        "first_provider_quote_at": quotes[0].isoformat() if quotes else None,
        "last_provider_quote_at": quotes[-1].isoformat() if quotes else None,
        "observation_count": len(observations),
        "valid_quote_count": len(valid),
        "max_receive_gap_seconds": str(Decimal(str(max_gap))),
        "minimum_bid": (
            str(min(item.bid for item in valid if item.bid is not None)) if valid else None
        ),
        "maximum_ask": (
            str(max(item.ask for item in valid if item.ask is not None)) if valid else None
        ),
        "minimum_last": str(min(item.last_trade for item in valid if item.last_trade is not None))
        if valid
        else None,
        "maximum_last": str(max(item.last_trade for item in valid if item.last_trade is not None))
        if valid
        else None,
        "outcome_counts": dict(sorted(outcome_counts.items())),
        "reason_counts": dict(sorted(reason_counts.items())),
        "gate_healthy_counts": gate_counts,
        "checkpoint_hashes": checkpoint_hashes,
        "observation_chain_hash": chain,
        "complete": not reasons,
        "reason_codes": reasons,
    }
    return PlanExecutionObservationBucket(
        trade_plan_id=identity.trade_plan_id,
        plan_decision_hash=identity.plan_decision_hash,
        strategy_id=identity.strategy_id,
        strategy_version=identity.strategy_version,
        symbol=identity.symbol,
        market_session=identity.market_session,
        bucket_started_at=aggregate.started_at,
        bucket_ended_at=aggregate.ended_at,
        expected_window_started_at=expected_start,
        expected_window_ended_at=expected_end,
        first_cycle_received_at=received[0],
        last_cycle_received_at=received[-1],
        first_provider_quote_at=quotes[0] if quotes else None,
        last_provider_quote_at=quotes[-1] if quotes else None,
        observation_count=len(observations),
        valid_quote_count=len(valid),
        max_receive_gap_seconds=Decimal(str(max_gap)),
        minimum_bid=min((item.bid for item in valid if item.bid is not None), default=None),
        maximum_ask=max((item.ask for item in valid if item.ask is not None), default=None),
        minimum_last=min(
            (item.last_trade for item in valid if item.last_trade is not None), default=None
        ),
        maximum_last=max(
            (item.last_trade for item in valid if item.last_trade is not None), default=None
        ),
        outcome_counts=dict(outcome_counts),
        reason_counts=dict(reason_counts),
        gate_healthy_counts=gate_counts,
        checkpoint_hashes=checkpoint_hashes,
        observation_chain_hash=chain,
        complete=not reasons,
        reason_codes=tuple(reasons),
        bucket_hash=_canonical_hash(payload),
    )


class PostgresPlanExecutionBucketSink:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def append_bucket(self, bucket: PlanExecutionObservationBucket) -> None:
        bucket_id = uuid.uuid5(EXECUTION_STARVATION_NAMESPACE, bucket.bucket_hash)
        values = asdict(bucket)
        values["id"] = bucket_id
        for key in (
            "outcome_counts",
            "reason_counts",
            "gate_healthy_counts",
            "checkpoint_hashes",
            "reason_codes",
        ):
            values[key] = _canonical_json(values[key])
        with self._factory.begin() as session:
            inserted = session.execute(
                text(
                    """
                    INSERT INTO paper_plan_execution_observation_buckets
                      (id, trade_plan_id, plan_decision_hash, strategy_id,
                       strategy_version, symbol, market_session, bucket_started_at,
                       bucket_ended_at, expected_window_started_at,
                       expected_window_ended_at, first_cycle_received_at,
                       last_cycle_received_at,
                       first_provider_quote_at, last_provider_quote_at,
                       observation_count, valid_quote_count, max_receive_gap_seconds,
                       minimum_bid, maximum_ask, minimum_last, maximum_last,
                       outcome_counts, reason_counts, gate_healthy_counts,
                       checkpoint_hashes, observation_chain_hash, bucket_hash,
                       complete, reason_codes, created_at)
                    VALUES
                      (:id, :trade_plan_id, :plan_decision_hash, :strategy_id,
                       :strategy_version, :symbol, :market_session, :bucket_started_at,
                       :bucket_ended_at, :expected_window_started_at,
                       :expected_window_ended_at, :first_cycle_received_at,
                       :last_cycle_received_at,
                       :first_provider_quote_at, :last_provider_quote_at,
                       :observation_count, :valid_quote_count, :max_receive_gap_seconds,
                       :minimum_bid, :maximum_ask, :minimum_last, :maximum_last,
                       CAST(:outcome_counts AS jsonb), CAST(:reason_counts AS jsonb),
                       CAST(:gate_healthy_counts AS jsonb), CAST(:checkpoint_hashes AS jsonb),
                       :observation_chain_hash, :bucket_hash, :complete,
                       CAST(:reason_codes AS jsonb), :created_at)
                    ON CONFLICT (trade_plan_id, market_session, bucket_started_at)
                    DO NOTHING
                    RETURNING id
                    """
                ),
                {**values, "created_at": datetime.now(UTC)},
            ).scalar_one_or_none()
            if inserted is not None:
                return
            else:
                existing = session.execute(
                    text(
                        "SELECT bucket_hash FROM paper_plan_execution_observation_buckets "
                        "WHERE trade_plan_id = :trade_plan_id "
                        "AND market_session = :market_session "
                        "AND bucket_started_at = :bucket_started_at"
                    ),
                    values,
                ).scalar_one_or_none()
                if existing != bucket.bucket_hash:
                    raise RuntimeError(
                        "Execution observation bucket conflicts with immutable evidence."
                    )


class PostgresExecutionDiagnosticFailureSink:
    """Persist one sanitized failure marker per type/hour without blocking trading."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def record(self, *, failure_code: str, observed_at: datetime) -> None:
        occurred_at = _aware(observed_at, "observed_at")
        if not failure_code or not failure_code.isascii() or len(failure_code) > 96:
            raise ValueError("Execution diagnostic failure code is invalid.")
        hour = occurred_at.replace(minute=0, second=0, microsecond=0)
        idempotency_key = f"execution-diagnostic-failure:{failure_code}:{hour.isoformat()}"
        event_id = uuid.uuid5(EXECUTION_STARVATION_NAMESPACE, idempotency_key)
        with self._factory.begin() as session:
            session.execute(
                text(
                    """
                    INSERT INTO audit_events
                      (id, actor, action, entity_type, entity_id, event_data,
                       occurred_at, idempotency_key)
                    VALUES
                      (:id, 'system:paper-worker',
                       'EXECUTION_DIAGNOSTIC_FAILED_CLOSED',
                       'paper_execution_diagnostic', :id,
                       CAST(:event_data AS jsonb), :occurred_at, :idempotency_key)
                    ON CONFLICT (idempotency_key) DO NOTHING
                    """
                ),
                {
                    "id": event_id,
                    "event_data": _canonical_json(
                        {
                            "failure_code": failure_code,
                            "promotable": False,
                            "paper_authority": False,
                            "live_authority": False,
                        }
                    ),
                    "occurred_at": occurred_at,
                    "idempotency_key": idempotency_key,
                },
            )


@dataclass(frozen=True, slots=True)
class ExecutionStarvationWindow:
    sessions: int
    complete_sessions: int
    published_plans: int
    entry_intents: int
    fills: int
    executable_observations: int
    terminal_observations: int
    incomplete_buckets: int


def classify_execution_starvation(window: ExecutionStarvationWindow) -> tuple[str, tuple[str, ...]]:
    """Classify only auditable activation scarcity; never grants promotion."""
    if window.entry_intents or window.fills or window.terminal_observations:
        return "NOT_STARVED", ("EXECUTION_ACTIVITY_OBSERVED",)
    reasons: list[str] = []
    if window.sessions not in {5, 10} or window.complete_sessions != window.sessions:
        reasons.append("EXECUTION_SESSION_COVERAGE_INCOMPLETE")
    if window.published_plans <= 0:
        reasons.append("EXECUTION_WINDOW_HAS_NO_PUBLISHED_PLAN")
    if window.incomplete_buckets:
        reasons.append("EXECUTION_BUCKET_COVERAGE_INCOMPLETE")
    if reasons:
        return "NOT_ASSESSABLE", tuple(reasons)
    if window.executable_observations:
        return "NOT_ASSESSABLE", ("EXECUTABLE_QUOTE_WITHOUT_ENTRY_INTENT",)
    return (
        "DAY5_DIAGNOSTIC" if window.sessions == 5 else "DAY10_STARVATION",
        ("PLAN_ACTIVATION_NOT_REACHED",),
    )


@dataclass(frozen=True, slots=True)
class _MarketSession:
    session_date: date
    open_at: datetime
    close_at: datetime


@dataclass(frozen=True, slots=True)
class _PlanWindow:
    trade_plan_id: uuid.UUID
    plan_decision_hash: str
    strategy_id: str
    strategy_version: str
    symbol: str
    valid_from: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class _StrategyIdentity:
    strategy_version_id: uuid.UUID
    strategy_id: str
    strategy_version: str
    parameter_hash: str


class PostgresExecutionStarvationAssessor:
    """Persist immutable 5/10-session activation-coverage assessments."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory
        self._last_assessed_key: tuple[uuid.UUID, date] | None = None

    def assess_and_persist(
        self,
        *,
        as_of: datetime,
        expected_strategy_id: str | None = None,
        expected_strategy_version: str | None = None,
    ) -> int:
        observed_at = _aware(as_of, "as_of")
        with self._factory.begin() as session:
            # Production owns the outer transaction and pins one coherent
            # snapshot. Integration tests may deliberately provide a savepoint
            # inside an already isolated rollback transaction.
            bound = session.get_bind()
            if not (isinstance(bound, Connection) and bound.in_transaction()):
                session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            identity = self._active_strategy_identity(session)
            if identity is None:
                return 0
            if (
                expected_strategy_id is not None and identity.strategy_id != expected_strategy_id
            ) or (
                expected_strategy_version is not None
                and identity.strategy_version != expected_strategy_version
            ):
                raise RuntimeError("Execution assessment strategy is not active Paper authority.")
            sessions = tuple(
                _MarketSession(
                    session_date=row.session_date,
                    open_at=_aware(row.open_at, "market open"),
                    close_at=_aware(row.close_at, "market close"),
                )
                for row in session.execute(
                    text(
                        """
                        SELECT session_date, open_at, close_at
                        FROM market_sessions
                        WHERE close_at <= :settled_through
                        ORDER BY session_date DESC
                        LIMIT 10
                        """
                    ),
                    {"settled_through": observed_at - ASSESSMENT_SETTLEMENT_DELAY},
                )
            )
            if len(sessions) < 5:
                return 0
            latest_session = sessions[0].session_date
            cache_key = (identity.strategy_version_id, latest_session)
            if self._last_assessed_key == cache_key:
                return 0
            ordered = tuple(reversed(sessions))
            created = 0
            for size in (5, 10):
                if len(ordered) >= size:
                    created += self._persist_window(
                        session,
                        identity=identity,
                        sessions=ordered[-size:],
                        created_at=observed_at,
                    )
            self._last_assessed_key = cache_key
            return created

    @staticmethod
    def _active_strategy_identity(session: Session) -> _StrategyIdentity | None:
        row = (
            session.execute(
                text(
                    """
                    SELECT activation.action, activation.paper_authority,
                           activation.live_authority,
                           strategy.id AS strategy_version_id,
                           strategy.strategy_id, strategy.version,
                           strategy.parameter_hash,
                           parameters.parameter_hash AS stored_parameter_hash
                    FROM paper_strategy_activation_events activation
                    JOIN strategy_versions strategy
                      ON strategy.id = activation.strategy_version_id
                    JOIN strategy_parameter_sets parameters
                      ON parameters.strategy_version_id = strategy.id
                    ORDER BY activation.occurred_at DESC, activation.id DESC
                    LIMIT 1
                    """
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        if row["action"] == "FROZEN":
            if row["paper_authority"] is not False or row["live_authority"] is not False:
                raise RuntimeError("Frozen Paper strategy authority is inconsistent.")
            return None
        parameter_hash = str(row["parameter_hash"])
        if (
            row["action"] not in {"BASELINE", "PROMOTED", "EXPERIMENTAL", "ROLLED_BACK"}
            or row["paper_authority"] is not True
            or row["live_authority"] is not False
            or parameter_hash != str(row["stored_parameter_hash"])
            or len(parameter_hash) != 64
            or any(character not in "0123456789abcdef" for character in parameter_hash)
        ):
            raise RuntimeError("Active Paper strategy authority is inconsistent.")
        return _StrategyIdentity(
            strategy_version_id=row["strategy_version_id"],
            strategy_id=str(row["strategy_id"]),
            strategy_version=str(row["version"]),
            parameter_hash=parameter_hash,
        )

    def _persist_window(
        self,
        session: Session,
        *,
        identity: _StrategyIdentity,
        sessions: tuple[_MarketSession, ...],
        created_at: datetime,
    ) -> int:
        # A settled window is an immutable assessment made with the facts and
        # rules available at creation. A restart (including a rules deployment)
        # must validate that snapshot, not replace it with a new interpretation.
        if self._persisted_window_exists(session, identity=identity, sessions=sessions):
            return 0
        plans = tuple(
            _PlanWindow(
                trade_plan_id=row.id,
                plan_decision_hash=str(row.decision_hash),
                strategy_id=str(row.strategy_id),
                strategy_version=str(row.strategy_version),
                symbol=str(row.symbol),
                valid_from=_aware(row.valid_from, "plan valid_from"),
                expires_at=_aware(row.expires_at, "plan expires_at"),
            )
            for row in session.execute(
                text(
                    """
                    SELECT plan.id, plan.decision_hash, plan.valid_from,
                           plan.expires_at, strategy.strategy_id,
                           strategy.version AS strategy_version,
                           instrument.symbol
                    FROM trade_plans plan
                    JOIN signals signal ON signal.id = plan.signal_id
                    JOIN strategy_versions strategy
                      ON strategy.id = signal.strategy_version_id
                    JOIN instruments instrument
                      ON instrument.id = signal.instrument_id
                    WHERE plan.portfolio = 'CHAMPION_PAPER'
                      AND strategy.id = :strategy_version_id
                      AND strategy.strategy_id = :strategy_id
                      AND strategy.version = :strategy_version
                      AND plan.valid_from < :window_end
                      AND plan.expires_at > :window_start
                    ORDER BY plan.id
                    """
                ),
                {
                    "strategy_version_id": identity.strategy_version_id,
                    "strategy_id": identity.strategy_id,
                    "strategy_version": identity.strategy_version,
                    "window_start": sessions[0].open_at,
                    "window_end": sessions[-1].close_at,
                },
            )
        )
        plan_ids = tuple(plan.trade_plan_id for plan in plans)
        bucket_rows: tuple[Mapping[str, object], ...] = ()
        entry_intents = 0
        fills = 0
        activity_hashes: set[str] = set()
        if plan_ids:
            bucket_rows = tuple(
                dict(row)
                for row in session.execute(
                    text(
                        """
                        SELECT trade_plan_id, plan_decision_hash, strategy_id,
                               strategy_version, symbol, market_session, bucket_started_at,
                               expected_window_started_at, expected_window_ended_at,
                               complete, outcome_counts, bucket_hash
                        FROM paper_plan_execution_observation_buckets
                        WHERE trade_plan_id = ANY(:plan_ids)
                          AND market_session BETWEEN :first_session AND :last_session
                        ORDER BY market_session, trade_plan_id, bucket_started_at
                        """
                    ),
                    {
                        "plan_ids": list(plan_ids),
                        "first_session": sessions[0].session_date,
                        "last_session": sessions[-1].session_date,
                    },
                ).mappings()
            )
            activity_rows = tuple(
                session.execute(
                    text(
                        """
                        SELECT intent.id AS intent_id, intent.request_hash,
                               fill.id AS fill_id, fill.content_hash AS fill_hash
                        FROM order_intents intent
                        LEFT JOIN paper_fill_observations fill
                          ON fill.order_intent_id = intent.id
                        WHERE intent.trade_plan_id = ANY(:plan_ids)
                          AND intent.purpose = 'ENTRY'
                        """
                    ),
                    {"plan_ids": list(plan_ids)},
                ).mappings()
            )
            intent_ids = {row["intent_id"] for row in activity_rows}
            fill_ids = {row["fill_id"] for row in activity_rows if row["fill_id"] is not None}
            entry_intents = len(intent_ids)
            fills = len(fill_ids)
            activity_hashes = {
                _canonical_hash(
                    {
                        "intent_id": str(row["intent_id"]),
                        "request_hash": str(row["request_hash"]),
                        "fill_id": str(row["fill_id"]) if row["fill_id"] is not None else None,
                        "fill_hash": (
                            str(row["fill_hash"]) if row["fill_hash"] is not None else None
                        ),
                    }
                )
                for row in activity_rows
            }

        rows_by_key = {
            (
                row["trade_plan_id"],
                row["market_session"],
                _aware(cast(datetime, row["bucket_started_at"]), "bucket start"),
            ): row
            for row in bucket_rows
        }
        source_hashes: set[str] = set()
        incomplete_buckets = 0
        complete_sessions = 0
        published_plan_sessions = 0
        executable = 0
        terminal = 0
        for market_session in sessions:
            session_plans = tuple(
                (plan, window)
                for plan in plans
                for window in (entry_session_window(
                    valid_from=plan.valid_from, expires_at=plan.expires_at,
                    session_date=market_session.session_date,
                    open_at=market_session.open_at, close_at=market_session.close_at,
                ),)
                if window[0] < window[1]
            )
            if not session_plans:
                continue
            published_plan_sessions += 1
            session_complete = True
            for plan, (expected_start, expected_end) in session_plans:
                bucket_start = _bucket_start(expected_start)
                while bucket_start < expected_end:
                    clipped_start = max(expected_start, bucket_start)
                    clipped_end = min(expected_end, bucket_start + BUCKET_DURATION)
                    row = rows_by_key.get(
                        (plan.trade_plan_id, market_session.session_date, bucket_start)
                    )
                    if (
                        row is None
                        or str(row["plan_decision_hash"]) != plan.plan_decision_hash
                        or str(row["strategy_id"]) != plan.strategy_id
                        or str(row["strategy_version"]) != plan.strategy_version
                        or str(row["symbol"]) != plan.symbol
                        or not bool(row["complete"])
                        or _aware(
                            cast(datetime, row["expected_window_started_at"]),
                            "expected start",
                        )
                        != clipped_start
                        or _aware(
                            cast(datetime, row["expected_window_ended_at"]),
                            "expected end",
                        )
                        != clipped_end
                    ):
                        incomplete_buckets += 1
                        session_complete = False
                    else:
                        source_hashes.add(str(row["bucket_hash"]))
                        outcomes = row["outcome_counts"]
                        if not isinstance(outcomes, dict):
                            incomplete_buckets += 1
                            session_complete = False
                        else:
                            executable += int(outcomes.get("ELIGIBLE", 0))
                            terminal += int(outcomes.get("CANCEL", 0))
                    bucket_start += BUCKET_DURATION
            complete_sessions += int(session_complete)

        window = ExecutionStarvationWindow(
            sessions=len(sessions),
            complete_sessions=complete_sessions,
            published_plans=published_plan_sessions,
            entry_intents=entry_intents,
            fills=fills,
            executable_observations=executable,
            terminal_observations=terminal,
            incomplete_buckets=incomplete_buckets,
        )
        status, reasons = classify_execution_starvation(window)
        if status in {"DAY5_DIAGNOSTIC", "DAY10_STARVATION"} and self._episode_notice_exists(
            session,
            identity=identity,
            status=status,
        ):
            return 0
        metrics = asdict(window)
        payload = {
            "strategy_version_id": str(identity.strategy_version_id),
            "strategy_id": identity.strategy_id,
            "strategy_version": identity.strategy_version,
            "parameter_hash": identity.parameter_hash,
            "window_ended_on": sessions[-1].session_date.isoformat(),
            "window_sessions": len(sessions),
            "status": status,
            "reason_codes": reasons,
            "metrics": metrics,
            "source_plan_hashes": tuple(sorted(plan.plan_decision_hash for plan in plans)),
            "source_bucket_hashes": tuple(sorted(source_hashes)),
            "source_activity_hashes": tuple(sorted(activity_hashes)),
            "complete": status != "NOT_ASSESSABLE",
            "promotable": False,
            "paper_authority": False,
            "live_authority": False,
        }
        evidence_hash = _canonical_hash(payload)
        values = {
            "id": uuid.uuid5(EXECUTION_STARVATION_NAMESPACE, evidence_hash),
            "strategy_version_id": identity.strategy_version_id,
            "strategy_id": identity.strategy_id,
            "strategy_version": identity.strategy_version,
            "parameter_hash": identity.parameter_hash,
            "window_ended_on": sessions[-1].session_date,
            "window_sessions": len(sessions),
            "status": status,
            "reason_codes": _canonical_json(reasons),
            "metrics": _canonical_json(metrics),
            "source_plan_hashes": _canonical_json(
                tuple(sorted(plan.plan_decision_hash for plan in plans))
            ),
            "source_hashes": _canonical_json(tuple(sorted(source_hashes))),
            "source_activity_hashes": _canonical_json(tuple(sorted(activity_hashes))),
            "evidence_hash": evidence_hash,
            "complete": status != "NOT_ASSESSABLE",
            "created_at": created_at,
        }
        inserted = session.execute(
            text(
                """
                INSERT INTO paper_execution_starvation_assessments
                  (id, strategy_version_id, strategy_id, strategy_version,
                   parameter_hash, window_ended_on,
                   window_sessions, status, reason_codes, metrics,
                   source_plan_hashes, source_bucket_hashes,
                   source_activity_hashes, evidence_hash, complete, promotable,
                   paper_authority, live_authority, created_at)
                VALUES
                  (:id, :strategy_version_id, :strategy_id, :strategy_version,
                   :parameter_hash, :window_ended_on,
                   :window_sessions, :status, CAST(:reason_codes AS jsonb),
                   CAST(:metrics AS jsonb), CAST(:source_plan_hashes AS jsonb),
                   CAST(:source_hashes AS jsonb),
                   CAST(:source_activity_hashes AS jsonb),
                   :evidence_hash, :complete, false, false, false, :created_at)
                ON CONFLICT (evidence_hash) DO NOTHING
                RETURNING id
                """
            ),
            values,
        ).scalar_one_or_none()
        if inserted is not None:
            return 1
        existing = session.execute(
            text(
                """
                SELECT evidence_hash
                FROM paper_execution_starvation_assessments
                WHERE strategy_id = :strategy_id
                  AND strategy_version = :strategy_version
                  AND window_ended_on = :window_ended_on
                  AND window_sessions = :window_sessions
                """
            ),
            values,
        ).scalar_one_or_none()
        if existing != evidence_hash:
            raise RuntimeError("Execution-starvation assessment evidence changed.")
        return 0

    @staticmethod
    def _persisted_window_exists(
        session: Session,
        *,
        identity: _StrategyIdentity,
        sessions: tuple[_MarketSession, ...],
    ) -> bool:
        row = session.execute(
            text(
                """
                SELECT * FROM paper_execution_starvation_assessments
                WHERE strategy_id = :strategy_id
                  AND strategy_version = :strategy_version
                  AND window_ended_on = :window_ended_on
                  AND window_sessions = :window_sessions
                """
            ),
            {
                "strategy_id": identity.strategy_id,
                "strategy_version": identity.strategy_version,
                "window_ended_on": sessions[-1].session_date,
                "window_sessions": len(sessions),
            },
        ).mappings().one_or_none()
        if row is None:
            return False
        payload = {
            key: row[key]
            for key in (
                "strategy_id", "strategy_version", "parameter_hash",
                "window_sessions", "status", "reason_codes", "metrics",
                "source_plan_hashes", "source_bucket_hashes", "source_activity_hashes",
                "complete", "promotable", "paper_authority", "live_authority",
            )
        }
        payload["strategy_version_id"] = str(row["strategy_version_id"])
        payload["window_ended_on"] = row["window_ended_on"].isoformat()
        evidence_hash = _canonical_hash(payload)
        if (
            row["strategy_version_id"] != identity.strategy_version_id
            or row["parameter_hash"] != identity.parameter_hash
            or row["evidence_hash"] != evidence_hash
            or row["id"] != uuid.uuid5(EXECUTION_STARVATION_NAMESPACE, evidence_hash)
            or row["promotable"] is not False
            or row["paper_authority"] is not False
            or row["live_authority"] is not False
        ):
            raise RuntimeError("Persisted execution-starvation assessment is inconsistent.")
        return True

    @staticmethod
    def _episode_notice_exists(
        session: Session,
        *,
        identity: _StrategyIdentity,
        status: str,
    ) -> bool:
        return bool(
            session.execute(
                text(
                    """
                    WITH latest_reset AS (
                      SELECT max(window_ended_on) AS reset_on
                      FROM paper_execution_starvation_assessments
                      WHERE strategy_version_id = :strategy_version_id
                        AND status IN ('NOT_STARVED', 'NOT_ASSESSABLE')
                    )
                    SELECT EXISTS (
                      SELECT 1
                      FROM paper_execution_starvation_assessments assessment,
                           latest_reset
                      WHERE assessment.strategy_version_id = :strategy_version_id
                        AND assessment.status = :status
                        AND (
                          latest_reset.reset_on IS NULL
                          OR assessment.window_ended_on > latest_reset.reset_on
                        )
                    )
                    """
                ),
                {
                    "strategy_version_id": identity.strategy_version_id,
                    "status": status,
                },
            ).scalar_one()
        )
