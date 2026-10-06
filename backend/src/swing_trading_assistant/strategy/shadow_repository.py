"""PostgreSQL boundary for prospective, non-executable Shadow Challengers."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.execution.paper import ActivationObservation, PaperExecutionGates
from swing_trading_assistant.execution.paper_exit import (
    EntryFillFact,
    PaperExit,
    PaperExitCommand,
    PaperExitCommandKind,
    PaperExitPhase,
)
from swing_trading_assistant.planning import ExitLifecycle, PaperTradePlan
from swing_trading_assistant.planning.champion import plan_snapshot
from swing_trading_assistant.portfolio_policy import PortfolioPolicyEvidence
from swing_trading_assistant.strategy.champion_v1 import Regime
from swing_trading_assistant.strategy.exit_policy import TRAILING_V2_POLICY
from swing_trading_assistant.strategy.paper_autopilot import CORE_SYMBOL, core_only_return
from swing_trading_assistant.strategy.shadow_challenger import (
    CALENDAR_COVERAGE_INSUFFICIENT,
    LEGACY_CALENDAR_LOOKAHEAD_SESSIONS,
    LEGACY_HOLDOUT_SESSIONS,
    LEGACY_LIFECYCLE_VERSION,
    LEGACY_MINIMUM_CALENDAR_SESSIONS,
    PRODUCTION_PLANNING_POLICY_HASH,
    PRODUCTION_RISK_ENVELOPE_HASH,
    FrozenShadowProgram,
    ShadowCohort,
    ShadowCycleCursor,
    ShadowEquityPoint,
    ShadowEvaluation,
    ShadowIntervalSettlementFacts,
    ShadowLifecycle,
    ShadowNomination,
    ShadowNominationDeferred,
    ShadowOutcome,
    ShadowPendingSettlement,
    ShadowPlan,
    ShadowPlanningCommitments,
    ShadowPlanningRun,
    ShadowPlanState,
    ShadowPromotionAssessment,
    ShadowPromotionContext,
    ShadowRawCycleFacts,
    ShadowValuationMark,
    ShadowValuationRequest,
    apply_shadow_observation,
    capture_shadow_cycle_observation,
    nominate_shadow_program,
    shadow_canonical_json,
    shadow_planning_run_id,
)
from swing_trading_assistant.strategy.shadow_generation import GenerationCalendar
from swing_trading_assistant.strategy.shadow_generation_closures import (
    ClosureEvidence,
    GenerationClosure,
    closed_dates,
)
from swing_trading_assistant.strategy.shadow_generation_manifest import (
    GenerationManifest,
    GenerationRegistration,
)
from swing_trading_assistant.strategy.shadow_generation_store import (
    generation_registered,
    load_generation_calendar,
    load_generation_closures,
    load_open_generation_programs,
    lock_strategy_generations,
    open_generation_ids,
    record_exchange_closure,
    register_generation,
    stop_generation,
)

if TYPE_CHECKING:
    from swing_trading_assistant.strategy.shadow_generation_reads import GenerationMarketSource

# One historical point pairs each plan row with its latest effective lifecycle row.
type _EquityPlanState = tuple[Mapping[str, Any], Mapping[str, Any] | None]
type _EquityPointStates = dict[datetime, tuple[_EquityPlanState, ...]]


# N-09 (W-05b): a frozen date with a confirmed full-exchange closure of the
# plan's own generation, recorded by the observation's evidence cutoff, consumes
# no hold session and is not an expected completed close. ``market_sessions``
# is upsert-only, so a date that was a scheduled session when stored keeps its
# row after an unscheduled closure; without this the lifecycle clocks would
# count it. Legacy (v1) plans have no generation: their clocks are unchanged.
def _not_confirmed_closed(column: str) -> str:
    return f"""NOT EXISTS (
      SELECT 1 FROM paper_shadow_generation_closures closure
      JOIN paper_shadow_challenger_programs closed_program
        ON closed_program.generation_id = closure.generation_id
      JOIN paper_shadow_challenger_plans closed_plan
        ON closed_plan.program_id = closed_program.id
      WHERE closed_plan.id = :plan_id AND closure.session_date = {column}
        AND closure.recorded_at <= :evidence_cutoff_at
    )"""


# Evidence-volume-only blockers (see shadow_challenger.shadow_nominable_reasons,
# which re-checks the evidence mode in Python before freezing a program).
NOMINABLE_REASON_CODES_SQL = """(
  jsonb_array_length({codes}) > 0
  AND NOT EXISTS (
    SELECT 1 FROM jsonb_array_elements_text({codes}) code
    WHERE code NOT LIKE 'INSUFFICIENT\\_%'
      AND code NOT IN ('EXECUTION_DIAGNOSTIC_REPLAY_NON_PROMOTABLE',
                       'EARLY_DIAGNOSTIC_REPLAY_NON_PROMOTABLE',
                       'BOUNDED_RESEARCH_REPLAY_NON_PROMOTABLE',
                       'CONDITIONAL_EXIT_RESEARCH_ONLY_INTRADAY_EVENT_VALIDATION_REQUIRED'))
  AND (SELECT count(*) FROM jsonb_array_elements_text({codes}) code
       WHERE code LIKE '%\\_REPLAY\\_NON\\_PROMOTABLE') = 1
)"""


# Non-zero items in the latest CHAMPION_PAPER checkpoint's position snapshot.
# portfolios.portfolio_key is unique, so one uncorrelated LIMIT 1 picks that
# checkpoint once. A correlated "checkpoint.id = (latest for this portfolio)"
# filter re-sorted every checkpoint for each snapshot item row (production
# 2026-10-02: ~176k items x ~35k checkpoints held the governor's first cycle).
CHAMPION_OPEN_POSITION_COUNT_SQL = """
SELECT count(*) FROM paper_position_snapshot_items item
WHERE item.quantity <> 0
  AND item.snapshot_id = (
    SELECT checkpoint.position_snapshot_id
    FROM paper_broker_checkpoints checkpoint
    JOIN portfolios portfolio ON portfolio.id=checkpoint.portfolio_id
    WHERE portfolio.portfolio_key='CHAMPION_PAPER'
    ORDER BY checkpoint.broker_observed_at DESC, checkpoint.id DESC
    LIMIT 1)
"""

@dataclass(frozen=True, slots=True)
class QualifiedShadowPromotion:
    program: FrozenShadowProgram
    assessment_id: uuid.UUID
    assessment: ShadowPromotionAssessment
    # None for a shadow-generation-v2 program (registered by its manifest).
    source_trial_id: uuid.UUID | None
    hypothesis_id: uuid.UUID | None


def _json(value: object) -> str:
    return shadow_canonical_json(value)


def _json_datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise ValueError("Shadow JSON timestamp is malformed.")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Shadow JSON timestamp must be timezone-aware.")
    return parsed.astimezone(UTC)


def _equity_point_plan_states(
    *,
    program: FrozenShadowProgram,
    evidence_cutoff: datetime,
    market_rows: tuple[Mapping[str, Any], ...],
    plan_rows: tuple[Mapping[str, Any], ...],
    event_rows: tuple[Mapping[str, Any], ...],
    observation_rows: tuple[Mapping[str, Any], ...],
) -> _EquityPointStates:
    """Share exact historical portfolio points between mark collection and replay."""
    events_by_plan: dict[uuid.UUID, list[tuple[datetime, Mapping[str, Any]]]] = {}
    cutoffs = {
        program.frozen_at,
        evidence_cutoff,
        *(row["close_at"] for row in market_rows),
        *(row["evidence_cutoff_at"] for row in observation_rows),
    }
    for event in event_rows:
        if event["occurred_at"] > evidence_cutoff:
            continue
        data = event["event_data"]
        if not isinstance(data, Mapping):
            raise ValueError("Shadow equity lifecycle evidence is malformed.")
        raw_cutoff = data.get("last_evidence_cutoff_at")
        effective_at = event["occurred_at"] if raw_cutoff is None else _json_datetime(raw_cutoff)
        events_by_plan.setdefault(event["shadow_plan_id"], []).append((effective_at, event))
        if event["state"] in {"OPEN", "REDUCED", "CLOSED"}:
            cutoffs.add(effective_at)
    result: _EquityPointStates = {}
    for point_at in sorted(
        point for point in cutoffs if program.frozen_at <= point <= evidence_cutoff
    ):
        point_plans: list[_EquityPlanState] = []
        for plan in plan_rows:
            if plan["created_at"] > point_at:
                continue
            available = (
                (effective_at, event)
                for effective_at, event in events_by_plan.get(plan["id"], ())
                if effective_at <= point_at
            )
            latest = max(
                available,
                key=lambda item: (item[0], item[1]["sequence"]),
                default=None,
            )
            point_plans.append((plan, None if latest is None else latest[1]))
        result[point_at] = tuple(point_plans)
    return result


def _validated_valuation_mark(
    row: Mapping[str, Any],
    *,
    program: FrozenShadowProgram,
    evidence_cutoff: datetime,
) -> ShadowValuationMark:
    """Decode typed or JSON evidence and recheck its immutable identity."""
    mark = ShadowValuationMark(
        program_id=uuid.UUID(str(row["program_id"])),
        instrument_id=uuid.UUID(str(row["instrument_id"])),
        symbol=str(row["symbol"]),
        point_at=_json_datetime(row["point_at"]),
        price=Decimal(str(row["price"])),
        trade_at=_json_datetime(row["trade_at"]),
        requested_start=_json_datetime(row["requested_start"]),
        requested_end=_json_datetime(row["requested_end"]),
        provider=str(row["provider"]),
        feed=str(row["feed"]),
        page_hashes=tuple(row["page_hashes"]),
        source_hash=str(row["source_hash"]),
        queried_at=_json_datetime(row["queried_at"]),
    )
    if (
        mark.program_id != program.id
        or mark.queried_at > evidence_cutoff
        or mark.mark_hash != row["mark_hash"]
    ):
        raise ValueError("Shadow valuation identity, cutoff or hash mismatch.")
    return mark


def _build_equity_curves(
    *,
    program: FrozenShadowProgram,
    evidence_cutoff: datetime,
    market_rows: tuple[Mapping[str, Any], ...],
    plan_rows: tuple[Mapping[str, Any], ...],
    event_rows: tuple[Mapping[str, Any], ...],
    observation_rows: tuple[Mapping[str, Any], ...],
    mark_rows: tuple[Mapping[str, Any], ...],
    valuation_rows: tuple[Mapping[str, Any], ...] = (),
) -> tuple[tuple[ShadowEquityPoint, ...], tuple[ShadowEquityPoint, ...]]:
    """Calculate paired point-in-time cohort equity from immutable sources."""
    market_by_close = {row["close_at"]: row for row in market_rows}
    try:
        point_plans = _equity_point_plan_states(
            program=program,
            evidence_cutoff=evidence_cutoff,
            market_rows=market_rows,
            plan_rows=plan_rows,
            event_rows=event_rows,
            observation_rows=observation_rows,
        )
    except ValueError:
        return (), ()
    if len(point_plans) < 2:
        return (), ()
    observations: dict[tuple[uuid.UUID, datetime], Mapping[str, Any]] = {}
    for row in observation_rows:
        key = (row["shadow_plan_id"], row["evidence_cutoff_at"])
        if key in observations:
            return (), ()
        observations[key] = row
    marks = {(row["instrument_id"], row["session_date"]): row for row in mark_rows}
    try:
        valuations = {
            (uuid.UUID(str(row["instrument_id"])), _json_datetime(row["point_at"])): row
            for row in valuation_rows
        }
    except (KeyError, TypeError, ValueError):
        return (), ()
    if len(valuations) != len(valuation_rows):
        return (), ()

    def curve_for(cohort: ShadowCohort) -> tuple[ShadowEquityPoint, ...]:
        curve: list[ShadowEquityPoint] = [
            ShadowEquityPoint(
                observed_at=program.frozen_at,
                equity=program.initial_equity,
                source_hash=program.initial_checkpoint_hash,
            )
        ]
        for point_at, states in point_plans.items():
            if point_at == program.frozen_at:
                continue
            realized_pnl = Decimal("0")
            unrealized_pnl = Decimal("0")
            components: list[dict[str, object]] = []
            session_row = market_by_close.get(point_at)
            for plan, event in states:
                if plan["cohort"] != cohort.value:
                    continue
                state = "WAITING" if event is None else str(event["state"])
                event_hash = None if event is None else str(event["event_hash"])
                event_data = {} if event is None else event["event_data"]
                if not isinstance(event_data, Mapping):
                    return ()
                if state == "INCOMPLETE":
                    return ()
                plan_realized = Decimal(str(event_data.get("realized_pnl", "0")))
                if state in {"OPEN", "REDUCED", "CLOSED"}:
                    realized_pnl += plan_realized
                component: dict[str, object] = {
                    "plan_id": str(plan["id"]),
                    "state": state,
                    "event_hash": event_hash,
                    "realized_pnl": plan_realized,
                }
                if state in {"OPEN", "REDUCED"}:
                    entry_price_raw = event_data.get("entry_price")
                    remaining_raw = event_data.get("remaining_quantity")
                    if entry_price_raw is None or remaining_raw is None:
                        return ()
                    entry_price = Decimal(str(entry_price_raw))
                    remaining = int(remaining_raw)
                    exact_observation = observations.get((plan["id"], point_at))
                    observation_hash: object = None
                    interval_evidence_hash: object = None
                    if session_row is not None:
                        if (
                            exact_observation is None
                            or exact_observation["interval_complete"] is not True
                            or exact_observation["interval_evidence_hash"] is None
                        ):
                            return ()
                        mark = marks.get((plan["instrument_id"], session_row["session_date"]))
                        if mark is None:
                            return ()
                        mark_price = Decimal(str(mark["close"]))
                        mark_hash = str(mark["raw_content_hash"])
                        mark_source_at = mark["source_at"]
                    elif exact_observation is not None:
                        activation = exact_observation["activation_snapshot"]
                        if not isinstance(activation, Mapping):
                            return ()
                        mark_price = Decimal(str(activation["last_trade"]))
                        mark_hash = str(exact_observation["observation_hash"])
                        mark_source_at = activation["last_trade_at"]
                    else:
                        # An unrelated plan may change at a different second.
                        # Its portfolio point needs an actual historical price,
                        # never a carried mark from a previous 16-minute cycle.
                        valuation = valuations.get((plan["instrument_id"], point_at))
                        if valuation is None:
                            return ()
                        try:
                            validated = _validated_valuation_mark(
                                valuation, program=program, evidence_cutoff=evidence_cutoff
                            )
                        except (ArithmeticError, KeyError, TypeError, ValueError):
                            return ()
                        if validated.symbol != plan.get("symbol", validated.symbol):
                            return ()
                        mark_price = validated.price
                        mark_hash = validated.mark_hash
                        mark_source_at = validated.trade_at
                    if exact_observation is not None:
                        observation_hash = exact_observation["observation_hash"]
                        interval_evidence_hash = exact_observation["interval_evidence_hash"]
                    unrealized_pnl += Decimal(remaining) * (mark_price - entry_price)
                    component.update(
                        {
                            "entry_price": entry_price,
                            "remaining_quantity": remaining,
                            "mark_price": mark_price,
                            "mark_hash": mark_hash,
                            "mark_source_at": mark_source_at,
                            "observation_hash": observation_hash,
                            "interval_evidence_hash": interval_evidence_hash,
                        }
                    )
                components.append(component)
            equity = program.initial_equity + realized_pnl + unrealized_pnl
            if not equity.is_finite() or equity <= 0:
                return ()
            point_hash = _hash_json(
                {
                    "program_hash": program.program_hash,
                    "cohort": cohort.value,
                    "observed_at": point_at,
                    "initial_checkpoint_hash": program.initial_checkpoint_hash,
                    "components": components,
                    "equity": equity,
                }
            )
            curve.append(
                ShadowEquityPoint(
                    observed_at=point_at,
                    equity=equity,
                    source_hash=point_hash,
                )
            )
        return tuple(curve)

    return curve_for(ShadowCohort.BASE), curve_for(ShadowCohort.CHALLENGER)


def _activation_from_snapshot(value: Mapping[str, Any]) -> ActivationObservation:
    return ActivationObservation(
        source=str(value["source"]),
        symbol=str(value["symbol"]),
        feed=str(value["feed"]),
        observed_at=_json_datetime(value["observed_at"]),
        last_trade=Decimal(str(value["last_trade"])),
        bid=Decimal(str(value["bid"])),
        ask=Decimal(str(value["ask"])),
        last_trade_at=_json_datetime(value["last_trade_at"]),
        quote_at=_json_datetime(value["quote_at"]),
        regular_session_open=bool(value["regular_session_open"]),
        quote_conditions=tuple(str(item) for item in value["quote_conditions"]),
        trade_conditions=tuple(str(item) for item in value["trade_conditions"]),
    )


def _entry_interval_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Decode immutable entry evidence; pre-0028 rows retain empty interval facts."""
    snapshot = row.get("entry_interval_snapshot", {})
    if not isinstance(snapshot, Mapping):
        raise ValueError("Stored Shadow entry interval is malformed.")
    values = dict(snapshot)
    expected = {
        key for key in ShadowRawCycleFacts.__dataclass_fields__ if key.startswith("interval_")
    }
    if values and set(values) != expected:
        raise ValueError("Stored Shadow entry interval fields are incomplete.")
    for key in ("interval_started_at", "interval_ended_at", "interval_min_ask_at"):
        if key in values:
            values[key] = _json_datetime(values[key])
    for key in ("interval_low_trade", "interval_min_ask"):
        if key in values:
            values[key] = Decimal(str(values[key]))
    for key in ("interval_page_hashes", "interval_event_hashes"):
        if key in values:
            values[key] = tuple(values[key])
    return values


def _valuation_snapshot_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    snapshot = row["mark_snapshot"]
    if not isinstance(snapshot, Mapping) or any(
        str(snapshot.get(key)) != str(row[key]) for key in ("program_id", "instrument_id")
    ):
        raise ValueError("Shadow valuation identity differs from its stored snapshot.")
    if any(_json_datetime(snapshot.get(key)) != row[key] for key in ("point_at", "queried_at")):
        raise ValueError("Shadow valuation timestamps differ from their stored snapshot.")
    if row["id"] != uuid.uuid5(uuid.NAMESPACE_URL, row["mark_hash"]):
        raise ValueError("Shadow valuation identifier differs from its evidence hash.")
    return {**snapshot, "mark_hash": row["mark_hash"]}


def _facts_from_raw_row(row: Mapping[str, Any]) -> ShadowRawCycleFacts:
    activation = row["activation_snapshot"]
    gates = row["gate_snapshot"]
    health = row["health_snapshot"]
    if not all(isinstance(value, Mapping) for value in (activation, gates, health)):
        raise RuntimeError("Stored Shadow realtime cycle snapshot is malformed.")
    return ShadowRawCycleFacts(
        market_session=row["market_session"],
        regular_window_started_at=row["regular_window_started_at"],
        regular_window_ended_at=row["regular_window_ended_at"],
        evidence_cutoff_at=row["evidence_cutoff_at"],
        received_at=row["captured_at"],
        activation=_activation_from_snapshot(activation),
        gates=PaperExecutionGates(**dict(gates)),
        worker_healthy=bool(health["worker"]),
        broker_healthy=bool(health["broker"]),
        reconciliation_healthy=bool(health["reconciliation"]),
        checkpoint_hash=str(row["checkpoint_hash"]),
        event_snapshot_current=bool(row["event_snapshot_current"]),
        mandatory_event_exit_due=bool(row["mandatory_event_exit_due"]),
        event_snapshot_source_at=row["event_snapshot_source_at"],
        event_snapshot_hash=row["event_snapshot_hash"],
        **_entry_interval_from_row(row),
    )


def _pending_from_raw_row(row: Mapping[str, Any]) -> ShadowPendingSettlement:
    return ShadowPendingSettlement(
        id=row["id"],
        plan_id=row["shadow_plan_id"],
        sequence=int(row["sequence"]),
        previous_raw_cycle_hash=row["previous_raw_cycle_hash"],
        raw_cycle_hash=str(row["raw_cycle_hash"]),
        facts=_facts_from_raw_row(row),
    )


@dataclass(frozen=True, slots=True)
class _RawCycleReference:
    id: uuid.UUID
    raw_cycle_hash: str


def _append_raw_cycle(
    session: Session,
    *,
    plan: ShadowPlan,
    lifecycle: ShadowLifecycle,
    lifecycle_event_hash: str | None,
    facts: ShadowRawCycleFacts,
) -> _RawCycleReference:
    if facts.interval_complete and lifecycle.state is not ShadowPlanState.ENTRY_PENDING:
        raise ValueError("Only an entry-pending raw cycle may contain immediate interval evidence.")
    if not (
        facts.regular_window_started_at <= facts.evidence_cutoff_at <= facts.regular_window_ended_at
        and facts.evidence_cutoff_at <= facts.received_at
        and facts.market_session == facts.evidence_cutoff_at.date()
    ):
        raise ValueError("Realtime Shadow capture is outside its market window.")

    def raw_value(sequence: int, previous: str | None) -> dict[str, object]:
        return {
            "schema_version": "prospective-shadow-challenger-v1",
            "shadow_plan_id": str(plan.id),
            "program_hash": plan.program.program_hash,
            "cohort": plan.cohort.value,
            "parameter_hash": plan.parameter_hash,
            "plan_decision_hash": plan.paper_plan.decision_hash,
            "sequence": sequence,
            "previous_raw_cycle_hash": previous,
            "lifecycle_state_at_capture": lifecycle.state.value,
            "lifecycle_event_hash_at_capture": lifecycle_event_hash,
            "facts": asdict(facts),
        }

    existing = (
        session.execute(
            text(
                """
            SELECT * FROM paper_shadow_challenger_raw_cycles
            WHERE shadow_plan_id=:plan_id AND evidence_cutoff_at=:cutoff
            """
            ),
            {"plan_id": plan.id, "cutoff": facts.evidence_cutoff_at},
        )
        .mappings()
        .one_or_none()
    )
    if existing is not None:
        expected_hash = _hash_json(
            raw_value(int(existing["sequence"]), existing["previous_raw_cycle_hash"])
        )
        if existing["raw_cycle_hash"] != expected_hash:
            raise RuntimeError("Conflicting Shadow realtime cycle already exists.")
        return _RawCycleReference(id=existing["id"], raw_cycle_hash=str(existing["raw_cycle_hash"]))
    latest = (
        session.execute(
            text(
                """
            SELECT sequence, raw_cycle_hash
            FROM paper_shadow_challenger_raw_cycles
            WHERE shadow_plan_id=:plan_id
            ORDER BY sequence DESC LIMIT 1
            """
            ),
            {"plan_id": plan.id},
        )
        .mappings()
        .one_or_none()
    )
    sequence = 1 if latest is None else int(latest["sequence"]) + 1
    previous = None if latest is None else str(latest["raw_cycle_hash"])
    raw_hash = _hash_json(raw_value(sequence, previous))
    identifier = uuid.uuid5(uuid.NAMESPACE_URL, raw_hash)
    session.execute(
        text(
            """
            INSERT INTO paper_shadow_challenger_raw_cycles
              (id, shadow_plan_id, sequence, previous_raw_cycle_hash,
               raw_cycle_hash, program_hash, cohort, parameter_hash,
               plan_decision_hash, lifecycle_state_at_capture,
               lifecycle_event_hash_at_capture, market_session,
               regular_window_started_at, regular_window_ended_at,
               evidence_cutoff_at, captured_at, activation_snapshot,
               gate_snapshot, health_snapshot, checkpoint_hash,
               event_snapshot_current, mandatory_event_exit_due,
               event_snapshot_source_at, event_snapshot_hash, entry_interval_snapshot, complete)
            VALUES
              (:id, :shadow_plan_id, :sequence, :previous_raw_cycle_hash,
               :raw_cycle_hash, :program_hash, :cohort, :parameter_hash,
               :plan_decision_hash, :lifecycle_state_at_capture,
               :lifecycle_event_hash_at_capture, :market_session,
               :regular_window_started_at, :regular_window_ended_at,
               :evidence_cutoff_at, :captured_at,
               CAST(:activation_snapshot AS jsonb), CAST(:gate_snapshot AS jsonb),
               CAST(:health_snapshot AS jsonb), :checkpoint_hash,
               :event_snapshot_current, :mandatory_event_exit_due,
               :event_snapshot_source_at, :event_snapshot_hash,
               CAST(:entry_interval_snapshot AS jsonb), true)
            """
        ),
        {
            "id": identifier,
            "shadow_plan_id": plan.id,
            "sequence": sequence,
            "previous_raw_cycle_hash": previous,
            "raw_cycle_hash": raw_hash,
            "program_hash": plan.program.program_hash,
            "cohort": plan.cohort.value,
            "parameter_hash": plan.parameter_hash,
            "plan_decision_hash": plan.paper_plan.decision_hash,
            "lifecycle_state_at_capture": lifecycle.state.value,
            "lifecycle_event_hash_at_capture": lifecycle_event_hash,
            "market_session": facts.market_session,
            "regular_window_started_at": facts.regular_window_started_at,
            "regular_window_ended_at": facts.regular_window_ended_at,
            "evidence_cutoff_at": facts.evidence_cutoff_at,
            "captured_at": facts.received_at,
            "activation_snapshot": _json(asdict(facts.activation)),
            "gate_snapshot": _json(asdict(facts.gates)),
            "health_snapshot": _json(
                {
                    "worker": facts.worker_healthy,
                    "broker": facts.broker_healthy,
                    "reconciliation": facts.reconciliation_healthy,
                }
            ),
            "checkpoint_hash": facts.checkpoint_hash,
            "event_snapshot_current": facts.event_snapshot_current,
            "mandatory_event_exit_due": facts.mandatory_event_exit_due,
            "event_snapshot_source_at": facts.event_snapshot_source_at,
            "event_snapshot_hash": facts.event_snapshot_hash,
            "entry_interval_snapshot": _json(
                {key: value for key, value in asdict(facts).items() if key.startswith("interval_")}
                if facts.interval_complete
                else {}
            ),
        },
    )
    return _RawCycleReference(id=identifier, raw_cycle_hash=raw_hash)


class PostgresShadowChallengerRepository:
    """Own strict source joins and append-only Shadow evidence writes."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        *,
        generation_market: GenerationMarketSource | None = None,
    ) -> None:
        self._factory = factory
        # The market series the generation terminal read used; qualification
        # rebuilds that read with the same source before any promotion.
        self.generation_market = generation_market

    def next_nomination(self, *, now: datetime) -> ShadowNomination | None:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Shadow nomination time must be timezone-aware.")
        frozen_at = now.astimezone(UTC)
        with self._factory() as session:
            row = (
                session.execute(
                    text(
                        """
                        WITH active AS (
                          SELECT activation.strategy_version_id,
                                 strategy.strategy_id, strategy.version,
                                 strategy.parameter_hash,
                                 activation.action,
                                 activation.paper_authority,
                                 activation.live_authority
                          FROM paper_strategy_activation_events activation
                          JOIN strategy_versions strategy
                            ON strategy.id = activation.strategy_version_id
                          ORDER BY activation.occurred_at DESC, activation.id DESC
                          LIMIT 1
                        ), next_session AS (
                          SELECT session_date, open_at, close_at, source, calendar_version
                          FROM market_sessions
                          WHERE open_at > :now
                          ORDER BY session_date
                          LIMIT 1
                        ), calendar AS (
                          SELECT jsonb_agg(
                                   jsonb_build_object(
                                     'session_date', session_date,
                                     'open_at', open_at,
                                     'close_at', close_at,
                                     'source', source,
                                     'calendar_version', calendar_version
                                   ) ORDER BY session_date
                                 ) AS sessions
                          FROM (
                            SELECT session_date, open_at, close_at, source, calendar_version
                            FROM market_sessions
                            WHERE open_at > :now
                            ORDER BY session_date
                            LIMIT :calendar_lookahead
                          ) future
                        ), latest_universe AS (
                          SELECT decision_hash
                          FROM paper_universe_releases
                          WHERE complete = true AND paper_authority = true
                            AND live_authority = false
                            AND (policy_version = 'paper-research-dynamic-100-v1'
                              OR (policy_version = 'paper-research-dynamic-100-v2'
                                  AND operational_usable = true
                                  AND selection_snapshot->'nomination_coverage_complete'
                                      = 'true'::jsonb
                                  AND selection_snapshot->'selection_processing_complete'
                                      = 'true'::jsonb
                                  AND selection_snapshot->'unavailable_nominations'
                                      = '[]'::jsonb))
                          ORDER BY signal_session DESC, created_at DESC, id DESC
                          LIMIT 1
                        ), latest_checkpoint AS (
                          SELECT checkpoint.checkpoint_hash,
                                 checkpoint.status,
                                 checkpoint.broker_observed_at,
                                 account.equity, account.cash,
                                 account.non_marginable_buying_power,
                                 account.is_complete,
                                 account.trading_blocked,
                                 account.account_blocked,
                                 account.trade_suspended_by_user
                          FROM paper_broker_checkpoints checkpoint
                          JOIN portfolios portfolio
                            ON portfolio.id = checkpoint.portfolio_id
                          JOIN paper_account_observations account
                            ON account.id = checkpoint.account_observation_id
                          WHERE portfolio.portfolio_key = 'CHAMPION_PAPER'
                          ORDER BY checkpoint.broker_observed_at DESC,
                                   checkpoint.id DESC
                          LIMIT 1
                        )
                        SELECT hypothesis.id AS hypothesis_id,
                               trial.id AS source_trial_id,
                               active.strategy_id, active.version,
                               active.parameter_hash,
                               hypothesis.hypothesis,
                               trial.evaluator_version, trial.status,
                               trial.complete, trial.promotable,
                               trial.reason_codes, trial.metrics,
                               trial.trial_hash,
                               latest_checkpoint.checkpoint_hash,
                               latest_checkpoint.equity,
                               latest_checkpoint.cash,
                               latest_checkpoint.non_marginable_buying_power,
                               next_session.session_date AS next_market_session,
                               latest_universe.decision_hash AS universe_release_hash,
                               calendar.sessions AS calendar_sessions
                        FROM active
                        JOIN strategy_hypotheses hypothesis
                          ON hypothesis.base_strategy_id = active.strategy_id
                         AND hypothesis.base_strategy_version = active.version
                         AND hypothesis.base_parameter_hash = active.parameter_hash
                         AND hypothesis.complete = true
                         AND hypothesis.executable = false
                        JOIN strategy_trials trial
                          ON trial.hypothesis_id = hypothesis.id
                        CROSS JOIN next_session
                        CROSS JOIN latest_universe
                        CROSS JOIN latest_checkpoint
                        CROSS JOIN calendar
                        WHERE trial.evaluator_version IN
                              ('trend-pullback-daily-replay-v4',
                               'trend-pullback-governance-v5')
                          AND trial.status = 'INCOMPLETE'
                          AND trial.complete = true
                          AND trial.promotable = false
                          AND """
                        + NOMINABLE_REASON_CODES_SQL.format(codes="trial.reason_codes")
                        + """
                          AND active.paper_authority = true
                          AND active.live_authority = false
                          AND active.action <> 'FROZEN'
                          AND latest_checkpoint.status = 'CLEAR'
                          AND latest_checkpoint.is_complete = true
                          AND latest_checkpoint.trading_blocked = false
                          AND latest_checkpoint.account_blocked = false
                          AND latest_checkpoint.trade_suspended_by_user = false
                          AND latest_checkpoint.broker_observed_at <= :now
                          AND latest_checkpoint.broker_observed_at >=
                              :now - interval '10 minutes'
                          AND NOT EXISTS (
                            SELECT 1 FROM paper_shadow_challenger_programs program
                            WHERE program.hypothesis_id = hypothesis.id
                              AND program.source_trial_id = trial.id
                          )
                        ORDER BY trial.data_cutoff DESC,
                                 trial.created_at DESC, trial.id DESC
                        LIMIT 1
                        """
                    ),
                    {
                        "now": frozen_at,
                        "calendar_lookahead": LEGACY_CALENDAR_LOOKAHEAD_SESSIONS,
                    },
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return None
        hypothesis = row["hypothesis"]
        if not isinstance(hypothesis, dict) or not isinstance(hypothesis.get("parameters"), dict):
            raise RuntimeError("Shadow source hypothesis is malformed.")
        calendar_sessions = row["calendar_sessions"]
        if not isinstance(calendar_sessions, list) or not calendar_sessions:
            raise ShadowNominationDeferred(
                CALENDAR_COVERAGE_INSUFFICIENT,
                "Future market calendar evidence is unavailable.",
            )
        if len(calendar_sessions) < LEGACY_MINIMUM_CALENDAR_SESSIONS:
            raise ShadowNominationDeferred(
                CALENDAR_COVERAGE_INSUFFICIENT,
                "Future Shadow planning/maturation calendar is incomplete.",
            )
        return ShadowNomination(
            hypothesis_id=row["hypothesis_id"],
            source_trial_id=row["source_trial_id"],
            strategy_id=str(row["strategy_id"]),
            active_strategy_version=str(row["version"]),
            active_parameter_hash=str(row["parameter_hash"]),
            challenger_parameters=hypothesis["parameters"],
            source_evaluator_version=str(row["evaluator_version"]),
            source_status=str(row["status"]),
            source_complete=bool(row["complete"]),
            source_promotable=bool(row["promotable"]),
            source_reason_codes=tuple(row["reason_codes"]),
            source_metrics=row["metrics"],
            risk_envelope_hash=PRODUCTION_RISK_ENVELOPE_HASH,
            universe_release_hash=str(row["universe_release_hash"]),
            market_calendar_hash=_hash_json(calendar_sessions),
            planning_policy_hash=PRODUCTION_PLANNING_POLICY_HASH,
            historical_evidence_hash=str(row["trial_hash"]),
            initial_checkpoint_hash=str(row["checkpoint_hash"]),
            initial_equity=Decimal(str(row["equity"])),
            initial_cash=Decimal(str(row["cash"])),
            initial_buying_power=Decimal(str(row["non_marginable_buying_power"])),
            next_market_session=row["next_market_session"],
            # Legacy nominations keep their frozen 15-session admission window.
            holdout_planning_ends_on=date.fromisoformat(
                str(calendar_sessions[LEGACY_HOLDOUT_SESSIONS - 1]["session_date"])
            ),
            frozen_at=frozen_at,
        )

    def nominate_program(self, nomination: ShadowNomination) -> FrozenShadowProgram | None:
        program = nominate_shadow_program(nomination)
        with self._factory.begin() as session:
            # Manifest identity (W-05): one open generation per base strategy.
            # The strategy-wide lock is shared with generation registration.
            lock_strategy_generations(session, strategy_id=program.strategy_id)
            scope = (
                "shadow-generation:"
                f"{program.strategy_id}:{program.base_strategy_version}:"
                f"{program.base_parameter_hash}"
            )
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
                {"scope": scope},
            )
            existing = session.execute(
                text(
                    """
                    SELECT program_hash FROM paper_shadow_challenger_programs
                    WHERE hypothesis_id=:hypothesis_id AND source_trial_id=:source_trial_id
                    """
                ),
                {
                    "hypothesis_id": program.hypothesis_id,
                    "source_trial_id": program.source_trial_id,
                },
            ).scalar_one_or_none()
            if existing is not None:
                if existing != program.program_hash:
                    raise RuntimeError("Conflicting Shadow nomination already exists.")
                return program
            active_generation = session.execute(
                text(
                    """
                    SELECT candidate.id
                    FROM paper_shadow_challenger_programs candidate
                    WHERE candidate.state='FROZEN'
                      AND candidate.lifecycle_version='prospective-shadow-v1'
                      AND candidate.strategy_id=:strategy_id
                      AND candidate.base_strategy_version=:base_strategy_version
                      AND candidate.base_parameter_hash=:base_parameter_hash
                      AND NOT EXISTS (
                        SELECT 1 FROM paper_shadow_challenger_promotions promotion
                        JOIN paper_shadow_challenger_assessments assessment
                          ON assessment.id=promotion.assessment_id
                        WHERE assessment.program_id=candidate.id
                      )
                      AND NOT EXISTS (
                        SELECT 1 FROM paper_shadow_challenger_assessments terminal
                        WHERE terminal.program_id=candidate.id
                          AND terminal.status='REJECTED'
                      )
                      AND NOT EXISTS (
                        SELECT 1 FROM paper_shadow_challenger_plans plan
                        JOIN LATERAL (
                          SELECT event.state
                          FROM paper_shadow_challenger_lifecycle_events event
                          WHERE event.shadow_plan_id=plan.id
                          ORDER BY event.sequence DESC LIMIT 1
                        ) latest ON true
                        WHERE plan.program_id=candidate.id AND latest.state='INCOMPLETE'
                      )
                    LIMIT 1
                    """
                ),
                {
                    "strategy_id": program.strategy_id,
                    "base_strategy_version": program.base_strategy_version,
                    "base_parameter_hash": program.base_parameter_hash,
                },
            ).scalar_one_or_none()
            if active_generation is not None or open_generation_ids(
                session, strategy_id=program.strategy_id
            ):
                return None
            inserted = session.execute(
                text(
                    """
                    INSERT INTO paper_shadow_challenger_programs
                      (id, hypothesis_id, source_trial_id, strategy_id,
                       base_strategy_version, base_parameter_hash,
                       challenger_parameter_hash, challenger_parameters,
                       risk_envelope_hash, universe_release_hash,
                       market_calendar_hash, planning_policy_hash,
                       historical_evidence_hash, initial_checkpoint_hash,
                       initial_equity, initial_cash, initial_buying_power,
                       holdout_started_on, holdout_planning_ends_on, frozen_at,
                       program_hash, state, paper_authority, live_authority, created_at)
                    VALUES
                      (:id, :hypothesis_id, :source_trial_id, :strategy_id,
                       :base_strategy_version, :base_parameter_hash,
                       :challenger_parameter_hash, CAST(:challenger_parameters AS jsonb),
                       :risk_envelope_hash, :universe_release_hash,
                       :market_calendar_hash, :planning_policy_hash,
                       :historical_evidence_hash, :initial_checkpoint_hash,
                       :initial_equity, :initial_cash, :initial_buying_power,
                       :holdout_started_on, :holdout_planning_ends_on, :frozen_at,
                       :program_hash, 'FROZEN', false, false, :created_at)
                    ON CONFLICT (hypothesis_id, source_trial_id) DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    **asdict(program),
                    "challenger_parameters": _json(program.challenger_parameters),
                    "program_hash": program.program_hash,
                    "created_at": program.frozen_at,
                },
            ).scalar_one_or_none()
            if inserted is None:
                raise RuntimeError("Shadow nomination insert lost its Base-scoped lock.")
        return program

    def active_program(self) -> FrozenShadowProgram | None:
        with self._factory() as session:
            row = (
                session.execute(
                    text(
                        """
                        SELECT program.*
                        FROM paper_shadow_challenger_programs program
                        JOIN LATERAL (
                          SELECT activation.strategy_version_id,
                                 activation.action,
                                 activation.paper_authority,
                                 activation.live_authority
                          FROM paper_strategy_activation_events activation
                          ORDER BY activation.occurred_at DESC, activation.id DESC
                          LIMIT 1
                        ) authority ON true
                        JOIN strategy_versions active
                          ON active.id = authority.strategy_version_id
                        WHERE program.state = 'FROZEN'
                          AND program.lifecycle_version = 'prospective-shadow-v1'
                          AND authority.paper_authority = true
                          AND authority.live_authority = false
                          AND authority.action <> 'FROZEN'
                          AND program.base_strategy_version = active.version
                          AND program.base_parameter_hash = active.parameter_hash
                          AND NOT EXISTS (
                            SELECT 1
                            FROM paper_shadow_challenger_promotions promotion
                            JOIN paper_shadow_challenger_assessments assessment
                              ON assessment.id = promotion.assessment_id
                            WHERE assessment.program_id = program.id
                          )
                          AND NOT EXISTS (
                            SELECT 1
                            FROM paper_shadow_challenger_plans failed_plan
                            JOIN LATERAL (
                              SELECT failed_event.state
                              FROM paper_shadow_challenger_lifecycle_events failed_event
                              WHERE failed_event.shadow_plan_id = failed_plan.id
                              ORDER BY failed_event.sequence DESC LIMIT 1
                            ) failed ON true
                            WHERE failed_plan.program_id = program.id
                              AND failed.state = 'INCOMPLETE'
                          )
                          AND NOT EXISTS (
                            SELECT 1
                            FROM paper_shadow_challenger_assessments terminal
                            WHERE terminal.program_id = program.id
                              AND terminal.status = 'REJECTED'
                          )
                        ORDER BY program.frozen_at DESC, program.id DESC
                        LIMIT 1
                        """
                    )
                )
                .mappings()
                .one_or_none()
            )
        return None if row is None else _program_from_row(dict(row))

    def active_generation_programs(self) -> tuple[FrozenShadowProgram, ...]:
        """Members of the open generation (no terminal read, no early stop)."""
        with self._factory() as session:
            return load_open_generation_programs(session)

    def planning_programs(self) -> tuple[FrozenShadowProgram, ...]:
        """Every program the daily close planner serves: legacy or one generation."""
        legacy = self.active_program()
        return (*(() if legacy is None else (legacy,)), *self.active_generation_programs())

    def generation_calendar(self, generation_id: uuid.UUID) -> GenerationCalendar:
        with self._factory() as session:
            return load_generation_calendar(session, generation_id=generation_id)

    def generation_closed_sessions(
        self, generation_id: uuid.UUID, *, as_of: datetime
    ) -> frozenset[date]:
        """Frozen dates confirmed closed (N-09) as known at ``as_of``."""
        with self._factory() as session:
            calendar = load_generation_calendar(session, generation_id=generation_id)
            return closed_dates(
                load_generation_closures(session, generation_id=generation_id),
                calendar=calendar, as_of=as_of,
            )

    def record_exchange_closure(
        self, generation_id: uuid.UUID, closure: ClosureEvidence, *, now: datetime
    ) -> GenerationClosure:
        """Append one evidence-backed full-exchange closure (N-09), or refuse it."""
        with self._factory.begin() as session:
            return record_exchange_closure(
                session, generation_id=generation_id, evidence=closure,
                now=now.astimezone(UTC),
            )

    def generation_registered(self, registration: GenerationRegistration) -> bool:
        """A manifest from this registration document and frozen calendar exists."""
        with self._factory() as session:
            return generation_registered(session, registration=registration)

    def register_generation(
        self, registration: GenerationRegistration, *, now: datetime
    ) -> GenerationManifest:
        """Admit the four generation programs on one start session (W-11 calls this)."""
        with self._factory.begin() as session:
            return register_generation(session, registration=registration, now=now)

    def stop_generation(
        self, *, generation_id: uuid.UUID, reason_codes: tuple[str, ...], now: datetime
    ) -> str:
        """Safety/spending review stop: terminal INCOMPLETE, never a promotion."""
        with self._factory.begin() as session:
            return stop_generation(
                session, generation_id=generation_id, reason_codes=reason_codes,
                now=now.astimezone(UTC),
            )

    def pending_plans(self, *, now: datetime) -> tuple[ShadowPlan, ...]:
        with self._factory() as session:
            identifiers: tuple[uuid.UUID, ...] = tuple(
                session.execute(
                    text(
                        """
                        SELECT plan.id
                        FROM paper_shadow_challenger_plans plan
                        JOIN paper_shadow_challenger_programs program
                          ON program.id = plan.program_id
                        LEFT JOIN LATERAL (
                          SELECT event.state
                          FROM paper_shadow_challenger_lifecycle_events event
                          WHERE event.shadow_plan_id = plan.id
                          ORDER BY event.sequence DESC LIMIT 1
                        ) latest ON true
                        WHERE program.state = 'FROZEN'
                          AND COALESCE(latest.state, 'WAITING')
                              NOT IN ('CANCELED', 'CLOSED', 'INCOMPLETE')
                          AND (
                            COALESCE(latest.state, 'WAITING') IN ('OPEN', 'REDUCED')
                            OR (
                              plan.valid_from <= :now
                              AND plan.expires_at >= :now
                            )
                          )
                        ORDER BY plan.cohort, plan.signal_session,
                                 plan.selection_rank, plan.id
                        """
                    ),
                    {"now": now},
                ).scalars()
            )
            return tuple(_load_plan(session, value) for value in identifiers)

    def pending_plan_cursors(self, *, now: datetime) -> tuple[ShadowCycleCursor, ...]:
        """Expose source-interval cursors; append still locks and revalidates them."""
        with self._factory() as session:
            rows = tuple(
                session.execute(
                    text(
                        """
                        SELECT plan.id, latest.event_data
                        FROM paper_shadow_challenger_plans plan
                        JOIN paper_shadow_challenger_programs program
                          ON program.id = plan.program_id
                        LEFT JOIN LATERAL (
                          SELECT event.state, event.event_data
                          FROM paper_shadow_challenger_lifecycle_events event
                          WHERE event.shadow_plan_id = plan.id
                          ORDER BY event.sequence DESC LIMIT 1
                        ) latest ON true
                        WHERE program.state = 'FROZEN'
                          AND COALESCE(latest.state, 'WAITING')
                              NOT IN ('CANCELED', 'CLOSED', 'INCOMPLETE')
                          AND (
                            COALESCE(latest.state, 'WAITING') IN ('OPEN', 'REDUCED')
                            OR (plan.valid_from <= :now AND plan.expires_at >= :now)
                          )
                        ORDER BY plan.cohort, plan.signal_session,
                                 plan.selection_rank, plan.id
                        """
                    ),
                    {"now": now},
                ).mappings()
            )
            return tuple(
                ShadowCycleCursor(
                    plan=_load_plan(session, row["id"]),
                    lifecycle=(
                        ShadowLifecycle()
                        if row["event_data"] is None
                        else _lifecycle_from_value(row["event_data"])
                    ),
                )
                for row in rows
            )

    def expire_waiting_plans(self, *, now: datetime) -> int:
        """Append terminal cancellation for never-triggered plans past entry expiry."""
        current = now.astimezone(UTC)
        with self._factory.begin() as session:
            identifiers: tuple[uuid.UUID, ...] = tuple(
                session.execute(
                    text(
                        """
                        SELECT plan.id
                        FROM paper_shadow_challenger_plans plan
                        LEFT JOIN LATERAL (
                          SELECT event.state
                          FROM paper_shadow_challenger_lifecycle_events event
                          WHERE event.shadow_plan_id=plan.id
                          ORDER BY event.sequence DESC LIMIT 1
                        ) latest ON true
                        WHERE plan.expires_at < :now
                          AND COALESCE(latest.state, 'WAITING') IN
                              ('WAITING', 'ENTRY_PENDING')
                        ORDER BY plan.id
                        """
                    ),
                    {"now": current},
                ).scalars()
            )
            expired = 0
            for plan_id in identifiers:
                session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                    {"key": f"shadow-plan:{plan_id}"},
                )
                latest = (
                    session.execute(
                        text(
                            """
                        SELECT sequence, event_hash, state, event_data
                        FROM paper_shadow_challenger_lifecycle_events
                        WHERE shadow_plan_id=:plan_id
                        ORDER BY sequence DESC LIMIT 1
                        """
                        ),
                        {"plan_id": plan_id},
                    )
                    .mappings()
                    .one_or_none()
                )
                if latest is not None and latest["state"] not in {
                    "WAITING",
                    "ENTRY_PENDING",
                }:
                    continue
                plan = _load_plan(session, plan_id)
                prior = (
                    ShadowLifecycle()
                    if latest is None
                    else _lifecycle_from_value(latest["event_data"])
                )
                lifecycle = replace(
                    prior,
                    state=ShadowPlanState.CANCELED,
                    reason_codes=("SHADOW_PLAN_EXPIRED_WITHOUT_PROVEN_FILL",),
                )
                _append_lifecycle_event(
                    session,
                    plan=plan,
                    lifecycle=lifecycle,
                    prior_event=latest,
                    occurred_at=current,
                )
                expired += 1
            return expired

    def planning_commitments(
        self,
        *,
        program_id: uuid.UUID,
        cohort: ShadowCohort,
        signal_session: date,
        as_of: datetime,
        session: Session | None = None,
    ) -> ShadowPlanningCommitments:
        """Hydrate one independent cohort ledger from immutable Shadow facts."""
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("Shadow ledger cutoff must be timezone-aware.")
        cutoff = as_of.astimezone(UTC)
        manager = self._factory() if session is None else nullcontext(session)
        with manager as db_session:
            program_row = (
                db_session.execute(
                    text(
                        """
                    SELECT * FROM paper_shadow_challenger_programs
                    WHERE id=:program_id AND state='FROZEN'
                    """
                    ),
                    {"program_id": program_id},
                )
                .mappings()
                .one()
            )
            program = _program_from_row(dict(program_row))
            rows = tuple(
                db_session.execute(
                    text(
                        """
                        SELECT plan.id, plan.plan_snapshot,
                               plan.portfolio_policy_evidence, plan.created_at,
                               plan.signal_session, plan.selection_rank,
                               plan.expires_at,
                               evaluation.instrument_id,
                               latest.state, latest.event_data,
                               mark.session_date AS mark_session,
                               mark.close AS mark_close,
                               mark.raw_content_hash AS mark_hash,
                               mark.observed_at AS mark_observed_at
                        FROM paper_shadow_challenger_plans plan
                        JOIN paper_shadow_challenger_evaluations evaluation
                          ON evaluation.id=plan.source_evaluation_id
                        LEFT JOIN LATERAL (
                          SELECT event.state, event.event_data
                          FROM paper_shadow_challenger_lifecycle_events event
                          WHERE event.shadow_plan_id=plan.id
                            AND event.occurred_at <= :as_of
                          ORDER BY event.sequence DESC LIMIT 1
                        ) latest ON true
                        LEFT JOIN LATERAL (
                          WITH available AS (
                            SELECT bar.session_date, bar.close,
                                   bar.raw_content_hash, bar.ingested_at AS observed_at
                            FROM daily_bars bar
                            WHERE bar.instrument_id=evaluation.instrument_id
                              AND bar.provider='massive'
                              AND bar.quality_status='VALID'
                              AND bar.is_complete=true
                              AND bar.session_date=:signal_session
                              AND bar.ingested_at <= :as_of
                            UNION ALL
                            SELECT revision.session_date, revision.close,
                                   revision.raw_content_hash, revision.observed_at
                            FROM daily_bar_revisions revision
                            WHERE revision.instrument_id=evaluation.instrument_id
                              AND revision.provider='massive'
                              AND revision.session_date=:signal_session
                              AND revision.observed_at <= :as_of
                          )
                          SELECT session_date, close, raw_content_hash, observed_at
                          FROM available
                          ORDER BY observed_at DESC, raw_content_hash DESC
                          LIMIT 1
                        ) mark ON true
                        WHERE plan.program_id=:program_id AND plan.cohort=:cohort
                          AND plan.signal_session < :signal_session
                          AND plan.created_at <= :as_of
                        ORDER BY plan.signal_session, plan.selection_rank, plan.id
                        """
                    ),
                    {
                        "program_id": program_id,
                        "cohort": cohort.value,
                        "signal_session": signal_session,
                        "as_of": cutoff,
                    },
                ).mappings()
            )
        active_ids: list[uuid.UUID] = []
        evidence: list[PortfolioPolicyEvidence] = []
        committed_risk = Decimal("0")
        committed_notional = Decimal("0")
        realized_pnl = Decimal("0")
        unrealized_pnl = Decimal("0")
        open_cost_basis = Decimal("0")
        reserved_entry_notional = Decimal("0")
        ledger_rows: list[dict[str, object]] = []
        for row in rows:
            state = "WAITING" if row["state"] is None else str(row["state"])
            if state == "CLOSED":
                lifecycle = _lifecycle_from_value(row["event_data"])
                realized_pnl += lifecycle.realized_pnl
                ledger_rows.append(
                    {
                        "plan_id": str(row["id"]),
                        "state": state,
                        "realized_pnl": lifecycle.realized_pnl,
                    }
                )
                continue
            if state in {"CANCELED", "INCOMPLETE"}:
                ledger_rows.append({"plan_id": str(row["id"]), "state": state})
                continue
            snapshot = row["plan_snapshot"]
            if not isinstance(snapshot, dict):
                raise RuntimeError("Shadow commitment plan snapshot is malformed.")
            if state in {"WAITING", "ENTRY_PENDING"} and row["expires_at"].date() < signal_session:
                raise RuntimeError(
                    "Expired Shadow entry commitment must be terminalized before planning."
                )
            if state in {"OPEN", "REDUCED"}:
                lifecycle = _lifecycle_from_value(row["event_data"])
                if (
                    lifecycle.entry_price is None
                    or lifecycle.confirmed_stop is None
                    or row["mark_session"] != signal_session
                    or row["mark_close"] is None
                    or row["mark_hash"] is None
                ):
                    raise RuntimeError("Open Shadow commitment is incomplete.")
                mark_close = Decimal(str(row["mark_close"]))
                realized_pnl += lifecycle.realized_pnl
                risk = Decimal(lifecycle.remaining_quantity) * max(
                    Decimal("0"), lifecycle.entry_price - lifecycle.confirmed_stop
                )
                notional = Decimal(lifecycle.remaining_quantity) * mark_close
                open_cost_basis += Decimal(lifecycle.remaining_quantity) * lifecycle.entry_price
                unrealized_pnl += Decimal(lifecycle.remaining_quantity) * (
                    mark_close - lifecycle.entry_price
                )
            else:
                risk = Decimal(str(snapshot["planned_risk"]))
                notional = Decimal(str(snapshot["maximum_notional"]))
                reserved_entry_notional += notional
            active_ids.append(row["id"])
            evidence.append(_policy_evidence_from_value(row["portfolio_policy_evidence"]))
            committed_risk += risk
            committed_notional += notional
            ledger_rows.append(
                {
                    "plan_id": str(row["id"]),
                    "state": state,
                    "risk": risk,
                    "notional": notional,
                    "mark_session": row["mark_session"],
                    "mark_close": row["mark_close"],
                    "mark_hash": row["mark_hash"],
                    "mark_observed_at": row["mark_observed_at"],
                }
            )
        equity = program.initial_equity + realized_pnl + unrealized_pnl
        if equity <= 0:
            raise RuntimeError("Shadow synthetic equity is non-positive.")
        available_cash = max(
            Decimal("0"),
            program.initial_cash + realized_pnl - open_cost_basis - reserved_entry_notional,
        )
        available_buying_power = max(
            Decimal("0"),
            program.initial_buying_power + realized_pnl - open_cost_basis - reserved_entry_notional,
        )
        ledger_snapshot = {
            "program_hash": program.program_hash,
            "cohort": cohort.value,
            "as_of_session": signal_session,
            "as_of": cutoff,
            "ordered_ledger": ledger_rows,
            "committed_risk": committed_risk,
            "committed_notional": committed_notional,
            "equity": equity,
            "realized_pnl": realized_pnl,
            "unrealized_pnl": unrealized_pnl,
            "open_cost_basis": open_cost_basis,
            "reserved_entry_notional": reserved_entry_notional,
            "available_cash": available_cash,
            "available_buying_power": available_buying_power,
        }
        ledger_hash = _hash_json(ledger_snapshot)
        return ShadowPlanningCommitments(
            program_id=program_id,
            cohort=cohort,
            as_of_session=signal_session,
            active_plan_ids=tuple(active_ids),
            active_plan_count=len(active_ids),
            committed_risk=committed_risk,
            committed_notional=committed_notional,
            equity=equity,
            available_cash=available_cash,
            available_buying_power=available_buying_power,
            policy_evidence=tuple(evidence),
            ledger_snapshot=ledger_snapshot,
            ledger_hash=ledger_hash,
        )

    def append_evaluation(self, evaluation: ShadowEvaluation, *, created_at: datetime) -> bool:
        with self._factory.begin() as session:
            return _append_evaluation_row(session, evaluation, created_at=created_at)

    def append_plan(self, plan: ShadowPlan, *, created_at: datetime) -> bool:
        with self._factory.begin() as session:
            return _append_plan_row(session, plan, created_at=created_at)

    def append_planning_run(self, run: ShadowPlanningRun, *, created_at: datetime) -> bool:
        with self._factory.begin() as session:
            return _append_planning_run_row(session, run, created_at=created_at)

    def persist_planning_batch(
        self,
        *,
        run: ShadowPlanningRun,
        evaluations: tuple[ShadowEvaluation, ...],
        plans: tuple[ShadowPlan, ...],
        created_at: datetime,
    ) -> bool:
        """Atomically persist a complete cohort/session, including zero-plan days."""
        if any(
            item.program_id != run.program_id
            or item.cohort is not run.cohort
            or item.signal_session != run.signal_session
            for item in evaluations
        ) or any(
            item.program.id != run.program_id
            or item.cohort is not run.cohort
            or item.signal_session != run.signal_session
            for item in plans
        ):
            raise ValueError("Shadow planning batch identity mismatch.")
        with self._factory.begin() as session:
            for evaluation in evaluations:
                _append_evaluation_row(session, evaluation, created_at=created_at)
            for plan in plans:
                _append_plan_row(session, plan, created_at=created_at)
            return _append_planning_run_row(session, run, created_at=created_at)

    def completed_planning_pair(
        self,
        *,
        program_id: uuid.UUID,
        signal_session: date,
        session: Session | None = None,
    ) -> (
        tuple[tuple[ShadowPlanningRun, ...], tuple[ShadowEvaluation, ...], tuple[ShadowPlan, ...]]
        | None
    ):
        """Return only a fully verified pair; immutable partial batches cannot be retried."""
        from swing_trading_assistant.strategy.shadow_qualification import _read_planning_evidence

        with self._factory() if session is None else nullcontext(session) as db:
            # Serialize the multi-query read with pair publication so READ
            # COMMITTED cannot combine pre-commit runs with post-commit rows.
            _lock_planning_pair(db, program_id=program_id, signal_session=signal_session)
            row = (
                db.execute(
                    text("SELECT * FROM paper_shadow_challenger_programs WHERE id=:id"),
                    {"id": program_id},
                )
                .mappings()
                .one()
            )
            program = _program_from_row(dict(row))
            runs, evaluations, plans = _read_planning_evidence(db, program=program)
            runs = tuple(run for run in runs if run.signal_session == signal_session)
            evaluations = tuple(
                item for item in evaluations if item.signal_session == signal_session
            )
            plans = tuple(plan for plan in plans if plan.signal_session == signal_session)
            if not runs and not evaluations and not plans:
                return None
            _verify_planning_pair(program=program, runs=runs, evaluations=evaluations, plans=plans)
            return runs, evaluations, plans

    def persist_planning_pair(
        self,
        *,
        runs: tuple[ShadowPlanningRun, ...],
        evaluations: tuple[ShadowEvaluation, ...],
        plans: tuple[ShadowPlan, ...],
        created_at: datetime,
    ) -> tuple[int, int]:
        """Publish every cohort of the program atomically, including empty-plan days.

        A legacy program publishes its BASE/CHALLENGER pair; a generation
        program publishes its own single cohort (verified against the program).
        """
        if not runs or len(runs) > 2:
            raise ValueError("Shadow planning requires the program's complete cohort set.")
        program_id, signal_session = runs[0].program_id, runs[0].signal_session
        with self._factory.begin() as session:
            _lock_planning_pair(session, program_id=program_id, signal_session=signal_session)
            row = (
                session.execute(
                    text("SELECT * FROM paper_shadow_challenger_programs WHERE id=:id"),
                    {"id": program_id},
                )
                .mappings()
                .one()
            )
            program = _program_from_row(dict(row))
            _verify_planning_pair(program=program, runs=runs, evaluations=evaluations, plans=plans)
            completed = self.completed_planning_pair(
                program_id=program_id, signal_session=signal_session, session=session
            )
            if completed is not None:
                stored_runs, stored_evaluations, stored_plans = completed
                if _planning_source_hash(runs, evaluations) != _planning_source_hash(
                    stored_runs, stored_evaluations
                ):
                    raise RuntimeError("Completed Shadow pair has different immutable sources.")
                plans = stored_plans
            else:
                for run in runs:
                    for evaluation in evaluations:
                        if evaluation.cohort is run.cohort:
                            _append_evaluation_row(session, evaluation, created_at=created_at)
                    for plan in plans:
                        if plan.cohort is run.cohort:
                            _append_plan_row(session, plan, created_at=created_at)
                    _append_planning_run_row(session, run, created_at=created_at)
            return (
                sum(plan.cohort is ShadowCohort.BASE for plan in plans),
                sum(plan.cohort is ShadowCohort.CHALLENGER for plan in plans),
            )

    def equity_curves(
        self,
        *,
        program_id: uuid.UUID,
        cutoff: datetime,
        session: Session | None = None,
    ) -> tuple[tuple[ShadowEquityPoint, ...], tuple[ShadowEquityPoint, ...]]:
        """Rebuild equity only from exact observations or frozen historical marks."""
        with self._factory() if session is None else nullcontext(session) as db_session:
            inputs = self._equity_inputs(program_id=program_id, cutoff=cutoff, session=db_session)
            if inputs is None:
                return (), ()
            rows = db_session.execute(
                text("""
                    SELECT * FROM paper_shadow_challenger_valuation_marks
                    WHERE program_id=:id AND queried_at <= :cutoff AND point_at <= :cutoff
                    ORDER BY point_at, instrument_id
                """),
                {"id": program_id, "cutoff": cutoff},
            ).mappings()
            marks = tuple(_valuation_snapshot_from_row(dict(row)) for row in rows)
        return _build_equity_curves(
            **inputs,
            valuation_rows=marks,
        )

    def pending_valuation_requests(self, *, now: datetime) -> tuple[ShadowValuationRequest, ...]:
        """Recover missing historical marks even after execution plans are terminal."""
        program = self.active_program()
        if program is None:
            return ()
        with self._factory() as session:
            inputs = self._equity_inputs(program_id=program.id, cutoff=now, session=session)
            if inputs is None:
                return ()
            existing = {
                (row["instrument_id"], row["point_at"])
                for row in session.execute(
                    text("""SELECT instrument_id, point_at
                            FROM paper_shadow_challenger_valuation_marks
                            WHERE program_id=:id"""),
                    {"id": program.id},
                ).mappings()
            }
        observations = {
            (row["shadow_plan_id"], row["evidence_cutoff_at"]) for row in inputs["observation_rows"]
        }
        closes = {row["close_at"] for row in inputs["market_rows"]}
        # The moving assessment cutoff is not a durable risk point. It is only
        # markable when a persisted observation already identifies that time.
        durable_points = {point for _, point in observations}
        for row in inputs["event_rows"]:
            value = row["event_data"].get("last_evidence_cutoff_at")
            durable_points.add(row["occurred_at"] if value is None else _json_datetime(value))
        states = _equity_point_plan_states(
            **{key: value for key, value in inputs.items() if key != "mark_rows"}
        )
        requests: dict[tuple[uuid.UUID, datetime], ShadowValuationRequest] = {}
        for point, plans in states.items():
            if point in closes or point not in durable_points:
                continue
            for plan, event in plans:
                if event is None or event["state"] not in {"OPEN", "REDUCED"}:
                    continue
                key = (plan["instrument_id"], point)
                if (plan["id"], point) in observations or key in existing:
                    continue
                requests[key] = ShadowValuationRequest(
                    program_id=program.id,
                    instrument_id=plan["instrument_id"],
                    symbol=plan["symbol"],
                    point_at=point,
                )
        return tuple(sorted(requests.values(), key=lambda item: (item.point_at, item.symbol)))

    def append_valuation_mark(self, mark: ShadowValuationMark) -> bool:
        """Freeze a source-bound valuation without advancing an execution state."""
        with self._factory.begin() as session:
            inserted = session.execute(
                text("""
                    INSERT INTO paper_shadow_challenger_valuation_marks
                      (id, program_id, instrument_id, point_at, queried_at,
                       mark_hash, mark_snapshot)
                    VALUES (:id, :program_id, :instrument_id, :point_at, :queried_at,
                            :mark_hash, CAST(:snapshot AS jsonb))
                    ON CONFLICT (program_id, instrument_id, point_at) DO NOTHING RETURNING id
                """),
                {
                    "id": uuid.uuid5(uuid.NAMESPACE_URL, mark.mark_hash),
                    "program_id": mark.program_id,
                    "instrument_id": mark.instrument_id,
                    "point_at": mark.point_at,
                    "queried_at": mark.queried_at,
                    "mark_hash": mark.mark_hash,
                    "snapshot": _json(asdict(mark)),
                },
            ).scalar_one_or_none()
        return inserted is not None

    def _equity_inputs(
        self,
        *,
        program_id: uuid.UUID,
        cutoff: datetime,
        session: Session | None = None,
    ) -> dict[str, Any] | None:
        """Load the same point-in-time inputs for valuation discovery and replay."""
        if cutoff.tzinfo is None or cutoff.utcoffset() is None:
            raise ValueError("Shadow equity-curve cutoff must be timezone-aware.")
        current = cutoff.astimezone(UTC)
        manager = self._factory() if session is None else nullcontext(session)
        with manager as db_session:
            program_row = (
                db_session.execute(
                    text("SELECT * FROM paper_shadow_challenger_programs WHERE id=:id"),
                    {"id": program_id},
                )
                .mappings()
                .one_or_none()
            )
            if program_row is None:
                return None
            program = _program_from_row(dict(program_row))
            market_rows = tuple(
                db_session.execute(
                    text(
                        """
                        SELECT session_date, open_at, close_at
                        FROM market_sessions
                        WHERE session_date >= :started AND close_at <= :cutoff
                        ORDER BY session_date
                        LIMIT :lookahead
                        """
                    ),
                    {
                        "started": program.holdout_started_on,
                        "cutoff": current,
                        # Legacy intraday equity curves span the frozen lookahead.
                        "lookahead": LEGACY_CALENDAR_LOOKAHEAD_SESSIONS,
                    },
                ).mappings()
            )
            plan_rows = tuple(
                db_session.execute(
                    text(
                        """
                        SELECT plan.id, plan.cohort, plan.created_at, plan.symbol,
                               evaluation.instrument_id
                        FROM paper_shadow_challenger_plans plan
                        JOIN paper_shadow_challenger_evaluations evaluation
                          ON evaluation.id=plan.source_evaluation_id
                        WHERE plan.program_id=:program_id
                          AND plan.created_at <= :cutoff
                        ORDER BY plan.cohort, plan.signal_session,
                                 plan.selection_rank, plan.id
                        """
                    ),
                    {"program_id": program_id, "cutoff": current},
                ).mappings()
            )
            event_rows = tuple(
                db_session.execute(
                    text(
                        """
                        SELECT event.shadow_plan_id, event.sequence,
                               event.event_hash, event.state, event.event_data,
                               event.occurred_at
                        FROM paper_shadow_challenger_lifecycle_events event
                        JOIN paper_shadow_challenger_plans plan
                          ON plan.id=event.shadow_plan_id
                        WHERE plan.program_id=:program_id
                          AND event.occurred_at <= :cutoff
                        ORDER BY event.shadow_plan_id, event.sequence
                        """
                    ),
                    {"program_id": program_id, "cutoff": current},
                ).mappings()
            )
            observation_rows = tuple(
                db_session.execute(
                    text(
                        """
                        SELECT observation.shadow_plan_id,
                               observation.evidence_cutoff_at,
                               observation.observation_hash,
                               observation.activation_snapshot,
                               observation.interval_complete,
                               observation.interval_evidence_hash
                        FROM paper_shadow_challenger_observations observation
                        JOIN paper_shadow_challenger_plans plan
                          ON plan.id=observation.shadow_plan_id
                        WHERE plan.program_id=:program_id
                          AND observation.received_at <= :cutoff
                          AND observation.evidence_cutoff_at <= :cutoff
                        ORDER BY observation.evidence_cutoff_at,
                                 observation.shadow_plan_id
                        """
                    ),
                    {"program_id": program_id, "cutoff": current},
                ).mappings()
            )
            mark_rows = tuple(
                db_session.execute(
                    text(
                        """
                        WITH available AS (
                          SELECT bar.instrument_id, bar.session_date, bar.close,
                                 bar.raw_content_hash,
                                 bar.ingested_at AS source_at
                          FROM daily_bars bar
                          WHERE bar.provider='massive'
                            AND bar.quality_status='VALID'
                            AND bar.is_complete=true
                            AND bar.session_date >= :started
                            AND bar.ingested_at <= :cutoff
                          UNION ALL
                          SELECT revision.instrument_id, revision.session_date,
                                 revision.close, revision.raw_content_hash,
                                 revision.observed_at AS source_at
                          FROM daily_bar_revisions revision
                          WHERE revision.provider='massive'
                            AND revision.session_date >= :started
                            AND revision.observed_at <= :cutoff
                        ), ranked AS (
                          SELECT available.*,
                                 row_number() OVER (
                                   PARTITION BY instrument_id, session_date
                                   ORDER BY source_at DESC, raw_content_hash DESC
                                 ) AS rank
                          FROM available
                        )
                        SELECT instrument_id, session_date, close,
                               raw_content_hash, source_at
                        FROM ranked WHERE rank=1
                        """
                    ),
                    {"started": program.holdout_started_on, "cutoff": current},
                ).mappings()
            )
        return {
            "program": program,
            "evidence_cutoff": current,
            "market_rows": tuple(dict(row) for row in market_rows),
            "plan_rows": tuple(dict(row) for row in plan_rows),
            "event_rows": tuple(dict(row) for row in event_rows),
            "observation_rows": tuple(dict(row) for row in observation_rows),
            "mark_rows": tuple(dict(row) for row in mark_rows),
        }

    def assessment_input(
        self, *, program_id: uuid.UUID, now: datetime, session: Session | None = None
    ) -> tuple[tuple[ShadowOutcome, ...], ShadowPromotionContext] | None:
        """Hydrate exact prospective evidence; missing facts remain visibly incomplete."""
        current = now.astimezone(UTC)
        with self._factory() if session is None else nullcontext(session) as session:
            program_row = (
                session.execute(
                    text("SELECT * FROM paper_shadow_challenger_programs WHERE id=:id"),
                    {"id": program_id},
                )
                .mappings()
                .one_or_none()
            )
            if program_row is None:
                return None
            program = _program_from_row(dict(program_row))
            expected_sessions: tuple[date, ...] = tuple(
                session.execute(
                    text(
                        """
                        SELECT session_date FROM market_sessions
                        WHERE session_date >= :started
                          AND session_date <= :planning_ends
                          AND close_at <= :now
                        ORDER BY session_date
                        """
                    ),
                    {
                        "started": program.holdout_started_on,
                        "planning_ends": program.holdout_planning_ends_on,
                        "now": current,
                    },
                ).scalars()
            )
            runs = tuple(
                session.execute(
                    text(
                        """
                        SELECT cohort, signal_session, universe_release_hash,
                               market_calendar_hash, planning_policy_hash,
                               starting_ledger_hash, run_hash, complete
                        FROM paper_shadow_challenger_session_runs
                        WHERE program_id=:program_id
                        ORDER BY signal_session, cohort
                        """
                    ),
                    {"program_id": program_id},
                ).mappings()
            )
            plan_rows = tuple(
                session.execute(
                    text(
                        """
                        SELECT plan.id, plan.cohort,
                               COALESCE(latest.state, 'WAITING') AS state
                        FROM paper_shadow_challenger_plans plan
                        LEFT JOIN LATERAL (
                          SELECT event.state
                          FROM paper_shadow_challenger_lifecycle_events event
                          WHERE event.shadow_plan_id=plan.id
                          ORDER BY event.sequence DESC LIMIT 1
                        ) latest ON true
                        WHERE plan.program_id=:program_id
                        ORDER BY plan.cohort, plan.id
                        """
                    ),
                    {"program_id": program_id},
                ).mappings()
            )
            outcome_rows = tuple(
                session.execute(
                    text(
                        """
                        SELECT outcome.*, plan.program_id,
                               market.session_date AS exit_session
                        FROM paper_shadow_challenger_outcomes outcome
                        JOIN paper_shadow_challenger_plans plan
                          ON plan.id=outcome.shadow_plan_id
                        JOIN market_sessions market
                          ON market.open_at <= outcome.exit_at
                         AND outcome.exit_at <= market.close_at
                        WHERE plan.program_id=:program_id
                        ORDER BY outcome.exit_at, outcome.shadow_plan_id
                        """
                    ),
                    {"program_id": program_id},
                ).mappings()
            )
            checkpoint = (
                session.execute(
                    text(
                        """
                    SELECT checkpoint.status, checkpoint.broker_observed_at
                    FROM paper_broker_checkpoints checkpoint
                    JOIN portfolios portfolio ON portfolio.id=checkpoint.portfolio_id
                    WHERE portfolio.portfolio_key='CHAMPION_PAPER'
                    ORDER BY checkpoint.broker_observed_at DESC, checkpoint.id DESC
                    LIMIT 1
                    """
                    )
                )
                .mappings()
                .one_or_none()
            )
            open_positions = int(
                session.execute(text(CHAMPION_OPEN_POSITION_COUNT_SQL)).scalar_one()
            )
            nonterminal = int(
                session.execute(
                    text(
                        """
                        SELECT count(*) FROM order_intents intent
                        JOIN trade_plans plan ON plan.id=intent.trade_plan_id
                        LEFT JOIN LATERAL (
                          SELECT event.state FROM order_intent_events event
                          WHERE event.order_intent_id=intent.id
                          ORDER BY event.event_version DESC LIMIT 1
                        ) latest ON true
                        WHERE plan.portfolio='CHAMPION_PAPER'
                          AND intent.purpose='ENTRY'
                          AND COALESCE(latest.state,intent.state) NOT IN
                            ('CLOSED','REJECTED','EXPIRED','CANCELED','QUARANTINED')
                        """
                    )
                ).scalar_one()
            )
            breaker_open = bool(
                session.execute(
                    text(
                        """
                        WITH latest AS (
                          SELECT DISTINCT ON (scope_type,scope_key,breaker_type) state
                          FROM circuit_breaker_events
                          WHERE (scope_type='PORTFOLIO' AND scope_key='CHAMPION_PAPER')
                             OR (scope_type='SYSTEM' AND scope_key='PAPER_EXECUTION')
                          ORDER BY scope_type,scope_key,breaker_type,event_version DESC
                        ) SELECT count(*) FROM latest WHERE state IN ('OPEN','HALF_OPEN')
                        """
                    )
                ).scalar_one()
            )
            base_curve, challenger_curve = self.equity_curves(
                program_id=program.id,
                cutoff=current,
                session=session,
            )
            core_only = _core_only_return(
                session, start_at=program.frozen_at, end_at=current,
            )
        outcomes = tuple(_outcome_from_row(dict(row)) for row in outcome_rows)
        complete_sessions = tuple(
            session_date
            for session_date in expected_sessions
            if {
                str(row["cohort"])
                for row in runs
                if row["signal_session"] == session_date
                and row["complete"] is True
                and row["market_calendar_hash"] == program.market_calendar_hash
                and row["planning_policy_hash"] == program.planning_policy_hash
            }
            == {"BASE", "CHALLENGER"}
        )
        base_ids = tuple(row["id"] for row in plan_rows if row["cohort"] == "BASE")
        challenger_ids = tuple(row["id"] for row in plan_rows if row["cohort"] == "CHALLENGER")
        terminal_ids = tuple(
            row["id"] for row in plan_rows if row["state"] in {"CANCELED", "CLOSED"}
        )
        incomplete_ids = tuple(row["id"] for row in plan_rows if row["state"] == "INCOMPLETE")
        outcome_ids = tuple(row["id"] for row in plan_rows if row["state"] == "CLOSED")
        checkpoint_status = "MISSING" if checkpoint is None else str(checkpoint["status"])
        checkpoint_at = (
            datetime.min.replace(tzinfo=UTC)
            if checkpoint is None
            else checkpoint["broker_observed_at"]
        )
        context = ShadowPromotionContext(
            holdout_sessions=len(expected_sessions),
            expected_base_plan_ids=base_ids,
            expected_challenger_plan_ids=challenger_ids,
            expected_outcome_plan_ids=outcome_ids,
            terminal_plan_ids=terminal_ids,
            incomplete_plan_ids=incomplete_ids,
            complete_session_dates=complete_sessions,
            expected_session_dates=expected_sessions,
            universe_release_hashes=tuple(str(row["universe_release_hash"]) for row in runs),
            market_calendar_hash=program.market_calendar_hash,
            planning_policy_hash=program.planning_policy_hash,
            risk_envelope_hash=program.risk_envelope_hash,
            current_risk_envelope_hash=PRODUCTION_RISK_ENVELOPE_HASH,
            checkpoint_status=checkpoint_status,
            checkpoint_observed_at=checkpoint_at,
            real_paper_open_positions=open_positions,
            real_paper_nonterminal_entries=nonterminal,
            circuit_breaker_open=breaker_open,
            base_equity_curve=base_curve,
            challenger_equity_curve=challenger_curve,
            core_only_return=core_only,
        )
        return outcomes, context

    def qualified_for_promotion(
        self, *, session: Session, active: Mapping[str, Any], now: datetime
    ) -> QualifiedShadowPromotion | None:
        from swing_trading_assistant.strategy.shadow_qualification import qualified_for_promotion

        return qualified_for_promotion(repository=self, session=session, active=active, now=now)

    def persist_assessment(self, assessment: ShadowPromotionAssessment) -> bool:
        program_hash = assessment.metrics.get("program_hash")
        if not isinstance(program_hash, str):
            raise ValueError("Shadow assessment lacks program identity.")
        with self._factory.begin() as session:
            inserted = session.execute(
                text(
                    """
                    INSERT INTO paper_shadow_challenger_assessments
                      (id, program_id, evidence_cutoff, evidence_hash, status,
                       reason_codes, metrics, source_outcome_hashes, complete,
                       promotable, paper_authority, live_authority, created_at)
                    SELECT :id, program.id, :evidence_cutoff, :evidence_hash,
                           :status, CAST(:reason_codes AS jsonb), CAST(:metrics AS jsonb),
                           CAST(:source_outcome_hashes AS jsonb), :complete,
                           :promotable, false, false, :created_at
                    FROM paper_shadow_challenger_programs program
                    WHERE program.program_hash=:program_hash
                    ON CONFLICT (program_id,evidence_hash) DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "id": uuid.uuid5(uuid.NAMESPACE_URL, assessment.evidence_hash),
                    "program_hash": program_hash,
                    "evidence_cutoff": assessment.evidence_cutoff,
                    "evidence_hash": assessment.evidence_hash,
                    "status": assessment.status,
                    "reason_codes": _json(assessment.reason_codes),
                    "metrics": _json(assessment.metrics),
                    "source_outcome_hashes": _json(
                        assessment.metrics.get("source_outcome_hashes", ())
                    ),
                    "complete": assessment.complete,
                    "promotable": assessment.promotable,
                    "created_at": assessment.evidence_cutoff,
                },
            ).scalar_one_or_none()
            return inserted is not None

    def capture_realtime_cycle(
        self, *, plan_id: uuid.UUID, facts: ShadowRawCycleFacts
    ) -> ShadowPendingSettlement:
        """Freeze point-in-time context before delayed market-only settlement."""
        with self._factory.begin() as session:
            plan = _load_plan(session, plan_id)
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"shadow-cohort:{plan.program.id}:{plan.cohort.value}"},
            )
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"shadow-plan:{plan_id}"},
            )
            latest_event = (
                session.execute(
                    text(
                        """
                    SELECT sequence, event_hash, event_data
                    FROM paper_shadow_challenger_lifecycle_events
                    WHERE shadow_plan_id=:plan_id
                    ORDER BY sequence DESC LIMIT 1
                    """
                    ),
                    {"plan_id": plan_id},
                )
                .mappings()
                .one_or_none()
            )
            lifecycle = (
                ShadowLifecycle()
                if latest_event is None
                else _lifecycle_from_value(latest_event["event_data"])
            )
            if lifecycle.state not in {
                ShadowPlanState.OPEN,
                ShadowPlanState.REDUCED,
            }:
                raise RuntimeError("Delayed Shadow capture is only valid for an open lifecycle.")
            unsettled = (
                session.execute(
                    text(
                        """
                    SELECT raw.id, raw.evidence_cutoff_at
                    FROM paper_shadow_challenger_raw_cycles raw
                    LEFT JOIN paper_shadow_challenger_observations observation
                      ON observation.raw_cycle_id=raw.id
                    WHERE raw.shadow_plan_id=:plan_id
                      AND observation.id IS NULL
                    LIMIT 1
                    """
                    ),
                    {"plan_id": plan_id},
                )
                .mappings()
                .one_or_none()
            )
            if (
                unsettled is not None
                and unsettled["evidence_cutoff_at"] != facts.evidence_cutoff_at
            ):
                raise RuntimeError("Shadow plan already has an unsettled realtime cycle.")
            captured = _append_raw_cycle(
                session,
                plan=plan,
                lifecycle=lifecycle,
                lifecycle_event_hash=(
                    None if latest_event is None else str(latest_event["event_hash"])
                ),
                facts=facts,
            )
            raw_row = (
                session.execute(
                    text("SELECT * FROM paper_shadow_challenger_raw_cycles WHERE id=:id"),
                    {"id": captured.id},
                )
                .mappings()
                .one()
            )
            return _pending_from_raw_row(dict(raw_row))

    def pending_settlements(self, *, now: datetime) -> tuple[ShadowPendingSettlement, ...]:
        """Return immutable raw cycles awaiting a consolidated market envelope."""
        current = now.astimezone(UTC)
        with self._factory() as session:
            rows = tuple(
                session.execute(
                    text(
                        """
                        SELECT raw.*
                        FROM paper_shadow_challenger_raw_cycles raw
                        LEFT JOIN paper_shadow_challenger_observations observation
                          ON observation.raw_cycle_id=raw.id
                        JOIN LATERAL (
                          SELECT event.state
                          FROM paper_shadow_challenger_lifecycle_events event
                          WHERE event.shadow_plan_id=raw.shadow_plan_id
                          ORDER BY event.sequence DESC LIMIT 1
                        ) latest ON true
                        WHERE observation.id IS NULL
                          AND raw.evidence_cutoff_at < :now
                          AND latest.state IN ('OPEN','REDUCED')
                        ORDER BY raw.evidence_cutoff_at, raw.shadow_plan_id
                        """
                    ),
                    {"now": current},
                ).mappings()
            )
        return tuple(_pending_from_raw_row(dict(row)) for row in rows)

    def finalize_cycle(
        self,
        *,
        raw_cycle_id: uuid.UUID,
        settlement: ShadowIntervalSettlementFacts,
    ) -> ShadowLifecycle:
        """Attach later consolidated market evidence to frozen realtime context."""
        with self._factory() as session:
            row = (
                session.execute(
                    text(
                        """
                    SELECT raw.*
                    FROM paper_shadow_challenger_raw_cycles raw
                    LEFT JOIN paper_shadow_challenger_observations observation
                      ON observation.raw_cycle_id=raw.id
                    WHERE raw.id=:id AND observation.id IS NULL
                    """
                    ),
                    {"id": raw_cycle_id},
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise RuntimeError("Shadow raw cycle is missing or already settled.")
            pending = _pending_from_raw_row(dict(row))
        if settlement.interval_ended_at != pending.facts.evidence_cutoff_at:
            raise ValueError("Shadow settlement cutoff changed after realtime capture.")
        finalized = replace(
            pending.facts,
            received_at=settlement.settled_at,
            interval_started_at=settlement.interval_started_at,
            interval_ended_at=settlement.interval_ended_at,
            interval_low_trade=settlement.interval_low_trade,
            interval_min_ask=settlement.interval_min_ask,
            interval_min_ask_at=settlement.interval_min_ask_at,
            interval_provider=settlement.interval_provider,
            interval_feed=settlement.interval_feed,
            interval_market_coverage=settlement.interval_market_coverage,
            interval_page_hashes=settlement.interval_page_hashes,
            interval_event_hashes=settlement.interval_event_hashes,
            interval_event_count=settlement.interval_event_count,
            interval_evidence_hash=settlement.interval_evidence_hash,
            interval_complete=True,
        )
        return self._append_cycle_facts(
            plan_id=pending.plan_id,
            facts=finalized,
            raw_cycle_id=pending.id,
            raw_cycle_hash=pending.raw_cycle_hash,
        )

    def append_cycle_facts(
        self, *, plan_id: uuid.UUID, facts: ShadowRawCycleFacts
    ) -> ShadowLifecycle:
        """Immediately evaluate WAITING/ENTRY_PENDING realtime evidence."""
        return self._append_cycle_facts(plan_id=plan_id, facts=facts)

    def _append_cycle_facts(
        self,
        *,
        plan_id: uuid.UUID,
        facts: ShadowRawCycleFacts,
        raw_cycle_id: uuid.UUID | None = None,
        raw_cycle_hash: str | None = None,
    ) -> ShadowLifecycle:
        """Lock one plan, allocate its chain position, and atomically append the cycle."""
        with self._factory.begin() as session:
            plan = _load_plan(session, plan_id)
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"shadow-cohort:{plan.program.id}:{plan.cohort.value}"},
            )
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"shadow-plan:{plan_id}"},
            )
            latest_observation = (
                session.execute(
                    text(
                        """
                        SELECT sequence, observation_hash
                        FROM paper_shadow_challenger_observations
                        WHERE shadow_plan_id = :plan_id
                        ORDER BY sequence DESC LIMIT 1
                        """
                    ),
                    {"plan_id": plan_id},
                )
                .mappings()
                .one_or_none()
            )
            latest_event = (
                session.execute(
                    text(
                        """
                        SELECT sequence, event_hash, event_data
                        FROM paper_shadow_challenger_lifecycle_events
                        WHERE shadow_plan_id = :plan_id
                        ORDER BY sequence DESC LIMIT 1
                        """
                    ),
                    {"plan_id": plan_id},
                )
                .mappings()
                .one_or_none()
            )
            lifecycle = (
                ShadowLifecycle()
                if latest_event is None
                else _lifecycle_from_value(latest_event["event_data"])
            )
            if raw_cycle_id is None:
                if lifecycle.state in {
                    ShadowPlanState.OPEN,
                    ShadowPlanState.REDUCED,
                }:
                    raise RuntimeError(
                        "Open Shadow lifecycle requires two-phase market settlement."
                    )
                immediate = _append_raw_cycle(
                    session,
                    plan=plan,
                    lifecycle=lifecycle,
                    lifecycle_event_hash=(
                        None if latest_event is None else str(latest_event["event_hash"])
                    ),
                    facts=facts,
                )
                raw_cycle_id = immediate.id
                raw_cycle_hash = immediate.raw_cycle_hash
            else:
                raw_row = (
                    session.execute(
                        text(
                            """
                        SELECT raw.*
                        FROM paper_shadow_challenger_raw_cycles raw
                        LEFT JOIN paper_shadow_challenger_observations observation
                          ON observation.raw_cycle_id=raw.id
                        WHERE raw.id=:id AND raw.shadow_plan_id=:plan_id
                          AND observation.id IS NULL
                        FOR UPDATE OF raw
                        """
                        ),
                        {"id": raw_cycle_id, "plan_id": plan_id},
                    )
                    .mappings()
                    .one_or_none()
                )
                if raw_row is None:
                    raise RuntimeError("Shadow raw cycle is missing or already settled.")
                pending = _pending_from_raw_row(dict(raw_row))
                if (
                    raw_cycle_hash != pending.raw_cycle_hash
                    or lifecycle.state not in {ShadowPlanState.OPEN, ShadowPlanState.REDUCED}
                    or facts.evidence_cutoff_at != pending.facts.evidence_cutoff_at
                ):
                    raise RuntimeError(
                        "Shadow settlement no longer matches its frozen realtime cycle."
                    )
                earlier = session.execute(
                    text(
                        """
                        SELECT 1
                        FROM paper_shadow_challenger_raw_cycles raw
                        LEFT JOIN paper_shadow_challenger_observations observation
                          ON observation.raw_cycle_id=raw.id
                        WHERE raw.shadow_plan_id=:plan_id
                          AND observation.id IS NULL
                          AND raw.sequence < :sequence
                        LIMIT 1
                        """
                    ),
                    {"plan_id": plan_id, "sequence": pending.sequence},
                ).scalar_one_or_none()
                if earlier is not None:
                    raise RuntimeError("Shadow raw cycles must settle in capture order.")
            assert raw_cycle_id is not None
            assert raw_cycle_hash is not None
            cycle_key = raw_cycle_hash
            if (
                session.execute(
                    text(
                        """
                    SELECT 1 FROM paper_shadow_challenger_observations
                    WHERE shadow_plan_id = :plan_id AND cycle_key = :cycle_key
                    """
                    ),
                    {"plan_id": plan_id, "cycle_key": cycle_key},
                ).scalar_one_or_none()
                is not None
            ):
                return lifecycle
            holding_session = 0
            highest_complete_close: Decimal | None = None
            highest_complete_close_at: datetime | None = None
            highest_complete_close_hash: str | None = None
            highest_complete_close_source_at: datetime | None = None
            if lifecycle.entry_at is not None:
                holding_session = _holding_session(
                    session, plan_id=plan_id, entry_session=lifecycle.entry_at.date(),
                    current_session=facts.market_session,
                    evidence_cutoff_at=facts.evidence_cutoff_at,
                )
                highest = (
                    session.execute(
                        text(
                            """
                        WITH lineage AS (
                          SELECT bar.session_date, bar.close, bar.ingested_at,
                                 bar.raw_content_hash
                          FROM daily_bars bar
                          JOIN paper_shadow_challenger_plans shadow_plan
                            ON shadow_plan.id = :plan_id
                          JOIN paper_shadow_challenger_evaluations evaluation
                            ON evaluation.id = shadow_plan.source_evaluation_id
                          WHERE bar.instrument_id = evaluation.instrument_id
                            AND bar.provider = 'massive'
                            AND bar.quality_status = 'VALID'
                            AND bar.is_complete = true
                          UNION ALL
                          SELECT revision.session_date, revision.close,
                                 revision.observed_at AS ingested_at,
                                 revision.raw_content_hash
                          FROM daily_bar_revisions revision
                          JOIN paper_shadow_challenger_plans shadow_plan
                            ON shadow_plan.id = :plan_id
                          JOIN paper_shadow_challenger_evaluations evaluation
                            ON evaluation.id = shadow_plan.source_evaluation_id
                          WHERE revision.instrument_id = evaluation.instrument_id
                            AND revision.provider = 'massive'
                        ), canonical AS (
                          SELECT DISTINCT ON (lineage.session_date)
                                 lineage.session_date, lineage.close,
                                 lineage.ingested_at, lineage.raw_content_hash
                          FROM lineage
                          WHERE lineage.ingested_at <= :evidence_cutoff_at
                          ORDER BY lineage.session_date, lineage.ingested_at DESC
                        )
                        SELECT canonical.close, canonical.raw_content_hash,
                               canonical.ingested_at, market.close_at
                        FROM canonical
                        JOIN market_sessions market
                          ON market.session_date = canonical.session_date
                        WHERE market.session_date >= :entry_session
                          AND market.session_date <= :current_session
                          AND market.close_at <= :evidence_cutoff_at
                        ORDER BY canonical.close DESC, market.close_at DESC
                        LIMIT 1
                        """
                        ),
                        {
                            "plan_id": plan_id,
                            "entry_session": lifecycle.entry_at.date(),
                            "current_session": facts.market_session,
                            "evidence_cutoff_at": facts.evidence_cutoff_at,
                        },
                    )
                    .mappings()
                    .one_or_none()
                )
                if highest is not None:
                    highest_complete_close = Decimal(str(highest["close"]))
                    highest_complete_close_at = highest["close_at"]
                    highest_complete_close_hash = str(highest["raw_content_hash"])
                    highest_complete_close_source_at = highest["ingested_at"]
            close_coverage: dict[str, Any] = {}
            if (
                lifecycle.entry_at is not None
                and plan.paper_plan.exit_lifecycle.exit_policy == TRAILING_V2_POLICY
            ):
                # W-04: the v2 chandelier raises only on current completed closes.
                # Recorded in the settlement context of v2 plans only, so every
                # legacy observation and replay is unchanged.
                close_coverage = _trailing_close_coverage(
                    session, plan_id=plan_id, entry_session=lifecycle.entry_at.date(),
                    current_session=facts.market_session,
                    evidence_cutoff_at=facts.evidence_cutoff_at,
                )
            close_evidence: dict[str, Any] = {}
            if plan.paper_plan.exit_lifecycle.exit_policy == "conditional-hold-v1":
                close_evidence = _conditional_close_evidence(
                    session, plan_id=plan_id, market_session=facts.market_session,
                    evidence_cutoff_at=facts.evidence_cutoff_at,
                )
            sequence = 1 if latest_observation is None else int(latest_observation["sequence"]) + 1
            previous_hash = (
                None if latest_observation is None else str(latest_observation["observation_hash"])
            )
            observation = capture_shadow_cycle_observation(
                plan=plan,
                sequence=sequence,
                market_session=facts.market_session,
                regular_window_started_at=facts.regular_window_started_at,
                regular_window_ended_at=facts.regular_window_ended_at,
                evidence_cutoff_at=facts.evidence_cutoff_at,
                received_at=facts.received_at,
                activation=facts.activation,
                gates=facts.gates,
                worker_healthy=facts.worker_healthy,
                broker_healthy=facts.broker_healthy,
                reconciliation_healthy=facts.reconciliation_healthy,
                checkpoint_hash=facts.checkpoint_hash,
                event_snapshot_source_at=facts.event_snapshot_source_at,
                event_snapshot_hash=facts.event_snapshot_hash,
                lifecycle_state=lifecycle.state,
                interval_started_at=facts.interval_started_at,
                interval_ended_at=facts.interval_ended_at,
                interval_low_trade=facts.interval_low_trade,
                interval_min_ask=facts.interval_min_ask,
                interval_min_ask_at=facts.interval_min_ask_at,
                interval_provider=facts.interval_provider,
                interval_feed=facts.interval_feed,
                interval_market_coverage=facts.interval_market_coverage,
                interval_page_hashes=facts.interval_page_hashes,
                interval_event_hashes=facts.interval_event_hashes,
                interval_event_count=facts.interval_event_count,
                interval_evidence_hash=facts.interval_evidence_hash,
                interval_complete=facts.interval_complete,
                previous_observation_hash=previous_hash,
                **close_evidence,
            )
            if observation is None:
                return lifecycle
            result = apply_shadow_observation(
                plan=plan,
                lifecycle=lifecycle,
                observation=observation,
                holding_session=holding_session,
                highest_complete_close=highest_complete_close,
                highest_complete_close_at=highest_complete_close_at,
                event_snapshot_current=facts.event_snapshot_current,
                mandatory_event_exit_due=facts.mandatory_event_exit_due,
                **close_coverage,
            )
            _append_observation(
                session,
                observation,
                raw_cycle_id=raw_cycle_id,
                raw_cycle_hash=raw_cycle_hash,
                cycle_key=cycle_key,
                settlement_context={
                    **observation.completed_close_evidence,
                    **close_coverage,
                    "holding_session": holding_session,
                    "highest_complete_close": highest_complete_close,
                    "highest_complete_close_at": highest_complete_close_at,
                    "highest_complete_close_hash": highest_complete_close_hash,
                    "highest_complete_close_source_at": highest_complete_close_source_at,
                    "event_snapshot_current": facts.event_snapshot_current,
                    "mandatory_event_exit_due": facts.mandatory_event_exit_due,
                    "event_snapshot_source_at": facts.event_snapshot_source_at,
                    "event_snapshot_hash": facts.event_snapshot_hash,
                },
                created_at=facts.received_at,
            )
            if (
                lifecycle.state is ShadowPlanState.WAITING
                and result.state is ShadowPlanState.ENTRY_PENDING
            ):
                claim_status = _claim_shadow_entry_cycle(
                    session,
                    plan=plan,
                    observation=observation,
                    created_at=facts.received_at,
                )
                if claim_status != "CLAIMED":
                    result = replace(
                        result,
                        state=(
                            ShadowPlanState.WAITING
                            if claim_status == "ALREADY_CLAIMED"
                            else ShadowPlanState.INCOMPLETE
                        ),
                        entry_decided_at=None,
                        reason_codes=(
                            "SHADOW_COHORT_CYCLE_ENTRY_ALREADY_CLAIMED"
                            if claim_status == "ALREADY_CLAIMED"
                            else "SHADOW_COHORT_ENTRY_ORDER_INCOMPLETE",
                        ),
                    )
            _append_lifecycle_event(
                session,
                plan=plan,
                lifecycle=result,
                prior_event=latest_event,
                occurred_at=facts.received_at,
            )
            _append_outcome_if_closed(session, plan=plan, lifecycle=result)
            return result


def _append_evaluation_row(
    session: Session, evaluation: ShadowEvaluation, *, created_at: datetime
) -> bool:
    inserted = session.execute(
        text(
            """
            INSERT INTO paper_shadow_challenger_evaluations
              (id, program_id, cohort, instrument_id, symbol, signal_session,
               parameter_hash, input_hash, decision_hash, status,
               decision_snapshot, source_bar_hashes, universe_release_hash,
               market_calendar_hash, paper_authority, live_authority, created_at)
            SELECT :id, :program_id, CAST(:cohort AS varchar), :instrument_id, :symbol,
                   :signal_session, CAST(:parameter_hash AS varchar), :input_hash, :decision_hash,
                   :status, CAST(:decision_snapshot AS jsonb),
                   CAST(:source_bar_hashes AS jsonb), :universe_release_hash,
                   :market_calendar_hash, false, false, :created_at
            FROM paper_shadow_challenger_programs program
            WHERE program.id = :program_id AND program.state = 'FROZEN'
              AND :signal_session >= program.holdout_started_on
              AND :signal_session <= program.holdout_planning_ends_on
              AND :created_at > program.frozen_at
              AND :parameter_hash = CASE WHEN :cohort = 'BASE'
                    THEN program.base_parameter_hash
                    ELSE program.challenger_parameter_hash END
            ON CONFLICT (program_id, cohort, instrument_id, signal_session)
              DO NOTHING
            RETURNING id
            """
        ),
        {
            **asdict(evaluation),
            "cohort": evaluation.cohort.value,
            "decision_snapshot": _json(evaluation.decision_snapshot),
            "source_bar_hashes": _json(evaluation.source_bar_hashes),
            "created_at": created_at,
        },
    ).scalar_one_or_none()
    if inserted is None:
        stored = session.execute(
            text(
                """
                SELECT decision_hash FROM paper_shadow_challenger_evaluations
                WHERE program_id=:program_id AND cohort=:cohort
                  AND instrument_id=:instrument_id AND signal_session=:signal_session
                """
            ),
            {
                "program_id": evaluation.program_id,
                "cohort": evaluation.cohort.value,
                "instrument_id": evaluation.instrument_id,
                "signal_session": evaluation.signal_session,
            },
        ).scalar_one_or_none()
        if stored != evaluation.decision_hash:
            raise RuntimeError("Conflicting Shadow evaluation already exists.")
    return inserted is not None


def _append_plan_row(session: Session, plan: ShadowPlan, *, created_at: datetime) -> bool:
    inserted = session.execute(
        text(
            """
            INSERT INTO paper_shadow_challenger_plans
              (id, program_id, cohort, symbol, signal_session, strategy_version,
               parameter_hash, plan_decision_hash, source_evaluation_id,
               source_evaluation_hash, universe_release_hash, market_calendar_hash,
               planning_policy_hash, portfolio_policy_evidence, plan_snapshot,
               selection_rank, valid_from, expires_at,
               paper_authority, live_authority, created_at)
            SELECT :id, :program_id, CAST(:cohort AS varchar), CAST(:symbol AS varchar),
                   :signal_session, :strategy_version, CAST(:parameter_hash AS varchar),
                   :plan_decision_hash, :source_evaluation_id,
                   CAST(:source_evaluation_hash AS varchar),
                   CAST(:universe_release_hash AS varchar), CAST(:market_calendar_hash AS varchar),
                   CAST(:planning_policy_hash AS varchar),
                   CAST(:portfolio_policy_evidence AS jsonb),
                   CAST(:plan_snapshot AS jsonb), :selection_rank,
                   :valid_from, :expires_at, false, false, :created_at
            FROM paper_shadow_challenger_evaluations evaluation
            JOIN paper_shadow_challenger_programs program
              ON program.id = evaluation.program_id
            WHERE evaluation.id = :source_evaluation_id
              AND evaluation.program_id = :program_id
              AND evaluation.cohort = :cohort
              AND evaluation.symbol = :symbol
              AND evaluation.signal_session = :signal_session
              AND evaluation.parameter_hash = :parameter_hash
              AND evaluation.decision_hash = :source_evaluation_hash
              AND evaluation.status = 'ACCEPTED'
              AND evaluation.universe_release_hash = :universe_release_hash
              AND evaluation.market_calendar_hash = :market_calendar_hash
              AND program.planning_policy_hash = :planning_policy_hash
              AND :created_at > program.frozen_at
            ON CONFLICT (program_id, cohort, plan_decision_hash) DO NOTHING
            RETURNING id
            """
        ),
        {
            "id": plan.id,
            "program_id": plan.program.id,
            "cohort": plan.cohort.value,
            "symbol": plan.paper_plan.symbol,
            "signal_session": plan.signal_session,
            "strategy_version": plan.paper_plan.strategy_version,
            "parameter_hash": plan.parameter_hash,
            "plan_decision_hash": plan.paper_plan.decision_hash,
            "source_evaluation_id": plan.source_evaluation_id,
            "source_evaluation_hash": plan.source_evaluation_hash,
            "universe_release_hash": plan.universe_release_hash,
            "market_calendar_hash": plan.market_calendar_hash,
            "planning_policy_hash": plan.planning_policy_hash,
            "portfolio_policy_evidence": _json(asdict(plan.portfolio_policy_evidence)),
            "selection_rank": plan.selection_rank,
            "plan_snapshot": _json(plan_snapshot(plan.paper_plan)),
            "valid_from": plan.paper_plan.valid_from,
            "expires_at": plan.paper_plan.expires_at,
            "created_at": created_at,
        },
    ).scalar_one_or_none()
    if inserted is None:
        stored = session.execute(
            text(
                """
                SELECT plan_decision_hash FROM paper_shadow_challenger_plans
                WHERE program_id=:program_id AND cohort=:cohort
                  AND plan_decision_hash=:plan_decision_hash
                """
            ),
            {
                "program_id": plan.program.id,
                "cohort": plan.cohort.value,
                "plan_decision_hash": plan.paper_plan.decision_hash,
            },
        ).scalar_one_or_none()
        if stored != plan.paper_plan.decision_hash:
            raise RuntimeError("Conflicting Shadow plan already exists.")
    return inserted is not None


def _lock_planning_pair(
    session: Session, *, program_id: uuid.UUID, signal_session: date
) -> None:
    """Keep pair reads and publication in the same transaction-scoped lock namespace."""
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"shadow-planning-pair:{program_id}:{signal_session}"},
    )


def _verify_planning_pair(
    *,
    program: FrozenShadowProgram,
    runs: tuple[ShadowPlanningRun, ...],
    evaluations: tuple[ShadowEvaluation, ...],
    plans: tuple[ShadowPlan, ...],
) -> None:
    from swing_trading_assistant.strategy.shadow_qualification import (
        verify_evaluation_identity,
        verify_plan_identity,
    )

    if (
        len(runs) != len(program.cohorts)
        or {run.cohort for run in runs} != set(program.cohorts)
        or len({run.signal_session for run in runs}) != 1
        or len({item.id for item in evaluations}) != len(evaluations)
        or len({plan.id for plan in plans}) != len(plans)
    ):
        raise RuntimeError("Shadow planning pair is incomplete or duplicated.")
    day = runs[0].signal_session
    if any(
        item.program_id != program.id or item.signal_session != day for item in evaluations
    ) or any(plan.program.id != program.id or plan.signal_session != day for plan in plans):
        raise RuntimeError("Shadow planning pair contains foreign evidence.")
    for run in runs:
        local_evaluations = sorted(
            (item for item in evaluations if item.cohort is run.cohort),
            key=lambda item: item.symbol,
        )
        local_plans = sorted(
            (plan for plan in plans if plan.cohort is run.cohort),
            key=lambda plan: plan.selection_rank,
        )
        if (
            run.program_id != program.id
            or not program.holdout_started_on <= day <= program.holdout_planning_ends_on
            or run.id
            != shadow_planning_run_id(program_id=program.id, cohort=run.cohort, signal_session=day)
            or run.market_calendar_hash != program.market_calendar_hash
            or run.planning_policy_hash != program.planning_policy_hash
            or run.universe_release_hash != runs[0].universe_release_hash
            or run.expected_symbols != runs[0].expected_symbols
            or run.sensor_bar_hashes != runs[0].sensor_bar_hashes
            or tuple(item.symbol for item in local_evaluations) != run.expected_symbols
            or tuple(item.decision_hash for item in local_evaluations) != run.evaluation_hashes
            or tuple(plan.paper_plan.decision_hash for plan in local_plans)
            != run.selected_plan_hashes
            or tuple(plan.selection_rank for plan in local_plans)
            != tuple(range(1, len(local_plans) + 1))
            or {plan.source_evaluation_id for plan in local_plans}
            != {item.id for item in local_evaluations if item.status == "ACCEPTED"}
        ):
            raise RuntimeError("Shadow planning pair manifest does not match its evidence.")
        by_id = {item.id: item for item in local_evaluations}
        for evaluation in local_evaluations:
            verify_evaluation_identity(program=program, run=run, evaluation=evaluation)
        for plan in local_plans:
            verify_plan_identity(
                program=program, plan=plan, evaluation=by_id[plan.source_evaluation_id]
            )


def _planning_source_hash(
    runs: tuple[ShadowPlanningRun, ...], evaluations: tuple[ShadowEvaluation, ...]
) -> str:
    """Ignore retry wall-clock/ledger outputs, but retain immutable candidate sources."""
    return _hash_json(
        {
            "runs": [
                {
                    "cohort": run.cohort.value,
                    "session": run.signal_session,
                    "universe": run.universe_release_hash,
                    "sensors": run.sensor_bar_hashes,
                    "symbols": run.expected_symbols,
                }
                for run in sorted(runs, key=lambda run: run.cohort)
            ],
            "evaluations": [
                {
                    "id": str(item.id),
                    "input_hash": item.input_hash,
                    "source": item.decision_snapshot["source_strategy_evaluation"],
                    "universe": cast(Mapping[str, Any], item.decision_snapshot["evaluation"])[
                        "decision_snapshot"
                    ]["universe"],
                }
                for item in sorted(evaluations, key=lambda item: (item.cohort, item.symbol))
            ],
        }
    )


def _append_planning_run_row(
    session: Session, run: ShadowPlanningRun, *, created_at: datetime
) -> bool:
    evaluation_rows = tuple(
        session.execute(
            text(
                """
                SELECT decision_hash, symbol
                FROM paper_shadow_challenger_evaluations
                WHERE program_id=:program_id AND cohort=:cohort
                  AND signal_session=:signal_session
                ORDER BY symbol
                """
            ),
            {
                "program_id": run.program_id,
                "cohort": run.cohort.value,
                "signal_session": run.signal_session,
            },
        ).mappings()
    )
    plan_hashes: tuple[str, ...] = tuple(
        session.execute(
            text(
                """
                SELECT plan_decision_hash FROM paper_shadow_challenger_plans
                WHERE program_id=:program_id AND cohort=:cohort
                  AND signal_session=:signal_session
                ORDER BY selection_rank, plan_decision_hash
                """
            ),
            {
                "program_id": run.program_id,
                "cohort": run.cohort.value,
                "signal_session": run.signal_session,
            },
        ).scalars()
    )
    if (
        tuple(str(row["symbol"]) for row in evaluation_rows) != run.expected_symbols
        or tuple(str(row["decision_hash"]) for row in evaluation_rows) != run.evaluation_hashes
        or plan_hashes != run.selected_plan_hashes
    ):
        raise RuntimeError("Shadow planning manifest does not match persisted facts.")
    inserted = session.execute(
        text(
            """
            INSERT INTO paper_shadow_challenger_session_runs
              (id, program_id, cohort, signal_session, universe_release_hash,
               market_calendar_hash, planning_policy_hash, starting_ledger_hash,
               starting_ledger_snapshot, sensor_bar_hashes,
               expected_symbols,
               evaluation_hashes, selected_plan_hashes, run_hash, complete,
               paper_authority, live_authority, created_at)
            VALUES
              (:id, :program_id, :cohort, :signal_session, :universe_release_hash,
               :market_calendar_hash, :planning_policy_hash, :starting_ledger_hash,
               CAST(:starting_ledger_snapshot AS jsonb),
               CAST(:sensor_bar_hashes AS jsonb),
               CAST(:expected_symbols AS jsonb), CAST(:evaluation_hashes AS jsonb),
               CAST(:selected_plan_hashes AS jsonb), :run_hash, true, false, false,
               :created_at)
            ON CONFLICT (program_id, cohort, signal_session) DO NOTHING
            RETURNING id
            """
        ),
        {
            **asdict(run),
            "cohort": run.cohort.value,
            "expected_symbols": _json(run.expected_symbols),
            "starting_ledger_snapshot": _json(run.starting_ledger_snapshot),
            "sensor_bar_hashes": _json(run.sensor_bar_hashes),
            "evaluation_hashes": _json(run.evaluation_hashes),
            "selected_plan_hashes": _json(run.selected_plan_hashes),
            "run_hash": run.run_hash,
            "created_at": created_at,
        },
    ).scalar_one_or_none()
    if inserted is None:
        stored = session.execute(
            text(
                """
                SELECT run_hash FROM paper_shadow_challenger_session_runs
                WHERE program_id=:program_id AND cohort=:cohort
                  AND signal_session=:signal_session
                """
            ),
            {
                "program_id": run.program_id,
                "cohort": run.cohort.value,
                "signal_session": run.signal_session,
            },
        ).scalar_one_or_none()
        if stored != run.run_hash:
            raise RuntimeError("Conflicting Shadow planning run already exists.")
    return inserted is not None


def _hash_json(value: object) -> str:
    import hashlib

    return hashlib.sha256(_json(value).encode()).hexdigest()


def _core_only_return(
    session: Session, *, start_at: datetime, end_at: datetime
) -> Decimal | None:
    """Buy-and-hold return of the core ETF between the last completed closes.

    The "hold the core only" standing challenger is priced from stored VALID
    complete daily bars at the last session close at or before each instant.
    Any missing close returns None, which keeps the assessment INCOMPLETE.
    """
    closes: list[Decimal] = []
    for at in (start_at, end_at):
        close = session.execute(
            text(
                """
                SELECT bar.close
                FROM daily_bars bar
                JOIN instruments instrument ON instrument.id = bar.instrument_id
                JOIN market_sessions market ON market.session_date = bar.session_date
                WHERE instrument.symbol = :symbol
                  AND bar.quality_status = 'VALID' AND bar.is_complete = true
                  AND market.close_at <= :at
                ORDER BY bar.session_date DESC, bar.ingested_at DESC
                LIMIT 1
                """
            ),
            {"symbol": CORE_SYMBOL, "at": at.astimezone(UTC)},
        ).scalars().one_or_none()
        if close is None:
            return None
        closes.append(Decimal(str(close)))
    return core_only_return(closes[0], closes[1])


def _program_from_row(row: dict[str, Any]) -> FrozenShadowProgram:
    return FrozenShadowProgram(
        id=row["id"],
        hypothesis_id=row["hypothesis_id"],
        source_trial_id=row["source_trial_id"],
        strategy_id=str(row["strategy_id"]),
        base_strategy_version=str(row["base_strategy_version"]),
        base_parameter_hash=str(row["base_parameter_hash"]),
        challenger_parameter_hash=str(row["challenger_parameter_hash"]),
        challenger_parameters=row["challenger_parameters"],
        risk_envelope_hash=str(row["risk_envelope_hash"]),
        universe_release_hash=str(row["universe_release_hash"]),
        market_calendar_hash=str(row["market_calendar_hash"]),
        planning_policy_hash=str(row["planning_policy_hash"]),
        historical_evidence_hash=str(row["historical_evidence_hash"]),
        initial_checkpoint_hash=str(row["initial_checkpoint_hash"]),
        initial_equity=Decimal(str(row["initial_equity"])),
        initial_cash=Decimal(str(row["initial_cash"])),
        initial_buying_power=Decimal(str(row["initial_buying_power"])),
        holdout_started_on=row["holdout_started_on"],
        holdout_planning_ends_on=row["holdout_planning_ends_on"],
        frozen_at=row["frozen_at"],
        lifecycle_version=str(row.get("lifecycle_version") or LEGACY_LIFECYCLE_VERSION),
        admission_sessions=row.get("admission_sessions"),
        maturation_sessions=row.get("maturation_sessions"),
        terminal_session_index=row.get("terminal_session_index"),
        descriptive_read_indexes=(
            None
            if row.get("descriptive_read_indexes") is None
            else tuple(int(value) for value in row["descriptive_read_indexes"])
        ),
        frozen_calendar_hash=row.get("frozen_calendar_hash"),
        generation_id=row.get("generation_id"),
        cohort_label=row.get("cohort_label"),
    )


def _paper_plan_from_value(value: dict[str, Any]) -> PaperTradePlan:
    lifecycle = value["exit_lifecycle"]
    return PaperTradePlan(
        strategy_id=str(value["strategy_id"]),
        strategy_version=str(value["strategy_version"]),
        portfolio=str(value["portfolio"]),
        symbol=str(value["symbol"]),
        side=str(value["side"]),
        effective_regime=Regime(str(value["effective_regime"])),
        portfolio_equity=Decimal(str(value["portfolio_equity"])),
        settled_unreserved_cash=Decimal(str(value["settled_unreserved_cash"])),
        risk_budget=Decimal(str(value["risk_budget"])),
        notional_cap=Decimal(str(value["notional_cap"])),
        sizing_risk_per_share=Decimal(str(value["sizing_risk_per_share"])),
        quantity=int(value["quantity"]),
        entry_order_type=str(value["entry_order_type"]),
        entry_trigger=Decimal(str(value["entry_trigger"])),
        maximum_entry=Decimal(str(value["maximum_entry"])),
        initial_stop=Decimal(str(value["initial_stop"])),
        pullback_low=Decimal(str(value["pullback_low"])),
        planned_risk=Decimal(str(value["planned_risk"])),
        maximum_notional=Decimal(str(value["maximum_notional"])),
        valid_from=datetime.fromisoformat(str(value["valid_from"])),
        expires_at=datetime.fromisoformat(str(value["expires_at"])),
        exit_lifecycle=ExitLifecycle(**lifecycle),
        setup_key=str(value["setup_key"]),
        decision_hash=str(value["decision_hash"]),
        portfolio_policy_version=str(value["portfolio_policy_version"]),
        state=str(value["state"]),
    )


def _policy_evidence_from_value(value: object) -> PortfolioPolicyEvidence:
    if not isinstance(value, dict):
        raise RuntimeError("Shadow portfolio-policy evidence is malformed.")
    return PortfolioPolicyEvidence(
        symbol=str(value["symbol"]),
        bucket=str(value["bucket"]),
        sessions=tuple(str(item) for item in value["sessions"]),
        closes=tuple(Decimal(str(item)) for item in value["closes"]),
        bar_content_hashes=tuple(str(item) for item in value["bar_content_hashes"]),
    )


def _load_plan(session: Session, plan_id: uuid.UUID) -> ShadowPlan:
    row = (
        session.execute(
            text(
                """
                SELECT plan.*, program.*,
                       plan.id AS shadow_plan_id,
                       program.id AS shadow_program_id,
                       plan.parameter_hash AS plan_parameter_hash,
                       plan.universe_release_hash AS plan_universe_release_hash,
                       plan.market_calendar_hash AS plan_market_calendar_hash,
                       plan.planning_policy_hash AS plan_planning_policy_hash
                FROM paper_shadow_challenger_plans plan
                JOIN paper_shadow_challenger_programs program
                  ON program.id = plan.program_id
                WHERE plan.id = :plan_id
                """
            ),
            {"plan_id": plan_id},
        )
        .mappings()
        .one()
    )
    values = dict(row)
    program = _program_from_row({**values, "id": values["shadow_program_id"]})
    snapshot = values["plan_snapshot"]
    if not isinstance(snapshot, dict):
        raise RuntimeError("Shadow plan snapshot is malformed.")
    return ShadowPlan(
        id=values["shadow_plan_id"],
        program=program,
        cohort=ShadowCohort(values["cohort"]),
        parameter_hash=str(values["plan_parameter_hash"]),
        signal_session=values["signal_session"],
        paper_plan=_paper_plan_from_value(snapshot),
        source_evaluation_id=values["source_evaluation_id"],
        source_evaluation_hash=str(values["source_evaluation_hash"]),
        universe_release_hash=str(values["plan_universe_release_hash"]),
        market_calendar_hash=str(values["plan_market_calendar_hash"]),
        planning_policy_hash=str(values["plan_planning_policy_hash"]),
        portfolio_policy_evidence=_policy_evidence_from_value(values["portfolio_policy_evidence"]),
        selection_rank=int(values["selection_rank"]),
    )


def _holding_session(
    session: Session, *, plan_id: uuid.UUID, entry_session: date, current_session: date,
    evidence_cutoff_at: datetime,
) -> int:
    """Hold clock: stored sessions from entry through the current session.

    N-09: a confirmed closure of the plan's generation, recorded by the cutoff,
    is not a session and consumes no hold day (legacy plans are unchanged).
    """
    return int(
        session.execute(
            text(
                f"""
                SELECT count(*)
                FROM market_sessions
                WHERE session_date >= :entry_session
                  AND session_date <= :current_session
                  AND {_not_confirmed_closed("market_sessions.session_date")}
                """
            ),
            {
                "entry_session": entry_session,
                "current_session": current_session,
                "plan_id": plan_id,
                "evidence_cutoff_at": evidence_cutoff_at,
            },
        ).scalar_one()
    )


def _trailing_close_coverage(
    session: Session, *, plan_id: uuid.UUID, entry_session: date, current_session: date,
    evidence_cutoff_at: datetime,
) -> dict[str, Any]:
    """How far the highest-close evidence reaches (W-04, PS-099).

    Calendar-first LEFT JOIN over the same lineage as the highest-close query:
    `complete_close_through_at` is the close of the last session before which
    every session since entry has a canonical bar known at the cutoff, and
    `complete_close_expected_at` the latest session that has closed. A missing
    or late bar leaves them unequal, so the v2 chandelier does not raise.
    """
    rows = session.execute(
        text(f"""
            WITH expected AS (
              SELECT session_date, close_at FROM market_sessions
              WHERE session_date >= :entry_session AND session_date <= :current_session
                AND close_at <= :evidence_cutoff_at
                AND {_not_confirmed_closed("market_sessions.session_date")}
            ), lineage AS (
              SELECT bar.session_date, bar.ingested_at
              FROM daily_bars bar
              JOIN paper_shadow_challenger_plans plan ON plan.id = :plan_id
              JOIN paper_shadow_challenger_evaluations evaluation
                ON evaluation.id = plan.source_evaluation_id
              WHERE bar.instrument_id = evaluation.instrument_id
                AND bar.provider = 'massive' AND bar.quality_status = 'VALID'
                AND bar.is_complete = true
              UNION ALL
              SELECT revision.session_date, revision.observed_at AS ingested_at
              FROM daily_bar_revisions revision
              JOIN paper_shadow_challenger_plans plan ON plan.id = :plan_id
              JOIN paper_shadow_challenger_evaluations evaluation
                ON evaluation.id = plan.source_evaluation_id
              WHERE revision.instrument_id = evaluation.instrument_id
                AND revision.provider = 'massive'
            ), known AS (
              SELECT DISTINCT session_date FROM lineage
              WHERE ingested_at <= :evidence_cutoff_at
            )
            SELECT expected.close_at, known.session_date IS NOT NULL AS covered
            FROM expected LEFT JOIN known USING (session_date)
            ORDER BY expected.session_date
        """),
        {"plan_id": plan_id, "entry_session": entry_session,
         "current_session": current_session, "evidence_cutoff_at": evidence_cutoff_at},
    ).mappings().all()
    return trailing_close_coverage(
        tuple((row["close_at"], bool(row["covered"])) for row in rows)
    )


def trailing_close_coverage(
    sessions: tuple[tuple[datetime, bool], ...],
) -> dict[str, Any]:
    """Pure part of `_trailing_close_coverage`: ordered (close_at, covered) rows."""
    through: datetime | None = None
    for close_at, covered in sessions:
        if not covered:
            break
        through = close_at
    return {
        "complete_close_through_at": through,
        "complete_close_expected_at": sessions[-1][0] if sessions else None,
    }


def _conditional_close_evidence(
    session: Session, *, plan_id: uuid.UUID, market_session: date,
    evidence_cutoff_at: datetime,
) -> dict[str, Any]:
    """Freeze six contiguous prior sessions known at this observation's cutoff.

    Calendar-first LEFT JOIN prevents missing bars from silently substituting an
    older session. Revisions ingested after the cutoff never enter the evidence.
    """
    rows = session.execute(
        text(f"""
            WITH expected AS (
              SELECT session_date, close_at FROM market_sessions
              WHERE session_date < :market_session AND close_at < :evidence_cutoff_at
                AND {_not_confirmed_closed("market_sessions.session_date")}
              ORDER BY session_date DESC LIMIT 6
            ), lineage AS (
              SELECT bar.session_date, bar.close, bar.ingested_at, bar.raw_content_hash
              FROM daily_bars bar
              JOIN paper_shadow_challenger_plans plan ON plan.id = :plan_id
              JOIN paper_shadow_challenger_evaluations evaluation
                ON evaluation.id = plan.source_evaluation_id
              WHERE bar.instrument_id = evaluation.instrument_id
                AND bar.provider = 'massive' AND bar.quality_status = 'VALID'
                AND bar.is_complete = true
              UNION ALL
              SELECT revision.session_date, revision.close,
                     revision.observed_at AS ingested_at, revision.raw_content_hash
              FROM daily_bar_revisions revision
              JOIN paper_shadow_challenger_plans plan ON plan.id = :plan_id
              JOIN paper_shadow_challenger_evaluations evaluation
                ON evaluation.id = plan.source_evaluation_id
              WHERE revision.instrument_id = evaluation.instrument_id
                AND revision.provider = 'massive'
            ), canonical AS (
              SELECT DISTINCT ON (session_date)
                     session_date, close, ingested_at, raw_content_hash
              FROM lineage WHERE ingested_at <= :evidence_cutoff_at
              ORDER BY session_date, ingested_at DESC, raw_content_hash DESC
            )
            SELECT expected.session_date, expected.close_at, canonical.close,
                   canonical.ingested_at, canonical.raw_content_hash
            FROM expected LEFT JOIN canonical USING (session_date)
            ORDER BY expected.session_date
        """),
        {"plan_id": plan_id, "market_session": market_session,
         "evidence_cutoff_at": evidence_cutoff_at},
    ).mappings().all()
    if not rows:
        return {}
    result: dict[str, Any] = {"completed_closes_expected_at": rows[-1]["close_at"]}
    if len(rows) != 6 or any(
        row["close"] is None or row["ingested_at"] is None
        or row["raw_content_hash"] is None for row in rows
    ):
        return result
    closes = tuple(Decimal(str(row["close"])) for row in rows)
    if any(not value.is_finite() or value <= 0 for value in closes):
        return result
    result.update(
        completed_closes=closes,
        completed_closes_at=rows[-1]["close_at"],
        completed_close_source_hashes=tuple(str(row["raw_content_hash"]) for row in rows),
        completed_close_source_times=tuple(row["ingested_at"] for row in rows),
    )
    return result


def _append_observation(
    session: Session,
    observation: Any,
    *,
    raw_cycle_id: uuid.UUID,
    raw_cycle_hash: str,
    cycle_key: str,
    settlement_context: dict[str, object],
    created_at: datetime,
) -> None:
    activation = observation.activation
    session.execute(
        text(
            """
            INSERT INTO paper_shadow_challenger_observations
              (id, shadow_plan_id, raw_cycle_id, raw_cycle_hash, sequence,
               program_hash, cohort,
               parameter_hash, plan_decision_hash, previous_observation_hash, cycle_key,
               observation_hash, provider, feed, market_session,
               regular_window_started_at, regular_window_ended_at,
               provider_quote_at, provider_trade_at, evidence_cutoff_at, received_at,
               bid, ask, last_trade, quote_conditions, trade_conditions,
               interval_started_at, interval_ended_at, interval_low_trade,
               interval_min_ask, interval_min_ask_at, interval_provider,
               interval_feed, interval_market_coverage, interval_page_hashes,
               interval_event_hashes, interval_event_count, interval_evidence_hash,
               interval_complete,
               activation_snapshot, settlement_context, gate_snapshot,
               health_snapshot, checkpoint_hash, complete, created_at)
            VALUES
              (:id, :shadow_plan_id, :raw_cycle_id, :raw_cycle_hash,
               :sequence, :program_hash, :cohort,
               :parameter_hash, :plan_decision_hash, :previous_observation_hash, :cycle_key,
               :observation_hash, :provider, :feed, :market_session,
               :regular_window_started_at, :regular_window_ended_at,
               :provider_quote_at, :provider_trade_at, :evidence_cutoff_at, :received_at,
               :bid, :ask, :last_trade, CAST(:quote_conditions AS jsonb),
               CAST(:trade_conditions AS jsonb), :interval_started_at,
               :interval_ended_at, :interval_low_trade, :interval_min_ask,
               :interval_min_ask_at, :interval_provider, :interval_feed,
               :interval_market_coverage, CAST(:interval_page_hashes AS jsonb),
               CAST(:interval_event_hashes AS jsonb), :interval_event_count,
               :interval_evidence_hash, :interval_complete,
               CAST(:activation_snapshot AS jsonb),
               CAST(:settlement_context AS jsonb),
               CAST(:gate_snapshot AS jsonb),
               CAST(:health_snapshot AS jsonb), :checkpoint_hash, true, :created_at)
            """
        ),
        {
            "id": uuid.uuid5(uuid.NAMESPACE_URL, observation.observation_hash),
            "shadow_plan_id": observation.shadow_plan_id,
            "raw_cycle_id": raw_cycle_id,
            "raw_cycle_hash": raw_cycle_hash,
            "sequence": observation.sequence,
            "program_hash": observation.program_hash,
            "cohort": observation.cohort.value,
            "parameter_hash": observation.parameter_hash,
            "plan_decision_hash": observation.plan_decision_hash,
            "previous_observation_hash": observation.previous_observation_hash,
            "cycle_key": cycle_key,
            "observation_hash": observation.observation_hash,
            "provider": activation.source,
            "feed": activation.feed,
            "market_session": observation.market_session,
            "regular_window_started_at": observation.regular_window_started_at,
            "regular_window_ended_at": observation.regular_window_ended_at,
            "provider_quote_at": activation.quote_at,
            "provider_trade_at": activation.last_trade_at,
            "evidence_cutoff_at": observation.evidence_cutoff_at,
            "received_at": observation.received_at,
            "bid": activation.bid,
            "ask": activation.ask,
            "last_trade": activation.last_trade,
            "quote_conditions": _json(activation.quote_conditions),
            "trade_conditions": _json(activation.trade_conditions),
            "interval_started_at": observation.interval_started_at,
            "interval_ended_at": observation.interval_ended_at,
            "interval_low_trade": observation.interval_low_trade,
            "interval_min_ask": observation.interval_min_ask,
            "interval_min_ask_at": observation.interval_min_ask_at,
            "interval_provider": observation.interval_provider,
            "interval_feed": observation.interval_feed,
            "interval_market_coverage": observation.interval_market_coverage,
            "interval_page_hashes": _json(observation.interval_page_hashes),
            "interval_event_hashes": _json(observation.interval_event_hashes),
            "interval_event_count": observation.interval_event_count,
            "interval_evidence_hash": observation.interval_evidence_hash,
            "interval_complete": observation.interval_complete,
            "activation_snapshot": _json(asdict(activation)),
            "settlement_context": _json(settlement_context),
            "gate_snapshot": _json(asdict(observation.gates)),
            "health_snapshot": _json(
                {
                    "worker": observation.worker_healthy,
                    "broker": observation.broker_healthy,
                    "reconciliation": observation.reconciliation_healthy,
                }
            ),
            "checkpoint_hash": observation.checkpoint_hash,
            "created_at": created_at,
        },
    )


def _claim_shadow_entry_cycle(
    session: Session,
    *,
    plan: ShadowPlan,
    observation: Any,
    created_at: datetime,
) -> str:
    """Enforce production's one-new-entry-per-cohort-cycle ordering."""
    rows = tuple(
        session.execute(
            text(
                """
                SELECT candidate.id, candidate.signal_session,
                       candidate.selection_rank,
                       COALESCE(latest.state, 'WAITING') AS state,
                       observed.evidence_cutoff_at,
                       latest.event_hash,
                       observed.observation_hash
                FROM paper_shadow_challenger_plans candidate
                LEFT JOIN LATERAL (
                  SELECT event.state, event.event_hash
                  FROM paper_shadow_challenger_lifecycle_events event
                  WHERE event.shadow_plan_id=candidate.id
                  ORDER BY event.sequence DESC LIMIT 1
                ) latest ON true
                LEFT JOIN LATERAL (
                  SELECT cycle.evidence_cutoff_at, cycle.observation_hash
                  FROM paper_shadow_challenger_observations cycle
                  WHERE cycle.shadow_plan_id=candidate.id
                  ORDER BY cycle.sequence DESC LIMIT 1
                ) observed ON true
                WHERE candidate.program_id=:program_id
                  AND candidate.cohort=:cohort
                  AND candidate.valid_from <= :cutoff
                  AND candidate.expires_at >= :cutoff
                  AND COALESCE(latest.state, 'WAITING')='WAITING'
                ORDER BY candidate.signal_session, candidate.selection_rank,
                         candidate.id
                """
            ),
            {
                "program_id": plan.program.id,
                "cohort": plan.cohort.value,
                "cutoff": observation.evidence_cutoff_at,
            },
        ).mappings()
    )
    ordered_ids = tuple(row["id"] for row in rows)
    if plan.id not in ordered_ids:
        return "ORDER_INCOMPLETE"
    position = ordered_ids.index(plan.id)
    earlier = rows[:position]
    if any(row["evidence_cutoff_at"] != observation.evidence_cutoff_at for row in earlier):
        return "ORDER_INCOMPLETE"
    existing = session.execute(
        text(
            """
            SELECT chosen_plan_id
            FROM paper_shadow_challenger_entry_claims
            WHERE program_id=:program_id AND cohort=:cohort
              AND cycle_cutoff_at=:cutoff
            """
        ),
        {
            "program_id": plan.program.id,
            "cohort": plan.cohort.value,
            "cutoff": observation.evidence_cutoff_at,
        },
    ).scalar_one_or_none()
    if existing is not None:
        return "CLAIMED" if existing == plan.id else "ALREADY_CLAIMED"
    selection_order_hash = _hash_json(tuple(str(value) for value in ordered_ids))
    ledger_hash = _hash_json(
        tuple(
            {
                "plan_id": str(row["id"]),
                "state": str(row["state"]),
                "event_hash": row["event_hash"],
                "observation_hash": row["observation_hash"],
            }
            for row in rows
        )
    )
    claim_hash = _hash_json(
        {
            "schema_version": "prospective-shadow-challenger-v1",
            "program_hash": plan.program.program_hash,
            "cohort": plan.cohort.value,
            "cycle_cutoff_at": observation.evidence_cutoff_at,
            "chosen_plan_id": str(plan.id),
            "selection_order_hash": selection_order_hash,
            "starting_ledger_hash": ledger_hash,
            "paper_authority": False,
            "live_authority": False,
        }
    )
    session.execute(
        text(
            """
            INSERT INTO paper_shadow_challenger_entry_claims
              (id, program_id, cohort, cycle_cutoff_at, chosen_plan_id,
               selection_order_hash, selection_order_snapshot,
               starting_ledger_hash, starting_ledger_snapshot, claim_hash,
               paper_authority, live_authority, created_at)
            VALUES
              (:id, :program_id, :cohort, :cycle_cutoff_at, :chosen_plan_id,
               :selection_order_hash, CAST(:selection_order_snapshot AS jsonb),
               :starting_ledger_hash, CAST(:starting_ledger_snapshot AS jsonb),
               :claim_hash,
               false, false, :created_at)
            """
        ),
        {
            "id": uuid.uuid5(uuid.NAMESPACE_URL, claim_hash),
            "program_id": plan.program.id,
            "cohort": plan.cohort.value,
            "cycle_cutoff_at": observation.evidence_cutoff_at,
            "chosen_plan_id": plan.id,
            "selection_order_hash": selection_order_hash,
            "selection_order_snapshot": _json(tuple(str(value) for value in ordered_ids)),
            "starting_ledger_hash": ledger_hash,
            "starting_ledger_snapshot": _json(
                tuple(
                    {
                        "plan_id": str(row["id"]),
                        "state": str(row["state"]),
                        "event_hash": row["event_hash"],
                        "observation_hash": row["observation_hash"],
                    }
                    for row in rows
                )
            ),
            "claim_hash": claim_hash,
            "created_at": created_at,
        },
    )
    return "CLAIMED"


def _lifecycle_value(lifecycle: ShadowLifecycle) -> dict[str, object]:
    snapshot = asdict(lifecycle)
    if snapshot["exit_state"] is not None and snapshot["exit_state"].get("hold_evaluation") is None:
        snapshot["exit_state"].pop("hold_evaluation", None)
    return cast(dict[str, object], json.loads(_json(snapshot)))


def _lifecycle_from_value(value: dict[str, Any]) -> ShadowLifecycle:
    from swing_trading_assistant.persistence.paper_exit import _hydrate_hold_evaluation

    exit_value = value.get("exit_state")
    pending_value = value.get("pending_exit_command")
    return ShadowLifecycle(
        state=ShadowPlanState(value["state"]),
        last_sequence=int(value["last_sequence"]),
        last_observation_hash=value.get("last_observation_hash"),
        last_received_at=(
            None
            if value.get("last_received_at") is None
            else datetime.fromisoformat(value["last_received_at"])
        ),
        last_evidence_cutoff_at=(
            None
            if value.get("last_evidence_cutoff_at") is None
            else datetime.fromisoformat(value["last_evidence_cutoff_at"])
        ),
        last_provider_trade_at=(
            None
            if value.get("last_provider_trade_at") is None
            else datetime.fromisoformat(value["last_provider_trade_at"])
        ),
        entry_decided_at=(
            None
            if value.get("entry_decided_at") is None
            else datetime.fromisoformat(value["entry_decided_at"])
        ),
        entry_at=(
            None if value.get("entry_at") is None else datetime.fromisoformat(value["entry_at"])
        ),
        entry_price=(None if value.get("entry_price") is None else Decimal(value["entry_price"])),
        quantity=int(value["quantity"]),
        remaining_quantity=int(value["remaining_quantity"]),
        first_target=(
            None if value.get("first_target") is None else Decimal(value["first_target"])
        ),
        highest_complete_close=(
            None
            if value.get("highest_complete_close") is None
            else Decimal(value["highest_complete_close"])
        ),
        exit_state=(
            None
            if exit_value is None
            else PaperExit(
                setup_key=exit_value["setup_key"],
                plan_decision_hash=exit_value["plan_decision_hash"],
                symbol=exit_value["symbol"],
                entry_client_order_id=exit_value["entry_client_order_id"],
                phase=PaperExitPhase(exit_value["phase"]),
                frozen_entry_fills=tuple(
                    EntryFillFact(
                        fill_id=item["fill_id"],
                        quantity=int(item["quantity"]),
                        price=Decimal(item["price"]),
                        filled_at=datetime.fromisoformat(item["filled_at"]),
                    )
                    for item in exit_value["frozen_entry_fills"]
                ),
                frozen_entry_quantity=int(exit_value["frozen_entry_quantity"]),
                frozen_entry_notional=Decimal(exit_value["frozen_entry_notional"]),
                actual_entry=(
                    None
                    if exit_value.get("actual_entry") is None
                    else Decimal(exit_value["actual_entry"])
                ),
                initial_risk=(
                    None
                    if exit_value.get("initial_risk") is None
                    else Decimal(exit_value["initial_risk"])
                ),
                first_target=(
                    None
                    if exit_value.get("first_target") is None
                    else Decimal(exit_value["first_target"])
                ),
                first_reduction_quantity=exit_value.get("first_reduction_quantity"),
                first_reduction_filled_quantity=int(exit_value["first_reduction_filled_quantity"]),
                previous_confirmed_stop=(
                    None
                    if exit_value.get("previous_confirmed_stop") is None
                    else Decimal(exit_value["previous_confirmed_stop"])
                ),
                pending_runner_stop=(
                    None
                    if exit_value.get("pending_runner_stop") is None
                    else Decimal(exit_value["pending_runner_stop"])
                ),
                pending_command_id=exit_value.get("pending_command_id"),
                pending_full_exit_kind=(
                    None
                    if exit_value.get("pending_full_exit_kind") is None
                    else PaperExitCommandKind(exit_value["pending_full_exit_kind"])
                ),
                pending_full_exit_quantity=exit_value.get("pending_full_exit_quantity"),
                last_broker_position_quantity=exit_value.get("last_broker_position_quantity"),
                last_observed_at=(
                    None
                    if exit_value.get("last_observed_at") is None
                    else datetime.fromisoformat(exit_value["last_observed_at"])
                ),
                discrepancy_codes=tuple(exit_value["discrepancy_codes"]),
                hold_evaluation=(None if exit_value.get("hold_evaluation") is None
                                 else _hydrate_hold_evaluation(exit_value["hold_evaluation"])),
            )
        ),
        synthetic_position_quantity=int(value["synthetic_position_quantity"]),
        confirmed_stop=(
            None if value.get("confirmed_stop") is None else Decimal(value["confirmed_stop"])
        ),
        pending_exit_command=(
            None
            if pending_value is None
            else PaperExitCommand(
                command_id=pending_value["command_id"],
                idempotency_key=pending_value["idempotency_key"],
                kind=PaperExitCommandKind(pending_value["kind"]),
                symbol=pending_value["symbol"],
                quantity=int(pending_value["quantity"]),
                reduce_only=bool(pending_value["reduce_only"]),
                stop_price=(
                    None
                    if pending_value.get("stop_price") is None
                    else Decimal(pending_value["stop_price"])
                ),
                required_protective_release_quantity=int(
                    pending_value["required_protective_release_quantity"]
                ),
                maximum_aggregate_sell_quantity=int(
                    pending_value["maximum_aggregate_sell_quantity"]
                ),
            )
        ),
        protective_exit_pending=bool(value["protective_exit_pending"]),
        realized_pnl=Decimal(value["realized_pnl"]),
        maximum_drawdown_r=Decimal(value["maximum_drawdown_r"]),
        realized_r=(None if value.get("realized_r") is None else Decimal(value["realized_r"])),
        gross_return=(
            None if value.get("gross_return") is None else Decimal(value["gross_return"])
        ),
        exit_at=(
            None if value.get("exit_at") is None else datetime.fromisoformat(value["exit_at"])
        ),
        exit_price=(None if value.get("exit_price") is None else Decimal(value["exit_price"])),
        exit_reason=value.get("exit_reason"),
        source_observation_hashes=tuple(value["source_observation_hashes"]),
        reason_codes=tuple(value["reason_codes"]),
    )


def _append_lifecycle_event(
    session: Session,
    *,
    plan: ShadowPlan,
    lifecycle: ShadowLifecycle,
    prior_event: Any,
    occurred_at: datetime,
) -> None:
    sequence = 1 if prior_event is None else int(prior_event["sequence"]) + 1
    previous_hash = None if prior_event is None else str(prior_event["event_hash"])
    value = _lifecycle_value(lifecycle)
    event_hash = _hash_json(
        {
            "plan_id": str(plan.id),
            "sequence": sequence,
            "previous_event_hash": previous_hash,
            "state": lifecycle.state.value,
            "event_data": value,
            "occurred_at": occurred_at,
        }
    )
    session.execute(
        text(
            """
            INSERT INTO paper_shadow_challenger_lifecycle_events
              (id, shadow_plan_id, program_hash, cohort, parameter_hash,
               plan_decision_hash, sequence, previous_event_hash, event_hash,
               state, reason_codes, event_data, occurred_at)
            VALUES
              (:id, :shadow_plan_id, :program_hash, :cohort, :parameter_hash,
               :plan_decision_hash, :sequence, :previous_event_hash, :event_hash,
               :state, CAST(:reason_codes AS jsonb), CAST(:event_data AS jsonb),
               :occurred_at)
            """
        ),
        {
            "id": uuid.uuid5(uuid.NAMESPACE_URL, event_hash),
            "shadow_plan_id": plan.id,
            "program_hash": plan.program.program_hash,
            "cohort": plan.cohort.value,
            "parameter_hash": plan.parameter_hash,
            "plan_decision_hash": plan.paper_plan.decision_hash,
            "sequence": sequence,
            "previous_event_hash": previous_hash,
            "event_hash": event_hash,
            "state": lifecycle.state.value,
            "reason_codes": _json(lifecycle.reason_codes),
            "event_data": _json(value),
            "occurred_at": occurred_at,
        },
    )


def _append_outcome_if_closed(
    session: Session, *, plan: ShadowPlan, lifecycle: ShadowLifecycle
) -> None:
    if lifecycle.state.value != "CLOSED":
        return
    if None in (
        lifecycle.entry_at,
        lifecycle.entry_price,
        lifecycle.exit_at,
        lifecycle.exit_price,
        lifecycle.realized_r,
        lifecycle.gross_return,
        lifecycle.exit_reason,
    ):
        raise RuntimeError("Closed Shadow lifecycle is incomplete.")
    outcome_value = {
        "plan_id": str(plan.id),
        "program_hash": plan.program.program_hash,
        "cohort": plan.cohort.value,
        "parameter_hash": plan.parameter_hash,
        "plan_decision_hash": plan.paper_plan.decision_hash,
        "entry_at": lifecycle.entry_at,
        "exit_at": lifecycle.exit_at,
        "entry_price": lifecycle.entry_price,
        "exit_price": lifecycle.exit_price,
        "realized_r": lifecycle.realized_r,
        "gross_return": lifecycle.gross_return,
        "maximum_drawdown_r": lifecycle.maximum_drawdown_r,
        "exit_reason": lifecycle.exit_reason,
        "source_event_hashes": lifecycle.source_observation_hashes,
    }
    outcome_hash = _hash_json(outcome_value)
    session.execute(
        text(
            """
            INSERT INTO paper_shadow_challenger_outcomes
              (id, shadow_plan_id, program_hash, cohort, parameter_hash,
               plan_decision_hash, entry_at, exit_at, entry_price, exit_price,
               realized_r, gross_return, maximum_drawdown_r, exit_reason,
               source_event_hashes, outcome_hash, complete, created_at)
            VALUES
              (:id, :shadow_plan_id, :program_hash, :cohort, :parameter_hash,
               :plan_decision_hash, :entry_at, :exit_at, :entry_price, :exit_price,
               :realized_r, :gross_return, :maximum_drawdown_r, :exit_reason,
               CAST(:source_event_hashes AS jsonb), :outcome_hash, true, :created_at)
            ON CONFLICT (shadow_plan_id) DO NOTHING
            """
        ),
        {
            "id": uuid.uuid5(uuid.NAMESPACE_URL, outcome_hash),
            **outcome_value,
            "shadow_plan_id": plan.id,
            "source_event_hashes": _json(lifecycle.source_observation_hashes),
            "outcome_hash": outcome_hash,
            "created_at": lifecycle.exit_at,
        },
    )


def _outcome_from_row(row: dict[str, Any]) -> ShadowOutcome:
    return ShadowOutcome(
        plan_id=row["shadow_plan_id"],
        program_id=row["program_id"],
        program_hash=str(row["program_hash"]),
        cohort=ShadowCohort(str(row["cohort"])),
        parameter_hash=str(row["parameter_hash"]),
        plan_decision_hash=str(row["plan_decision_hash"]),
        entry_at=row["entry_at"],
        exit_at=row["exit_at"],
        exit_session=row["exit_session"],
        realized_r=Decimal(str(row["realized_r"])),
        gross_return=Decimal(str(row["gross_return"])),
        maximum_drawdown_r=Decimal(str(row["maximum_drawdown_r"])),
        source_observation_hashes=tuple(str(value) for value in row["source_event_hashes"]),
        complete=bool(row["complete"]),
    )
