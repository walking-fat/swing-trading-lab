"""Append-only PostgreSQL journal for the pure Champion Paper exit machine.

This adapter persists immutable state transitions and dispatch preparation. It
never calls a broker. Every mutating broker command requires a durable SENT
event before the caller crosses the external side-effect boundary.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any, cast

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.brokers import (
    AlpacaOrderStatusClass,
    AlpacaPaperFill,
    AlpacaPaperOrder,
    PaperOrderRequest,
    PaperOrderSide,
    PaperOrderType,
    PaperTimeInForce,
    classify_order_status,
    client_order_id_for,
)
from swing_trading_assistant.execution import (
    EntryFillFact,
    PaperExit,
    PaperExitCommand,
    PaperExitCommandKind,
    PaperExitPhase,
    PaperExitTransition,
    new_paper_exit,
)
from swing_trading_assistant.execution.exit_evidence import ExitActionEvidence, ExitEvidenceAction
from swing_trading_assistant.execution.paper_exit import (
    MAX_REFUSED_STOP_REPLACES,
    MAX_V2_REFUSED_STOP_REPLACES_TOTAL,
    HoldEvaluation,
    PriorProtection,
    initial_protection_recovery_transition,
    refused_replaces_counted,
)
from swing_trading_assistant.persistence.paper_execution import (
    FillObservation,
    PersistenceConflict,
    PersistResult,
    PostgresPaperExecutionRepository,
    _hydrate_paper_trade_plan,
    _validate_hydrated_plan_columns,
    canonical_hash,
    canonical_json,
    record_terminal_broker_fact_while_quarantined,
    stable_id,
    validate_intent_transition,
)
from swing_trading_assistant.planning import PaperTradePlan
from swing_trading_assistant.strategy.champion_v1.pricing import round_up_cent
from swing_trading_assistant.strategy.exit_policy import TRAILING_V2_POLICY
from swing_trading_assistant.workflows.paper_exit_application import (
    ExitBrokerAction,
    ExitBrokerActionKind,
    ExitDispatchOutcome,
    ExitOrderIdentity,
    JournaledExitDispatch,
)

EXIT_PLAN_SQL = """
SELECT plan.id, plan.decision_hash, plan.quantity, plan.entry_trigger,
       plan.maximum_entry, plan.initial_stop, plan.valid_from, plan.expires_at,
       plan.published_at, plan.decision_snapshot, plan.state, instrument.symbol
FROM trade_plans plan
JOIN signals signal ON signal.id = plan.signal_id
JOIN instruments instrument ON instrument.id = signal.instrument_id
WHERE plan.decision_hash = :decision_hash
  AND plan.portfolio = 'CHAMPION_PAPER'
FOR SHARE
"""

LATEST_EXIT_EVENT_SQL = """
SELECT event.id, event.event_version, event.phase, event.previous_exit_hash,
       event.exit_hash, event.transition_hash, event.exit_snapshot,
       event.command_hashes, event.action_hashes, event.discrepancy_codes
FROM paper_exit_events event
WHERE event.trade_plan_id = :trade_plan_id
ORDER BY event.event_version DESC
LIMIT 1
"""

FIRST_EXIT_EVENT_SQL = LATEST_EXIT_EVENT_SQL.replace(
    "ORDER BY event.event_version DESC", "ORDER BY event.event_version ASC"
)

RECOVERABLE_EXITS_SQL = """
SELECT plan.id, plan.decision_hash, plan.quantity, plan.entry_trigger,
       plan.maximum_entry, plan.initial_stop, plan.valid_from, plan.expires_at,
       plan.published_at, plan.decision_snapshot, plan.state, instrument.symbol,
       latest.id AS exit_event_id, latest.event_version, latest.phase,
       latest.previous_exit_hash, latest.exit_hash, latest.transition_hash,
       latest.exit_snapshot, latest.command_hashes, latest.action_hashes,
       latest.discrepancy_codes
FROM trade_plans plan
JOIN signals signal ON signal.id = plan.signal_id
JOIN instruments instrument ON instrument.id = signal.instrument_id
JOIN LATERAL (
  SELECT event.id, event.event_version, event.phase, event.previous_exit_hash,
         event.exit_hash, event.transition_hash, event.exit_snapshot,
         event.command_hashes, event.action_hashes, event.discrepancy_codes
  FROM paper_exit_events event
  WHERE event.trade_plan_id = plan.id
  ORDER BY event.event_version DESC
  LIMIT 1
) latest ON true
WHERE plan.portfolio = 'CHAMPION_PAPER'
  AND (
    CAST(:decision_hash AS text) IS NULL
    OR plan.decision_hash = CAST(:decision_hash AS text)
  )
  AND (:include_terminal OR latest.phase <> 'CLOSED')
ORDER BY plan.published_at, plan.id
LIMIT :limit
"""

OUTSTANDING_EXIT_DISPATCHES_SQL = """
SELECT dispatch.id AS dispatch_id, dispatch.order_intent_id,
       dispatch.attempt_id, attempt.attempt_number,
       attempt.client_order_id AS attempt_client_order_id,
       outbox.state AS outbox_state, action.id AS exit_action_id,
       action.action_sequence, action.action_id, action.action_kind,
       action.action_hash, action.action_snapshot,
       action.idempotency_key AS action_idempotency_key,
       command.id AS exit_command_id,
       command.command_id, command.kind, command.idempotency_key,
       command.command_hash, command.command_snapshot, command.quantity,
       command.required_protective_release_quantity,
       command.maximum_aggregate_sell_quantity,
       latest.event_type AS latest_attempt_event
FROM paper_exit_dispatches dispatch
JOIN paper_exit_actions action ON action.id = dispatch.exit_action_id
JOIN paper_exit_commands command ON command.id = action.exit_command_id
JOIN paper_order_attempts attempt ON attempt.id = dispatch.attempt_id
JOIN outbox_actions outbox ON outbox.id = dispatch.outbox_action_id
LEFT JOIN LATERAL (
  SELECT event.event_type
  FROM paper_order_attempt_events event
  WHERE event.attempt_id = attempt.id
  ORDER BY event.event_sequence DESC
  LIMIT 1
) latest ON true
WHERE command.trade_plan_id = :trade_plan_id
  AND (
    latest.event_type IS NULL
    OR latest.event_type IN ('SENT', 'REJECTED', 'UNKNOWN', 'ERROR')
    OR (
      latest.event_type = 'LOOKUP_CONFIRMED_ABSENT'
      AND action.action_kind <> 'CANCEL_ORDER'
    )
  )
ORDER BY command.created_at, command.id, action.action_sequence
"""

ALL_EVENT_EXIT_DISPATCHES_SQL = OUTSTANDING_EXIT_DISPATCHES_SQL.replace(
    "  AND (\n"
    "    latest.event_type IS NULL\n"
    "    OR latest.event_type IN ('SENT', 'REJECTED', 'UNKNOWN', 'ERROR')\n"
    "    OR (\n"
    "      latest.event_type = 'LOOKUP_CONFIRMED_ABSENT'\n"
    "      AND action.action_kind <> 'CANCEL_ORDER'\n"
    "    )\n"
    "  )\n",
    "",
)

EXIT_DISPATCH_BY_ID_SQL = """
SELECT dispatch.id, dispatch.attempt_id, dispatch.order_intent_id, dispatch.outbox_action_id,
       attempt.client_order_id AS attempt_client_order_id,
       action.action_id, action.action_kind, action.action_hash,
       action.action_snapshot, action.idempotency_key,
       command.command_id, command.kind, command.command_hash,
       command.command_snapshot
FROM paper_exit_dispatches dispatch
JOIN paper_exit_actions action ON action.id = dispatch.exit_action_id
JOIN paper_exit_commands command ON command.id = action.exit_command_id
JOIN paper_order_attempts attempt ON attempt.id = dispatch.attempt_id
WHERE dispatch.id = :dispatch_id
"""

EXIT_EVENT_COMMAND_HASHES_SQL = """
SELECT command.command_hash
FROM paper_exit_commands command
WHERE command.exit_event_id = :exit_event_id
ORDER BY command.id
"""

EXIT_EVENT_COMMANDS_SQL = """
SELECT command.command_id, command.kind, command.idempotency_key,
       command.command_hash, command.command_snapshot, command.quantity,
       command.required_protective_release_quantity,
       command.maximum_aggregate_sell_quantity
FROM paper_exit_commands command
WHERE command.exit_event_id = :exit_event_id
ORDER BY command.id
"""

EXIT_EVENT_ACTION_HASHES_SQL = """
SELECT action.action_hash
FROM paper_exit_actions action
JOIN paper_exit_commands command ON command.id = action.exit_command_id
WHERE command.exit_event_id = :exit_event_id
ORDER BY command.id, action.action_sequence
"""

EXIT_EVENT_BY_HASH_SQL = """
SELECT event.exit_hash, event.exit_snapshot
FROM paper_exit_events event
WHERE event.trade_plan_id = :trade_plan_id
  AND event.exit_hash = :exit_hash
"""

EXIT_EVENT_CHAIN_SQL = """
SELECT event.id, event.plan_decision_hash, event.event_version, event.phase,
       event.previous_exit_hash, event.exit_hash, event.transition_hash,
       event.exit_snapshot, event.command_hashes, event.action_hashes,
       event.discrepancy_codes
FROM paper_exit_events event
WHERE event.trade_plan_id = :trade_plan_id
ORDER BY event.event_version
"""

# Read every member in the same recovery snapshot, without two SQL round trips
# per historical event. Ordering matches the single-event verification queries.
EXIT_CHAIN_COMMAND_HASHES_SQL = """
SELECT command.exit_event_id, command.command_hash
FROM paper_exit_commands command
JOIN paper_exit_events event ON event.id = command.exit_event_id
WHERE event.trade_plan_id = :trade_plan_id
ORDER BY event.event_version, command.id
"""

EXIT_CHAIN_ACTION_HASHES_SQL = """
SELECT command.exit_event_id, action.action_hash
FROM paper_exit_actions action
JOIN paper_exit_commands command ON command.id = action.exit_command_id
JOIN paper_exit_events event ON event.id = command.exit_event_id
WHERE event.trade_plan_id = :trade_plan_id
ORDER BY event.event_version, command.id, action.action_sequence
"""

ATTEMPT_EVENT_TYPES = frozenset(
    {
        "EXIT_TERMINAL_PARTIAL",
        "SENT",
        "ACKNOWLEDGED",
        "REJECTED",
        "UNKNOWN",
        "ERROR",
        "LOOKUP_CONFIRMED_ORDER",
        "LOOKUP_CONFIRMED_ABSENT",
        "ABANDONED",
        "EXIT_REPLACE_NOT_APPLIED",
    }
)


@dataclass(frozen=True, slots=True)
class RecoverablePaperExit:
    trade_plan_id: uuid.UUID
    plan: PaperTradePlan
    previous_exit: PaperExit
    exit: PaperExit
    transition: PaperExitTransition
    exit_event_version: int
    dispatches: tuple[JournaledExitDispatch, ...]

    @property
    def outstanding_dispatches(self) -> tuple[JournaledExitDispatch, ...]:
        """Compatibility view containing only actionable recovered dispatches."""
        return tuple(
            item for item in self.dispatches if item.should_dispatch or item.requires_lookup
        )


class PostgresPaperExitJournal:
    """Persistence-only boundary for Champion Paper exits."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def initialize_exit(
        self, *, plan: PaperTradePlan, exit: PaperExit, recorded_at: datetime
    ) -> PersistResult:
        """Persist the pristine exit state once before processing observations."""
        _aware(recorded_at, "recorded_at")
        if exit != new_paper_exit(plan):
            raise PersistenceConflict("Initial Paper exit is not pristine for this plan.")
        with self._factory.begin() as session:
            _lock(session, "portfolio-entry-claim:CHAMPION_PAPER")
            plan_id = _verified_exit_plan(session, plan, require_active=False)
            _lock(session, f"paper-exit:{plan_id}")
            first = (
                session.execute(text(FIRST_EXIT_EVENT_SQL), {"trade_plan_id": plan_id})
                .mappings()
                .one_or_none()
            )
            exit_snapshot = _exit_snapshot(exit)
            exit_hash = canonical_hash(exit_snapshot)
            if first is not None:
                if (
                    first["exit_hash"] != exit_hash
                    or int(first["event_version"]) != 1
                    or first["previous_exit_hash"] is not None
                    or not isinstance(first["command_hashes"], list | tuple)
                    or tuple(first["command_hashes"]) != ()
                    or not isinstance(first["action_hashes"], list | tuple)
                    or tuple(first["action_hashes"]) != ()
                    or not isinstance(first["discrepancy_codes"], list | tuple)
                    or tuple(first["discrepancy_codes"]) != ()
                ):
                    raise PersistenceConflict("Paper exit was initialized with different state.")
                return PersistResult(first["id"], False)
            plan_state: str = session.execute(
                text("SELECT state FROM trade_plans WHERE id = :plan_id"),
                {"plan_id": plan_id},
            ).scalar_one()
            if plan_state != "ACTIVE":
                raise PersistenceConflict("Only an ACTIVE Trade Plan may initialize its exit.")
            event_id = _insert_exit_event(
                session,
                plan_id=plan_id,
                exit=exit,
                previous_exit_hash=None,
                commands=(),
                actions=(),
                discrepancy_codes=(),
                version=1,
                occurred_at=recorded_at,
            )
            return PersistResult(event_id, True)

    def journal_transition(
        self,
        *,
        plan: PaperTradePlan,
        transition: PaperExitTransition,
        actions: tuple[ExitBrokerAction, ...],
        recorded_at: datetime,
    ) -> tuple[JournaledExitDispatch, ...]:
        """Atomically append one exact transition and one dispatch per action."""
        _aware(recorded_at, "recorded_at")
        exit_snapshot = _exit_snapshot(transition.exit)
        exit_hash = canonical_hash(exit_snapshot)
        command_hashes = tuple(
            canonical_hash(_command_snapshot(item)) for item in transition.commands
        )
        action_hashes = tuple(canonical_hash(_action_snapshot(item)) for item in actions)
        _validate_transition_actions(transition.commands, actions)
        with self._factory.begin() as session:
            _lock(session, "portfolio-entry-claim:CHAMPION_PAPER")
            plan_id = _verified_exit_plan(session, plan, require_active=False)
            _lock(session, f"paper-exit:{plan_id}")
            replay = (
                session.execute(
                    text(
                        "SELECT id, command_hashes, action_hashes, discrepancy_codes "
                        "FROM paper_exit_events "
                        "WHERE trade_plan_id = :plan_id AND exit_hash = :exit_hash"
                    ),
                    {"plan_id": plan_id, "exit_hash": exit_hash},
                )
                .mappings()
                .one_or_none()
            )
            if replay is not None:
                if (
                    not isinstance(replay["command_hashes"], list | tuple)
                    or tuple(replay["command_hashes"]) != command_hashes
                    or not isinstance(replay["action_hashes"], list | tuple)
                    or tuple(replay["action_hashes"]) != action_hashes
                    or not isinstance(replay["discrepancy_codes"], list | tuple)
                    or tuple(replay["discrepancy_codes"]) != transition.discrepancy_codes
                ):
                    raise PersistenceConflict(
                        "Paper exit replay changed commands, actions, or discrepancies."
                    )
                return _dispatches_for_event(session, cast(uuid.UUID, replay["id"]), plan)
            plan_state: str = session.execute(
                text("SELECT state FROM trade_plans WHERE id = :plan_id"),
                {"plan_id": plan_id},
            ).scalar_one()
            if plan_state != "ACTIVE":
                raise PersistenceConflict("Only an ACTIVE Trade Plan may advance its exit.")
            latest = _latest_exit_event(session, plan_id)
            if latest is None:
                previous_exit = new_paper_exit(plan)
                _insert_exit_event(
                    session,
                    plan_id=plan_id,
                    exit=previous_exit,
                    previous_exit_hash=None,
                    commands=(),
                    actions=(),
                    discrepancy_codes=(),
                    version=1,
                    occurred_at=recorded_at,
                )
                latest = _latest_exit_event(session, plan_id)
                assert latest is not None
            else:
                previous_exit = _hydrate_exit(
                    latest["exit_snapshot"], str(latest["exit_hash"]), plan
                )
            _validate_exit_transition(plan, previous_exit, transition)
            if transition.exit.refused_stop_replaces != previous_exit.refused_stop_replaces:
                # v2 targets change only with the history (refused_replace_release).
                _verify_refused_replace(session, plan_id, previous_exit.pending_command_id)
            previous_hash = canonical_hash(_exit_snapshot(previous_exit))
            if exit_hash == previous_hash and not transition.commands and not actions:
                return ()
            event_id = _insert_exit_event(
                session,
                plan_id=plan_id,
                exit=transition.exit,
                previous_exit_hash=previous_hash,
                commands=transition.commands,
                actions=actions,
                discrepancy_codes=transition.discrepancy_codes,
                version=int(latest["event_version"]) + 1,
                occurred_at=recorded_at,
            )
            dispatches: tuple[JournaledExitDispatch, ...] = ()
            if transition.commands:
                command_record_id = _ensure_exit_command(
                    session,
                    plan_id=plan_id,
                    event_id=event_id,
                    command=transition.commands[0],
                    prepared_at=recorded_at,
                )
                dispatches = tuple(
                    _ensure_exit_action_dispatch(
                        session,
                        plan_id=plan_id,
                        command_record_id=command_record_id,
                        command=transition.commands[0],
                        action=action,
                        sequence=sequence,
                        prepared_at=recorded_at,
                    )
                    for sequence, action in enumerate(actions, start=1)
                )
            if transition.exit.phase is PaperExitPhase.CLOSED:
                session.execute(
                    text(
                        "UPDATE trade_plans SET state = 'CLOSED' "
                        "WHERE id = :plan_id AND state = 'ACTIVE'"
                    ),
                    {"plan_id": plan_id},
                )
                if transition.exit.last_broker_position_quantity == 0:
                    _close_filled_entry_intents(
                        session,
                        plan_id=plan_id,
                        entry_client_order_id=transition.exit.entry_client_order_id,
                        exit_hash=exit_hash,
                        occurred_at=recorded_at,
                    )
            return dispatches

    def mark_dispatch_sent(self, *, dispatch_id: str, sent_at: datetime) -> bool:
        """Append SENT before HTTP; any replay is lookup-only and returns false."""
        _aware(sent_at, "sent_at")
        parsed_id = _dispatch_id(dispatch_id)
        with self._factory.begin() as session:
            row = (
                session.execute(text(EXIT_DISPATCH_BY_ID_SQL), {"dispatch_id": parsed_id})
                .mappings()
                .one()
            )
            _validate_dispatch_row(row)
            _lock(session, f"attempt:{row['attempt_id']}")
            if _latest_attempt_event(session, row["attempt_id"]) is not None:
                return False
            _append_attempt_event(
                session,
                attempt_id=row["attempt_id"],
                event_type="SENT",
                event_data={"boundary": "BEFORE_BROKER_HTTP"},
                key=f"paper-exit-sent:{parsed_id}",
                observed_at=sent_at,
            )
            return True

    def record_action_evidence(
        self,
        *,
        dispatch_id: str,
        evidence: ExitActionEvidence,
        recorded_at: datetime,
    ) -> None:
        """Persist immutable original timestamps before authorizing the HTTP boundary."""
        _aware(recorded_at, "recorded_at")
        parsed_id = _dispatch_id(dispatch_id)
        with self._factory.begin() as session:
            row = (
                session.execute(text(EXIT_DISPATCH_BY_ID_SQL), {"dispatch_id": parsed_id})
                .mappings()
                .one()
            )
            _validate_dispatch_row(row)
            command = _hydrate_exit_command(row["command_snapshot"], str(row["command_hash"]))
            if evidence.command_codes(
                command.kind.value,
                plan_decision_hash=_command_plan_hash(command.idempotency_key),
                symbol=command.symbol,
                now=recorded_at,
                proposed_stop=command.stop_price,
            ):
                raise PersistenceConflict("Invalid refreshed exit action evidence.")
            payload = asdict(evidence)
            digest = canonical_hash(payload)
            session.execute(
                text(
                    "INSERT INTO paper_exit_action_evidence "
                    "(id, dispatch_id, evidence_hash, evidence_snapshot, recorded_at) "
                    "VALUES (:id, :dispatch, :hash, CAST(:snapshot AS jsonb), :now) "
                    "ON CONFLICT (dispatch_id, evidence_hash) DO NOTHING"
                ),
                {
                    "id": stable_id(f"exit-evidence:{parsed_id}:{digest}"),
                    "dispatch": parsed_id,
                    "hash": digest,
                    "snapshot": canonical_json(payload),
                    "now": recorded_at,
                },
            )

    def abandon_unsent_dispatch(
        self, *, dispatch_id: str, observed_at: datetime, reason_code: str
    ) -> bool:
        """Terminally reject a prepared action only if no HTTP boundary was crossed.

        The same attempt lock is used by SENT, so abandonment cannot race a
        broker submission. Unknown/SENT attempts remain lookup-only forever.
        """
        _aware(observed_at, "observed_at")
        if reason_code != "EXIT_ACTION_EVIDENCE_EXPIRED":
            raise ValueError("Unsupported unsent abandonment reason.")
        parsed_id = _dispatch_id(dispatch_id)
        with self._factory.begin() as session:
            row = (
                session.execute(text(EXIT_DISPATCH_BY_ID_SQL), {"dispatch_id": parsed_id})
                .mappings()
                .one()
            )
            _validate_dispatch_row(row)
            attempt_id = row["attempt_id"]
            _lock(session, f"attempt:{attempt_id}")
            latest = _latest_attempt_event(session, attempt_id)
            if latest == "ABANDONED":
                return True
            if latest is not None:
                return False
            intent_id = row["order_intent_id"]
            _lock(session, f"intent:{intent_id}")
            current = (
                session.execute(
                    text(
                        "SELECT state, event_version FROM order_intent_events "
                        "WHERE order_intent_id = :intent_id ORDER BY event_version DESC LIMIT 1"
                    ),
                    {"intent_id": intent_id},
                )
                .mappings()
                .one()
            )
            if current["state"] != "SUBMITTING":
                raise PersistenceConflict("Unsent exit intent is not prepared.")
            validate_intent_transition(str(current["state"]), "REJECTED")
            data = {
                "dispatch_id": str(parsed_id),
                "reason": reason_code,
                "boundary": "ABANDONED_BEFORE_BROKER_HTTP",
            }
            _append_attempt_event(
                session,
                attempt_id=attempt_id,
                event_type="ABANDONED",
                event_data=data,
                key=f"paper-exit-abandoned:{parsed_id}",
                observed_at=observed_at,
            )
            key = f"paper-exit-intent-abandoned:{parsed_id}"
            session.execute(
                text(
                    "INSERT INTO order_intent_events "
                    "(id, order_intent_id, event_version, state, reason_code, "
                    "event_hash, event_data, idempotency_key, occurred_at) "
                    "VALUES (:id, :intent_id, :version, 'REJECTED', 'EXIT_UNSENT_ABANDONED', "
                    ":hash, CAST(:data AS jsonb), :key, :now)"
                ),
                {
                    "id": stable_id(key),
                    "intent_id": intent_id,
                    "version": int(current["event_version"]) + 1,
                    "hash": canonical_hash(
                        {"intent_id": intent_id, "state": "REJECTED", "data": data}
                    ),
                    "data": canonical_json(data),
                    "key": key,
                    "now": observed_at,
                },
            )
            session.execute(
                text(
                    "UPDATE outbox_actions SET state = 'ABANDONED', updated_at = :now "
                    "WHERE id = :id AND state = 'PENDING'"
                ),
                {"id": row["outbox_action_id"], "now": observed_at},
            )
            return True

    def retire_rejected_dispatch(self, *, dispatch_id: str, observed_at: datetime) -> bool:
        """Persist a compensation obligation only for a definitive rejected submission."""
        parsed_id = _dispatch_id(dispatch_id)
        _aware(observed_at, "observed_at")
        with self._factory.begin() as session:
            row = (
                session.execute(text(EXIT_DISPATCH_BY_ID_SQL), {"dispatch_id": parsed_id})
                .mappings()
                .one()
            )
            action = _validate_dispatch_row(row)
            if action.kind is ExitBrokerActionKind.CANCEL_ORDER:
                return False
            attempt_id = row["attempt_id"]
            _lock(session, f"attempt:{attempt_id}")
            latest = (
                session.execute(
                    text(
                        "SELECT event_type, event_data, event_sequence, event_hash "
                        "FROM paper_order_attempt_events "
                        "WHERE attempt_id = :id ORDER BY event_sequence DESC LIMIT 1"
                    ),
                    {"id": attempt_id},
                )
                .mappings()
                .one_or_none()
            )
            if latest is None:
                return False
            if latest["event_type"] == "ABANDONED":
                return True
            # LOOKUP_CONFIRMED_REJECTED is persisted as REJECTED. An ACK,
            # even after lookup, never authorizes retiring an unknown order.
            if latest["event_type"] not in {"REJECTED", "EXIT_TERMINAL_PARTIAL"}:
                return False
            original_data = latest["event_data"]
            data = {
                **original_data,
                "dispatch_id": str(parsed_id),
                "boundary": "COMPENSATION_AFTER_DEFINITIVE_REJECTION",
                "source_event_type": latest["event_type"],
                "source_event_sequence": latest["event_sequence"],
                "source_event_hash": latest["event_hash"],
                "source_event_data": original_data,
            }
            _append_attempt_event(
                session,
                attempt_id=attempt_id,
                event_type="ABANDONED",
                event_data=data,
                key=f"paper-exit-rejected-compensation:{parsed_id}",
                observed_at=observed_at,
            )
            if original_data.get("order") is None:
                _reject_exit_intent_without_order(
                    session, row["order_intent_id"], data, observed_at
                )
            return True

    def record_dispatch_outcome(
        self,
        *,
        dispatch_id: str,
        outcome: ExitDispatchOutcome,
        broker_order: AlpacaPaperOrder | None,
        recorded_at: datetime,
    ) -> None:
        """Append one sanitized workflow outcome for one action attempt."""
        _aware(recorded_at, "recorded_at")
        parsed_id = _dispatch_id(dispatch_id)
        event_type = _outcome_event_type(outcome)
        with self._factory.begin() as session:
            row = (
                session.execute(text(EXIT_DISPATCH_BY_ID_SQL), {"dispatch_id": parsed_id})
                .mappings()
                .one()
            )
            action = _validate_dispatch_row(row)
            _validate_broker_outcome(action, broker_order, event_type)
            attempt_id = row["attempt_id"]
            if broker_order is not None:
                owner_intent_id = session.execute(
                    text("SELECT id FROM order_intents WHERE client_order_id = :client_order_id"),
                    {"client_order_id": broker_order.client_order_id},
                ).scalar_one_or_none()
                if owner_intent_id is None:
                    raise PersistenceConflict(
                        "Exit broker observation has no durable owning intent."
                    )
                _append_exit_broker_order(
                    session,
                    intent_id=cast(uuid.UUID, owner_intent_id),
                    order=broker_order,
                    observed_at=recorded_at,
                )
                _append_terminal_exit_intent_fact(
                    session,
                    intent_id=cast(uuid.UUID, owner_intent_id),
                    order=broker_order,
                    observed_at=recorded_at,
                )
            _lock(session, f"attempt:{attempt_id}")
            latest = _latest_attempt_event(session, attempt_id)
            allowed = {
                "SENT": ATTEMPT_EVENT_TYPES - {"SENT", "ABANDONED"},
                "UNKNOWN": frozenset(
                    {
                        "EXIT_TERMINAL_PARTIAL",
                        "UNKNOWN",
                        "REJECTED",
                        "LOOKUP_CONFIRMED_ORDER",
                        "LOOKUP_CONFIRMED_ABSENT",
                        "ERROR",
                        "EXIT_REPLACE_NOT_APPLIED",
                    }
                ),
                "ERROR": frozenset(
                    {
                        "EXIT_TERMINAL_PARTIAL",
                        "UNKNOWN",
                        "REJECTED",
                        "LOOKUP_CONFIRMED_ORDER",
                        "LOOKUP_CONFIRMED_ABSENT",
                        "ERROR",
                        "EXIT_REPLACE_NOT_APPLIED",
                    }
                ),
                "REJECTED": frozenset(
                    {
                        "REJECTED",
                        "LOOKUP_CONFIRMED_ORDER",
                        "LOOKUP_CONFIRMED_ABSENT",
                        "ERROR",
                        "EXIT_REPLACE_NOT_APPLIED",
                    }
                ),
                "LOOKUP_CONFIRMED_ABSENT": frozenset(
                    {
                        "REJECTED",
                        "LOOKUP_CONFIRMED_ORDER",
                        "LOOKUP_CONFIRMED_ABSENT",
                        "ERROR",
                    }
                ),
            }
            if latest is None or event_type not in allowed.get(latest, frozenset()):
                raise PersistenceConflict(
                    "Paper exit outcome requires a prior SENT or unresolved attempt event."
                )
            safe_data = _broker_outcome_snapshot(broker_order)
            sequence = _next_attempt_sequence(session, attempt_id)
            _append_attempt_event(
                session,
                attempt_id=attempt_id,
                event_type=event_type,
                event_data=safe_data,
                key=f"paper-exit-outcome:{parsed_id}:{sequence}:{event_type}",
                observed_at=recorded_at,
            )
            if event_type == "EXIT_REPLACE_NOT_APPLIED":
                # The replacement never worked: end the replace intent (it owns
                # no working order); the prior stop's own intent is unchanged.
                _reject_exit_intent_without_order(
                    session,
                    cast(uuid.UUID, row["order_intent_id"]),
                    {"dispatch_id": str(parsed_id), **safe_data},
                    recorded_at,
                    reason="EXIT_REPLACE_NOT_APPLIED",
                )
            if action.kind is ExitBrokerActionKind.CANCEL_ORDER and event_type in {
                "LOOKUP_CONFIRMED_ORDER",
                "LOOKUP_CONFIRMED_ABSENT",
            }:
                _append_confirmed_cancel_intent_facts(
                    session,
                    intent_id=cast(uuid.UUID, row["order_intent_id"]),
                    dispatch_id=parsed_id,
                    target=broker_order,
                    observed_at=recorded_at,
                )

    def record_broker_observation(
        self,
        *,
        broker_order: AlpacaPaperOrder,
        observed_at: datetime,
    ) -> None:
        """Journal a later typed broker fact before using it for exit convergence."""
        _aware(observed_at, "observed_at")
        with self._factory.begin() as session:
            owner = (
                session.execute(
                    text(
                        """
                        SELECT intent.id, intent.purpose, instrument.symbol
                        FROM order_intents intent
                        JOIN trade_plans plan ON plan.id = intent.trade_plan_id
                        JOIN signals signal ON signal.id = plan.signal_id
                        JOIN instruments instrument ON instrument.id = signal.instrument_id
                        WHERE intent.client_order_id = :client_order_id
                          AND plan.portfolio = 'CHAMPION_PAPER'
                          AND intent.purpose IN (
                            'ENTRY', 'ENSURE_PROTECTIVE_STOP',
                            'EXIT_SUBMIT_MARKET_SELL', 'EXIT_SUBMIT_STOP_SELL',
                            'EXIT_REPLACE_STOP_SELL'
                          )
                        """
                    ),
                    {"client_order_id": broker_order.client_order_id},
                )
                .mappings()
                .one_or_none()
            )
            if owner is None or str(owner["symbol"]) != broker_order.symbol:
                raise PersistenceConflict(
                    "Exit broker observation has no matching Champion submission intent."
                )
            owner_intent_id = cast(uuid.UUID, owner["id"])
            _append_exit_broker_order(
                session,
                intent_id=owner_intent_id,
                order=broker_order,
                observed_at=observed_at,
            )
            _append_terminal_exit_intent_fact(
                session,
                intent_id=owner_intent_id,
                order=broker_order,
                observed_at=observed_at,
            )

    def record_broker_fill(
        self,
        *,
        broker_fill: AlpacaPaperFill,
        observed_at: datetime,
    ) -> None:
        """Persist one validated broker fill under its immutable Paper intent."""
        _aware(observed_at, "observed_at")
        with self._factory() as session:
            owner = (
                session.execute(
                    text(
                        """
                        SELECT DISTINCT intent.id, intent.purpose, instrument.symbol
                        FROM paper_order_observations observation
                        JOIN order_intents intent
                          ON intent.id = observation.order_intent_id
                        JOIN trade_plans plan ON plan.id = intent.trade_plan_id
                        JOIN signals signal ON signal.id = plan.signal_id
                        JOIN instruments instrument ON instrument.id = signal.instrument_id
                        WHERE observation.broker = 'ALPACA_PAPER'
                          AND observation.broker_order_id = :broker_order_id
                          AND plan.portfolio = 'CHAMPION_PAPER'
                          AND intent.purpose IN (
                            'ENTRY', 'ENSURE_PROTECTIVE_STOP',
                            'EXIT_SUBMIT_MARKET_SELL', 'EXIT_SUBMIT_STOP_SELL',
                            'EXIT_REPLACE_STOP_SELL'
                          )
                        """
                    ),
                    {"broker_order_id": broker_fill.broker_order_id},
                )
                .mappings()
                .one_or_none()
            )
        expected_side = (
            PaperOrderSide.BUY
            if owner is not None and str(owner["purpose"]) == "ENTRY"
            else PaperOrderSide.SELL
        )
        if (
            owner is None
            or str(owner["symbol"]) != broker_fill.symbol
            or broker_fill.side is not expected_side
        ):
            raise PersistenceConflict(
                "Exit broker fill has no matching Champion submission intent."
            )
        raw_snapshot = {str(key): value for key, value in asdict(broker_fill).items()}
        result = PostgresPaperExecutionRepository(self._factory).record_fill(
            FillObservation(
                order_intent_id=cast(uuid.UUID, owner["id"]),
                broker="ALPACA_PAPER",
                broker_order_id=broker_fill.broker_order_id,
                broker_fill_id=broker_fill.activity_id,
                quantity=broker_fill.quantity,
                price=broker_fill.price,
                executed_at=broker_fill.transaction_at,
                observed_at=observed_at,
                raw_snapshot=raw_snapshot,
            )
        )
        if result.conflict:
            raise PersistenceConflict("Immutable Paper fill content conflicts.")

    def record_unrecorded_exit_discrepancy(
        self,
        *,
        plan: PaperTradePlan,
        journaled_exit: PaperExit,
        discrepancy_codes: tuple[str, ...],
        observed_at: datetime | None,
        detected_at: datetime,
    ) -> bool:
        """Append one audit row for a discrepancy the exit journal cannot record.

        The exit journal is untouched (its monotonic-observation rule refused
        the quarantine). The row is idempotent per plan, code set and
        observation, so a discrepancy repeated every cycle is stored once with
        its first detection time. Returns False when it could not be written.
        """
        _aware(detected_at, "detected_at")
        if observed_at is not None:
            _aware(observed_at, "observed_at")
        codes = tuple(sorted(set(discrepancy_codes)))
        if not codes or any(not isinstance(code, str) or not code for code in codes):
            raise ValueError("An unrecorded exit discrepancy needs its codes.")
        observation = "none" if observed_at is None else observed_at.astimezone(UTC).isoformat()
        code_digest = sha256("\n".join(codes).encode()).hexdigest()[:24]
        key = (
            f"exit-discrepancy-not-recorded:{plan.decision_hash}:{code_digest}:{observation}"
        )
        journaled_hash = canonical_hash(_exit_snapshot(journaled_exit))
        data = {
            "plan_decision_hash": plan.decision_hash,
            "symbol": plan.symbol,
            "discrepancy_codes": list(codes),
            "observed_at": None if observed_at is None else observation,
            "detected_at": detected_at.astimezone(UTC).isoformat(),
            "journaled_exit_hash": journaled_hash,
            "journaled_phase": journaled_exit.phase.value,
            "journaled_observed_at": None
            if journaled_exit.last_observed_at is None
            else journaled_exit.last_observed_at.astimezone(UTC).isoformat(),
        }
        try:
            with self._factory.begin() as session:
                plan_id = _verified_exit_plan(session, plan, require_active=False)
                session.execute(
                    text(
                        """
                        INSERT INTO audit_events
                          (id, actor, action, entity_type, entity_id, event_data,
                           occurred_at, idempotency_key)
                        VALUES (:id, 'system:paper-exit-application',
                                'EXIT_DISCREPANCY_NOT_RECORDED', 'trade_plan', :plan_id,
                                CAST(:data AS jsonb), :occurred_at, :key)
                        ON CONFLICT (idempotency_key) DO NOTHING
                        """
                    ),
                    {
                        "id": stable_id(f"audit:{key}"),
                        "plan_id": plan_id,
                        "data": canonical_json(data),
                        "occurred_at": detected_at.astimezone(UTC),
                        "key": key,
                    },
                )
        except (SQLAlchemyError, PersistenceConflict):
            return False
        return True

    def full_exit_command_chain(
        self, *, plan: PaperTradePlan, command_id: str
    ) -> tuple[PaperExitCommand, tuple[JournaledExitDispatch, ...]] | None:
        """PS-104: one journaled command of this plan and its whole action chain.

        Read-only. Returns None unless exactly one command row has this ID and
        every dispatch hydrates and verifies against it; the chain must pass the
        same action-shape validation as when it was journaled.
        """
        if not isinstance(command_id, str) or not command_id:
            return None
        with self._factory.begin() as session:
            plan_id = _verified_exit_plan(session, plan, require_active=True)
            rows = (
                session.execute(
                    text(
                        ALL_EVENT_EXIT_DISPATCHES_SQL.replace(
                            "WHERE command.trade_plan_id = :trade_plan_id",
                            "WHERE command.trade_plan_id = :trade_plan_id\n"
                            "  AND command.command_id = :command_id",
                        )
                    ),
                    {"trade_plan_id": plan_id, "command_id": command_id},
                )
                .mappings()
                .all()
            )
            if not rows or len({row["exit_command_id"] for row in rows}) != 1:
                return None
            command = _hydrate_exit_command(
                rows[0]["command_snapshot"], str(rows[0]["command_hash"])
            )
            dispatches = tuple(
                _hydrate_exit_dispatch(row, plan, allow_terminal=True) for row in rows
            )
            if command.command_id != command_id:
                return None
            _validate_transition_actions((command,), tuple(item.action for item in dispatches))
            return command, dispatches

    def list_recoverable_exits(self, *, limit: int = 100) -> tuple[RecoverablePaperExit, ...]:
        """Return complete nonterminal state or fail closed on any corrupt fact."""
        return self._recover(decision_hash=None, include_terminal=False, limit=limit)

    def get_exit(self, decision_hash: str) -> RecoverablePaperExit | None:
        """Return one latest exit, including terminal state, with strict hydration."""
        _decision_hash(decision_hash)
        rows = self._recover(decision_hash=decision_hash, include_terminal=True, limit=1)
        return rows[0] if rows else None

    def _recover(
        self, *, decision_hash: str | None, include_terminal: bool, limit: int
    ) -> tuple[RecoverablePaperExit, ...]:
        _bounded_limit(limit)
        recovered: list[RecoverablePaperExit] = []
        with self._factory.begin() as session:
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            rows = (
                session.execute(
                    text(RECOVERABLE_EXITS_SQL),
                    {
                        "decision_hash": decision_hash,
                        "include_terminal": include_terminal,
                        "limit": limit,
                    },
                )
                .mappings()
                .all()
            )
            for row in rows:
                plan = _hydrate_verified_plan(row)
                _verify_exit_event_chain(session, row["id"], plan)
                exit = _hydrate_exit(row["exit_snapshot"], str(row["exit_hash"]), plan)
                if exit.phase.value != str(row["phase"]) or int(row["event_version"]) <= 0:
                    raise PersistenceConflict("Stored Paper exit event columns conflict.")
                command_hashes = row["command_hashes"]
                action_hashes = row["action_hashes"]
                discrepancy_codes = row["discrepancy_codes"]
                if (
                    not isinstance(command_hashes, list | tuple)
                    or not isinstance(action_hashes, list | tuple)
                    or not isinstance(discrepancy_codes, list | tuple)
                ):
                    raise PersistenceConflict("Stored Paper exit transition is invalid.")
                verified_transition_hash = canonical_hash(
                    {
                        "previous_exit_hash": row["previous_exit_hash"],
                        "exit_hash": row["exit_hash"],
                        "command_hashes": command_hashes,
                        "action_hashes": action_hashes,
                        "discrepancy_codes": discrepancy_codes,
                    }
                )
                if verified_transition_hash != str(row["transition_hash"]):
                    raise PersistenceConflict("Stored Paper exit transition hash does not verify.")
                stored_command_rows: list[object] = list(
                    session.execute(
                        text(EXIT_EVENT_COMMAND_HASHES_SQL),
                        {"exit_event_id": row["exit_event_id"]},
                    ).scalars()
                )
                stored_command_hashes = tuple(str(item) for item in stored_command_rows)
                if stored_command_hashes != tuple(str(item) for item in command_hashes):
                    raise PersistenceConflict(
                        "Stored Paper exit transition command set does not verify."
                    )
                stored_action_rows: list[object] = list(
                    session.execute(
                        text(EXIT_EVENT_ACTION_HASHES_SQL),
                        {"exit_event_id": row["exit_event_id"]},
                    ).scalars()
                )
                stored_action_hashes = tuple(str(item) for item in stored_action_rows)
                if stored_action_hashes != tuple(str(item) for item in action_hashes):
                    raise PersistenceConflict(
                        "Stored Paper exit transition action set does not verify."
                    )
                command_rows = (
                    session.execute(
                        text(EXIT_EVENT_COMMANDS_SQL),
                        {"exit_event_id": row["exit_event_id"]},
                    )
                    .mappings()
                    .all()
                )
                commands = tuple(_hydrate_event_command(item, plan) for item in command_rows)
                previous_hash = row["previous_exit_hash"]
                if previous_hash is None:
                    previous_exit = exit
                else:
                    previous_row = (
                        session.execute(
                            text(EXIT_EVENT_BY_HASH_SQL),
                            {"trade_plan_id": row["id"], "exit_hash": previous_hash},
                        )
                        .mappings()
                        .one_or_none()
                    )
                    if previous_row is None:
                        raise PersistenceConflict(
                            "Paper exit transition has no verified predecessor."
                        )
                    previous_exit = _hydrate_exit(
                        previous_row["exit_snapshot"],
                        str(previous_row["exit_hash"]),
                        plan,
                    )
                codes = tuple(str(item) for item in discrepancy_codes)
                if any(not item for item in codes):
                    raise PersistenceConflict("Stored Paper exit discrepancy is invalid.")
                transition = PaperExitTransition(exit, commands, codes)
                _validate_exit_transition(plan, previous_exit, transition)
                expected_plan_state = "CLOSED" if exit.phase is PaperExitPhase.CLOSED else "ACTIVE"
                if str(row["state"]) != expected_plan_state:
                    raise PersistenceConflict(
                        "Trade Plan state conflicts with its latest Paper exit."
                    )
                dispatch_rows = (
                    session.execute(
                        text(
                            ALL_EVENT_EXIT_DISPATCHES_SQL.replace(
                                "WHERE command.trade_plan_id = :trade_plan_id",
                                "WHERE command.exit_event_id = :trade_plan_id",
                            )
                        ),
                        {"trade_plan_id": row["exit_event_id"]},
                    )
                    .mappings()
                    .all()
                )
                dispatches = tuple(
                    _hydrate_exit_dispatch(item, plan, allow_terminal=True)
                    for item in dispatch_rows
                )
                _validate_transition_actions(commands, tuple(item.action for item in dispatches))
                recovered.append(
                    RecoverablePaperExit(
                        trade_plan_id=row["id"],
                        plan=plan,
                        previous_exit=previous_exit,
                        exit=exit,
                        transition=transition,
                        exit_event_version=int(row["event_version"]),
                        dispatches=dispatches,
                    )
                )
        return tuple(recovered)


def _verify_refused_replace(
    session: Session, plan_id: uuid.UUID, command_id: str | None
) -> None:
    """The pending raise's single replace ended EXIT_REPLACE_NOT_APPLIED."""
    rows = session.execute(
        text(
            """
            SELECT action.action_kind, latest.event_type
            FROM paper_exit_actions action
            JOIN paper_exit_dispatches dispatch ON dispatch.exit_action_id = action.id
            LEFT JOIN LATERAL (
              SELECT event.event_type FROM paper_order_attempt_events event
              WHERE event.attempt_id = dispatch.attempt_id
              ORDER BY event.event_sequence DESC LIMIT 1
            ) latest ON true
            WHERE action.trade_plan_id = :plan_id AND action.command_id = :command_id
            """
        ),
        {"plan_id": plan_id, "command_id": command_id},
    ).all()
    if [tuple(row) for row in rows] != [("REPLACE_STOP_SELL", "EXIT_REPLACE_NOT_APPLIED")]:
        raise PersistenceConflict("Refused stop replace is not proven by its dispatch.")


def _verified_exit_plan(
    session: Session, plan: PaperTradePlan, *, require_active: bool
) -> uuid.UUID:
    row = (
        session.execute(text(EXIT_PLAN_SQL), {"decision_hash": plan.decision_hash}).mappings().one()
    )
    hydrated = _hydrate_verified_plan(row)
    if hydrated != plan:
        raise PersistenceConflict("Stored Paper Trade Plan differs from the supplied plan.")
    allowed = {"ACTIVE"} if require_active else {"ACTIVE", "CLOSED"}
    if str(row["state"]) not in allowed:
        raise PersistenceConflict("Trade Plan is not in the required exit lifecycle state.")
    return cast(uuid.UUID, row["id"])


def _hydrate_verified_plan(row: RowMapping) -> PaperTradePlan:
    try:
        plan = _hydrate_paper_trade_plan(row)
        _validate_hydrated_plan_columns(row, plan)
    except (KeyError, TypeError, ValueError) as error:
        raise PersistenceConflict("Stored exit Trade Plan snapshot is invalid.") from error
    return plan


def _latest_exit_event(session: Session, plan_id: uuid.UUID) -> RowMapping | None:
    return (
        session.execute(text(LATEST_EXIT_EVENT_SQL), {"trade_plan_id": plan_id})
        .mappings()
        .one_or_none()
    )


def _verify_exit_event_chain(session: Session, plan_id: uuid.UUID, plan: PaperTradePlan) -> None:
    rows = session.execute(text(EXIT_EVENT_CHAIN_SQL), {"trade_plan_id": plan_id}).mappings().all()
    commands_by_event: dict[uuid.UUID, list[str]] = {}
    actions_by_event: dict[uuid.UUID, list[str]] = {}
    for member in session.execute(
        text(EXIT_CHAIN_COMMAND_HASHES_SQL), {"trade_plan_id": plan_id}
    ).mappings():
        commands_by_event.setdefault(member["exit_event_id"], []).append(
            str(member["command_hash"])
        )
    for member in session.execute(
        text(EXIT_CHAIN_ACTION_HASHES_SQL), {"trade_plan_id": plan_id}
    ).mappings():
        actions_by_event.setdefault(member["exit_event_id"], []).append(str(member["action_hash"]))
    previous_hash: str | None = None
    for expected_version, row in enumerate(rows, start=1):
        exit = _hydrate_exit(row["exit_snapshot"], str(row["exit_hash"]), plan)
        command_hashes = row["command_hashes"]
        action_hashes = row["action_hashes"]
        discrepancy_codes = row["discrepancy_codes"]
        if (
            int(row["event_version"]) != expected_version
            or str(row["plan_decision_hash"]) != plan.decision_hash
            or str(row["phase"]) != exit.phase.value
            or row["previous_exit_hash"] != previous_hash
            or not isinstance(command_hashes, list | tuple)
            or not isinstance(action_hashes, list | tuple)
            or not isinstance(discrepancy_codes, list | tuple)
        ):
            raise PersistenceConflict("Stored Paper exit event chain is invalid.")
        transition_hash = canonical_hash(
            {
                "previous_exit_hash": previous_hash,
                "exit_hash": row["exit_hash"],
                "command_hashes": command_hashes,
                "action_hashes": action_hashes,
                "discrepancy_codes": discrepancy_codes,
            }
        )
        if transition_hash != str(row["transition_hash"]):
            raise PersistenceConflict("Stored Paper exit event chain hash does not verify.")
        stored_commands = tuple(commands_by_event.get(row["id"], ()))
        stored_actions = tuple(actions_by_event.get(row["id"], ()))
        if stored_commands != tuple(command_hashes) or stored_actions != tuple(action_hashes):
            raise PersistenceConflict("Stored Paper exit event members do not verify.")
        previous_hash = str(row["exit_hash"])


def _insert_exit_event(
    session: Session,
    *,
    plan_id: uuid.UUID,
    exit: PaperExit,
    previous_exit_hash: str | None,
    commands: tuple[PaperExitCommand, ...],
    actions: tuple[ExitBrokerAction, ...],
    discrepancy_codes: tuple[str, ...],
    version: int,
    occurred_at: datetime,
) -> uuid.UUID:
    snapshot = _exit_snapshot(exit)
    exit_hash = canonical_hash(snapshot)
    command_hashes = tuple(canonical_hash(_command_snapshot(item)) for item in commands)
    action_hashes = tuple(canonical_hash(_action_snapshot(item)) for item in actions)
    transition_hash = canonical_hash(
        {
            "previous_exit_hash": previous_exit_hash,
            "exit_hash": exit_hash,
            "command_hashes": command_hashes,
            "action_hashes": action_hashes,
            "discrepancy_codes": discrepancy_codes,
        }
    )
    event_id = stable_id(f"paper-exit-event:{plan_id}:{transition_hash}")
    session.execute(
        text(
            """
            INSERT INTO paper_exit_events
              (id, trade_plan_id, plan_decision_hash, event_version, phase,
               previous_exit_hash, exit_hash, transition_hash, exit_snapshot,
               command_hashes, action_hashes, discrepancy_codes,
               idempotency_key, occurred_at)
            VALUES (:id, :plan_id, :decision_hash, :version, :phase,
                    :previous_exit_hash, :exit_hash, :transition_hash,
                    CAST(:snapshot AS jsonb), CAST(:command_hashes AS jsonb),
                    CAST(:action_hashes AS jsonb), CAST(:codes AS jsonb),
                    :key, :occurred_at)
            """
        ),
        {
            "id": event_id,
            "plan_id": plan_id,
            "decision_hash": exit.plan_decision_hash,
            "version": version,
            "phase": exit.phase.value,
            "previous_exit_hash": previous_exit_hash,
            "exit_hash": exit_hash,
            "transition_hash": transition_hash,
            "snapshot": canonical_json(snapshot),
            "command_hashes": canonical_json(command_hashes),
            "action_hashes": canonical_json(action_hashes),
            "codes": canonical_json(discrepancy_codes),
            "key": f"paper-exit-transition:{transition_hash}",
            "occurred_at": occurred_at.astimezone(UTC),
        },
    )
    return event_id


def _ensure_exit_command(
    session: Session,
    *,
    plan_id: uuid.UUID,
    event_id: uuid.UUID,
    command: PaperExitCommand,
    prepared_at: datetime,
) -> uuid.UUID:
    snapshot = _command_snapshot(command)
    command_hash = canonical_hash(snapshot)
    command_record_id = stable_id(f"paper-exit-command:{command.idempotency_key}")
    now = prepared_at.astimezone(UTC)
    session.execute(
        text(
            """
            INSERT INTO paper_exit_commands
              (id, exit_event_id, trade_plan_id, command_id, kind, idempotency_key,
               command_hash, command_snapshot, quantity,
               required_protective_release_quantity,
               maximum_aggregate_sell_quantity, created_at)
            VALUES (:id, :event_id, :plan_id, :command_id, :kind, :key,
                    :command_hash, CAST(:snapshot AS jsonb), :quantity,
                    :release_quantity, :maximum_sell, :created_at)
            ON CONFLICT (idempotency_key) DO NOTHING
            """
        ),
        {
            "id": command_record_id,
            "event_id": event_id,
            "plan_id": plan_id,
            "command_id": command.command_id,
            "kind": command.kind.value,
            "key": command.idempotency_key,
            "command_hash": command_hash,
            "snapshot": canonical_json(snapshot),
            "quantity": command.quantity,
            "release_quantity": command.required_protective_release_quantity,
            "maximum_sell": command.maximum_aggregate_sell_quantity,
            "created_at": now,
        },
    )
    stored_command = (
        session.execute(
            text(
                "SELECT id, exit_event_id, trade_plan_id, command_id, kind, command_hash "
                "FROM paper_exit_commands WHERE idempotency_key = :key"
            ),
            {"key": command.idempotency_key},
        )
        .mappings()
        .one()
    )
    if (
        stored_command["id"] != command_record_id
        or stored_command["exit_event_id"] != event_id
        or stored_command["trade_plan_id"] != plan_id
        or stored_command["command_id"] != command.command_id
        or stored_command["kind"] != command.kind.value
        or stored_command["command_hash"] != command_hash
    ):
        raise PersistenceConflict("Paper exit command changed immutable content.")
    return command_record_id


def _ensure_exit_action_dispatch(
    session: Session,
    *,
    plan_id: uuid.UUID,
    command_record_id: uuid.UUID,
    command: PaperExitCommand,
    action: ExitBrokerAction,
    sequence: int,
    prepared_at: datetime,
) -> JournaledExitDispatch:
    snapshot = _action_snapshot(action)
    action_hash = canonical_hash(snapshot)
    action_key = _action_idempotency_key(action, command)
    action_record_id = stable_id(f"paper-exit-action:{action_key}")
    intent_key = f"paper-exit-action:{action_hash}"
    intent_id = stable_id(f"intent:{intent_key}")
    attempt_id = stable_id(f"paper-exit-attempt:{action_key}:1")
    outbox_id = stable_id(f"paper-exit-outbox:{action_key}")
    dispatch_id = stable_id(f"paper-exit-dispatch:{action_key}")
    now = prepared_at.astimezone(UTC)
    purpose = f"EXIT_{action.kind.value}"
    request_hash = canonical_hash(
        {
            "trade_plan_id": plan_id,
            "purpose": purpose,
            "client_order_id": action.action_id,
            "request_snapshot": snapshot,
        }
    )
    inserted = session.execute(
        text(
            """
            INSERT INTO order_intents
              (id, trade_plan_id, purpose, state, idempotency_key, request_snapshot,
               created_at, updated_at, request_hash, client_order_id)
            VALUES (:id, :plan_id, :purpose, 'PROPOSED', :key,
                    CAST(:snapshot AS jsonb), :now, :now, :request_hash, :client_order_id)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id
            """
        ),
        {
            "id": intent_id,
            "plan_id": plan_id,
            "purpose": purpose,
            "key": intent_key,
            "snapshot": canonical_json(snapshot),
            "now": now,
            "request_hash": request_hash,
            "client_order_id": action.action_id,
        },
    ).scalar_one_or_none()
    if inserted is None:
        existing = (
            session.execute(
                text(
                    "SELECT id, trade_plan_id, purpose, request_hash, client_order_id "
                    "FROM order_intents WHERE idempotency_key = :key"
                ),
                {"key": intent_key},
            )
            .mappings()
            .one()
        )
        if (
            existing["id"] != intent_id
            or existing["trade_plan_id"] != plan_id
            or existing["purpose"] != purpose
            or existing["request_hash"] != request_hash
            or existing["client_order_id"] != action.action_id
        ):
            raise PersistenceConflict("Paper exit action intent changed immutable content.")
    else:
        _insert_intent_lifecycle(session, intent_id, action_hash, now)
    session.execute(
        text(
            """
            INSERT INTO paper_exit_actions
              (id, exit_command_id, trade_plan_id, action_sequence, action_id,
               action_kind, command_id, action_hash, action_snapshot,
               idempotency_key, created_at)
            VALUES (:id, :command_record_id, :plan_id, :sequence, :action_id,
                    :action_kind, :command_id, :action_hash,
                    CAST(:snapshot AS jsonb), :key, :created_at)
            ON CONFLICT (idempotency_key) DO NOTHING
            """
        ),
        {
            "id": action_record_id,
            "command_record_id": command_record_id,
            "plan_id": plan_id,
            "sequence": sequence,
            "action_id": action.action_id,
            "action_kind": action.kind.value,
            "command_id": command.command_id,
            "action_hash": action_hash,
            "snapshot": canonical_json(snapshot),
            "key": action_key,
            "created_at": now,
        },
    )
    stored_action = (
        session.execute(
            text(
                "SELECT id, exit_command_id, trade_plan_id, action_sequence, "
                "action_id, action_kind, command_id, action_hash "
                "FROM paper_exit_actions WHERE idempotency_key = :key"
            ),
            {"key": action_key},
        )
        .mappings()
        .one()
    )
    if (
        stored_action["id"] != action_record_id
        or stored_action["exit_command_id"] != command_record_id
        or stored_action["trade_plan_id"] != plan_id
        or int(stored_action["action_sequence"]) != sequence
        or stored_action["action_id"] != action.action_id
        or stored_action["action_kind"] != action.kind.value
        or stored_action["command_id"] != command.command_id
        or stored_action["action_hash"] != action_hash
    ):
        raise PersistenceConflict("Paper exit action changed immutable content.")
    session.execute(
        text(
            """
            INSERT INTO outbox_actions
              (id, action_type, idempotency_key, state, payload, attempt,
               available_at, leased_until, created_at, updated_at)
            VALUES (:id, :kind, :key, 'PENDING', CAST(:payload AS jsonb), 0,
                    :now, NULL, :now, :now)
            ON CONFLICT (idempotency_key) DO NOTHING
            """
        ),
        {
            "id": outbox_id,
            "kind": action.kind.value,
            "key": f"paper-exit-dispatch:{action_hash}",
            "payload": canonical_json(snapshot),
            "now": now,
        },
    )
    session.execute(
        text(
            """
            INSERT INTO paper_order_attempts
              (id, order_intent_id, attempt_number, client_order_id, request_hash,
               request_snapshot, idempotency_key, prepared_at)
            VALUES (:id, :intent_id, 1, :client_order_id, :request_hash,
                    CAST(:snapshot AS jsonb), :key, :now)
            ON CONFLICT (idempotency_key) DO NOTHING
            """
        ),
        {
            "id": attempt_id,
            "intent_id": intent_id,
            "client_order_id": action.action_id,
            "request_hash": action_hash,
            "snapshot": canonical_json(snapshot),
            "key": f"paper-exit-attempt:{action_hash}",
            "now": now,
        },
    )
    session.execute(
        text(
            """
            INSERT INTO paper_exit_dispatches
              (id, exit_action_id, order_intent_id, attempt_id,
               outbox_action_id, idempotency_key, created_at)
            VALUES (:id, :action_id, :intent_id, :attempt_id, :outbox_id,
                    :key, :created_at)
            ON CONFLICT (idempotency_key) DO NOTHING
            """
        ),
        {
            "id": dispatch_id,
            "action_id": action_record_id,
            "intent_id": intent_id,
            "attempt_id": attempt_id,
            "outbox_id": outbox_id,
            "key": action_key,
            "created_at": now,
        },
    )
    latest = _latest_attempt_event(session, attempt_id)
    return _dispatch_value(dispatch_id, action, latest, "PENDING", allow_terminal=False)


def _insert_intent_lifecycle(
    session: Session, intent_id: uuid.UUID, command_hash: str, occurred_at: datetime
) -> None:
    states = (
        (1, "PROPOSED", "EXIT_COMMAND_CREATED"),
        (2, "RISK_ACCEPTED", "EXIT_CONSTRAINTS_VERIFIED"),
        (3, "OUTBOXED", "EXIT_OUTBOX_PERSISTED"),
        (4, "SUBMITTING", "EXIT_ATTEMPT_PREPARED"),
    )
    for version, state, reason in states:
        key = f"paper-exit-intent:{intent_id}:{state}"
        data = {"command_hash": command_hash}
        session.execute(
            text(
                """
                INSERT INTO order_intent_events
                  (id, order_intent_id, event_version, state, reason_code,
                   event_hash, event_data, idempotency_key, occurred_at)
                VALUES (:id, :intent_id, :version, :state, :reason, :event_hash,
                        CAST(:data AS jsonb), :key, :occurred_at)
                ON CONFLICT (idempotency_key) DO NOTHING
                """
            ),
            {
                "id": stable_id(key),
                "intent_id": intent_id,
                "version": version,
                "state": state,
                "reason": reason,
                "event_hash": canonical_hash(
                    {"intent_id": intent_id, "state": state, "data": data}
                ),
                "data": canonical_json(data),
                "key": key,
                "occurred_at": occurred_at,
            },
        )


def _dispatches_for_event(
    session: Session, event_id: uuid.UUID, plan: PaperTradePlan
) -> tuple[JournaledExitDispatch, ...]:
    rows = (
        session.execute(
            text(
                ALL_EVENT_EXIT_DISPATCHES_SQL.replace(
                    "WHERE command.trade_plan_id = :trade_plan_id",
                    "WHERE command.exit_event_id = :trade_plan_id",
                )
            ),
            {"trade_plan_id": event_id},
        )
        .mappings()
        .all()
    )
    return tuple(_hydrate_exit_dispatch(row, plan, allow_terminal=True) for row in rows)


def _exit_snapshot(exit: PaperExit) -> dict[str, object]:
    snapshot = {str(key): value for key, value in asdict(exit).items()}
    if exit.hold_evaluation is None:
        snapshot.pop("hold_evaluation")
    if not exit.refused_stop_replaces:
        # Absent unless a replace was refused: older snapshots hash unchanged.
        snapshot.pop("refused_stop_replaces")
    if not exit.refused_stop_targets:
        # Only a refused trailing-dead-money-v2 raise records its target level.
        snapshot.pop("refused_stop_targets")
    if exit.restore_context is None and not exit.restored_actions:
        snapshot.pop("restore_context")
        snapshot.pop("restored_actions")
    if exit.observation_evidence_version == 0:
        # Preserve byte-for-byte canonical legacy commitments. Reader support
        # ships before any v1 producer; old history is never rewritten.
        snapshot.pop("observation_evidence_version")
        snapshot.pop("last_full_trade_observed_at")
    return snapshot


def _command_snapshot(command: PaperExitCommand) -> dict[str, object]:
    snapshot = {str(key): value for key, value in asdict(command).items()}
    # These two fields did not exist in legacy commands. Omit absent extensions
    # to preserve the exact nine-field legacy snapshot and its canonical hash.
    for field in ("action_evidence", "compensation"):
        if snapshot[field] is None:
            snapshot.pop(field)
    return snapshot


def _action_snapshot(action: ExitBrokerAction) -> dict[str, object]:
    return {str(key): value for key, value in asdict(action).items()}


def _hydrate_exit(raw: object, exit_hash: str, plan: PaperTradePlan) -> PaperExit:
    if not isinstance(raw, dict) or canonical_hash(raw) != exit_hash:
        raise PersistenceConflict("Stored Paper exit snapshot does not verify.")
    required = {
        "setup_key",
        "plan_decision_hash",
        "symbol",
        "entry_client_order_id",
        "phase",
        "frozen_entry_fills",
        "frozen_entry_quantity",
        "frozen_entry_notional",
        "actual_entry",
        "initial_risk",
        "first_target",
        "first_reduction_quantity",
        "first_reduction_filled_quantity",
        "previous_confirmed_stop",
        "pending_runner_stop",
        "pending_command_id",
        "pending_full_exit_kind",
        "pending_full_exit_quantity",
        "last_broker_position_quantity",
        "last_observed_at",
        "discrepancy_codes",
    }
    versioned = {"observation_evidence_version", "last_full_trade_observed_at"}
    retry_fields = {"restore_context", "restored_actions"}
    if set(raw) - {"hold_evaluation", "refused_stop_replaces", "refused_stop_targets"} not in (
        required,
        required | versioned,
        required | retry_fields,
        required | versioned | retry_fields,
    ):
        raise PersistenceConflict("Stored Paper exit snapshot fields are invalid.")
    try:
        fill_rows = raw["frozen_entry_fills"]
        if not isinstance(fill_rows, list | tuple):
            raise ValueError("fills must be an array")
        fills = tuple(_hydrate_entry_fill(item) for item in fill_rows)
        codes = raw["discrepancy_codes"]
        if not isinstance(codes, list | tuple) or not all(
            isinstance(code, str) and code for code in codes
        ):
            raise ValueError("invalid discrepancy codes")
        last_observed_at = _optional_datetime(raw["last_observed_at"])
        evidence_version = raw.get("observation_evidence_version", 0)
        if type(evidence_version) is not int or (
            evidence_version != (1 if versioned <= set(raw) else 0)
        ):
            raise ValueError("invalid observation evidence version")
        pending_kind = (
            PaperExitCommandKind(str(raw["pending_full_exit_kind"]))
            if raw["pending_full_exit_kind"] is not None
            else None
        )
        exit = PaperExit(
            setup_key=str(raw["setup_key"]),
            plan_decision_hash=str(raw["plan_decision_hash"]),
            symbol=str(raw["symbol"]),
            entry_client_order_id=str(raw["entry_client_order_id"]),
            phase=PaperExitPhase(str(raw["phase"])),
            frozen_entry_fills=fills,
            frozen_entry_quantity=int(raw["frozen_entry_quantity"]),
            frozen_entry_notional=Decimal(str(raw["frozen_entry_notional"])),
            actual_entry=_optional_decimal(raw["actual_entry"]),
            initial_risk=_optional_decimal(raw["initial_risk"]),
            first_target=_optional_decimal(raw["first_target"]),
            first_reduction_quantity=_optional_int(raw["first_reduction_quantity"]),
            first_reduction_filled_quantity=int(raw["first_reduction_filled_quantity"]),
            previous_confirmed_stop=_optional_decimal(raw["previous_confirmed_stop"]),
            pending_runner_stop=_optional_decimal(raw["pending_runner_stop"]),
            pending_command_id=_optional_string(raw["pending_command_id"]),
            pending_full_exit_kind=pending_kind,
            pending_full_exit_quantity=_optional_int(raw["pending_full_exit_quantity"]),
            last_broker_position_quantity=_optional_int(raw["last_broker_position_quantity"]),
            last_observed_at=last_observed_at,
            discrepancy_codes=tuple(codes),
            observation_evidence_version=evidence_version,
            last_full_trade_observed_at=_optional_datetime(raw.get("last_full_trade_observed_at")),
            restore_context=_hydrate_prior_protection(raw["restore_context"])
            if raw.get("restore_context") is not None
            else None,
            restored_actions=tuple(tuple(item) for item in raw.get("restored_actions", ())),
            hold_evaluation=_hydrate_hold_evaluation(raw["hold_evaluation"])
            if "hold_evaluation" in raw else None,
            refused_stop_replaces=_hydrate_refused_replaces(raw),
            refused_stop_targets=_hydrate_refused_targets(raw),
        )
    except (TypeError, ValueError) as error:
        raise PersistenceConflict("Stored Paper exit snapshot is invalid.") from error
    _validate_exit_state(plan, exit)
    return exit


def _hydrate_refused_replaces(raw: Mapping[str, Any]) -> tuple[str, ...]:
    if "refused_stop_replaces" not in raw:
        return ()
    values = raw["refused_stop_replaces"]
    if (
        not isinstance(values, list | tuple)
        or not values
        or not all(isinstance(value, str) and value for value in values)
    ):
        raise ValueError("invalid refused stop replaces")
    return tuple(values)


def _hydrate_refused_targets(raw: Mapping[str, Any]) -> tuple[Decimal, ...]:
    if "refused_stop_targets" not in raw:
        return ()
    values = raw["refused_stop_targets"]
    if not isinstance(values, list | tuple) or not values:
        raise ValueError("invalid refused stop targets")
    targets = tuple(_optional_decimal(value) for value in values)
    if any(target is None for target in targets):
        raise ValueError("invalid refused stop targets")
    return cast(tuple[Decimal, ...], targets)


def _hydrate_hold_evaluation(raw: object) -> HoldEvaluation:
    try:
        required = {
            "policy", "holding_day", "observed_at", "closes", "complete_at",
            "expected_complete_at", "actual_entry", "initial_risk", "time_exit_due",
            "session_close_at",
        }
        if not isinstance(raw, dict) or set(raw) != required:
            raise ValueError("Invalid hold evaluation fields")
        if not isinstance(raw["closes"], list | tuple):
            raise ValueError("Invalid hold evaluation closes")
        observed_at = _optional_datetime(raw["observed_at"])
        complete_at = _optional_datetime(raw["complete_at"])
        expected_at = _optional_datetime(raw["expected_complete_at"])
        entry = _optional_decimal(raw["actual_entry"])
        risk = _optional_decimal(raw["initial_risk"])
        if any(v is None for v in (observed_at, complete_at, expected_at, entry, risk)):
            raise ValueError("Missing hold evaluation evidence")
        assert observed_at is not None and complete_at is not None and expected_at is not None
        assert entry is not None and risk is not None
        return HoldEvaluation(
            policy=str(raw["policy"]), holding_day=_required_int(raw["holding_day"]),
            observed_at=observed_at, closes=tuple(Decimal(str(v)) for v in raw["closes"]),
            complete_at=complete_at, expected_complete_at=expected_at,
            actual_entry=entry, initial_risk=risk, time_exit_due=_strict_bool(raw["time_exit_due"]),
            session_close_at=_optional_datetime(raw["session_close_at"]),
        )
    except ArithmeticError as error:
        raise ValueError("Invalid hold evaluation numeric evidence") from error


def _hydrate_entry_fill(raw: object) -> EntryFillFact:
    if not isinstance(raw, dict) or set(raw) != {"fill_id", "quantity", "price", "filled_at"}:
        raise ValueError("invalid entry fill")
    filled_at = datetime.fromisoformat(str(raw["filled_at"]))
    _aware(filled_at, "filled_at")
    fill = EntryFillFact(
        fill_id=str(raw["fill_id"]),
        quantity=int(raw["quantity"]),
        price=Decimal(str(raw["price"])),
        filled_at=filled_at,
    )
    if not fill.fill_id or fill.quantity <= 0 or not fill.price.is_finite() or fill.price <= 0:
        raise ValueError("invalid entry fill")
    return fill


def _hydrate_exit_command(raw: object, command_hash: str) -> PaperExitCommand:
    if not isinstance(raw, dict) or canonical_hash(raw) != command_hash:
        raise PersistenceConflict("Stored Paper exit command does not verify.")
    required = {
        "command_id",
        "idempotency_key",
        "kind",
        "symbol",
        "quantity",
        "reduce_only",
        "stop_price",
        "required_protective_release_quantity",
        "maximum_aggregate_sell_quantity",
    }
    if not required <= set(raw) or set(raw) - required - {"action_evidence", "compensation"}:
        raise PersistenceConflict("Stored Paper exit command fields are invalid.")
    try:
        command = PaperExitCommand(
            command_id=str(raw["command_id"]),
            idempotency_key=str(raw["idempotency_key"]),
            kind=PaperExitCommandKind(str(raw["kind"])),
            symbol=str(raw["symbol"]),
            quantity=int(raw["quantity"]),
            reduce_only=_strict_bool(raw["reduce_only"]),
            stop_price=_optional_decimal(raw["stop_price"]),
            required_protective_release_quantity=int(raw["required_protective_release_quantity"]),
            maximum_aggregate_sell_quantity=int(raw["maximum_aggregate_sell_quantity"]),
            action_evidence=_hydrate_action_evidence(raw["action_evidence"])
            if "action_evidence" in raw
            else None,
            compensation=_hydrate_prior_protection(raw["compensation"])
            if "compensation" in raw
            else None,
        )
    except (TypeError, ValueError) as error:
        raise PersistenceConflict("Stored Paper exit command is invalid.") from error
    _validate_exit_command(command)
    return command


def _hydrate_action_evidence(raw: object) -> ExitActionEvidence:
    if not isinstance(raw, dict) or set(raw) != {
        "action",
        "plan_decision_hash",
        "symbol",
        "evaluated_at",
        "broker_observed_at",
        "quote_at",
        "bid",
        "ask",
        "trade_at",
        "last_trade",
        "events_valid_until",
        "session_close_at",
        "complete_close_at",
        "complete_close",
        "complete_history_verified",
        "version",
    }:
        raise ValueError("Invalid action evidence fields")
    if type(raw["version"]) is not int or raw["version"] != 1:
        raise ValueError("Invalid action evidence version")
    return ExitActionEvidence(
        action=ExitEvidenceAction(str(raw["action"])),
        plan_decision_hash=str(raw["plan_decision_hash"]),
        symbol=str(raw["symbol"]),
        evaluated_at=datetime.fromisoformat(str(raw["evaluated_at"])),
        broker_observed_at=datetime.fromisoformat(str(raw["broker_observed_at"])),
        quote_at=_optional_datetime(raw["quote_at"]),
        bid=_optional_decimal(raw["bid"]),
        ask=_optional_decimal(raw["ask"]),
        trade_at=_optional_datetime(raw["trade_at"]),
        last_trade=_optional_decimal(raw["last_trade"]),
        events_valid_until=datetime.fromisoformat(str(raw["events_valid_until"])),
        session_close_at=datetime.fromisoformat(str(raw["session_close_at"])),
        complete_close_at=_optional_datetime(raw["complete_close_at"]),
        complete_close=_optional_decimal(raw["complete_close"]),
        complete_history_verified=_strict_bool(raw["complete_history_verified"]),
        version=1,
    )


def _hydrate_prior_protection(raw: object) -> PriorProtection:
    if not isinstance(raw, dict) or set(raw) != {
        "original_command_id",
        "stop_price",
        "quantity",
        "client_order_id",
        "broker_order_id",
        "original_kind",
        "root_command_id",
        "additional_stops",
    }:
        raise ValueError("Invalid prior protection fields")
    return PriorProtection(
        original_command_id=str(raw["original_command_id"]),
        stop_price=Decimal(str(raw["stop_price"])),
        quantity=_required_int(raw["quantity"]),
        client_order_id=str(raw["client_order_id"]),
        broker_order_id=str(raw["broker_order_id"]),
        original_kind=_optional_string(raw["original_kind"]),
        root_command_id=_optional_string(raw["root_command_id"]),
        additional_stops=tuple(
            (str(item[0]), str(item[1]), _required_int(item[2])) for item in raw["additional_stops"]
        ),
    )


def _hydrate_action(raw: object, action_hash: str) -> ExitBrokerAction:
    if not isinstance(raw, dict) or canonical_hash(raw) != action_hash:
        raise PersistenceConflict("Stored Paper exit action does not verify.")
    if set(raw) != {"action_id", "kind", "command_id", "cancel_identity", "request"}:
        raise PersistenceConflict("Stored Paper exit action fields are invalid.")
    try:
        identity_raw = raw["cancel_identity"]
        request_raw = raw["request"]
        identity = _hydrate_order_identity(identity_raw) if identity_raw is not None else None
        request = _hydrate_order_request(request_raw) if request_raw is not None else None
        return ExitBrokerAction(
            action_id=str(raw["action_id"]),
            kind=ExitBrokerActionKind(str(raw["kind"])),
            command_id=str(raw["command_id"]),
            cancel_identity=identity,
            request=request,
        )
    except (TypeError, ValueError) as error:
        raise PersistenceConflict("Stored Paper exit action is invalid.") from error


def _hydrate_order_identity(raw: object) -> ExitOrderIdentity:
    required = {
        "broker_order_id",
        "client_order_id",
        "symbol",
        "quantity",
        "filled_quantity",
        "side",
        "order_type",
        "time_in_force",
        "stop_price",
    }
    if not isinstance(raw, dict) or set(raw) != required:
        raise ValueError("invalid cancel identity")
    return ExitOrderIdentity(
        broker_order_id=str(raw["broker_order_id"]),
        client_order_id=str(raw["client_order_id"]),
        symbol=str(raw["symbol"]),
        quantity=_required_int(raw["quantity"]),
        filled_quantity=_required_int(raw["filled_quantity"]),
        side=PaperOrderSide(str(raw["side"])),
        order_type=str(raw["order_type"]),
        time_in_force=str(raw["time_in_force"]),
        stop_price=_optional_decimal(raw["stop_price"]),
    )


def _hydrate_order_request(raw: object) -> PaperOrderRequest:
    required = {
        "symbol",
        "quantity",
        "side",
        "order_type",
        "time_in_force",
        "idempotency_key",
        "limit_price",
        "stop_price",
    }
    if not isinstance(raw, dict) or set(raw) != required:
        raise ValueError("invalid order request")
    return PaperOrderRequest(
        symbol=str(raw["symbol"]),
        quantity=_required_int(raw["quantity"]),
        side=PaperOrderSide(str(raw["side"])),
        order_type=PaperOrderType(str(raw["order_type"])),
        time_in_force=PaperTimeInForce(str(raw["time_in_force"])),
        idempotency_key=str(raw["idempotency_key"]),
        limit_price=_optional_decimal(raw["limit_price"]),
        stop_price=_optional_decimal(raw["stop_price"]),
    )


def _hydrate_exit_dispatch(
    row: RowMapping, plan: PaperTradePlan, *, allow_terminal: bool
) -> JournaledExitDispatch:
    command = _hydrate_exit_command(row["command_snapshot"], str(row["command_hash"]))
    action = _hydrate_action(row["action_snapshot"], str(row["action_hash"]))
    if (
        command.command_id != str(row["command_id"])
        or command.idempotency_key != str(row["idempotency_key"])
        or command.kind.value != str(row["kind"])
        or command.quantity != int(row["quantity"])
        or command.required_protective_release_quantity
        != int(row["required_protective_release_quantity"])
        or command.maximum_aggregate_sell_quantity != int(row["maximum_aggregate_sell_quantity"])
        or action.command_id != command.command_id
        or action.action_id != str(row["action_id"])
        or action.kind.value != str(row["action_kind"])
        or _action_idempotency_key(action, command) != str(row["action_idempotency_key"])
        or action.action_id != str(row["attempt_client_order_id"])
        or int(row["attempt_number"]) != 1
        or command.symbol != plan.symbol
        or _command_plan_hash(command.idempotency_key) != plan.decision_hash
    ):
        raise PersistenceConflict("Stored Paper exit dispatch columns conflict.")
    latest = str(row["latest_attempt_event"]) if row["latest_attempt_event"] else None
    return _dispatch_value(
        row["dispatch_id"],
        action,
        latest,
        str(row["outbox_state"]),
        allow_terminal=allow_terminal,
    )


def _validate_dispatch_row(row: RowMapping) -> ExitBrokerAction:
    command = _hydrate_exit_command(row["command_snapshot"], str(row["command_hash"]))
    action = _hydrate_action(row["action_snapshot"], str(row["action_hash"]))
    _validate_exit_action(action, command)
    if (
        action.action_id != str(row["action_id"])
        or action.kind.value != str(row["action_kind"])
        or action.command_id != str(row["command_id"])
        or action.action_id != str(row["attempt_client_order_id"])
        or _action_idempotency_key(action, command) != str(row["idempotency_key"])
        or command.kind.value != str(row["kind"])
    ):
        raise PersistenceConflict("Stored Paper exit dispatch identity conflicts.")
    return action


def _hydrate_event_command(row: RowMapping, plan: PaperTradePlan) -> PaperExitCommand:
    command = _hydrate_exit_command(row["command_snapshot"], str(row["command_hash"]))
    if (
        command.command_id != str(row["command_id"])
        or command.kind.value != str(row["kind"])
        or command.idempotency_key != str(row["idempotency_key"])
        or command.quantity != int(row["quantity"])
        or command.required_protective_release_quantity
        != int(row["required_protective_release_quantity"])
        or command.maximum_aggregate_sell_quantity != int(row["maximum_aggregate_sell_quantity"])
        or command.symbol != plan.symbol
        or _command_plan_hash(command.idempotency_key) != plan.decision_hash
    ):
        raise PersistenceConflict("Stored Paper exit command columns conflict.")
    return command


def _dispatch_value(
    dispatch_id: uuid.UUID,
    action: ExitBrokerAction,
    latest: str | None,
    outbox_state: str,
    *,
    allow_terminal: bool,
) -> JournaledExitDispatch:
    if latest is None:
        if outbox_state != "PENDING":
            raise PersistenceConflict("Unsent Paper exit dispatch is not PENDING.")
        should_dispatch, requires_lookup = True, False
    elif latest in {"SENT", "REJECTED", "UNKNOWN", "ERROR"}:
        should_dispatch, requires_lookup = False, True
    elif (
        latest == "LOOKUP_CONFIRMED_ABSENT" and action.kind is not ExitBrokerActionKind.CANCEL_ORDER
    ):
        # A confirmed-absent submission is not a safe terminal state. Keeping it
        # lookup-only makes a crash between this observation and the durable
        # emergency-exit journal recoverable on the next worker cycle.
        should_dispatch, requires_lookup = False, True
    elif allow_terminal and latest in {
        "ABANDONED",
        "EXIT_TERMINAL_PARTIAL",
        "ACKNOWLEDGED",
        "LOOKUP_CONFIRMED_ORDER",
        "LOOKUP_CONFIRMED_ABSENT",
        "EXIT_REPLACE_NOT_APPLIED",
    }:
        should_dispatch, requires_lookup = False, False
    else:
        raise PersistenceConflict("Paper exit dispatch state is invalid.")
    return JournaledExitDispatch(
        dispatch_id=str(dispatch_id),
        action=action,
        should_dispatch=should_dispatch,
        intent_persisted=True,
        outbox_persisted=True,
        attempt_persisted=True,
        requires_lookup=requires_lookup,
        compensation_required=latest in {"ABANDONED", "EXIT_TERMINAL_PARTIAL"},
        replace_not_applied=latest == "EXIT_REPLACE_NOT_APPLIED",
    )


def _validate_transition_actions(
    commands: tuple[PaperExitCommand, ...], actions: tuple[ExitBrokerAction, ...]
) -> None:
    if not commands:
        if actions:
            raise PersistenceConflict("A Paper exit action requires a durable command.")
        return
    if len(commands) != 1:
        raise PersistenceConflict("A Paper exit transition may contain at most one command.")
    command = commands[0]
    if not actions:
        raise PersistenceConflict("A broker-mutating Paper exit command has no actions.")
    if len({item.action_id for item in actions}) != len(actions):
        raise PersistenceConflict("Paper exit actions contain duplicate identities.")
    for action in actions:
        _validate_exit_action(action, command)
    if any(item.kind is ExitBrokerActionKind.REPLACE_STOP_SELL for item in actions):
        # Only a runner-stop raise of one stop covering the whole position.
        replace_action = actions[0]
        identity = replace_action.cancel_identity
        request = replace_action.request
        if (
            len(actions) != 1
            or command.kind is not PaperExitCommandKind.RAISE_RUNNER_STOP
            or identity is None
            or request is None
            or identity.quantity - identity.filled_quantity
            != command.required_protective_release_quantity
            or request.quantity != command.quantity
            or request.stop_price != command.stop_price
            or request.idempotency_key != command.idempotency_key
            or replace_action.action_id != command.command_id
            or command.quantity > command.maximum_aggregate_sell_quantity
        ):
            raise PersistenceConflict("Paper exit stop replace is not an exact runner raise.")
        return
    cancels = tuple(item for item in actions if item.kind is ExitBrokerActionKind.CANCEL_ORDER)
    submits = tuple(item for item in actions if item.kind is not ExitBrokerActionKind.CANCEL_ORDER)
    if actions[: len(cancels)] != cancels:
        raise PersistenceConflict("Paper exit cancel actions must precede submit actions.")
    if command.kind is PaperExitCommandKind.CANCEL_ENTRY_REMAINDER:
        if len(cancels) != 1 or submits:
            raise PersistenceConflict("Entry cancellation must contain one cancel action.")
        identity = cancels[0].cancel_identity
        assert identity is not None
        if identity.side is not PaperOrderSide.BUY:
            raise PersistenceConflict("Entry cancellation is not bound to a buy order.")
        return
    if not submits or submits[-1].request is None:
        raise PersistenceConflict("Paper exit sell command has no final submit action.")
    if any(item.cancel_identity is None for item in cancels):
        raise PersistenceConflict("Paper exit cancel identity is incomplete.")
    canceled_quantity = sum(
        cast(ExitOrderIdentity, item.cancel_identity).quantity
        - cast(ExitOrderIdentity, item.cancel_identity).filled_quantity
        for item in cancels
    )
    residual = canceled_quantity - command.required_protective_release_quantity
    if residual < 0:
        raise PersistenceConflict("Paper exit actions do not release required capacity.")
    final = submits[-1]
    final_request = cast(PaperOrderRequest, final.request)
    if final_request.quantity != command.quantity:
        raise PersistenceConflict("Final Paper exit action quantity differs from its command.")
    restore = submits[:-1]
    if residual:
        if len(restore) != 1 or restore[0].kind is not ExitBrokerActionKind.SUBMIT_STOP_SELL:
            raise PersistenceConflict("Paper exit residual protection is not restored exactly.")
        assert restore[0].request is not None
        if restore[0].request.quantity != residual:
            raise PersistenceConflict("Residual protective quantity is incorrect.")
    elif restore:
        raise PersistenceConflict("Paper exit contains an unnecessary protective restore.")
    if command.kind is PaperExitCommandKind.RAISE_RUNNER_STOP:
        if final.kind is not ExitBrokerActionKind.SUBMIT_STOP_SELL or not cancels or residual != 0:
            raise PersistenceConflict("Runner stop command does not finish with a stop sell.")
    elif command.kind is PaperExitCommandKind.RESTORE_PRIOR_PROTECTION:
        if (
            final.kind is not ExitBrokerActionKind.SUBMIT_STOP_SELL
            or cancels
            or residual != 0
            or command.compensation is None
            or final_request.stop_price != command.compensation.stop_price
        ):
            raise PersistenceConflict("Compensation must restore exactly the prior stop.")
    elif final.kind is not ExitBrokerActionKind.SUBMIT_MARKET_SELL:
        raise PersistenceConflict("Paper exit command does not finish with a market sell.")
    aggregate_after = residual + command.quantity
    if aggregate_after > command.maximum_aggregate_sell_quantity:
        raise PersistenceConflict("Paper exit actions exceed aggregate sell capacity.")


def _validate_exit_action(action: ExitBrokerAction, command: PaperExitCommand) -> None:
    if action.command_id != command.command_id:
        raise PersistenceConflict("Paper exit action is not bound to its command.")
    action_key = _action_idempotency_key(action, command)
    if len(action_key) > 192 or len(action.action_id) > 48:
        raise PersistenceConflict("Paper exit action identity exceeds storage limits.")
    if action.action_id != client_order_id_for(action_key):
        raise PersistenceConflict("Paper exit action deterministic identity is invalid.")
    if action.kind is ExitBrokerActionKind.CANCEL_ORDER:
        identity = action.cancel_identity
        if identity is None or action.request is not None:
            raise PersistenceConflict("Paper exit cancel action is malformed.")
        if (
            not identity.broker_order_id
            or not identity.client_order_id
            or identity.symbol != command.symbol
            or isinstance(identity.quantity, bool)
            or not isinstance(identity.quantity, int)
            or isinstance(identity.filled_quantity, bool)
            or not isinstance(identity.filled_quantity, int)
            or identity.quantity <= 0
            or not 0 <= identity.filled_quantity <= identity.quantity
        ):
            raise PersistenceConflict("Paper exit cancel identity is invalid.")
        if command.kind is PaperExitCommandKind.CANCEL_ENTRY_REMAINDER:
            expected_cancel = (
                PaperOrderSide.BUY,
                PaperOrderType.LIMIT.value,
                PaperTimeInForce.DAY.value,
            )
            if (
                identity.side,
                identity.order_type,
                identity.time_in_force,
            ) != expected_cancel:
                raise PersistenceConflict("Entry cancel action identity is invalid.")
        elif (
            identity.side is not PaperOrderSide.SELL
            or identity.order_type != PaperOrderType.STOP.value
            or identity.time_in_force != PaperTimeInForce.GTC.value
            or identity.filled_quantity != 0
            or identity.stop_price is None
            or not identity.stop_price.is_finite()
            or identity.stop_price <= 0
        ):
            raise PersistenceConflict("Protective cancel action identity is invalid.")
        return
    request = action.request
    if action.kind is ExitBrokerActionKind.REPLACE_STOP_SELL:
        replaced = action.cancel_identity
        if (
            request is None
            or replaced is None
            or not replaced.broker_order_id
            or not replaced.client_order_id
            or replaced.client_order_id == action.action_id
            or replaced.symbol != command.symbol
            or isinstance(replaced.quantity, bool)
            or not isinstance(replaced.quantity, int)
            or replaced.quantity <= 0
            or replaced.filled_quantity != 0
            or replaced.side is not PaperOrderSide.SELL
            or replaced.order_type != PaperOrderType.STOP.value
            or replaced.time_in_force != PaperTimeInForce.GTC.value
            or replaced.stop_price is None
            or not replaced.stop_price.is_finite()
            or replaced.stop_price <= 0
        ):
            raise PersistenceConflict("Paper exit replace action is malformed.")
    elif request is None or action.cancel_identity is not None:
        raise PersistenceConflict("Paper exit submit action is malformed.")
    if (
        request.symbol != command.symbol
        or request.side is not PaperOrderSide.SELL
        or isinstance(request.quantity, bool)
        or request.quantity <= 0
    ):
        raise PersistenceConflict("Paper exit submit request is invalid.")
    expected = {
        ExitBrokerActionKind.SUBMIT_MARKET_SELL: (
            PaperOrderType.MARKET,
            PaperTimeInForce.DAY,
        ),
        ExitBrokerActionKind.SUBMIT_STOP_SELL: (
            PaperOrderType.STOP,
            PaperTimeInForce.GTC,
        ),
        ExitBrokerActionKind.REPLACE_STOP_SELL: (
            PaperOrderType.STOP,
            PaperTimeInForce.GTC,
        ),
    }[action.kind]
    if (request.order_type, request.time_in_force) != expected:
        raise PersistenceConflict("Paper exit submit action type is invalid.")
    if request.order_type is PaperOrderType.MARKET and (
        request.limit_price is not None or request.stop_price is not None
    ):
        raise PersistenceConflict("Paper exit market action contains a price.")
    if request.order_type is PaperOrderType.STOP and (
        request.limit_price is not None
        or request.stop_price is None
        or not request.stop_price.is_finite()
        or request.stop_price <= 0
    ):
        raise PersistenceConflict("Paper exit stop action has an invalid price.")


def _action_idempotency_key(action: ExitBrokerAction, command: PaperExitCommand) -> str:
    if action.kind is ExitBrokerActionKind.CANCEL_ORDER:
        identity = action.cancel_identity
        if identity is None:
            raise PersistenceConflict("Paper exit cancel action has no identity.")
        return f"{command.idempotency_key}:cancel:{identity.client_order_id}"
    if action.request is None:
        raise PersistenceConflict("Paper exit submit action has no request.")
    return action.request.idempotency_key


def _validate_exit_transition(
    plan: PaperTradePlan, previous: PaperExit, transition: PaperExitTransition
) -> None:
    _validate_exit_state(plan, previous)
    _validate_exit_state(plan, transition.exit)
    previous_audit = previous.hold_evaluation
    next_audit = transition.exit.hold_evaluation
    if previous_audit is not None and (
        next_audit is None or next_audit.observed_at < previous_audit.observed_at
    ):
        raise PersistenceConflict("Hold evaluation history cannot disappear or regress.")
    if len(transition.commands) > 1:
        raise PersistenceConflict("A Paper exit transition may prepare at most one command.")
    allowed = {
        PaperExitPhase.AWAITING_ENTRY_TERMINAL: {
            PaperExitPhase.AWAITING_ENTRY_TERMINAL,
            PaperExitPhase.ENTRY_CANCEL_PENDING,
            PaperExitPhase.INITIAL_PROTECTION,
            PaperExitPhase.CLOSED,
            PaperExitPhase.QUARANTINED,
        },
        PaperExitPhase.ENTRY_CANCEL_PENDING: {
            PaperExitPhase.ENTRY_CANCEL_PENDING,
            PaperExitPhase.INITIAL_PROTECTION,
            PaperExitPhase.CLOSED,
            PaperExitPhase.QUARANTINED,
        },
        PaperExitPhase.INITIAL_PROTECTION: {
            PaperExitPhase.INITIAL_PROTECTION,
            PaperExitPhase.FIRST_REDUCTION_PENDING,
            PaperExitPhase.RUNNER,
            PaperExitPhase.RUNNER_STOP_PENDING,
            PaperExitPhase.FULL_EXIT_PENDING,
            PaperExitPhase.PROTECTIVE_EXIT_PENDING,
            PaperExitPhase.CLOSED,
            PaperExitPhase.QUARANTINED,
        },
        PaperExitPhase.FIRST_REDUCTION_PENDING: {
            PaperExitPhase.FIRST_REDUCTION_PENDING,
            PaperExitPhase.RUNNER,
            PaperExitPhase.RUNNER_STOP_PENDING,
            PaperExitPhase.FULL_EXIT_PENDING,
            PaperExitPhase.PROTECTIVE_EXIT_PENDING,
            PaperExitPhase.CLOSED,
            PaperExitPhase.QUARANTINED,
        },
        PaperExitPhase.RUNNER: {
            PaperExitPhase.RUNNER,
            PaperExitPhase.RUNNER_STOP_PENDING,
            PaperExitPhase.FULL_EXIT_PENDING,
            PaperExitPhase.PROTECTIVE_EXIT_PENDING,
            PaperExitPhase.CLOSED,
            PaperExitPhase.QUARANTINED,
        },
        PaperExitPhase.RUNNER_STOP_PENDING: {
            PaperExitPhase.RUNNER_STOP_PENDING,
            PaperExitPhase.RUNNER,
            PaperExitPhase.FULL_EXIT_PENDING,
            PaperExitPhase.PROTECTIVE_EXIT_PENDING,
            PaperExitPhase.CLOSED,
            PaperExitPhase.QUARANTINED,
        },
        PaperExitPhase.FULL_EXIT_PENDING: {
            PaperExitPhase.FULL_EXIT_PENDING,
            PaperExitPhase.PROTECTIVE_EXIT_PENDING,
            PaperExitPhase.CLOSED,
            PaperExitPhase.QUARANTINED,
        },
        PaperExitPhase.PROTECTIVE_EXIT_PENDING: {
            PaperExitPhase.PROTECTIVE_EXIT_PENDING,
            PaperExitPhase.CLOSED,
            PaperExitPhase.QUARANTINED,
        },
        PaperExitPhase.CLOSED: {PaperExitPhase.CLOSED},
        PaperExitPhase.QUARANTINED: {PaperExitPhase.QUARANTINED},
    }
    restore = (
        len(transition.commands) == 1
        and transition.commands[0].kind is PaperExitCommandKind.RESTORE_PRIOR_PROTECTION
        and transition.commands[0].compensation is not None
        and transition.commands[0].compensation.original_command_id == previous.pending_command_id
        and transition.exit.phase is PaperExitPhase.PROTECTION_RESTORE_PENDING
        and previous.phase
        in {
            PaperExitPhase.RUNNER_STOP_PENDING,
            PaperExitPhase.FIRST_REDUCTION_PENDING,
            PaperExitPhase.FULL_EXIT_PENDING,
        }
    )
    allowed[PaperExitPhase.PROTECTION_RESTORE_PENDING] = {
        PaperExitPhase.PROTECTION_RESTORE_PENDING,
        PaperExitPhase.RUNNER,
        PaperExitPhase.INITIAL_PROTECTION,
        PaperExitPhase.FULL_EXIT_PENDING,
        PaperExitPhase.PROTECTIVE_EXIT_PENDING,
        PaperExitPhase.CLOSED,
        PaperExitPhase.QUARANTINED,
    }
    if (
        transition.exit.phase not in allowed[previous.phase]
        and not restore
        and not (initial_protection_recovery_transition(previous, plan, transition))
    ):
        raise PersistenceConflict("Paper exit phase transition is invalid.")
    if transition.exit.observation_evidence_version < previous.observation_evidence_version:
        raise PersistenceConflict("Paper exit evidence version cannot move backwards.")
    if previous.last_full_trade_observed_at is not None and (
        transition.exit.last_full_trade_observed_at is None
        or transition.exit.last_full_trade_observed_at < previous.last_full_trade_observed_at
    ):
        raise PersistenceConflict("Paper exit full-trade clock cannot move backwards.")
    if transition.exit.restored_actions != previous.restored_actions:
        context = previous.restore_context
        expected_record = (
            None
            if context is None
            else (
                context.original_kind,
                context.root_command_id,
                previous.pending_command_id,
                context.original_command_id,
            )
        )
        if (
            previous.phase is not PaperExitPhase.PROTECTION_RESTORE_PENDING
            or expected_record is None
            or transition.exit.restore_context is not None
            or transition.exit.restored_actions != (*previous.restored_actions, expected_record)
            or transition.commands
        ):
            raise PersistenceConflict("Retry authority requires confirmed protection restoration.")
    if (
        transition.exit.refused_stop_replaces != previous.refused_stop_replaces
        or transition.exit.refused_stop_targets != previous.refused_stop_targets
    ) and not refused_replace_release(
        previous, transition, exit_policy=plan.exit_lifecycle.exit_policy
    ):
        raise PersistenceConflict("A refused stop replace is recorded only by its release.")
    if (
        previous.frozen_entry_fills
        and transition.exit.frozen_entry_fills != previous.frozen_entry_fills
    ):
        raise PersistenceConflict("Frozen entry fills cannot change.")
    if (
        previous.last_observed_at is not None
        and transition.exit.last_observed_at is not None
        and transition.exit.last_observed_at < previous.last_observed_at
    ):
        raise PersistenceConflict("Paper exit observations must advance monotonically.")
    if (
        previous.last_observed_at is not None
        and transition.exit.last_observed_at == previous.last_observed_at
        and not _same_observation_emergency_fallback(previous, transition)
        and not restore
    ):
        raise PersistenceConflict("Paper exit observations must advance monotonically.")
    for command in transition.commands:
        _validate_exit_command(command)
        if command.kind is not PaperExitCommandKind.RESTORE_PRIOR_PROTECTION:
            attempts = sum(r[0] == command.kind.value for r in previous.restored_actions)
            if attempts >= 2 or command.idempotency_key.endswith(":retry1") != (attempts == 1):
                raise PersistenceConflict("Exit action retry authority does not verify.")
        if (
            command.symbol != plan.symbol
            or _command_plan_hash(command.idempotency_key) != plan.decision_hash
            or transition.exit.pending_command_id != command.command_id
        ):
            raise PersistenceConflict("Paper exit command is not bound to the transition.")
        _validate_command_phase(transition.exit, command)
        if _refused_replace_suffix(command.idempotency_key) != (
            f"rr{len(transition.exit.refused_stop_replaces)}"
            if command.kind is PaperExitCommandKind.RAISE_RUNNER_STOP
            and transition.exit.refused_stop_replaces
            else None
        ):
            raise PersistenceConflict("Runner raise identity ignores its refused replaces.")


def refused_replace_release(
    previous: PaperExit,
    transition: PaperExitTransition,
    *,
    exit_policy: str | None = None,
) -> bool:
    """RUNNER_STOP_PENDING -> RUNNER after its replace was refused (PS-088).

    The pending raise is ended without any broker action, its command ID is
    appended to the bounded refusal history, and the confirmed stop is
    unchanged. The journal also proves the refusal from the dispatch itself.
    A trailing-dead-money-v2 release also appends the refused target level and
    is bounded per raise episode (refused_replaces_counted); every other policy
    keeps the whole-exit bound and records no target.
    """
    current = transition.exit
    if exit_policy == TRAILING_V2_POLICY:
        targets_ok = bool(
            previous.pending_runner_stop is not None
            and len(previous.refused_stop_targets) == len(previous.refused_stop_replaces)
            and current.refused_stop_targets
            == (*previous.refused_stop_targets, previous.pending_runner_stop)
            and refused_replaces_counted(
                previous, exit_policy, previous.pending_runner_stop
            )
            < MAX_REFUSED_STOP_REPLACES
        )
    else:
        targets_ok = bool(
            not previous.refused_stop_targets
            and not current.refused_stop_targets
            and len(previous.refused_stop_replaces) < MAX_REFUSED_STOP_REPLACES
        )
    return targets_ok and bool(
        previous.phase is PaperExitPhase.RUNNER_STOP_PENDING
        and previous.pending_command_id is not None
        and current.phase is PaperExitPhase.RUNNER
        and not transition.commands
        and not transition.discrepancy_codes
        and current.refused_stop_replaces
        == (*previous.refused_stop_replaces, previous.pending_command_id)
        and current.pending_command_id is None
        and current.pending_runner_stop is None
        and current.previous_confirmed_stop == previous.previous_confirmed_stop
    )


def _same_observation_emergency_fallback(
    previous: PaperExit,
    transition: PaperExitTransition,
) -> bool:
    return (
        previous.phase
        in {
            PaperExitPhase.FIRST_REDUCTION_PENDING,
            PaperExitPhase.RUNNER_STOP_PENDING,
        }
        and transition.exit.phase is PaperExitPhase.FULL_EXIT_PENDING
        and len(transition.commands) == 1
        and transition.commands[0].kind is PaperExitCommandKind.EMERGENCY_EXIT
        and transition.exit.pending_command_id == transition.commands[0].command_id
    )


def _validate_exit_state(plan: PaperTradePlan, exit: PaperExit) -> None:
    if exit.hold_evaluation is not None:
        audit = exit.hold_evaluation
        if (
            not isinstance(audit, HoldEvaluation)
            or audit.policy != plan.exit_lifecycle.exit_policy
            or audit.actual_entry != exit.actual_entry or audit.initial_risk != exit.initial_risk
            or exit.last_observed_at is None or audit.observed_at > exit.last_observed_at
        ):
            raise PersistenceConflict("Hold evaluation does not match immutable exit contract.")
    v2 = plan.exit_lifecycle.exit_policy == TRAILING_V2_POLICY
    if len(exit.refused_stop_replaces) > (
        MAX_V2_REFUSED_STOP_REPLACES_TOTAL if v2 else MAX_REFUSED_STOP_REPLACES
    ) or len(
        set(exit.refused_stop_replaces)
    ) != len(exit.refused_stop_replaces) or any(
        not isinstance(value, str) or not value for value in exit.refused_stop_replaces
    ):
        raise PersistenceConflict("Invalid refused stop replace history.")
    # v2 records one target level per refusal (its per-episode bound); no other
    # policy records any.
    if len(exit.refused_stop_targets) != (len(exit.refused_stop_replaces) if v2 else 0) or any(
        not isinstance(value, Decimal) or not value.is_finite() or value <= 0
        for value in exit.refused_stop_targets
    ):
        raise PersistenceConflict("Invalid refused stop target history.")
    if (
        len(exit.restored_actions) > 12
        or any(
            len(item) != 4
            or any(not isinstance(v, str) or not v for v in item)
            or item[0] not in {k.value for k in PaperExitCommandKind}
            for item in exit.restored_actions
        )
        or any(
            sum(r[0] == k.value for r in exit.restored_actions) > 2 for k in PaperExitCommandKind
        )
    ):
        raise PersistenceConflict("Invalid action retry history.")
    if (
        exit.setup_key != plan.setup_key
        or exit.plan_decision_hash != plan.decision_hash
        or exit.symbol != plan.symbol
        or exit.entry_client_order_id != client_order_id_for(f"paper-entry:{plan.decision_hash}")
    ):
        raise PersistenceConflict("Paper exit identity does not match the Trade Plan.")
    if exit.last_observed_at is not None:
        _aware(exit.last_observed_at, "last_observed_at")
    if (
        type(exit.observation_evidence_version) is not int
        or exit.observation_evidence_version not in (0, 1)
        or (exit.observation_evidence_version == 0 and exit.last_full_trade_observed_at is not None)
    ):
        raise PersistenceConflict("Paper exit evidence version is invalid.")
    if exit.last_full_trade_observed_at is not None:
        _aware(exit.last_full_trade_observed_at, "last_full_trade_observed_at")
        if (
            exit.last_observed_at is None
            or exit.last_full_trade_observed_at > exit.last_observed_at
        ):
            raise PersistenceConflict("Paper exit full-trade clock exceeds observation clock.")
    if any(not code or not isinstance(code, str) for code in exit.discrepancy_codes):
        raise PersistenceConflict("Paper exit discrepancy codes are invalid.")
    fills = exit.frozen_entry_fills
    if len({fill.fill_id for fill in fills}) != len(fills):
        raise PersistenceConflict("Paper exit frozen fills contain duplicate IDs.")
    for fill in fills:
        if fill.quantity <= 0 or not fill.price.is_finite() or fill.price <= 0:
            raise PersistenceConflict("Paper exit frozen fill is invalid.")
        _aware(fill.filled_at, "fill.filled_at")
    quantity = sum(fill.quantity for fill in fills)
    notional = sum((fill.price * fill.quantity for fill in fills), Decimal(0))
    if (
        not exit.frozen_entry_notional.is_finite()
        or exit.frozen_entry_quantity != quantity
        or exit.frozen_entry_notional != notional
    ):
        raise PersistenceConflict("Paper exit frozen fill totals do not verify.")
    if not 0 <= exit.first_reduction_filled_quantity <= exit.frozen_entry_quantity:
        raise PersistenceConflict("Paper exit reduction fill total is invalid.")
    if exit.first_reduction_quantity is not None and not (
        0 <= exit.first_reduction_filled_quantity <= exit.first_reduction_quantity
    ):
        raise PersistenceConflict("Paper exit reduction quantity is invalid.")
    if exit.last_broker_position_quantity is not None and exit.last_broker_position_quantity < 0:
        raise PersistenceConflict("Paper exit broker position is invalid.")
    pending_phases = {
        PaperExitPhase.PROTECTION_RESTORE_PENDING,
        PaperExitPhase.ENTRY_CANCEL_PENDING,
        PaperExitPhase.FIRST_REDUCTION_PENDING,
        PaperExitPhase.RUNNER_STOP_PENDING,
        PaperExitPhase.FULL_EXIT_PENDING,
    }
    if exit.phase in pending_phases and not exit.pending_command_id:
        raise PersistenceConflict("Pending Paper exit phase has no command identity.")
    if exit.phase is PaperExitPhase.FIRST_REDUCTION_PENDING and (
        exit.first_reduction_quantity is None or exit.first_reduction_quantity <= 0
    ):
        raise PersistenceConflict("First-reduction phase has no valid quantity.")
    if exit.phase is PaperExitPhase.RUNNER_STOP_PENDING and exit.pending_runner_stop is None:
        raise PersistenceConflict("Runner-stop phase has no pending stop.")
    if exit.phase is PaperExitPhase.FULL_EXIT_PENDING and (
        exit.pending_full_exit_kind
        not in {
            PaperExitCommandKind.EMERGENCY_EXIT,
            PaperExitCommandKind.EVENT_EXIT,
            PaperExitCommandKind.TIME_EXIT,
        }
        or exit.pending_full_exit_quantity is None
        or exit.pending_full_exit_quantity <= 0
    ):
        raise PersistenceConflict("Full-exit phase has invalid pending state.")
    if exit.phase is PaperExitPhase.CLOSED and any(
        value is not None
        for value in (
            exit.pending_command_id,
            exit.pending_full_exit_kind,
            exit.pending_full_exit_quantity,
        )
    ):
        raise PersistenceConflict("Closed Paper exit retains pending command state.")
    if not fills:
        if any(
            value is not None for value in (exit.actual_entry, exit.initial_risk, exit.first_target)
        ):
            raise PersistenceConflict("Unfrozen Paper exit contains entry metrics.")
    else:
        if any(
            value is None or not value.is_finite() or value <= 0
            for value in (exit.actual_entry, exit.initial_risk, exit.first_target)
        ):
            raise PersistenceConflict("Frozen Paper exit entry metrics are invalid.")
        assert exit.actual_entry is not None
        assert exit.initial_risk is not None
        assert exit.first_target is not None
        expected_actual = notional / Decimal(quantity)
        expected_risk = expected_actual - plan.initial_stop
        expected_target = round_up_cent(expected_actual + Decimal("1.50") * expected_risk)
        if (
            exit.actual_entry != expected_actual
            or exit.initial_risk != expected_risk
            or exit.first_target != expected_target
        ):
            raise PersistenceConflict("Paper exit frozen metrics do not verify.")


def _validate_exit_command(command: PaperExitCommand) -> None:
    price_component = "none" if command.stop_price is None else format(command.stop_price, "f")
    expected_key = ":".join(
        (
            "paper-exit",
            _command_plan_hash(command.idempotency_key),
            command.kind.value,
            str(command.quantity),
            str(command.required_protective_release_quantity),
            price_component,
        )
    )
    if command.kind is PaperExitCommandKind.RESTORE_PRIOR_PROTECTION:
        if command.compensation is None:
            raise PersistenceConflict("Restore command has no original protection.")
        expected_key = (
            f"paper-exit:{_command_plan_hash(command.idempotency_key)}:"
            "RESTORE_PRIOR_PROTECTION:"
            + sha256(command.compensation.original_command_id.encode()).hexdigest()[:24]
        )
    else:
        refused = _refused_replace_suffix(command.idempotency_key)
        if refused is not None:
            if command.kind is not PaperExitCommandKind.RAISE_RUNNER_STOP:
                raise PersistenceConflict("Only a runner raise retries a refused replace.")
            expected_key += f":{refused}"
        if command.idempotency_key.endswith(":retry1"):
            expected_key += ":retry1"
    if command.idempotency_key != expected_key or command.command_id != client_order_id_for(
        expected_key
    ):
        raise PersistenceConflict("Paper exit command deterministic identity is invalid.")
    if len(command.idempotency_key) > 128 or len(command.command_id) > 48:
        raise PersistenceConflict("Paper exit command identity exceeds storage limits.")
    if (
        command.quantity <= 0
        or command.required_protective_release_quantity < 0
        or command.maximum_aggregate_sell_quantity < 0
    ):
        raise PersistenceConflict("Paper exit command quantities are invalid.")
    if command.stop_price is not None and (
        not command.stop_price.is_finite() or command.stop_price <= 0
    ):
        raise PersistenceConflict("Paper exit stop price is invalid.")
    if command.kind is PaperExitCommandKind.CANCEL_ENTRY_REMAINDER:
        valid = (
            not command.reduce_only
            and command.stop_price is None
            and command.required_protective_release_quantity == 0
        )
    elif command.kind is PaperExitCommandKind.FIRST_REDUCTION:
        valid = (
            command.reduce_only
            and command.stop_price is None
            and command.required_protective_release_quantity == command.quantity
            and command.quantity <= command.maximum_aggregate_sell_quantity
        )
    elif command.kind is PaperExitCommandKind.RESTORE_PRIOR_PROTECTION:
        valid = (
            command.reduce_only
            and command.stop_price is not None
            and command.compensation is not None
            and command.stop_price == command.compensation.stop_price
            and command.quantity <= command.maximum_aggregate_sell_quantity
            and command.required_protective_release_quantity == 0
        )
    elif command.kind is PaperExitCommandKind.RAISE_RUNNER_STOP:
        valid = (
            command.reduce_only
            and command.stop_price is not None
            and command.quantity == command.maximum_aggregate_sell_quantity
            and command.required_protective_release_quantity
            <= command.maximum_aggregate_sell_quantity
        )
    else:
        valid = (
            command.reduce_only
            and command.stop_price is None
            and command.quantity == command.maximum_aggregate_sell_quantity
            and command.required_protective_release_quantity
            <= command.maximum_aggregate_sell_quantity
        )
    if not valid:
        raise PersistenceConflict(
            "Paper exit command violates protective-release or aggregate-sell constraints."
        )


def _validate_command_phase(exit: PaperExit, command: PaperExitCommand) -> None:
    expected_phase = {
        PaperExitCommandKind.CANCEL_ENTRY_REMAINDER: PaperExitPhase.ENTRY_CANCEL_PENDING,
        PaperExitCommandKind.FIRST_REDUCTION: PaperExitPhase.FIRST_REDUCTION_PENDING,
        PaperExitCommandKind.RAISE_RUNNER_STOP: PaperExitPhase.RUNNER_STOP_PENDING,
        PaperExitCommandKind.EMERGENCY_EXIT: PaperExitPhase.FULL_EXIT_PENDING,
        PaperExitCommandKind.EVENT_EXIT: PaperExitPhase.FULL_EXIT_PENDING,
        PaperExitCommandKind.TIME_EXIT: PaperExitPhase.FULL_EXIT_PENDING,
        PaperExitCommandKind.RESTORE_PRIOR_PROTECTION: PaperExitPhase.PROTECTION_RESTORE_PENDING,
    }[command.kind]
    if exit.phase is not expected_phase:
        raise PersistenceConflict("Paper exit command is invalid for the durable phase.")
    if command.kind is PaperExitCommandKind.FIRST_REDUCTION:
        if exit.first_reduction_quantity != command.quantity:
            raise PersistenceConflict("First-reduction quantity differs from its command.")
    elif command.kind in {
        PaperExitCommandKind.RAISE_RUNNER_STOP,
        PaperExitCommandKind.RESTORE_PRIOR_PROTECTION,
    }:
        if exit.pending_runner_stop != command.stop_price:
            raise PersistenceConflict("Runner stop differs from its command.")
    elif command.kind in {
        PaperExitCommandKind.EMERGENCY_EXIT,
        PaperExitCommandKind.EVENT_EXIT,
        PaperExitCommandKind.TIME_EXIT,
    } and (
        exit.pending_full_exit_kind is not command.kind
        or exit.pending_full_exit_quantity != command.quantity
    ):
        raise PersistenceConflict("Full-exit state differs from its command.")


# ":rr<n>" with n = the refusal history length (checked exactly against the
# exit state); v2 histories may exceed MAX_REFUSED_STOP_REPLACES (per-episode bound).
_REFUSED_REPLACE_PART = re.compile(r"rr[1-9][0-9]{0,2}")


def _refused_replace_suffix(idempotency_key: str) -> str | None:
    parts = idempotency_key.split(":")
    if len(parts) in {7, 8} and _REFUSED_REPLACE_PART.fullmatch(parts[6]):
        return parts[6]
    return None


def _command_plan_hash(idempotency_key: str) -> str:
    parts = idempotency_key.split(":")
    restore_key = (
        len(parts) == 4
        and parts[2] == "RESTORE_PRIOR_PROTECTION"
        and len(parts[3]) == 24
        and all(c in "0123456789abcdef" for c in parts[3])
    )
    refused = len(parts) in {7, 8} and _REFUSED_REPLACE_PART.fullmatch(parts[6]) is not None
    retry_key = (len(parts) == 7 and parts[-1] == "retry1") or (
        len(parts) == 8 and refused and parts[-1] == "retry1"
    )
    if (
        len(parts) != 6 and not restore_key and not retry_key and not (len(parts) == 7 and refused)
    ) or parts[0] != "paper-exit":
        raise PersistenceConflict("Paper exit command idempotency key is invalid.")
    _decision_hash(parts[1])
    return parts[1]


def _dispatch_id(value: str) -> uuid.UUID:
    try:
        parsed = uuid.UUID(value)
    except (AttributeError, TypeError, ValueError) as error:
        raise ValueError("dispatch_id must be a canonical UUID string") from error
    if str(parsed) != value:
        raise ValueError("dispatch_id must be a canonical UUID string")
    return parsed


def _outcome_event_type(outcome: ExitDispatchOutcome) -> str:
    mapping = {
        "ACKNOWLEDGED": "ACKNOWLEDGED",
        "REJECTED": "REJECTED",
        "UNKNOWN": "UNKNOWN",
        "LOOKUP_ACKNOWLEDGED": "LOOKUP_CONFIRMED_ORDER",
        "LOOKUP_CONFIRMED_ABSENT": "LOOKUP_CONFIRMED_ABSENT",
        "LOOKUP_CONFIRMED_REJECTED": "REJECTED",
        "LOOKUP_TERMINAL_PARTIAL": "EXIT_TERMINAL_PARTIAL",
        "LOOKUP_UNRESOLVED": "ERROR",
        "REPLACE_NOT_APPLIED": "EXIT_REPLACE_NOT_APPLIED",
    }
    try:
        return mapping[outcome.value]
    except (AttributeError, KeyError) as error:
        raise ValueError("Unsupported Paper exit dispatch outcome.") from error


def _validate_broker_outcome(
    action: ExitBrokerAction,
    broker_order: AlpacaPaperOrder | None,
    event_type: str,
) -> None:
    if event_type == "EXIT_TERMINAL_PARTIAL" and (
        broker_order is None
        or action.kind is not ExitBrokerActionKind.SUBMIT_MARKET_SELL
        or broker_order.status.lower() not in {"canceled", "expired"}
        or not Decimal(0) < broker_order.filled_quantity < broker_order.quantity
    ):
        raise PersistenceConflict("Terminal partial exit requires a verified partial market fill.")
    if event_type in {"ACKNOWLEDGED", "LOOKUP_CONFIRMED_ORDER"} and broker_order is None:
        raise PersistenceConflict("Confirmed Paper exit outcome has no broker order fact.")
    if event_type == "EXIT_REPLACE_NOT_APPLIED" and (
        broker_order is None or action.kind is not ExitBrokerActionKind.REPLACE_STOP_SELL
    ):
        raise PersistenceConflict("A replace not applied needs its prior order fact.")
    if broker_order is None:
        return
    if event_type == "EXIT_REPLACE_NOT_APPLIED":
        identity = action.cancel_identity
        assert identity is not None
        matches = (
            broker_order.broker_order_id == identity.broker_order_id
            and broker_order.client_order_id == identity.client_order_id
            and broker_order.symbol == identity.symbol
            and broker_order.quantity == Decimal(identity.quantity)
            and broker_order.side is identity.side
            and broker_order.order_type == identity.order_type
            and broker_order.time_in_force == identity.time_in_force
            and broker_order.stop_price == identity.stop_price
            and classify_order_status(broker_order.status)
            not in {AlpacaOrderStatusClass.REPLACED, AlpacaOrderStatusClass.REPLACE_PENDING}
        )
    elif action.kind is ExitBrokerActionKind.CANCEL_ORDER:
        identity = action.cancel_identity
        assert identity is not None
        matches = (
            broker_order.broker_order_id == identity.broker_order_id
            and broker_order.client_order_id == identity.client_order_id
            and broker_order.symbol == identity.symbol
            and broker_order.quantity == Decimal(identity.quantity)
            and broker_order.filled_quantity == Decimal(identity.filled_quantity)
            and broker_order.side is identity.side
            and broker_order.order_type == identity.order_type
            and broker_order.time_in_force == identity.time_in_force
            and broker_order.stop_price == identity.stop_price
        )
    else:
        request = action.request
        assert request is not None
        matches = (
            broker_order.client_order_id == action.action_id
            and broker_order.symbol == request.symbol
            and broker_order.quantity == Decimal(request.quantity)
            and broker_order.side is request.side
            and broker_order.order_type == request.order_type.value
            and broker_order.time_in_force == request.time_in_force.value
            and broker_order.limit_price == request.limit_price
            and broker_order.stop_price == request.stop_price
        )
    if not matches:
        raise PersistenceConflict("Broker outcome does not match its Paper exit action.")


def _broker_outcome_snapshot(order: AlpacaPaperOrder | None) -> dict[str, object]:
    if order is None:
        return {"broker": "ALPACA_PAPER", "order": None}
    return {
        "broker": "ALPACA_PAPER",
        "order": {
            "broker_order_id": order.broker_order_id,
            "client_order_id": order.client_order_id,
            "symbol": order.symbol,
            "quantity": order.quantity,
            "filled_quantity": order.filled_quantity,
            "side": order.side.value,
            "order_type": order.order_type,
            "time_in_force": order.time_in_force,
            "status": order.status,
            "limit_price": order.limit_price,
            "stop_price": order.stop_price,
        },
    }


def _append_exit_broker_order(
    session: Session,
    *,
    intent_id: uuid.UUID,
    order: AlpacaPaperOrder,
    observed_at: datetime,
) -> None:
    snapshot = {str(key): value for key, value in asdict(order).items()}
    content_hash = canonical_hash(
        {
            "intent_id": intent_id,
            "broker_order_id": order.broker_order_id,
            "snapshot": snapshot,
        }
    )
    session.execute(
        text(
            """
            INSERT INTO paper_order_observations
              (id, order_intent_id, broker, broker_order_id, status, side,
               order_type, requested_quantity, cumulative_filled_quantity,
               limit_price, stop_price, broker_updated_at, observed_at,
               observation_quality, content_hash, raw_snapshot)
            VALUES (:id, :intent_id, 'ALPACA_PAPER', :broker_order_id, :status,
                    :side, :order_type, :quantity, :filled, :limit_price,
                    :stop_price, :observed_at, :observed_at, 'CURRENT',
                    :content_hash, CAST(:snapshot AS jsonb))
            ON CONFLICT (broker, broker_order_id, content_hash) DO NOTHING
            """
        ),
        {
            "id": stable_id(f"exit-order-observation:{content_hash}"),
            "intent_id": intent_id,
            "broker_order_id": order.broker_order_id,
            "status": order.status.strip().upper(),
            "side": order.side.value.upper(),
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


def _append_terminal_exit_intent_fact(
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
    current_row = (
        session.execute(
            text(
                "SELECT state, event_version FROM order_intent_events "
                "WHERE order_intent_id = :intent_id "
                "ORDER BY event_version DESC LIMIT 1"
            ),
            {"intent_id": intent_id},
        )
        .mappings()
        .one()
    )
    current = str(current_row["state"])
    version = int(current_row["event_version"])
    if current == "QUARANTINED":
        # PS-101: a quarantined intent stays terminal; journal the broker fact.
        record_terminal_broker_fact_while_quarantined(
            session,
            intent_id=intent_id,
            broker_order_id=order.broker_order_id,
            broker_status=order.status,
            target_state=target,
            observed_at=observed_at,
        )
        return
    if current in {target, "CLOSED"}:
        return
    path: tuple[str, ...]
    if current in {"SUBMITTING", "UNKNOWN"} and target in {
        "FILLED",
        "CANCELED",
        "EXPIRED",
    }:
        path = ("ACKNOWLEDGED", target)
    else:
        path = (target,)
    for state in path:
        validate_intent_transition(current, state)
        version += 1
        data = {
            "broker": "ALPACA_PAPER",
            "broker_order_id": order.broker_order_id,
            "broker_status": order.status,
        }
        key = f"paper-exit-broker-terminal:{intent_id}:{state}:{order.broker_order_id}"
        session.execute(
            text(
                """
                INSERT INTO order_intent_events
                  (id, order_intent_id, event_version, state, reason_code,
                   event_hash, event_data, idempotency_key, occurred_at)
                VALUES (:id, :intent_id, :version, :state,
                        'BROKER_TERMINAL_ORDER_OBSERVED', :event_hash,
                        CAST(:data AS jsonb), :key, :occurred_at)
                ON CONFLICT (idempotency_key) DO NOTHING
                """
            ),
            {
                "id": stable_id(key),
                "intent_id": intent_id,
                "version": version,
                "state": state,
                "event_hash": canonical_hash(
                    {"intent_id": intent_id, "state": state, "data": data}
                ),
                "data": canonical_json(data),
                "key": key,
                "occurred_at": observed_at.astimezone(UTC),
            },
        )
        current = state


EXIT_CANCEL_CONFIRMED_REASON = "EXIT_CANCEL_CONFIRMED"


def _append_confirmed_cancel_intent_facts(
    session: Session,
    *,
    intent_id: uuid.UUID,
    dispatch_id: uuid.UUID,
    target: AlpacaPaperOrder | None,
    observed_at: datetime,
) -> None:
    """Terminate a cancel action's own intent once the broker confirms the cancel.

    A cancel intent owns no broker order: the canceled order's terminal fact is
    appended to that order's intent. Before this, the cancel intent stayed at
    SUBMITTING forever. Its lifecycle now ends ACKNOWLEDGED -> CANCELED (the
    target is no longer working). Only a confirmed cancel ends it: the target
    absent (404) or terminal unfilled/replaced. Appended, never rewritten.
    """
    if target is not None and classify_order_status(target.status) not in {
        AlpacaOrderStatusClass.TERMINAL_UNFILLED,
        AlpacaOrderStatusClass.REPLACED,
    }:
        return
    _lock(session, f"intent:{intent_id}")
    current_row = (
        session.execute(
            text(
                "SELECT state, event_version FROM order_intent_events "
                "WHERE order_intent_id = :intent_id ORDER BY event_version DESC LIMIT 1"
            ),
            {"intent_id": intent_id},
        )
        .mappings()
        .one()
    )
    current = str(current_row["state"])
    version = int(current_row["event_version"])
    if current not in {"SUBMITTING", "UNKNOWN", "ACKNOWLEDGED"}:
        return
    data = {
        "dispatch_id": str(dispatch_id),
        "target_broker_order_id": None if target is None else target.broker_order_id,
        "target_broker_status": None if target is None else target.status,
    }
    path = ("CANCELED",) if current == "ACKNOWLEDGED" else ("ACKNOWLEDGED", "CANCELED")
    for state in path:
        validate_intent_transition(current, state)
        version += 1
        key = f"paper-exit-cancel-confirmed:{intent_id}:{state}"
        session.execute(
            text(
                """
                INSERT INTO order_intent_events
                  (id, order_intent_id, event_version, state, reason_code,
                   event_hash, event_data, idempotency_key, occurred_at)
                VALUES (:id, :intent_id, :version, :state, :reason, :event_hash,
                        CAST(:data AS jsonb), :key, :occurred_at)
                ON CONFLICT (idempotency_key) DO NOTHING
                """
            ),
            {
                "id": stable_id(key),
                "intent_id": intent_id,
                "version": version,
                "state": state,
                "reason": EXIT_CANCEL_CONFIRMED_REASON,
                "event_hash": canonical_hash(
                    {"intent_id": intent_id, "state": state, "data": data}
                ),
                "data": canonical_json(data),
                "key": key,
                "occurred_at": observed_at.astimezone(UTC),
            },
        )
        current = state


ENTRY_CLOSED_REASON = "PLAN_EXIT_CLOSED_FLAT"


def _close_filled_entry_intents(
    session: Session,
    *,
    plan_id: uuid.UUID,
    entry_client_order_id: str,
    exit_hash: str,
    occurred_at: datetime,
) -> None:
    """Terminate the plan's filled ENTRY intent when its exit closes flat.

    Appends one CLOSED event (never rewrites history) in the exit transaction so
    a naturally closed trade no longer looks like an unresolved entry.
    """
    rows: list[uuid.UUID] = list(
        session.execute(
            text(
                "SELECT id FROM order_intents WHERE trade_plan_id = :plan_id "
                "AND purpose = 'ENTRY' AND client_order_id = :client_order_id"
            ),
            {"plan_id": plan_id, "client_order_id": entry_client_order_id},
        )
        .scalars()
        .all()
    )
    for intent_id in rows:
        _lock(session, f"intent:{intent_id}")
        current = (
            session.execute(
                text(
                    "SELECT state, event_version FROM order_intent_events "
                    "WHERE order_intent_id = :id ORDER BY event_version DESC LIMIT 1"
                ),
                {"id": intent_id},
            )
            .mappings()
            .one_or_none()
        )
        if current is None or current["state"] not in {"FILLED", "PROTECTED"}:
            continue
        validate_intent_transition(str(current["state"]), "CLOSED")
        data = {"trade_plan_id": str(plan_id), "exit_hash": exit_hash}
        key = f"paper-entry-closed:{intent_id}"
        session.execute(
            text(
                "INSERT INTO order_intent_events (id, order_intent_id, event_version, state, "
                "reason_code, event_hash, event_data, idempotency_key, occurred_at) "
                "VALUES (:id, :intent_id, :version, 'CLOSED', :reason, :hash, "
                "CAST(:data AS jsonb), :key, :now) ON CONFLICT (idempotency_key) DO NOTHING"
            ),
            {
                "id": stable_id(key),
                "intent_id": intent_id,
                "version": int(current["event_version"]) + 1,
                "reason": ENTRY_CLOSED_REASON,
                "hash": canonical_hash(
                    {"intent_id": intent_id, "state": "CLOSED", "data": data}
                ),
                "data": canonical_json(data),
                "key": key,
                "now": occurred_at,
            },
        )


def _reject_exit_intent_without_order(
    session: Session,
    intent_id: uuid.UUID,
    data: Mapping[str, object],
    observed_at: datetime,
    *,
    reason: str = "EXIT_DEFINITIVE_REJECTION",
) -> None:
    _lock(session, f"intent:{intent_id}")
    current = (
        session.execute(
            text(
                "SELECT state,event_version FROM order_intent_events WHERE order_intent_id=:id "
                "ORDER BY event_version DESC LIMIT 1"
            ),
            {"id": intent_id},
        )
        .mappings()
        .one()
    )
    if current["state"] == "REJECTED":
        return
    validate_intent_transition(str(current["state"]), "REJECTED")
    key = (
        f"exit-definitive-rejection:{intent_id}"
        if reason == "EXIT_DEFINITIVE_REJECTION"
        else f"exit-replace-not-applied:{intent_id}"
    )
    session.execute(
        text(
            "INSERT INTO order_intent_events (id,order_intent_id,event_version,state,reason_code,"
            "event_hash,event_data,idempotency_key,occurred_at) VALUES "
            "(:id,:intent,:version,'REJECTED',:reason,:hash,"
            "CAST(:data AS jsonb),:key,:now)"
        ),
        {
            "id": stable_id(key),
            "reason": reason,
            "intent": intent_id,
            "version": current["event_version"] + 1,
            "hash": canonical_hash({"intent_id": intent_id, "state": "REJECTED", "data": data}),
            "data": canonical_json(data),
            "key": key,
            "now": observed_at,
        },
    )


def _latest_attempt_event(session: Session, attempt_id: uuid.UUID) -> str | None:
    value = session.execute(
        text(
            "SELECT event_type FROM paper_order_attempt_events "
            "WHERE attempt_id = :attempt_id ORDER BY event_sequence DESC LIMIT 1"
        ),
        {"attempt_id": attempt_id},
    ).scalar_one_or_none()
    return str(value) if value is not None else None


def _next_attempt_sequence(session: Session, attempt_id: uuid.UUID) -> int:
    return (
        int(
            session.execute(
                text(
                    "SELECT COALESCE(MAX(event_sequence), 0) "
                    "FROM paper_order_attempt_events WHERE attempt_id = :attempt_id"
                ),
                {"attempt_id": attempt_id},
            ).scalar_one()
        )
        + 1
    )


def _append_attempt_event(
    session: Session,
    *,
    attempt_id: uuid.UUID,
    event_type: str,
    event_data: Mapping[str, object],
    key: str,
    observed_at: datetime,
) -> tuple[uuid.UUID, bool]:
    if event_type not in ATTEMPT_EVENT_TYPES:
        raise ValueError("Unsupported Paper exit attempt event type.")
    event_hash = canonical_hash(
        {"attempt_id": attempt_id, "event_type": event_type, "data": event_data}
    )
    _lock(session, f"attempt:{attempt_id}")
    replay = (
        session.execute(
            text(
                "SELECT id, event_hash FROM paper_order_attempt_events WHERE idempotency_key = :key"
            ),
            {"key": key},
        )
        .mappings()
        .one_or_none()
    )
    if replay is not None:
        if replay["event_hash"] != event_hash:
            raise PersistenceConflict("Paper exit attempt event changed immutable content.")
        return replay["id"], False
    sequence = (
        int(
            session.execute(
                text(
                    "SELECT COALESCE(MAX(event_sequence), 0) "
                    "FROM paper_order_attempt_events WHERE attempt_id = :attempt_id"
                ),
                {"attempt_id": attempt_id},
            ).scalar_one()
        )
        + 1
    )
    record_id = stable_id(f"paper-exit-attempt-event:{key}")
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
            "id": record_id,
            "attempt_id": attempt_id,
            "sequence": sequence,
            "event_type": event_type,
            "event_hash": event_hash,
            "event_data": canonical_json(event_data),
            "key": key,
            "observed_at": observed_at.astimezone(UTC),
        },
    )
    return record_id, True


def _optional_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("decimal is not finite")
    return result


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("integer is a boolean")
    return int(str(value))


def _required_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("integer field is invalid")
    return value


def _optional_string(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("string field is invalid")
    return value


def _optional_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    result = datetime.fromisoformat(str(value))
    _aware(result, "datetime")
    return result


def _strict_bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("boolean field is invalid")
    return value


def _lock(session: Session, scope: str) -> None:
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(CAST(:scope AS text), 0))"),
        {"scope": scope},
    )


def _aware(value: datetime, field: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware.")


def _nonempty(value: str, field: str) -> None:
    if not value.strip():
        raise ValueError(f"{field} must not be empty.")


def _decision_hash(value: str) -> None:
    if len(value) != 64 or value != value.lower():
        raise ValueError("decision hash must be 64 lowercase hexadecimal characters")
    try:
        int(value, 16)
    except ValueError as error:
        raise ValueError("decision hash must be 64 lowercase hexadecimal characters") from error


def _bounded_limit(value: int) -> None:
    if not 1 <= value <= 1000:
        raise ValueError("limit must be between 1 and 1000")


def _json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    return value
