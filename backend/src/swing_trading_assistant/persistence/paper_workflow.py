"""PostgreSQL implementation of the Paper execution workflow journal.

The adapter is deliberately persistence-only. It prepares durable dispatches
inside database transactions and returns them to the workflow only after commit;
it has no broker client and performs no network I/O.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import asdict, is_dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.brokers import (
    AlpacaOrderStatusClass,
    AlpacaPaperOrder,
    classify_order_status,
    client_order_id_for,
)
from swing_trading_assistant.execution import (
    MAX_PROTECTION_RECOVERY_ATTEMPTS,
    BrokerOrderObservation,
    BrokerOrderStatus,
    CommandKind,
    ExecutionCommand,
    ExecutionReviewReport,
    PaperExecution,
    PaperExecutionState,
    ReconciliationReport,
    Transition,
    mark_submission_rejected,
    protection_recovery_idempotency_key,
    reconcile_execution,
)
from swing_trading_assistant.persistence.paper_execution import (
    PS102_REJECTED_STOP_REASON,
    PS102_REJECTED_STOP_RECONCILED_REASON,
    IntentTransitionRefused,
    PersistenceConflict,
    _hydrate_execution_command,
    canonical_hash,
    canonical_json,
    entry_intent_idempotency_key,
    record_terminal_broker_fact_while_quarantined,
    stable_id,
    validate_intent_transition,
    verified_unsent_entry_reservation,
)
from swing_trading_assistant.planning import PaperTradePlan
from swing_trading_assistant.workflows.paper_execution import (
    UNSENT_ENTRY_ABANDON_REASONS,
    DispatchOutcome,
    EntryAuthorityKilledBeforeSent,
    JournaledDispatch,
    RejectedProtectiveStop,
    RejectedProtectiveStopOutcome,
    broker_observation_from_alpaca,
)

PLAN_BY_HASH_SQL = """
SELECT id, decision_hash, quantity, entry_trigger, maximum_entry, initial_stop,
       valid_from, expires_at, state, portfolio
FROM trade_plans
WHERE decision_hash = :decision_hash
FOR SHARE
"""

DISPATCH_BY_ID_SQL = """
SELECT dispatch.id, dispatch.trade_plan_id, dispatch.order_intent_id,
       dispatch.attempt_id, dispatch.outbox_action_id, dispatch.command_kind,
       dispatch.idempotency_key, dispatch.command_hash, dispatch.command_snapshot
FROM paper_dispatches dispatch
WHERE dispatch.id = :dispatch_id
"""

DISPATCH_BY_KEY_SQL = """
SELECT dispatch.id AS dispatch_id, dispatch.command_kind, dispatch.idempotency_key,
       dispatch.command_hash, dispatch.command_snapshot, dispatch.attempt_id,
       attempt.attempt_number, attempt.client_order_id AS attempt_client_order_id,
       latest_event.event_type AS latest_attempt_event
FROM paper_dispatches dispatch
JOIN paper_order_attempts attempt ON attempt.id = dispatch.attempt_id
LEFT JOIN LATERAL (
  SELECT event.event_type
  FROM paper_order_attempt_events event
  WHERE event.attempt_id = attempt.id
  ORDER BY event.event_sequence DESC
  LIMIT 1
) latest_event ON true
WHERE dispatch.idempotency_key = :key
"""

LATEST_ENTRY_OBSERVATION_SQL = """
SELECT observation.broker_order_id, observation.status,
       observation.requested_quantity, observation.cumulative_filled_quantity,
       observation.limit_price, observation.observed_at
FROM paper_order_observations observation
JOIN order_intents intent ON intent.id = observation.order_intent_id
JOIN trade_plans plan ON plan.id = intent.trade_plan_id
WHERE plan.decision_hash = :decision_hash AND intent.purpose = 'ENTRY'
  AND observation.observation_quality = 'CURRENT'
ORDER BY observation.observed_at DESC, observation.id DESC
LIMIT 1
"""

LATEST_POSITION_QUANTITY_SQL = """
SELECT COALESCE(item.quantity, 0) AS quantity
FROM portfolios portfolio
JOIN LATERAL (
  SELECT candidate.id
  FROM paper_position_snapshots candidate
  WHERE candidate.portfolio_id = portfolio.id AND candidate.is_complete = true
  ORDER BY candidate.broker_observed_at DESC, candidate.id DESC
  LIMIT 1
) snapshot ON true
LEFT JOIN instruments instrument ON instrument.symbol = :symbol
LEFT JOIN paper_position_snapshot_items item
  ON item.snapshot_id = snapshot.id AND item.instrument_id = instrument.id
WHERE portfolio.portfolio_key = 'CHAMPION_PAPER'
"""


_REJECTION_FIELDS = frozenset({"http_status", "broker_error_code", "broker_error_message"})

# PS-107: the intent reason and attempt boundary of an abandoned never-SENT entry.
ENTRY_UNSENT_ABANDONED_REASON = "ENTRY_UNSENT_ABANDONED"
ABANDONED_BEFORE_BROKER_HTTP = "ABANDONED_BEFORE_BROKER_HTTP"


class UnsentEntryDispatchAbandoned(PersistenceConflict):
    """PS-107: the entry dispatch was abandoned before SENT; it can never be sent."""

# PS-102: an entry-side protective stop the broker refused whose intent never
# left SUBMITTING (written before PS-102). Exactly one attempt with exactly
# SENT then REJECTED, no broker order id in the rejection, no broker observation.
UNRESOLVED_REJECTED_PROTECTIVE_STOPS_SQL = """
SELECT intent.id AS order_intent_id, intent.client_order_id,
       attempt.id AS attempt_id
FROM order_intents intent
JOIN trade_plans plan ON plan.id = intent.trade_plan_id
JOIN paper_order_attempts attempt ON attempt.order_intent_id = intent.id
JOIN LATERAL (
  SELECT event.state
  FROM order_intent_events event
  WHERE event.order_intent_id = intent.id
  ORDER BY event.event_version DESC
  LIMIT 1
) latest_intent ON true
WHERE intent.purpose = 'ENSURE_PROTECTIVE_STOP'
  AND plan.portfolio = 'CHAMPION_PAPER'
  AND intent.client_order_id IS NOT NULL
  AND attempt.client_order_id = intent.client_order_id
  AND latest_intent.state = 'SUBMITTING'
  AND (CAST(:intent_id AS uuid) IS NULL OR intent.id = CAST(:intent_id AS uuid))
  AND (
    SELECT count(*) FROM paper_order_attempts other
    WHERE other.order_intent_id = intent.id
  ) = 1
  AND (
    SELECT array_agg(CAST(event.event_type AS text) ORDER BY event.event_sequence)
    FROM paper_order_attempt_events event
    WHERE event.attempt_id = attempt.id
  ) = ARRAY['SENT', 'REJECTED']::text[]
  AND NOT EXISTS (
    SELECT 1 FROM paper_order_attempt_events event
    WHERE event.attempt_id = attempt.id
      AND event.event_type = 'REJECTED'
      AND (event.event_data ? 'broker_order_id' OR event.event_sequence <> 2)
  )
  AND NOT EXISTS (
    SELECT 1 FROM paper_order_observations observation
    WHERE observation.order_intent_id = intent.id
  )
ORDER BY intent.created_at, intent.id
LIMIT :row_limit
"""


class PostgresPaperExecutionJournal:
    """Durable implementation of ``PaperExecutionJournal``."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def prepare_entry_submission(
        self,
        *,
        plan: PaperTradePlan,
        execution: PaperExecution,
        command: ExecutionCommand,
        prepared_at: datetime,
    ) -> JournaledDispatch:
        _aware(prepared_at, "prepared_at")
        _validate_entry_command(plan, execution, command)
        with self._factory.begin() as session:
            plan_id = _verified_plan_id(session, plan)
            _activate_plan(session, plan_id, prepared_at)
            intent_id = _ensure_intent(
                session,
                plan_id=plan_id,
                command=command,
                created_at=prepared_at,
            )
            _ensure_submission_states(session, intent_id, prepared_at)
            _append_execution_event(session, intent_id, execution, prepared_at)
            return _ensure_dispatch(
                session,
                plan_id=plan_id,
                intent_id=intent_id,
                command=command,
                prepared_at=prepared_at,
            )

    def journal_transition(
        self,
        *,
        plan: PaperTradePlan,
        transition: Transition,
        broker_order: AlpacaPaperOrder | None,
        recorded_at: datetime,
    ) -> tuple[JournaledDispatch, ...]:
        _aware(recorded_at, "recorded_at")
        if transition.execution.plan_decision_hash != plan.decision_hash:
            raise PersistenceConflict("Execution transition belongs to a different Trade Plan.")
        with self._factory.begin() as session:
            plan_id = _verified_plan_id(session, plan)
            entry_intent_id = _entry_intent_id(session, plan_id)
            _append_execution_event(session, entry_intent_id, transition.execution, recorded_at)
            _append_domain_intent_state(
                session, entry_intent_id, transition.execution, recorded_at
            )
            _release_unfilled_terminal_plan(session, plan_id, transition.execution, recorded_at)
            if broker_order is not None:
                observed_intent_id = _intent_for_client_order_id(
                    session, broker_order.client_order_id
                )
                _append_broker_order(
                    session,
                    intent_id=observed_intent_id,
                    order=broker_order,
                    observed_at=recorded_at,
                )
            dispatches = tuple(
                _ensure_followup_dispatch(
                    session,
                    plan_id=plan_id,
                    command=command,
                    prepared_at=recorded_at,
                )
                for command in transition.commands
            )
            if transition.discrepancy_codes:
                _audit(
                    session,
                    action="PAPER_EXECUTION_DISCREPANCY_RECORDED",
                    entity_type="order_intent",
                    entity_id=entry_intent_id,
                    key=f"execution-discrepancy:{canonical_hash(_execution_snapshot(transition.execution))}",
                    data={"codes": transition.discrepancy_codes},
                    occurred_at=recorded_at,
                )
            return dispatches

    def prepare_protection_recovery(
        self,
        *,
        plan: PaperTradePlan,
        execution: PaperExecution,
        quantity: int,
        prepared_at: datetime,
    ) -> JournaledDispatch | None:
        """PS-101: journal (or resume) one bounded recovery stop before any POST.

        Attempts use deterministic keys ``protect:{entry}:{filled}:ps101-{n}``.
        An unsent or unresolved attempt is returned as-is (its stored command,
        never a rewritten one); a resolved attempt (acknowledged or rejected)
        is never reused. Returns None once the episode's attempts are spent.
        """
        _aware(prepared_at, "prepared_at")
        if execution.plan_decision_hash != plan.decision_hash:
            raise PersistenceConflict("Execution belongs to a different Trade Plan.")
        if (
            execution.state is not PaperExecutionState.QUARANTINED
            or execution.broker_order_id is None
            or not 0 < quantity <= execution.filled_quantity - execution.protected_quantity
        ):
            raise PersistenceConflict("Protection recovery is outside its PS-101 boundary.")
        with self._factory.begin() as session:
            plan_id = _verified_plan_id(session, plan)
            entry_intent_id = _entry_intent_id(session, plan_id)
            current, _ = _latest_intent_state(session, entry_intent_id)
            if current != "QUARANTINED":
                raise PersistenceConflict("Protection recovery requires a QUARANTINED entry.")
            _lock(session, f"protection-recovery:{entry_intent_id}")
            for attempt in range(1, MAX_PROTECTION_RECOVERY_ATTEMPTS + 1):
                key = protection_recovery_idempotency_key(
                    execution.client_order_id, execution.filled_quantity, attempt
                )
                row = (
                    session.execute(text(DISPATCH_BY_KEY_SQL), {"key": key})
                    .mappings()
                    .one_or_none()
                )
                if row is None:
                    command = ExecutionCommand(
                        CommandKind.ENSURE_PROTECTIVE_STOP,
                        key,
                        quantity,
                        broker_order_id=execution.broker_order_id,
                        order_type="STOP_MARKET",
                        time_in_force="GTC",
                        protective_stop_price=plan.initial_stop,
                    )
                    dispatch = _ensure_followup_dispatch(
                        session, plan_id=plan_id, command=command, prepared_at=prepared_at
                    )
                    _audit(
                        session,
                        action="PAPER_PROTECTION_RECOVERY_PREPARED",
                        entity_type="order_intent",
                        entity_id=entry_intent_id,
                        key=f"paper-protection-recovery-prepared:{key}",
                        data={
                            "safety_rule": "PS-101",
                            "attempt": attempt,
                            "quantity": quantity,
                            "stop_price": plan.initial_stop,
                            "filled_quantity": execution.filled_quantity,
                            "protected_quantity": execution.protected_quantity,
                        },
                        occurred_at=prepared_at,
                    )
                    return dispatch
                should_dispatch, requires_lookup = _dispatch_recovery_flags(
                    row["latest_attempt_event"]
                )
                if should_dispatch or requires_lookup:
                    return JournaledDispatch(
                        str(row["dispatch_id"]),
                        _hydrate_execution_command(row),
                        should_dispatch,
                        True,
                        True,
                        True,
                        requires_lookup,
                    )
            return None

    def record_protection_recovery_blocked(
        self,
        *,
        plan: PaperTradePlan,
        execution: PaperExecution,
        codes: tuple[str, ...],
        recorded_at: datetime,
    ) -> None:
        """PS-101: an append-only, idempotent fact that recovery stayed quarantined."""
        _aware(recorded_at, "recorded_at")
        if execution.plan_decision_hash != plan.decision_hash:
            raise PersistenceConflict("Execution belongs to a different Trade Plan.")
        with self._factory.begin() as session:
            plan_id = _verified_plan_id(session, plan)
            entry_intent_id = _entry_intent_id(session, plan_id)
            data = {
                "safety_rule": "PS-101",
                "codes": codes,
                "filled_quantity": execution.filled_quantity,
                "protected_quantity": execution.protected_quantity,
            }
            _audit(
                session,
                action="PAPER_PROTECTION_RECOVERY_BLOCKED",
                entity_type="order_intent",
                entity_id=entry_intent_id,
                key=f"paper-protection-recovery-blocked:{entry_intent_id}:{canonical_hash(data)}",
                data=data,
                occurred_at=recorded_at,
            )

    def record_dispatch_outcome(
        self,
        *,
        dispatch_id: str,
        outcome: DispatchOutcome,
        broker_order: AlpacaPaperOrder | None,
        recorded_at: datetime,
        rejection: Mapping[str, object] | None = None,
    ) -> None:
        _aware(recorded_at, "recorded_at")
        try:
            parsed_dispatch_id = uuid.UUID(dispatch_id)
        except ValueError as error:
            raise PersistenceConflict("dispatch_id is not a valid durable identifier.") from error
        with self._factory.begin() as session:
            row = (
                session.execute(text(DISPATCH_BY_ID_SQL), {"dispatch_id": parsed_dispatch_id})
                .mappings()
                .one()
            )
            event_type = _attempt_event_type(outcome)
            event_data: dict[str, object] = {"outcome": outcome.value}
            if outcome is DispatchOutcome.REJECTED and rejection:
                # PS-101 (d): broker HTTP status and Alpaca error code/message only.
                event_data["broker_rejection"] = {
                    str(key): value
                    for key, value in rejection.items()
                    if key in _REJECTION_FIELDS
                }
            if broker_order is not None:
                command_snapshot = row["command_snapshot"]
                lookup_client_id = (
                    str(command_snapshot.get("lookup_client_order_id"))
                    if isinstance(command_snapshot, dict)
                    and command_snapshot.get("lookup_client_order_id") is not None
                    else None
                )
                expected_client_id = (
                    lookup_client_id
                    if outcome is DispatchOutcome.LOOKUP_ACKNOWLEDGED
                    else client_order_id_for(str(row["idempotency_key"]))
                )
                if broker_order.client_order_id != expected_client_id:
                    raise PersistenceConflict(
                        "Broker observation client ID does not match the durable dispatch."
                    )
                event_data.update(
                    {
                        "broker_order_id": broker_order.broker_order_id,
                        "broker_status": broker_order.status,
                    }
                )
                _append_broker_order(
                    session,
                    intent_id=_intent_for_client_order_id(session, broker_order.client_order_id),
                    order=broker_order,
                    observed_at=recorded_at,
                )
            _append_attempt_event(
                session,
                attempt_id=row["attempt_id"],
                event_type=event_type,
                event_data=event_data,
                key=f"dispatch-outcome:{dispatch_id}:{outcome.value}",
                observed_at=recorded_at,
            )
            if outcome is DispatchOutcome.REJECTED:
                _close_rejected_protective_stop(
                    session,
                    intent_id=row["order_intent_id"],
                    attempt_id=row["attempt_id"],
                    dispatch_id=parsed_dispatch_id,
                    recorded_at=recorded_at,
                )
            if outcome is DispatchOutcome.LOOKUP_ACKNOWLEDGED:
                _resolve_entry_unknown(
                    session,
                    trade_plan_id=row["trade_plan_id"],
                    broker_order=broker_order,
                    recorded_at=recorded_at,
                )
            _audit(
                session,
                action="PAPER_DISPATCH_OUTCOME_RECORDED",
                entity_type="paper_dispatch",
                entity_id=parsed_dispatch_id,
                key=f"paper-dispatch-outcome:{dispatch_id}:{outcome.value}",
                data=event_data,
                occurred_at=recorded_at,
            )

    def list_unresolved_rejected_protective_stops(
        self, *, limit: int
    ) -> tuple[RejectedProtectiveStop, ...]:
        """PS-102: refused entry-side stops still SUBMITTING (pre-PS-102 rows)."""
        if not 1 <= limit <= 50:
            raise ValueError("limit must be between 1 and 50.")
        with self._factory() as session:
            rows = (
                session.execute(
                    text(UNRESOLVED_REJECTED_PROTECTIVE_STOPS_SQL),
                    {"intent_id": None, "row_limit": limit},
                )
                .mappings()
                .all()
            )
        return tuple(
            RejectedProtectiveStop(
                order_intent_id=str(row["order_intent_id"]),
                attempt_id=str(row["attempt_id"]),
                client_order_id=str(row["client_order_id"]),
            )
            for row in rows
        )

    def resolve_rejected_protective_stop(
        self, *, stop: RejectedProtectiveStop, looked_up_at: datetime, recorded_at: datetime
    ) -> bool:
        """PS-102: append intent REJECTED after the broker returned not-found.

        Called only after ``GET /v2/orders:by_client_order_id`` raised HTTP 404
        for this exact client order ID. The row is re-verified under a lock in
        the same transaction; anything that changed leaves it untouched.
        """
        _aware(looked_up_at, "looked_up_at")
        _aware(recorded_at, "recorded_at")
        with self._factory.begin() as session:
            intent_id = uuid.UUID(stop.order_intent_id)
            _lock(session, f"execution:{intent_id}")
            row = (
                session.execute(
                    text(UNRESOLVED_REJECTED_PROTECTIVE_STOPS_SQL),
                    {"intent_id": str(intent_id), "row_limit": 1},
                )
                .mappings()
                .one_or_none()
            )
            if (
                row is None
                or str(row["attempt_id"]) != stop.attempt_id
                or str(row["client_order_id"]) != stop.client_order_id
            ):
                return False
            current, version = _latest_intent_state(session, intent_id)
            validate_intent_transition(current, "REJECTED")
            data: dict[str, object] = {
                "safety_rule": "PS-102",
                "attempt_id": stop.attempt_id,
                "lookup": {
                    "method": "GET_ORDER_BY_CLIENT_ORDER_ID",
                    "client_order_id": stop.client_order_id,
                    "result": "NOT_FOUND",
                    "http_status": 404,
                    "looked_up_at": looked_up_at.astimezone(UTC).isoformat(),
                },
            }
            _insert_intent_event(
                session,
                intent_id=intent_id,
                version=version + 1,
                state="REJECTED",
                reason=PS102_REJECTED_STOP_RECONCILED_REASON,
                data=data,
                key=f"ps102-rejected-stop-reconciled:{intent_id}",
                occurred_at=recorded_at,
            )
            _audit(
                session,
                action="PAPER_REJECTED_PROTECTIVE_STOP_RECONCILED",
                entity_type="order_intent",
                entity_id=intent_id,
                key=f"paper-rejected-protective-stop-reconciled:{intent_id}",
                data=data,
                occurred_at=recorded_at,
            )
            return True

    def record_rejected_protective_stop_unresolved(
        self,
        *,
        stop: RejectedProtectiveStop,
        outcome: RejectedProtectiveStopOutcome,
        recorded_at: datetime,
    ) -> None:
        """PS-102: an idempotent fact that the absence proof was not obtained."""
        _aware(recorded_at, "recorded_at")
        data: dict[str, object] = {
            "safety_rule": "PS-102",
            "attempt_id": stop.attempt_id,
            "client_order_id": stop.client_order_id,
            "outcome": outcome.value,
        }
        with self._factory.begin() as session:
            _audit(
                session,
                action="PAPER_REJECTED_PROTECTIVE_STOP_LEFT_UNRESOLVED",
                entity_type="order_intent",
                entity_id=uuid.UUID(stop.order_intent_id),
                key=(
                    "paper-rejected-protective-stop-unresolved:"
                    f"{stop.order_intent_id}:{outcome.value}"
                ),
                data=data,
                occurred_at=recorded_at,
            )

    def mark_dispatch_sent(self, *, dispatch_id: str, sent_at: datetime) -> bool:
        """Durably cross the SENT boundary before any broker HTTP call.

        A replay returns false after any attempt event. The caller must then use
        client-order-id lookup/reconciliation and must never repeat the POST.

        W-47 A4a: a SUBMIT_ENTRY dispatch first takes the portfolio lock (the one
        the governor holds while it appends a kill row), then the attempt lock, the
        order ``abandon_unsent_entry_dispatch`` uses. A replay of an existing
        attempt stays lookup-only (false) even after a kill; only crossing SENT is
        refused, with ``EntryAuthorityKilledBeforeSent`` and nothing written.
        """
        _aware(sent_at, "sent_at")
        try:
            parsed_dispatch_id = uuid.UUID(dispatch_id)
        except ValueError as error:
            raise PersistenceConflict("dispatch_id is not a valid durable identifier.") from error
        with self._factory.begin() as session:
            row = (
                session.execute(text(DISPATCH_BY_ID_SQL), {"dispatch_id": parsed_dispatch_id})
                .mappings()
                .one()
            )
            entry = row["command_kind"] == CommandKind.SUBMIT_ENTRY.value
            if entry:
                _lock(session, "portfolio-entry-claim:CHAMPION_PAPER")
            _lock(session, f"attempt:{row['attempt_id']}")
            latest = session.execute(
                text(
                    "SELECT event_type FROM paper_order_attempt_events "
                    "WHERE attempt_id = :attempt_id "
                    "ORDER BY event_sequence DESC LIMIT 1"
                ),
                {"attempt_id": row["attempt_id"]},
            ).scalar_one_or_none()
            if latest == "ABANDONED":
                # PS-107: abandonment and SENT are exclusive under this lock.
                raise UnsentEntryDispatchAbandoned(
                    "Dispatch was abandoned before broker HTTP; it cannot be sent."
                )
            if latest is not None:
                return False
            if entry and _latest_authority_killed(session):
                raise EntryAuthorityKilledBeforeSent(
                    "The Champion Paper authority is killed (CP1-4); the entry "
                    "reservation cannot cross SENT."
                )
            _append_attempt_event(
                session,
                attempt_id=row["attempt_id"],
                event_type="SENT",
                event_data={"boundary": "BEFORE_BROKER_HTTP"},
                key=f"dispatch-sent:{dispatch_id}",
                observed_at=sent_at,
            )
            _audit(
                session,
                action="PAPER_DISPATCH_SENT_BOUNDARY_RECORDED",
                entity_type="paper_dispatch",
                entity_id=parsed_dispatch_id,
                key=f"paper-dispatch-sent:{dispatch_id}",
                data={"boundary": "BEFORE_BROKER_HTTP"},
                occurred_at=sent_at,
            )
            return True

    def entry_authority_killed(self) -> bool:
        """W-47: the latest Champion Paper activation row carries the kill code."""
        with self._factory.begin() as session:
            return _latest_authority_killed(session)

    def abandon_unsent_entry_dispatch(
        self,
        *,
        plan: PaperTradePlan,
        execution: PaperExecution,
        dispatch_id: str,
        observed_at: datetime,
        reason_code: str,
    ) -> bool:
        """PS-107: retire a verified entry reservation that never crossed SENT.

        The caller has already confirmed by client-order-id lookup that Alpaca
        has no such order. Under the same attempt lock that ``mark_dispatch_sent``
        takes, the attempt must have no event at all: SENT (committed before the
        only entry POST) or any later event refuses (false). Then, atomically:
        attempt ABANDONED (boundary ABANDONED_BEFORE_BROKER_HTTP), intent
        SUBMITTING -> REJECTED, outbox ABANDONED, execution REJECTED, the plan
        released as an unfilled terminal (CLOSED), and the pristine exit
        placeholder, if any, CLOSED. Only the complete verified-reservation
        lineage (PS-067) qualifies; anything else raises.
        """
        _aware(observed_at, "observed_at")
        if reason_code not in UNSENT_ENTRY_ABANDON_REASONS:
            raise ValueError("Unsupported unsent entry abandonment reason.")
        if execution.plan_decision_hash != plan.decision_hash:
            raise PersistenceConflict("Execution belongs to a different Trade Plan.")
        key = entry_intent_idempotency_key(plan.decision_hash)
        try:
            parsed_dispatch_id = uuid.UUID(dispatch_id)
        except ValueError as error:
            raise PersistenceConflict("dispatch_id is not a valid durable identifier.") from error
        with self._factory.begin() as session:
            # Same lock order as the exit journal (portfolio, then exit).
            _lock(session, "portfolio-entry-claim:CHAMPION_PAPER")
            row = (
                session.execute(text(DISPATCH_BY_ID_SQL), {"dispatch_id": parsed_dispatch_id})
                .mappings()
                .one()
            )
            if (
                row["command_kind"] != CommandKind.SUBMIT_ENTRY.value
                or row["idempotency_key"] != key
                or execution.client_order_id != client_order_id_for(key)
            ):
                raise PersistenceConflict("Dispatch is not this Trade Plan's entry.")
            attempt_id = row["attempt_id"]
            _lock(session, f"attempt:{attempt_id}")
            latest = session.execute(
                text(
                    "SELECT event_type FROM paper_order_attempt_events "
                    "WHERE attempt_id = :attempt_id "
                    "ORDER BY event_sequence DESC LIMIT 1"
                ),
                {"attempt_id": attempt_id},
            ).scalar_one_or_none()
            if latest == "ABANDONED":
                return True
            if latest is not None:
                return False
            plan_id = _verified_plan_id(session, plan)
            if row["trade_plan_id"] != plan_id:
                raise PersistenceConflict("Dispatch belongs to a different Trade Plan.")
            portfolio_id = session.execute(
                text("SELECT id FROM portfolios WHERE portfolio_key = 'CHAMPION_PAPER'")
            ).scalar_one()
            reservation = verified_unsent_entry_reservation(
                session, portfolio_id=portfolio_id, decision_hash=plan.decision_hash,
                observed_through=datetime.max.replace(tzinfo=UTC),
            )
            if reservation is None or reservation.client_order_id != execution.client_order_id:
                raise PersistenceConflict("Entry is not a verified unsent reservation.")
            rejected = mark_submission_rejected(execution).execution
            if (
                execution.state is not PaperExecutionState.SUBMISSION_PENDING
                or rejected.state is not PaperExecutionState.REJECTED
                or rejected.filled_quantity != 0
            ):
                raise PersistenceConflict("Only a pending unfilled entry may be abandoned.")
            intent_id = row["order_intent_id"]
            current, version = _latest_intent_state(session, intent_id)
            if current != "SUBMITTING":
                raise PersistenceConflict("Unsent entry intent is not prepared.")
            validate_intent_transition(current, "REJECTED")
            data: dict[str, object] = {
                "dispatch_id": str(parsed_dispatch_id),
                "reason": reason_code,
                "boundary": ABANDONED_BEFORE_BROKER_HTTP,
                "broker_lookup": {
                    "client_order_id": execution.client_order_id,
                    "result": "NOT_FOUND",
                },
            }
            _append_attempt_event(
                session,
                attempt_id=attempt_id,
                event_type="ABANDONED",
                event_data=data,
                key=f"paper-entry-abandoned:{parsed_dispatch_id}",
                observed_at=observed_at,
            )
            _insert_intent_event(
                session,
                intent_id=intent_id,
                version=version + 1,
                state="REJECTED",
                reason=ENTRY_UNSENT_ABANDONED_REASON,
                data=data,
                key=f"paper-entry-intent-abandoned:{parsed_dispatch_id}",
                occurred_at=observed_at,
            )
            outbox = session.execute(
                text(
                    "UPDATE outbox_actions SET state = 'ABANDONED', updated_at = :now "
                    "WHERE id = :id AND state = 'PENDING'"
                ),
                {"id": row["outbox_action_id"], "now": observed_at.astimezone(UTC)},
            )
            if outbox.rowcount != 1:  # type: ignore[attr-defined]
                raise PersistenceConflict("Unsent entry outbox is not pending.")
            _append_execution_event(session, intent_id, rejected, observed_at)
            _release_unfilled_terminal_plan(session, plan_id, rejected, observed_at)
            _close_unsent_entry_exit_placeholder(session, plan, plan_id, observed_at)
            _audit(
                session,
                action="PAPER_ENTRY_UNSENT_DISPATCH_ABANDONED",
                entity_type="paper_dispatch",
                entity_id=parsed_dispatch_id,
                key=f"paper-entry-unsent-abandoned:{parsed_dispatch_id}",
                data={
                    "reason": reason_code,
                    "boundary": ABANDONED_BEFORE_BROKER_HTTP,
                    "reservation_evidence_hash": reservation.evidence_hash,
                },
                occurred_at=observed_at,
            )
            return True

    def reconciliation_report(
        self, *, plan: PaperTradePlan, execution: PaperExecution
    ) -> ReconciliationReport:
        if execution.plan_decision_hash != plan.decision_hash:
            raise PersistenceConflict("Execution belongs to a different Trade Plan.")
        recorded_at = datetime.now(UTC)
        with self._factory.begin() as session:
            _verified_plan_id(
                session, plan,
                allow_terminal_unfilled=execution.filled_quantity == 0 and execution.state in {
                    PaperExecutionState.REJECTED, PaperExecutionState.CANCELED,
                    PaperExecutionState.EXPIRED, PaperExecutionState.KILLED,
                },
            )
            observation_row = (
                session.execute(
                    text(LATEST_ENTRY_OBSERVATION_SQL),
                    {"decision_hash": plan.decision_hash},
                )
                .mappings()
                .one_or_none()
            )
            broker_observation = (
                _stored_broker_observation(plan, execution, observation_row)
                if observation_row is not None
                else None
            )
            position_quantity = session.execute(
                text(LATEST_POSITION_QUANTITY_SQL), {"symbol": plan.symbol}
            ).scalar_one_or_none()
            position_missing = position_quantity is None
            report = reconcile_execution(
                execution,
                plan,
                broker_observation,
                broker_position_quantity=int(position_quantity or 0),
                protected_quantity=execution.protected_quantity,
            )
            if position_missing:
                codes = tuple(
                    dict.fromkeys((*report.discrepancy_codes, "POSITION_SNAPSHOT_MISSING"))
                )
                report = ReconciliationReport(
                    clean=False,
                    discrepancy_codes=codes,
                    local_filled_quantity=report.local_filled_quantity,
                    broker_filled_quantity=report.broker_filled_quantity,
                    broker_position_quantity=report.broker_position_quantity,
                    protected_quantity=report.protected_quantity,
                )
            _store_reconciliation_report(session, plan.decision_hash, report, recorded_at)
            return report

    def record_review(self, *, report: ExecutionReviewReport, recorded_at: datetime) -> None:
        _aware(recorded_at, "recorded_at")
        snapshot = _safe_asdict(report)
        report_hash = canonical_hash(snapshot)
        record_id = stable_id(f"execution-review:{report_hash}")
        with self._factory.begin() as session:
            session.execute(
                text(
                    """
                    INSERT INTO paper_execution_reviews
                      (id, plan_decision_hash, report_hash, report, recorded_at)
                    VALUES (:id, :decision_hash, :report_hash, CAST(:report AS jsonb),
                            :recorded_at)
                    ON CONFLICT (report_hash) DO NOTHING
                    """
                ),
                {
                    "id": record_id,
                    "decision_hash": report.plan_decision_hash,
                    "report_hash": report_hash,
                    "report": canonical_json(snapshot),
                    "recorded_at": recorded_at.astimezone(UTC),
                },
            )
            _audit(
                session,
                action="PAPER_EXECUTION_REVIEW_RECORDED",
                entity_type="paper_execution_review",
                entity_id=record_id,
                key=f"paper-execution-review:{report_hash}",
                data={
                    "plan_decision_hash": report.plan_decision_hash,
                    "report_hash": report_hash,
                    "safe_to_submit": report.safe_to_submit,
                },
                occurred_at=recorded_at,
            )


def _validate_entry_command(
    plan: PaperTradePlan, execution: PaperExecution, command: ExecutionCommand
) -> None:
    expected_key = entry_intent_idempotency_key(plan.decision_hash)
    if command.kind is not CommandKind.SUBMIT_ENTRY or command.idempotency_key != expected_key:
        raise PersistenceConflict("Entry command identity does not match the Trade Plan.")
    if execution.plan_decision_hash != plan.decision_hash:
        raise PersistenceConflict("Execution identity does not match the Trade Plan.")
    if execution.client_order_id != client_order_id_for(expected_key):
        raise PersistenceConflict("Execution client ID does not match the shared derivation.")
    if command.quantity != plan.quantity or command.maximum_limit_price != plan.maximum_entry:
        raise PersistenceConflict("Entry command exceeds or differs from the immutable Trade Plan.")


def _verified_plan_id(
    session: Session, plan: PaperTradePlan, *, allow_terminal_unfilled: bool = False,
) -> uuid.UUID:
    row = (
        session.execute(text(PLAN_BY_HASH_SQL), {"decision_hash": plan.decision_hash})
        .mappings()
        .one()
    )
    expected = {
        "quantity": plan.quantity,
        "entry_trigger": plan.entry_trigger,
        "maximum_entry": plan.maximum_entry,
        "initial_stop": plan.initial_stop,
        "valid_from": plan.valid_from,
        "expires_at": plan.expires_at,
        "portfolio": "CHAMPION_PAPER",
    }
    for field, value in expected.items():
        if row[field] != value:
            raise PersistenceConflict(f"Stored Trade Plan {field} does not match the command.")
    allowed = {"PUBLISHED_NO_SUBMISSION", "ACTIVE"}
    if allow_terminal_unfilled:
        # Read-only reconciliation of an entry that just ended unfilled (its
        # plan was released by ``_release_unfilled_terminal_plan``).
        allowed |= {"CLOSED", "EXPIRED"}
    if row["state"] not in allowed:
        raise PersistenceConflict("Stored Trade Plan is not in an executable lifecycle state.")
    return cast(uuid.UUID, row["id"])


def _entry_intent_id(session: Session, plan_id: uuid.UUID) -> uuid.UUID:
    value = session.execute(
        text("SELECT id FROM order_intents WHERE trade_plan_id = :plan_id AND purpose = 'ENTRY'"),
        {"plan_id": plan_id},
    ).scalar_one_or_none()
    if value is None:
        raise PersistenceConflict("Trade Plan has no durable ENTRY intent.")
    return cast(uuid.UUID, value)


def _activate_plan(session: Session, plan_id: uuid.UUID, occurred_at: datetime) -> None:
    session.execute(
        text(
            "UPDATE trade_plans SET state = 'ACTIVE' "
            "WHERE id = :plan_id AND state = 'PUBLISHED_NO_SUBMISSION'"
        ),
        {"plan_id": plan_id},
    )
    _audit(
        session,
        action="PAPER_TRADE_PLAN_ACTIVATED",
        entity_type="trade_plan",
        entity_id=plan_id,
        key=f"paper-plan-activated:{plan_id}",
        data={"state": "ACTIVE"},
        occurred_at=occurred_at,
    )


def _release_unfilled_terminal_plan(
    session: Session,
    plan_id: uuid.UUID,
    execution: PaperExecution,
    occurred_at: datetime,
) -> None:
    if execution.filled_quantity != 0:
        return
    plan_state = {
        PaperExecutionState.CANCELED: "CLOSED",
        PaperExecutionState.REJECTED: "CLOSED",
        PaperExecutionState.EXPIRED: "EXPIRED",
        PaperExecutionState.KILLED: "CLOSED",
    }.get(execution.state)
    if plan_state is None:
        return
    session.execute(
        text("UPDATE trade_plans SET state = :state WHERE id = :plan_id AND state = 'ACTIVE'"),
        {"plan_id": plan_id, "state": plan_state},
    )
    _audit(
        session,
        action="PAPER_TRADE_PLAN_TERMINATED_UNFILLED",
        entity_type="trade_plan",
        entity_id=plan_id,
        key=f"paper-plan-terminal:{plan_id}:{execution.state.value}",
        data={"state": plan_state, "execution_state": execution.state.value},
        occurred_at=occurred_at,
    )


def _intent_for_client_order_id(session: Session, client_order_id: str) -> uuid.UUID:
    value = session.execute(
        text("SELECT id FROM order_intents WHERE client_order_id = :client_order_id"),
        {"client_order_id": client_order_id},
    ).scalar_one_or_none()
    if value is None:
        raise PersistenceConflict("Broker observation has no matching durable intent.")
    return cast(uuid.UUID, value)


def _ensure_intent(
    session: Session,
    *,
    plan_id: uuid.UUID,
    command: ExecutionCommand,
    created_at: datetime,
) -> uuid.UUID:
    command_snapshot = _command_snapshot(command)
    purpose = "ENTRY" if command.kind is CommandKind.SUBMIT_ENTRY else command.kind.value
    request_hash = canonical_hash(
        {
            "trade_plan_id": plan_id,
            "purpose": purpose,
            "client_order_id": client_order_id_for(command.idempotency_key),
            "request_snapshot": command_snapshot,
        }
    )
    intent_id = stable_id(f"intent:{command.idempotency_key}")
    inserted = session.execute(
        text(
            """
            INSERT INTO order_intents
              (id, trade_plan_id, purpose, state, idempotency_key, request_snapshot,
               created_at, updated_at, request_hash, client_order_id)
            VALUES (:id, :plan_id, :purpose, 'PROPOSED', :key, CAST(:snapshot AS jsonb),
                    :created_at, :created_at, :request_hash, :client_order_id)
            ON CONFLICT DO NOTHING
            RETURNING id
            """
        ),
        {
            "id": intent_id,
            "plan_id": plan_id,
            "purpose": purpose,
            "key": command.idempotency_key,
            "snapshot": canonical_json(command_snapshot),
            "created_at": created_at.astimezone(UTC),
            "request_hash": request_hash,
            "client_order_id": client_order_id_for(command.idempotency_key),
        },
    ).scalar_one_or_none()
    if inserted is not None:
        _insert_intent_event(
            session,
            intent_id=intent_id,
            version=1,
            state="PROPOSED",
            reason="COMMAND_CREATED",
            data={"request_hash": request_hash},
            key=f"command-intent:{command.idempotency_key}:proposed",
            occurred_at=created_at,
        )
        return intent_id
    row = (
        session.execute(
            text(
                "SELECT id, trade_plan_id, purpose, request_hash, client_order_id "
                "FROM order_intents "
                "WHERE idempotency_key = :key"
            ),
            {"key": command.idempotency_key},
        )
        .mappings()
        .one()
    )
    if (
        row["trade_plan_id"] != plan_id
        or row["purpose"] != purpose
        or row["client_order_id"] != client_order_id_for(command.idempotency_key)
    ):
        raise PersistenceConflict("Command idempotency key changed immutable content.")
    if purpose != "ENTRY" and row["request_hash"] != request_hash:
        raise PersistenceConflict("Command idempotency key changed immutable content.")
    return cast(uuid.UUID, row["id"])


def _ensure_submission_states(
    session: Session, intent_id: uuid.UUID, occurred_at: datetime
) -> None:
    current, _ = _latest_intent_state(session, intent_id)
    stages = ("PROPOSED", "RISK_ACCEPTED", "OUTBOXED", "SUBMITTING")
    if current not in stages:
        return
    remaining = dict(
        (
            ("RISK_ACCEPTED", "DETERMINISTIC_GATES_ACCEPTED"),
            ("OUTBOXED", "OUTBOX_PERSISTED"),
            ("SUBMITTING", "ATTEMPT_PREPARED"),
        )
    )
    for state in stages[stages.index(current) + 1 :]:
        reason = remaining[state]
        current, version = _latest_intent_state(session, intent_id)
        validate_intent_transition(current, state)
        _insert_intent_event(
            session,
            intent_id=intent_id,
            version=version + 1,
            state=state,
            reason=reason,
            data={},
            key=f"intent-state:{intent_id}:{state}",
            occurred_at=occurred_at,
        )


def _ensure_followup_dispatch(
    session: Session,
    *,
    plan_id: uuid.UUID,
    command: ExecutionCommand,
    prepared_at: datetime,
) -> JournaledDispatch:
    if command.kind is CommandKind.CANCEL_ENTRY_REMAINDER:
        command = _journaled_cancel_command(session, plan_id=plan_id, command=command)
    intent_id = _ensure_intent(session, plan_id=plan_id, command=command, created_at=prepared_at)
    _ensure_submission_states(session, intent_id, prepared_at)
    return _ensure_dispatch(
        session,
        plan_id=plan_id,
        intent_id=intent_id,
        command=command,
        prepared_at=prepared_at,
    )


def _journaled_cancel_command(
    session: Session, *, plan_id: uuid.UUID, command: ExecutionCommand,
) -> ExecutionCommand:
    """PS-106: a later read with a smaller remainder is the same cancel.

    ``cancel:{entry}:protection-pending`` carries ``requested - filled``, which
    shrinks when another fill lands while the cancel works (TMO: 2, then 1).
    The DELETE targets the whole BUY either way, so the journaled command is
    reused (same intent, same dispatch, never a second DELETE) when only the
    quantity is lower. Any other difference is left to the ordinary conflict.
    """
    row = (
        session.execute(
            text(
                "SELECT trade_plan_id, command_kind, command_hash, command_snapshot "
                "FROM paper_dispatches WHERE idempotency_key = :key"
            ),
            {"key": command.idempotency_key},
        )
        .mappings()
        .one_or_none()
    )
    if row is None or row["trade_plan_id"] != plan_id:
        return command
    snapshot = row["command_snapshot"]
    stored_quantity = snapshot.get("quantity") if isinstance(snapshot, Mapping) else None
    if (
        row["command_kind"] != CommandKind.CANCEL_ENTRY_REMAINDER.value
        or isinstance(stored_quantity, bool)
        or not isinstance(stored_quantity, int)
        or stored_quantity <= command.quantity
    ):
        return command
    journaled = replace(command, quantity=stored_quantity)
    if canonical_hash(_command_snapshot(journaled)) != row["command_hash"]:
        return command
    return journaled


def _ensure_dispatch(
    session: Session,
    *,
    plan_id: uuid.UUID,
    intent_id: uuid.UUID,
    command: ExecutionCommand,
    prepared_at: datetime,
) -> JournaledDispatch:
    snapshot = _command_snapshot(command)
    command_hash = canonical_hash(snapshot)
    attempt_id = stable_id(f"attempt:{command.idempotency_key}:1")
    outbox_id = stable_id(f"outbox:{command.idempotency_key}")
    dispatch_id = stable_id(f"dispatch:{command.idempotency_key}")
    client_order_id = client_order_id_for(command.idempotency_key)
    now = prepared_at.astimezone(UTC)
    session.execute(
        text(
            """
            INSERT INTO outbox_actions
              (id, action_type, idempotency_key, state, payload, attempt, available_at,
               leased_until, created_at, updated_at)
            VALUES (:id, :action_type, :key, 'PENDING', CAST(:payload AS jsonb), 0,
                    :available_at, NULL, :created_at, :created_at)
            ON CONFLICT (idempotency_key) DO NOTHING
            """
        ),
        {
            "id": outbox_id,
            "action_type": command.kind.value,
            "key": f"paper-dispatch:{command.idempotency_key}",
            "payload": canonical_json(snapshot),
            "available_at": now,
            "created_at": now,
        },
    )
    session.execute(
        text(
            """
            INSERT INTO paper_order_attempts
              (id, order_intent_id, attempt_number, client_order_id, request_hash,
               request_snapshot, idempotency_key, prepared_at)
            VALUES (:id, :intent_id, 1, :client_order_id, :request_hash,
                    CAST(:snapshot AS jsonb), :key, :prepared_at)
            ON CONFLICT (idempotency_key) DO NOTHING
            """
        ),
        {
            "id": attempt_id,
            "intent_id": intent_id,
            "client_order_id": client_order_id,
            "request_hash": command_hash,
            "snapshot": canonical_json(snapshot),
            "key": f"paper-dispatch-attempt:{command.idempotency_key}",
            "prepared_at": now,
        },
    )
    inserted_dispatch = session.execute(
        text(
            """
            INSERT INTO paper_dispatches
              (id, trade_plan_id, order_intent_id, attempt_id, outbox_action_id,
               command_kind, idempotency_key, command_hash, command_snapshot, created_at)
            VALUES (:id, :plan_id, :intent_id, :attempt_id, :outbox_id, :command_kind,
                    :key, :command_hash, CAST(:snapshot AS jsonb), :created_at)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id
            """
        ),
        {
            "id": dispatch_id,
            "plan_id": plan_id,
            "intent_id": intent_id,
            "attempt_id": attempt_id,
            "outbox_id": outbox_id,
            "command_kind": command.kind.value,
            "key": command.idempotency_key,
            "command_hash": command_hash,
            "snapshot": canonical_json(snapshot),
            "created_at": now,
        },
    ).scalar_one_or_none()
    stored = (
        session.execute(
            text(
                "SELECT id, command_hash, attempt_id, outbox_action_id FROM paper_dispatches "
                "WHERE idempotency_key = :key"
            ),
            {"key": command.idempotency_key},
        )
        .mappings()
        .one()
    )
    if (
        stored["command_hash"] != command_hash
        or stored["attempt_id"] != attempt_id
        or stored["outbox_action_id"] != outbox_id
    ):
        raise PersistenceConflict("Dispatch idempotency key changed immutable command content.")
    latest_attempt_event = session.execute(
        text(
            "SELECT event_type FROM paper_order_attempt_events "
            "WHERE attempt_id = :attempt_id "
            "ORDER BY event_sequence DESC LIMIT 1"
        ),
        {"attempt_id": attempt_id},
    ).scalar_one_or_none()
    should_dispatch, requires_lookup = _dispatch_recovery_flags(latest_attempt_event)
    _audit(
        session,
        action="PAPER_DISPATCH_PREPARED",
        entity_type="paper_dispatch",
        entity_id=stored["id"],
        key=f"paper-dispatch-prepared:{command.idempotency_key}",
        data={
            "command_kind": command.kind.value,
            "command_hash": command_hash,
            "new_dispatch": inserted_dispatch is not None,
        },
        occurred_at=prepared_at,
    )
    return JournaledDispatch(
        str(stored["id"]),
        command,
        should_dispatch,
        True,
        True,
        True,
        requires_lookup,
    )


def _close_unsent_entry_exit_placeholder(
    session: Session, plan: PaperTradePlan, plan_id: uuid.UUID, observed_at: datetime,
) -> None:
    """PS-107: close the pristine pre-entry exit placeholder with its abandoned entry.

    A CLOSED plan must not keep a nonterminal exit (exit recovery refuses that
    pair). The reservation check already proved the placeholder holds no
    command, action, discrepancy, fill or nonzero position.
    """
    from swing_trading_assistant.execution import (
        PaperExitPhase,
        observed_pristine_entry_placeholder,
    )
    from swing_trading_assistant.persistence.paper_exit import (
        _exit_snapshot,
        _hydrate_exit,
        _insert_exit_event,
        _latest_exit_event,
    )

    _lock(session, f"paper-exit:{plan_id}")
    latest = _latest_exit_event(session, plan_id)
    if latest is None:
        return
    previous = _hydrate_exit(latest["exit_snapshot"], str(latest["exit_hash"]), plan)
    if (
        previous.phase is not PaperExitPhase.AWAITING_ENTRY_TERMINAL
        or latest["command_hashes"] or latest["action_hashes"] or latest["discrepancy_codes"]
        or not observed_pristine_entry_placeholder(previous, plan)
    ):
        raise PersistenceConflict("Exit placeholder is not pristine; entry cannot be abandoned.")
    closed_at = observed_at
    if previous.last_observed_at is not None and closed_at <= previous.last_observed_at:
        # Exit observations advance strictly; keep the order without going back.
        closed_at = previous.last_observed_at + timedelta(microseconds=1)
    closed = replace(previous, phase=PaperExitPhase.CLOSED, last_observed_at=closed_at)
    _insert_exit_event(
        session,
        plan_id=plan_id,
        exit=closed,
        previous_exit_hash=canonical_hash(_exit_snapshot(previous)),
        commands=(),
        actions=(),
        discrepancy_codes=(),
        version=int(latest["event_version"]) + 1,
        occurred_at=observed_at,
    )


def _dispatch_recovery_flags(latest_attempt_event: object | None) -> tuple[bool, bool]:
    if latest_attempt_event is None:
        return True, False
    event = str(latest_attempt_event)
    if event in {"SENT", "UNKNOWN", "ERROR"}:
        return False, True
    if event in {
        "ACKNOWLEDGED",
        "REJECTED",
        "LOOKUP_CONFIRMED_ORDER",
        "LOOKUP_CONFIRMED_ABSENT",
        # PS-107: abandoned before broker HTTP; terminal, never sent or looked up.
        "ABANDONED",
    }:
        return False, False
    raise PersistenceConflict("Stored dispatch has an unsupported attempt event.")


def _append_execution_event(
    session: Session,
    intent_id: uuid.UUID,
    execution: PaperExecution,
    occurred_at: datetime,
) -> None:
    snapshot = _execution_snapshot(execution)
    execution_hash = canonical_hash(snapshot)
    _lock(session, f"execution:{intent_id}")
    replay = session.execute(
        text(
            "SELECT 1 FROM paper_execution_events "
            "WHERE order_intent_id = :intent_id AND execution_hash = :execution_hash LIMIT 1"
        ),
        {"intent_id": intent_id, "execution_hash": execution_hash},
    ).scalar_one_or_none()
    if replay is not None:
        return
    version = (
        int(
            session.execute(
                text(
                    "SELECT COALESCE(MAX(event_version), 0) FROM paper_execution_events "
                    "WHERE order_intent_id = :intent_id"
                ),
                {"intent_id": intent_id},
            ).scalar_one()
        )
        + 1
    )
    session.execute(
        text(
            """
            INSERT INTO paper_execution_events
              (id, order_intent_id, plan_decision_hash, event_version, state,
               execution_hash, execution_snapshot, discrepancy_codes, idempotency_key,
               occurred_at)
            VALUES (:id, :intent_id, :decision_hash, :version, :state, :execution_hash,
                    CAST(:snapshot AS jsonb), CAST(:codes AS jsonb), :key, :occurred_at)
            """
        ),
        {
            "id": stable_id(f"execution-event:{intent_id}:{execution_hash}"),
            "intent_id": intent_id,
            "decision_hash": execution.plan_decision_hash,
            "version": version,
            "state": execution.state.value,
            "execution_hash": execution_hash,
            "snapshot": canonical_json(snapshot),
            "codes": canonical_json(execution.discrepancy_codes),
            "key": f"execution:{intent_id}:{execution_hash}",
            "occurred_at": occurred_at.astimezone(UTC),
        },
    )


# PS-106: terminal intent states a broker fact can set before the entry
# journal's own QUARANTINED arrives (exit journal sees the BUY canceled first).
PS106_TERMINAL_BROKER_FACT_STATES = frozenset({"CANCELED", "EXPIRED"})
PS106_REASON = "PS106_QUARANTINE_AFTER_TERMINAL_BROKER_FACT"


def _append_domain_intent_state(
    session: Session,
    intent_id: uuid.UUID,
    execution: PaperExecution,
    occurred_at: datetime,
) -> None:
    state = execution.state
    target = {
        PaperExecutionState.PUBLISHED: "PROPOSED",
        PaperExecutionState.SUBMISSION_PENDING: "SUBMITTING",
        PaperExecutionState.SUBMISSION_UNCERTAIN: "UNKNOWN",
        PaperExecutionState.SUBMITTED: "ACKNOWLEDGED",
        PaperExecutionState.PARTIALLY_FILLED: "PARTIALLY_FILLED",
        PaperExecutionState.FILLED: "FILLED",
        PaperExecutionState.CANCEL_PENDING: "CANCEL_PENDING",
        PaperExecutionState.CANCELED: "CANCELED",
        PaperExecutionState.REJECTED: "REJECTED",
        PaperExecutionState.EXPIRED: "EXPIRED",
        PaperExecutionState.KILLED: "CANCELED",
        PaperExecutionState.QUARANTINED: "QUARANTINED",
    }[state]
    current, _ = _latest_intent_state(session, intent_id)
    if current == target:
        return
    if target == "QUARANTINED" and current in PS106_TERMINAL_BROKER_FACT_STATES:
        _escalate_terminal_entry_to_quarantine(
            session, intent_id, execution, current, occurred_at
        )
        return
    intermediate: tuple[str, ...] = ()
    if current in {"SUBMITTING", "UNKNOWN"} and target in {
        "PARTIALLY_FILLED",
        "FILLED",
        "CANCEL_PENDING",
    }:
        intermediate = ("ACKNOWLEDGED",)
    for next_state in (*intermediate, target):
        current, version = _latest_intent_state(session, intent_id)
        if current == next_state:
            continue
        validate_intent_transition(current, next_state)
        _insert_intent_event(
            session,
            intent_id=intent_id,
            version=version + 1,
            state=next_state,
            reason="DOMAIN_TRANSITION_RECORDED",
            data={"domain_state": state.value},
            key=f"intent-domain-state:{intent_id}:{next_state}:{state.value}",
            occurred_at=occurred_at,
        )


def _escalate_terminal_entry_to_quarantine(
    session: Session,
    intent_id: uuid.UUID,
    execution: PaperExecution,
    current: str,
    occurred_at: datetime,
) -> None:
    """PS-106: QUARANTINED after a terminal broker fact, append-only and scoped.

    The exit journal may record the BUY ``canceled``/``expired`` (intent
    CANCELED/EXPIRED) before the entry journal records its own QUARANTINED
    (e.g. FILL_INCREASED_WHILE_RISK_FROZEN for a late fill). Quarantine is
    stricter and is what PS-101/PS-103 key off, so one escalation event is
    appended. Only for an ENTRY intent with filled shares; INTENT_TRANSITIONS
    is unchanged, so no other path gains the edge, and anything else is refused
    with the typed error (the worker isolates it to its plan).
    """
    purpose = session.execute(
        text("SELECT purpose FROM order_intents WHERE id = :id"), {"id": intent_id}
    ).scalar_one()
    if purpose != "ENTRY" or execution.filled_quantity <= 0:
        raise IntentTransitionRefused(
            f"Invalid order-intent transition: {current} -> QUARANTINED"
        )
    _insert_intent_event(
        session,
        intent_id=intent_id,
        version=_latest_intent_state(session, intent_id)[1] + 1,
        state="QUARANTINED",
        reason=PS106_REASON,
        data={
            "safety_rule": "PS-106",
            "prior_state": current,
            "domain_state": execution.state.value,
            "filled_quantity": execution.filled_quantity,
            "protected_quantity": execution.protected_quantity,
            "discrepancy_codes": list(execution.discrepancy_codes),
        },
        key=f"intent-ps106-quarantine:{intent_id}:{current}",
        occurred_at=occurred_at,
    )


def _append_broker_order(
    session: Session,
    *,
    intent_id: uuid.UUID,
    order: AlpacaPaperOrder,
    observed_at: datetime,
) -> None:
    snapshot = _safe_asdict(order)
    status = (
        broker_observation_from_alpaca(order, observed_at=observed_at).status.value
        if str(order.side).upper() == "BUY"
        else order.status.strip().upper()
    )
    content = {
        "intent_id": intent_id,
        "broker_order_id": order.broker_order_id,
        "snapshot": snapshot,
    }
    content_hash = canonical_hash(content)
    session.execute(
        text(
            """
            INSERT INTO paper_order_observations
              (id, order_intent_id, broker, broker_order_id, status, side, order_type,
               requested_quantity, cumulative_filled_quantity, limit_price, stop_price,
               broker_updated_at, observed_at, observation_quality, content_hash, raw_snapshot)
            VALUES (:id, :intent_id, 'ALPACA_PAPER', :broker_order_id, :status, :side,
                    :order_type, :quantity, :filled, :limit_price, :stop_price, :observed_at,
                    :observed_at, 'CURRENT', :content_hash, CAST(:snapshot AS jsonb))
            ON CONFLICT (broker, broker_order_id, content_hash) DO NOTHING
            """
        ),
        {
            "id": stable_id(f"workflow-order-observation:{content_hash}"),
            "intent_id": intent_id,
            "broker_order_id": order.broker_order_id,
            "status": status,
            "side": str(order.side).upper(),
            "order_type": order.order_type,
            "quantity": order.quantity,
            "filled": order.filled_quantity,
            "limit_price": order.limit_price,
            "stop_price": order.stop_price,
            "observed_at": observed_at.astimezone(UTC),
            "content_hash": content_hash,
            "snapshot": canonical_json(snapshot),
        },
    )
    _append_terminal_broker_intent_fact(
        session,
        intent_id=intent_id,
        order=order,
        observed_at=observed_at,
    )


def _append_terminal_broker_intent_fact(
    session: Session,
    *,
    intent_id: uuid.UUID,
    order: AlpacaPaperOrder,
    observed_at: datetime,
) -> None:
    status_class = classify_order_status(order.status)
    if status_class is AlpacaOrderStatusClass.FILLED:
        target = "FILLED"
    elif status_class in {
        AlpacaOrderStatusClass.TERMINAL_UNFILLED,
        AlpacaOrderStatusClass.REPLACED,
    }:
        normalized = order.status.strip().lower()
        target = (
            "REJECTED"
            if normalized == "rejected"
            else "EXPIRED"
            if normalized == "expired"
            else "CANCELED"
        )
    else:
        return
    current, version = _latest_intent_state(session, intent_id)
    if current == "QUARANTINED":
        # PS-101: quarantine is terminal; record the broker fact, never rewind.
        record_terminal_broker_fact_while_quarantined(
            session,
            intent_id=intent_id,
            broker_order_id=order.broker_order_id,
            broker_status=order.status,
            target_state=target,
            observed_at=observed_at,
        )
        return
    if current in {target, "CLOSED"} or (current == "PROTECTED" and target == "FILLED"):
        return
    path = (
        ("ACKNOWLEDGED", target)
        if current in {"SUBMITTING", "UNKNOWN"}
        and target in {"FILLED", "CANCELED", "EXPIRED"}
        else (target,)
    )
    for state in path:
        validate_intent_transition(current, state)
        version += 1
        data: dict[str, object] = {
            "broker": "ALPACA_PAPER",
            "broker_order_id": order.broker_order_id,
            "broker_status": order.status,
        }
        _insert_intent_event(
            session,
            intent_id=intent_id,
            version=version,
            state=state,
            reason="BROKER_TERMINAL_ORDER_OBSERVED",
            data=data,
            key=f"broker-terminal:{intent_id}:{state}:{order.broker_order_id}",
            occurred_at=observed_at,
        )
        current = state


def _append_attempt_event(
    session: Session,
    *,
    attempt_id: uuid.UUID,
    event_type: str,
    event_data: dict[str, object],
    key: str,
    observed_at: datetime,
) -> None:
    event_hash = canonical_hash(
        {"attempt_id": attempt_id, "event_type": event_type, "data": event_data}
    )
    _lock(session, f"attempt:{attempt_id}")
    replay = session.execute(
        text("SELECT event_hash FROM paper_order_attempt_events WHERE idempotency_key = :key"),
        {"key": key},
    ).scalar_one_or_none()
    if replay is not None:
        if replay != event_hash:
            raise PersistenceConflict("Dispatch outcome idempotency key changed content.")
        return
    sequence = (
        int(
            session.execute(
                text(
                    "SELECT COALESCE(MAX(event_sequence), 0) FROM paper_order_attempt_events "
                    "WHERE attempt_id = :attempt_id"
                ),
                {"attempt_id": attempt_id},
            ).scalar_one()
        )
        + 1
    )
    session.execute(
        text(
            """
            INSERT INTO paper_order_attempt_events
              (id, attempt_id, event_sequence, event_type, event_hash, event_data,
               idempotency_key, observed_at)
            VALUES (:id, :attempt_id, :sequence, :event_type, :event_hash,
                    CAST(:event_data AS jsonb), :key, :observed_at)
            """
        ),
        {
            "id": stable_id(f"workflow-attempt-event:{key}"),
            "attempt_id": attempt_id,
            "sequence": sequence,
            "event_type": event_type,
            "event_hash": event_hash,
            "event_data": canonical_json(event_data),
            "key": key,
            "observed_at": observed_at.astimezone(UTC),
        },
    )


def _close_rejected_protective_stop(
    session: Session,
    *,
    intent_id: uuid.UUID,
    attempt_id: uuid.UUID,
    dispatch_id: uuid.UUID,
    recorded_at: datetime,
) -> None:
    """PS-102: a broker-refused entry-side stop leaves SUBMITTING for REJECTED.

    ``REJECTED`` is recorded only for a definitive refusal (HTTP 4xx other than
    the ambiguous codes, or submission disabled before any POST); an ambiguous
    outcome is ``UNKNOWN`` and resolved by lookup. Same transaction as the
    attempt event, append-only, scoped to ``ENSURE_PROTECTIVE_STOP``. Any other
    purpose or intent state is left exactly as before.
    """
    purpose: object = session.execute(
        text("SELECT purpose FROM order_intents WHERE id = :intent_id"),
        {"intent_id": intent_id},
    ).scalar_one()
    if purpose != "ENSURE_PROTECTIVE_STOP":
        return
    current, version = _latest_intent_state(session, intent_id)
    if current != "SUBMITTING":
        return
    observed = session.execute(
        text("SELECT 1 FROM paper_order_observations WHERE order_intent_id = :intent_id LIMIT 1"),
        {"intent_id": intent_id},
    ).scalar_one_or_none()
    if observed is not None:
        return
    validate_intent_transition(current, "REJECTED")
    _insert_intent_event(
        session,
        intent_id=intent_id,
        version=version + 1,
        state="REJECTED",
        reason=PS102_REJECTED_STOP_REASON,
        data={
            "safety_rule": "PS-102",
            "attempt_id": str(attempt_id),
            "dispatch_id": str(dispatch_id),
        },
        key=f"ps102-rejected-stop:{intent_id}",
        occurred_at=recorded_at,
    )


def _resolve_entry_unknown(
    session: Session,
    *,
    trade_plan_id: uuid.UUID,
    broker_order: AlpacaPaperOrder | None,
    recorded_at: datetime,
) -> None:
    attempt_id = session.execute(
        text(
            """
            SELECT attempt.id
            FROM paper_order_attempts attempt
            JOIN order_intents intent ON intent.id = attempt.order_intent_id
            JOIN paper_order_attempt_events unknown_event ON unknown_event.attempt_id = attempt.id
            WHERE intent.trade_plan_id = :plan_id AND intent.purpose = 'ENTRY'
              AND unknown_event.event_type = 'UNKNOWN'
              AND NOT EXISTS (
                SELECT 1 FROM paper_order_attempt_events resolution
                WHERE resolution.attempt_id = attempt.id
                  AND resolution.event_sequence > unknown_event.event_sequence
                  AND resolution.event_type IN (
                    'ACKNOWLEDGED', 'REJECTED', 'LOOKUP_CONFIRMED_ORDER',
                    'LOOKUP_CONFIRMED_ABSENT'
                  )
              )
            ORDER BY attempt.attempt_number DESC LIMIT 1
            """
        ),
        {"plan_id": trade_plan_id},
    ).scalar_one_or_none()
    if attempt_id is None:
        return
    data: dict[str, object] = {}
    if broker_order is not None:
        data = {"broker_order_id": broker_order.broker_order_id}
    _append_attempt_event(
        session,
        attempt_id=attempt_id,
        event_type="LOOKUP_CONFIRMED_ORDER",
        event_data=data,
        key=f"entry-unknown-resolved:{attempt_id}",
        observed_at=recorded_at,
    )


def _store_reconciliation_report(
    session: Session,
    decision_hash: str,
    report: ReconciliationReport,
    recorded_at: datetime,
) -> None:
    snapshot = _safe_asdict(report)
    report_hash = canonical_hash({"plan_decision_hash": decision_hash, "report": snapshot})
    record_id = stable_id(f"workflow-reconciliation:{report_hash}")
    session.execute(
        text(
            """
            INSERT INTO paper_reconciliation_reports
              (id, plan_decision_hash, report_hash, report, recorded_at)
            VALUES (:id, :decision_hash, :report_hash, CAST(:report AS jsonb), :recorded_at)
            ON CONFLICT (report_hash) DO NOTHING
            """
        ),
        {
            "id": record_id,
            "decision_hash": decision_hash,
            "report_hash": report_hash,
            "report": canonical_json(snapshot),
            "recorded_at": recorded_at,
        },
    )
    _audit(
        session,
        action="PAPER_RECONCILIATION_REPORT_RECORDED",
        entity_type="paper_reconciliation_report",
        entity_id=record_id,
        key=f"paper-reconciliation-report:{report_hash}",
        data={"plan_decision_hash": decision_hash, "clean": report.clean},
        occurred_at=recorded_at,
    )


def _stored_broker_observation(
    plan: PaperTradePlan,
    execution: PaperExecution,
    row: RowMapping,
) -> BrokerOrderObservation:
    return BrokerOrderObservation(
        broker_order_id=str(row["broker_order_id"]),
        client_order_id=execution.client_order_id,
        symbol=plan.symbol,
        side="BUY",
        requested_quantity=int(row["requested_quantity"]),
        limit_price=Decimal(row["limit_price"]),
        status=BrokerOrderStatus(str(row["status"])),
        cumulative_filled_quantity=int(row["cumulative_filled_quantity"]),
        observed_at=row["observed_at"],
    )


def _attempt_event_type(outcome: DispatchOutcome) -> str:
    return {
        DispatchOutcome.ACKNOWLEDGED: "ACKNOWLEDGED",
        DispatchOutcome.REJECTED: "REJECTED",
        DispatchOutcome.UNKNOWN: "UNKNOWN",
        DispatchOutcome.CANCEL_REQUESTED: "ACKNOWLEDGED",
        DispatchOutcome.LOOKUP_ACKNOWLEDGED: "LOOKUP_CONFIRMED_ORDER",
        DispatchOutcome.LOOKUP_UNRESOLVED: "ERROR",
    }[outcome]


def _latest_intent_state(session: Session, intent_id: uuid.UUID) -> tuple[str, int]:
    row = (
        session.execute(
            text(
                """
            SELECT state, event_version FROM order_intent_events
            WHERE order_intent_id = :intent_id
            ORDER BY event_version DESC LIMIT 1
            """
            ),
            {"intent_id": intent_id},
        )
        .mappings()
        .one()
    )
    return str(row["state"]), int(row["event_version"])


def _insert_intent_event(
    session: Session,
    *,
    intent_id: uuid.UUID,
    version: int,
    state: str,
    reason: str,
    data: dict[str, object],
    key: str,
    occurred_at: datetime,
) -> None:
    event_hash = canonical_hash(
        {"intent_id": intent_id, "state": state, "reason": reason, "data": data}
    )
    session.execute(
        text(
            """
            INSERT INTO order_intent_events
              (id, order_intent_id, event_version, state, reason_code, event_hash,
               event_data, idempotency_key, occurred_at)
            VALUES (:id, :intent_id, :version, :state, :reason, :event_hash,
                    CAST(:data AS jsonb), :key, :occurred_at)
            ON CONFLICT (idempotency_key) DO NOTHING
            """
        ),
        {
            "id": stable_id(f"workflow-intent-event:{key}"),
            "intent_id": intent_id,
            "version": version,
            "state": state,
            "reason": reason,
            "event_hash": event_hash,
            "data": canonical_json(data),
            "key": key,
            "occurred_at": occurred_at.astimezone(UTC),
        },
    )


def _command_snapshot(command: ExecutionCommand) -> dict[str, object]:
    return _safe_asdict(command)


def _execution_snapshot(execution: PaperExecution) -> dict[str, object]:
    return _safe_asdict(execution)


def _safe_asdict(value: object) -> dict[str, object]:
    if isinstance(value, type) or not is_dataclass(value):
        raise TypeError("A durable snapshot must be a dataclass instance.")
    result = asdict(value)  # type: ignore[arg-type]
    return {str(key): item for key, item in result.items()}


def _latest_authority_killed(session: Session) -> bool:
    """W-47 A4a: read under the portfolio lock that the governor's kill row takes.

    K3-8: either checkpoint-kill reason code (Kill 2 or Kill 3) is sufficient.
    """
    # Imported here: checkpoint_kill reads the scorecard, which imports persistence.
    from swing_trading_assistant.strategy.checkpoint_kill import (
        CHECKPOINT_KILL_2_REASON,
        CHECKPOINT_KILL_3_REASON,
    )

    return bool(session.execute(
        text(
            "SELECT COALESCE((SELECT reason_codes @> CAST(:kill2 AS jsonb) "
            "OR reason_codes @> CAST(:kill3 AS jsonb) "
            "FROM paper_strategy_activation_events "
            "ORDER BY occurred_at DESC, id DESC LIMIT 1), false)"
        ),
        {"kill2": f'["{CHECKPOINT_KILL_2_REASON}"]',
         "kill3": f'["{CHECKPOINT_KILL_3_REASON}"]'},
    ).scalar_one())


def _lock(session: Session, scope: str) -> None:
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(CAST(:scope AS text), 0))"),
        {"scope": scope},
    )


def _audit(
    session: Session,
    *,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID,
    key: str,
    data: dict[str, object],
    occurred_at: datetime,
) -> None:
    session.execute(
        text(
            """
            INSERT INTO audit_events
              (id, actor, action, entity_type, entity_id, event_data, occurred_at,
               idempotency_key)
            VALUES (:id, 'system:paper-execution-journal', :action, :entity_type,
                    :entity_id, CAST(:data AS jsonb), :occurred_at, :key)
            ON CONFLICT (idempotency_key) DO NOTHING
            """
        ),
        {
            "id": stable_id(f"workflow-audit:{key}"),
            "action": action,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "data": canonical_json(data),
            "occurred_at": occurred_at.astimezone(UTC),
            "key": key,
        },
    )


def _aware(value: datetime, field: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware.")
