"""Append-only PostgreSQL journal for Paper execution and reconciliation.

This module stores commands and observations; it never calls a broker. Network
I/O must happen after an attempt has been durably prepared and outside the
database transaction. An UNKNOWN attempt blocks preparation of another attempt
until a broker lookup records an explicit resolution event.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.brokers import (
    AlpacaOrderStatusClass,
    PaperOrderSemanticIdentity,
    PaperOrderSide,
    classify_order_status,
    client_order_id_for,
)
from swing_trading_assistant.execution import (
    BrokerOrderStatus,
    CommandKind,
    ExecutionCommand,
    PaperExecution,
    PaperExecutionState,
)
from swing_trading_assistant.planning import ExitLifecycle, PaperTradePlan
from swing_trading_assistant.portfolio_policy import (
    CHAMPION_PORTFOLIO_POLICY_VERSION,
    MAX_ACTIVE_OR_PENDING_POSITIONS,
    MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION,
    MAX_PORTFOLIO_PLANNED_RISK_FRACTION,
)
from swing_trading_assistant.strategy.champion_v1 import Regime

NAMESPACE = uuid.UUID("2a5ff87c-4f3f-40e2-a249-f2bcdd2ae676")

INTENT_TRANSITIONS: dict[str, frozenset[str]] = {
    "PROPOSED": frozenset({"RISK_ACCEPTED", "REJECTED", "CANCELED", "EXPIRED"}),
    "RISK_ACCEPTED": frozenset({"OUTBOXED", "CANCELED", "EXPIRED", "QUARANTINED"}),
    "OUTBOXED": frozenset({"SUBMITTING", "CANCELED", "QUARANTINED"}),
    "SUBMITTING": frozenset({"ACKNOWLEDGED", "REJECTED", "UNKNOWN", "QUARANTINED"}),
    "UNKNOWN": frozenset({"ACKNOWLEDGED", "REJECTED", "CANCELED", "QUARANTINED"}),
    "ACKNOWLEDGED": frozenset(
        {
            "PARTIALLY_FILLED",
            "FILLED",
            "CANCEL_PENDING",
            "CANCELED",
            "EXPIRED",
            "QUARANTINED",
        }
    ),
    "PARTIALLY_FILLED": frozenset(
        {
            "PARTIALLY_FILLED",
            "FILLED",
            "CANCEL_PENDING",
            "CANCELED",
            "PROTECTED",
            "QUARANTINED",
        }
    ),
    "CANCEL_PENDING": frozenset({"PARTIALLY_FILLED", "FILLED", "CANCELED", "QUARANTINED"}),
    "FILLED": frozenset({"PROTECTED", "QUARANTINED"}),
    "PROTECTED": frozenset({"CLOSED", "QUARANTINED"}),
    "CLOSED": frozenset(),
    "REJECTED": frozenset(),
    "EXPIRED": frozenset(),
    "CANCELED": frozenset(),
    "QUARANTINED": frozenset(),
}

ATTEMPT_EVENT_TYPES = frozenset(
    {
        "SENT",
        "ACKNOWLEDGED",
        "REJECTED",
        "UNKNOWN",
        "ERROR",
        "LOOKUP_CONFIRMED_ORDER",
        "LOOKUP_CONFIRMED_ABSENT",
    }
)
CIRCUIT_STATES = frozenset({"OPEN", "HALF_OPEN", "CLOSED"})
RECONCILIATION_STATUSES = frozenset({"CLEAR", "MISMATCH", "INCOMPLETE", "QUARANTINED"})

KNOWN_TERMINAL_RECENT_ORDERS_SQL = """
SELECT portfolio.id AS portfolio_id, portfolio.environment, portfolio.broker,
       portfolio.execution_mode, intent.id AS order_intent_id,
       intent.trade_plan_id, plan.decision_hash AS plan_decision_hash,
       plan.quantity AS plan_quantity, plan.maximum_entry AS plan_maximum_entry,
       plan.initial_stop AS plan_initial_stop,
       intent.purpose, intent.client_order_id,
       instrument.symbol AS plan_symbol,
       intent.request_hash AS intent_request_hash,
       intent.request_snapshot AS intent_request_snapshot, intent.created_at,
       intent_event.state AS latest_intent_state,
       intent_event.event_version AS latest_intent_version,
       intent_event.event_hash AS latest_intent_hash,
       intent_event.reason_code AS latest_intent_reason,
       intent_event.event_data AS latest_intent_data,
       intent_counts.event_count AS intent_event_count,
       attempt.id AS attempt_id, attempt.attempt_number,
       attempt.client_order_id AS attempt_client_order_id,
       attempt.request_hash AS attempt_request_hash,
       attempt.request_snapshot AS attempt_request_snapshot,
       attempt_event.event_type AS latest_attempt_event,
       attempt_event.event_sequence AS latest_attempt_sequence,
       attempt_event.event_hash AS latest_attempt_hash,
       attempt_event.event_data AS latest_attempt_data,
       attempt_counts.event_count AS attempt_event_count,
       observation.broker_order_id, observation.status AS broker_status,
       observation.side AS broker_side, observation.order_type AS broker_order_type,
       observation.requested_quantity, observation.cumulative_filled_quantity,
       observation.limit_price, observation.stop_price,
       observation.broker_updated_at, observation.observed_at,
       observation.observation_quality, observation.content_hash,
       observation.raw_snapshot
FROM order_intents intent
JOIN trade_plans plan ON plan.id = intent.trade_plan_id
JOIN signals signal ON signal.id = plan.signal_id
JOIN instruments instrument ON instrument.id = signal.instrument_id
JOIN portfolios portfolio
  ON portfolio.id = :portfolio_id AND portfolio.portfolio_key = plan.portfolio
LEFT JOIN LATERAL (
  SELECT event.state, event.event_version, event.event_hash,
         event.reason_code, event.event_data
  FROM order_intent_events event
  WHERE event.order_intent_id = intent.id
  ORDER BY event.event_version DESC
  LIMIT 1
) intent_event ON true
LEFT JOIN LATERAL (
  SELECT count(*) AS event_count
  FROM order_intent_events event
  WHERE event.order_intent_id = intent.id
) intent_counts ON true
LEFT JOIN LATERAL (
  SELECT candidate.id, candidate.attempt_number, candidate.client_order_id,
         candidate.request_hash, candidate.request_snapshot
  FROM paper_order_attempts candidate
  WHERE candidate.order_intent_id = intent.id
  ORDER BY candidate.attempt_number DESC
  LIMIT 1
) attempt ON true
LEFT JOIN LATERAL (
  SELECT event.event_type, event.event_sequence, event.event_hash, event.event_data
  FROM paper_order_attempt_events event
  WHERE event.attempt_id = attempt.id
  ORDER BY event.event_sequence DESC
  LIMIT 1
) attempt_event ON true
LEFT JOIN LATERAL (
  SELECT count(*) AS event_count
  FROM paper_order_attempt_events event
  WHERE event.attempt_id = attempt.id
) attempt_counts ON true
LEFT JOIN LATERAL (
  SELECT candidate.broker_order_id, candidate.status, candidate.side,
         candidate.order_type, candidate.requested_quantity,
         candidate.cumulative_filled_quantity, candidate.limit_price,
         candidate.stop_price, candidate.broker_updated_at, candidate.observed_at,
         candidate.observation_quality, candidate.content_hash,
         candidate.raw_snapshot
  FROM paper_order_observations candidate
  WHERE candidate.order_intent_id = intent.id
    AND candidate.broker = 'ALPACA_PAPER'
    AND candidate.observed_at >= :observed_after
    AND candidate.observed_at <= :observed_through
  ORDER BY candidate.broker_updated_at DESC, candidate.observed_at DESC,
           candidate.id DESC
  LIMIT 1
) observation ON true
WHERE intent.client_order_id IS NOT NULL
  AND intent.purpose IN (
    'ENTRY', 'ENSURE_PROTECTIVE_STOP',
    'EXIT_SUBMIT_MARKET_SELL', 'EXIT_SUBMIT_STOP_SELL'
  )
  AND intent.created_at <= :observed_through
  AND (
    intent.created_at >= :observed_after
    OR observation.broker_order_id IS NOT NULL
  )
ORDER BY COALESCE(observation.observed_at, intent.created_at), intent.id
LIMIT :row_limit
"""

KNOWN_OPEN_ORDERS_SQL = KNOWN_TERMINAL_RECENT_ORDERS_SQL.replace(
    "  AND intent.created_at <= :observed_through\n",
    "  AND intent.created_at <= :observed_through\n"
    "  AND (\n"
    "    (intent.purpose = 'ENTRY' AND COALESCE(intent_event.state, intent.state) "
    "NOT IN ('FILLED', 'PROTECTED', 'CLOSED', 'REJECTED', 'EXPIRED', "
    "'CANCELED', 'QUARANTINED'))\n"
    "    OR (intent.purpose <> 'ENTRY' AND COALESCE(intent_event.state, intent.state) "
    "NOT IN ('CLOSED', 'REJECTED', 'EXPIRED', 'CANCELED', 'QUARANTINED'))\n"
    "  )\n",
)

KNOWN_TERMINAL_RECENT_ORDERS_SQL = KNOWN_TERMINAL_RECENT_ORDERS_SQL.replace(
    "  AND intent.created_at <= :observed_through\n",
    "  AND intent.created_at <= :observed_through\n"
    "  AND COALESCE(intent_event.state, intent.state) IN ("
    "'CLOSED', 'FILLED', 'PROTECTED', 'REJECTED', 'EXPIRED', 'CANCELED')\n",
)

PORTFOLIO_COMMITMENT_SQL = """
SELECT plan.id, plan.decision_hash, plan.quantity, plan.entry_trigger,
       plan.maximum_entry, plan.initial_stop, plan.valid_from, plan.expires_at,
       plan.published_at, plan.decision_snapshot, plan.state, plan.planned_risk,
       plan.maximum_notional, instrument.id AS instrument_id, instrument.symbol,
       signal.signal_session,
       latest.phase AS exit_phase, latest.exit_hash, latest.exit_snapshot,
       latest.event_version AS exit_event_version
FROM trade_plans plan
JOIN signals signal ON signal.id = plan.signal_id
JOIN instruments instrument ON instrument.id = signal.instrument_id
LEFT JOIN LATERAL (
  SELECT event.phase, event.exit_hash, event.exit_snapshot, event.event_version
  FROM paper_exit_events event
  WHERE event.trade_plan_id = plan.id
  ORDER BY event.event_version DESC
  LIMIT 1
) latest ON true
WHERE plan.portfolio = 'CHAMPION_PAPER'
  AND plan.state = 'ACTIVE'
ORDER BY plan.published_at, plan.id
LIMIT 4
"""

LIST_CLAIMABLE_ENTRY_PLANS_SQL = """
SELECT plan.id, plan.decision_hash, plan.quantity, plan.entry_trigger,
       plan.maximum_entry, plan.initial_stop, plan.valid_from, plan.expires_at,
       plan.published_at, plan.decision_snapshot, plan.planned_risk,
       plan.maximum_notional, instrument.symbol, signal.signal_session,
       checkpoint.id AS checkpoint_id,
       portfolio.id AS checkpoint_portfolio_id,
       checkpoint.broker AS checkpoint_broker,
       checkpoint.broker_observed_at AS checkpoint_broker_observed_at,
       checkpoint.known_terminal_recent_order_client_ids,
       checkpoint.known_terminal_recent_orders_complete,
       checkpoint.known_terminal_recent_orders_snapshot_hash,
       checkpoint.known_terminal_recent_orders_observed_after,
       checkpoint.known_terminal_recent_orders_observed_through,
       checkpoint.recent_order_semantic_snapshot,
       checkpoint.recent_order_semantic_snapshot_hash,
       checkpoint.known_open_order_semantic_snapshot,
       checkpoint.known_open_orders_complete,
       checkpoint.known_open_orders_snapshot_hash,
       checkpoint.portfolio_commitment_snapshot_hash,
       account.cash AS checkpoint_cash,
       account.equity AS checkpoint_equity,
       account.non_marginable_buying_power AS checkpoint_buying_power
FROM trade_plans plan
JOIN signals signal ON signal.id = plan.signal_id
JOIN instruments instrument ON instrument.id = signal.instrument_id
JOIN portfolios portfolio ON portfolio.portfolio_key = 'CHAMPION_PAPER'
JOIN LATERAL (
  SELECT candidate.id, candidate.account_observation_id, candidate.broker,
         candidate.position_snapshot_id, candidate.required_notional,
         candidate.status, candidate.broker_observed_at,
         candidate.account_status, candidate.currency,
         candidate.open_orders_complete, candidate.recent_orders_complete,
         candidate.known_terminal_recent_orders_complete,
         candidate.known_terminal_recent_orders_snapshot_hash,
         candidate.known_terminal_recent_orders_observed_after,
         candidate.known_terminal_recent_orders_observed_through,
         candidate.recent_order_semantic_snapshot,
         candidate.recent_order_semantic_snapshot_hash,
         candidate.known_open_order_semantic_snapshot,
         candidate.known_open_orders_complete,
         candidate.known_open_orders_snapshot_hash,
         candidate.portfolio_commitment_snapshot_hash
  FROM paper_broker_checkpoints candidate
  WHERE candidate.portfolio_id = portfolio.id
  ORDER BY candidate.broker_observed_at DESC, candidate.id DESC
  LIMIT 1
) checkpoint ON true
JOIN paper_account_observations account
  ON account.id = checkpoint.account_observation_id
 AND account.portfolio_id = checkpoint.portfolio_id
JOIN paper_position_snapshots snapshot
  ON snapshot.id = checkpoint.position_snapshot_id
 AND snapshot.portfolio_id = checkpoint.portfolio_id
WHERE plan.portfolio = 'CHAMPION_PAPER'
  AND portfolio.environment = 'PAPER'
  AND portfolio.broker = 'ALPACA_PAPER'
  AND portfolio.execution_mode = 'JOURNAL_FIRST'
  AND portfolio.policy_version = 'champion-paper-research-12-v1'
  AND plan.state = 'PUBLISHED_NO_SUBMISSION'
  AND plan.decision_hash IS NOT NULL
  AND plan.quantity >= 2
  AND plan.valid_from <= :now
  AND plan.expires_at > :now
  AND NOT EXISTS (
    SELECT 1 FROM order_intents intent
    WHERE intent.trade_plan_id = plan.id AND intent.purpose = 'ENTRY'
  )
  AND checkpoint.status = 'CLEAR'
  AND checkpoint.broker_observed_at >= :reconciliation_fresh_after
  AND checkpoint.broker_observed_at <= :now
  AND checkpoint.broker = 'ALPACA_PAPER'
  AND checkpoint.account_status = 'ACTIVE'
  AND checkpoint.currency = 'USD'
  AND checkpoint.open_orders_complete = true
  AND checkpoint.recent_orders_complete = true
  AND checkpoint.known_terminal_recent_orders_complete = true
  AND checkpoint.known_terminal_recent_orders_snapshot_hash IS NOT NULL
  AND checkpoint.known_terminal_recent_orders_observed_after
      < checkpoint.known_terminal_recent_orders_observed_through
  AND checkpoint.known_terminal_recent_orders_observed_through
      = checkpoint.broker_observed_at
  AND checkpoint.recent_order_semantic_snapshot_hash IS NOT NULL
  AND checkpoint.known_open_orders_complete = true
  AND checkpoint.known_open_orders_snapshot_hash IS NOT NULL
  AND checkpoint.portfolio_commitment_snapshot_hash IS NOT NULL
  AND checkpoint.required_notional >= plan.maximum_notional
  AND account.broker = 'ALPACA_PAPER'
  AND account.is_complete = true
  AND account.broker_observed_at = checkpoint.broker_observed_at
  AND account.equity > 0
  AND account.cash >= plan.maximum_notional
  AND account.non_marginable_buying_power >= plan.maximum_notional
  AND account.trading_blocked = false
  AND account.account_blocked = false
  AND account.trade_suspended_by_user = false
  AND snapshot.broker = 'ALPACA_PAPER'
  AND snapshot.is_complete = true
  AND snapshot.broker_observed_at = checkpoint.broker_observed_at
  AND NOT EXISTS (
    SELECT 1
    FROM circuit_breaker_events breaker
    WHERE (
        (breaker.scope_type = 'PORTFOLIO' AND breaker.scope_key = 'CHAMPION_PAPER')
        OR (breaker.scope_type = 'SYSTEM' AND breaker.scope_key = 'PAPER_EXECUTION')
      )
      AND breaker.event_version = (
        SELECT max(newer.event_version)
        FROM circuit_breaker_events newer
        WHERE newer.scope_type = breaker.scope_type
          AND newer.scope_key = breaker.scope_key
          AND newer.breaker_type = breaker.breaker_type
      )
      AND breaker.state IN ('OPEN', 'HALF_OPEN')
  )
ORDER BY plan.published_at, plan.id
LIMIT :limit
"""

LIST_PENDING_ENTRY_PLANS_SQL = """
SELECT plan.id, plan.decision_hash, plan.quantity, plan.entry_trigger,
       plan.maximum_entry, plan.initial_stop, plan.valid_from, plan.expires_at,
       plan.published_at, plan.decision_snapshot, instrument.symbol
FROM trade_plans plan
JOIN signals signal ON signal.id = plan.signal_id
JOIN instruments instrument ON instrument.id = signal.instrument_id
WHERE plan.portfolio = 'CHAMPION_PAPER'
  AND plan.state = 'PUBLISHED_NO_SUBMISSION'
  AND plan.decision_hash IS NOT NULL
  AND plan.quantity >= 2
  AND plan.valid_from <= :now
  AND plan.expires_at > :now
  AND NOT EXISTS (
    SELECT 1 FROM order_intents intent
    WHERE intent.trade_plan_id = plan.id AND intent.purpose = 'ENTRY'
  )
  AND NOT EXISTS (
    SELECT 1
    FROM circuit_breaker_events breaker
    WHERE (
        (breaker.scope_type = 'PORTFOLIO' AND breaker.scope_key = 'CHAMPION_PAPER')
        OR (breaker.scope_type = 'SYSTEM' AND breaker.scope_key = 'PAPER_EXECUTION')
      )
      AND breaker.event_version = (
        SELECT max(newer.event_version)
        FROM circuit_breaker_events newer
        WHERE newer.scope_type = breaker.scope_type
          AND newer.scope_key = breaker.scope_key
          AND newer.breaker_type = breaker.breaker_type
      )
      AND breaker.state IN ('OPEN', 'HALF_OPEN')
  )
ORDER BY plan.published_at, plan.id
LIMIT :limit
"""

CLAIM_NEXT_ENTRY_PLAN_SQL = LIST_CLAIMABLE_ENTRY_PLANS_SQL.replace(
    "LIMIT :limit\n", "LIMIT 1\nFOR UPDATE OF plan SKIP LOCKED\n"
)

CLAIM_TRIGGERED_ENTRY_PLAN_SQL = LIST_CLAIMABLE_ENTRY_PLANS_SQL.replace(
    "WHERE plan.portfolio = 'CHAMPION_PAPER'",
    "WHERE plan.decision_hash = :decision_hash "
    "AND checkpoint.id = :checkpoint_id "
    "AND checkpoint.known_terminal_recent_orders_snapshot_hash "
    "= :known_terminal_recent_orders_snapshot_hash "
    "AND checkpoint.recent_order_semantic_snapshot_hash "
    "= :recent_order_semantic_snapshot_hash "
    "AND checkpoint.known_open_orders_snapshot_hash "
    "= :known_open_orders_snapshot_hash "
    "AND checkpoint.portfolio_commitment_snapshot_hash "
    "= :portfolio_commitment_snapshot_hash "
    "AND plan.portfolio = 'CHAMPION_PAPER'",
).replace("LIMIT :limit\n", "LIMIT 1\nFOR UPDATE OF plan\n")

CLAIMED_ENTRY_REPLAY_SQL = """
SELECT plan.id, plan.decision_hash, plan.quantity, plan.entry_trigger,
       plan.maximum_entry, plan.initial_stop, plan.valid_from, plan.expires_at,
       plan.published_at, plan.decision_snapshot, instrument.symbol,
       intent.id AS order_intent_id, intent.idempotency_key, intent.client_order_id,
       intent.request_hash, intent.request_snapshot,
       execution.execution_hash, execution.execution_snapshot,
       CAST(intent.request_snapshot ->> 'checkpoint_id' AS uuid) AS checkpoint_id
FROM trade_plans plan
JOIN signals signal ON signal.id = plan.signal_id
JOIN instruments instrument ON instrument.id = signal.instrument_id
JOIN order_intents intent
  ON intent.trade_plan_id = plan.id AND intent.purpose = 'ENTRY'
LEFT JOIN LATERAL (
  SELECT event.execution_hash, event.execution_snapshot
  FROM paper_execution_events event
  WHERE event.order_intent_id = intent.id
  ORDER BY event.event_version ASC
  LIMIT 1
) execution ON true
WHERE plan.decision_hash = :decision_hash
  AND plan.portfolio = 'CHAMPION_PAPER'
FOR UPDATE OF plan, intent
"""

RECOVERABLE_ENTRY_INTENTS_SQL = """
SELECT intent.id AS order_intent_id, intent.trade_plan_id, intent.idempotency_key,
       intent.client_order_id, intent.created_at,
       COALESCE(latest_intent.state, intent.state) AS latest_state,
       COALESCE(latest_intent.event_version, 0) AS state_version,
       latest_attempt.id AS latest_attempt_id,
       latest_attempt.attempt_number AS latest_attempt_number,
       latest_attempt_event.event_type AS latest_attempt_event,
       EXISTS (
         SELECT 1
         FROM paper_order_attempts unknown_attempt
         JOIN paper_order_attempt_events unknown_event
           ON unknown_event.attempt_id = unknown_attempt.id
          AND unknown_event.event_type = 'UNKNOWN'
         WHERE unknown_attempt.order_intent_id = intent.id
           AND NOT EXISTS (
             SELECT 1
             FROM paper_order_attempt_events resolution
             WHERE resolution.attempt_id = unknown_attempt.id
               AND resolution.event_sequence > unknown_event.event_sequence
               AND resolution.event_type IN (
                 'ACKNOWLEDGED', 'REJECTED', 'LOOKUP_CONFIRMED_ORDER',
                 'LOOKUP_CONFIRMED_ABSENT'
               )
           )
       ) AS has_unresolved_unknown
FROM order_intents intent
JOIN trade_plans plan ON plan.id = intent.trade_plan_id
LEFT JOIN LATERAL (
  SELECT event.state, event.event_version
  FROM order_intent_events event
  WHERE event.order_intent_id = intent.id
  ORDER BY event.event_version DESC
  LIMIT 1
) latest_intent ON true
LEFT JOIN LATERAL (
  SELECT attempt.id, attempt.attempt_number
  FROM paper_order_attempts attempt
  WHERE attempt.order_intent_id = intent.id
  ORDER BY attempt.attempt_number DESC, attempt.id DESC
  LIMIT 1
) latest_attempt ON true
LEFT JOIN LATERAL (
  SELECT attempt_event.event_type
  FROM paper_order_attempt_events attempt_event
  WHERE attempt_event.attempt_id = latest_attempt.id
  ORDER BY attempt_event.event_sequence DESC
  LIMIT 1
) latest_attempt_event ON true
WHERE plan.portfolio = 'CHAMPION_PAPER'
  AND intent.purpose = 'ENTRY'
  AND (CAST(:intent_id AS uuid) IS NULL OR intent.id = CAST(:intent_id AS uuid))
  AND (
    :include_terminal
    OR COALESCE(latest_intent.state, intent.state) NOT IN (
      'CLOSED', 'REJECTED', 'EXPIRED', 'CANCELED'
    )
  )
ORDER BY intent.created_at, intent.id
LIMIT :limit
"""

RECOVERABLE_PAPER_WORK_SQL = """
SELECT intent.id AS order_intent_id, intent.trade_plan_id,
       COALESCE(intent_event.state, intent.state) AS latest_intent_state,
       plan.decision_hash, plan.quantity, plan.entry_trigger, plan.maximum_entry,
       plan.initial_stop, plan.valid_from, plan.expires_at, plan.published_at,
       plan.decision_snapshot, instrument.symbol,
       execution.execution_hash, execution.execution_snapshot,
       intent.request_snapshot ->> 'checkpoint_id' AS checkpoint_id
FROM order_intents intent
JOIN trade_plans plan ON plan.id = intent.trade_plan_id
JOIN signals signal ON signal.id = plan.signal_id
JOIN instruments instrument ON instrument.id = signal.instrument_id
LEFT JOIN LATERAL (
  SELECT event.state
  FROM order_intent_events event
  WHERE event.order_intent_id = intent.id
  ORDER BY event.event_version DESC
  LIMIT 1
) intent_event ON true
LEFT JOIN LATERAL (
  SELECT event.execution_hash, event.execution_snapshot
  FROM paper_execution_events event
  WHERE event.order_intent_id = intent.id
  ORDER BY event.event_version DESC
  LIMIT 1
) execution ON true
WHERE intent.purpose = 'ENTRY'
  AND plan.portfolio = 'CHAMPION_PAPER'
  AND plan.state = 'ACTIVE'
ORDER BY intent.created_at, intent.id
LIMIT :limit
"""

TERMINALIZE_UNSUBMITTED_CLAIM_SQL = """
SELECT intent.id AS order_intent_id, intent.trade_plan_id,
       COALESCE(latest.state, intent.state) AS latest_state,
       COALESCE(latest.event_version, 0) AS event_version,
       plan.state AS plan_state,
       EXISTS (
         SELECT 1
         FROM paper_order_attempts attempt
         JOIN paper_order_attempt_events event ON event.attempt_id = attempt.id
         WHERE attempt.order_intent_id = intent.id
       ) AS may_have_reached_broker,
       EXISTS (
         SELECT 1 FROM paper_order_observations observation
         WHERE observation.order_intent_id = intent.id
       ) AS has_broker_observation
FROM order_intents intent
JOIN trade_plans plan ON plan.id = intent.trade_plan_id
LEFT JOIN LATERAL (
  SELECT event.state, event.event_version
  FROM order_intent_events event
  WHERE event.order_intent_id = intent.id
  ORDER BY event.event_version DESC
  LIMIT 1
) latest ON true
WHERE intent.id = :intent_id
  AND intent.purpose = 'ENTRY'
  AND plan.portfolio = 'CHAMPION_PAPER'
FOR UPDATE OF intent, plan
"""

CLOSE_ACTIVE_PLAN_IF_FLAT_SQL = """
SELECT plan.id AS trade_plan_id, plan.state AS plan_state,
       entry.id AS order_intent_id,
       COALESCE(latest.state, entry.state) AS latest_state,
       COALESCE(latest.event_version, 0) AS event_version,
       checkpoint.broker_observed_at,
       COALESCE(item.quantity, 0) AS broker_quantity,
       EXISTS (
         SELECT 1
         FROM order_intent_events filled_event
         WHERE filled_event.order_intent_id = entry.id
           AND filled_event.state IN ('PARTIALLY_FILLED', 'FILLED', 'PROTECTED')
       ) OR EXISTS (
         SELECT 1
         FROM paper_order_observations observation
         WHERE observation.order_intent_id = entry.id
           AND observation.cumulative_filled_quantity > 0
       ) AS formerly_filled
FROM trade_plans plan
JOIN order_intents entry
  ON entry.trade_plan_id = plan.id AND entry.purpose = 'ENTRY'
JOIN paper_broker_checkpoints checkpoint
  ON checkpoint.id = :checkpoint_id
JOIN paper_position_snapshots snapshot
  ON snapshot.id = checkpoint.position_snapshot_id
 AND snapshot.portfolio_id = checkpoint.portfolio_id
JOIN signals signal ON signal.id = plan.signal_id
LEFT JOIN paper_position_snapshot_items item
  ON item.snapshot_id = snapshot.id AND item.instrument_id = signal.instrument_id
LEFT JOIN LATERAL (
  SELECT event.state, event.event_version
  FROM order_intent_events event
  WHERE event.order_intent_id = entry.id
  ORDER BY event.event_version DESC
  LIMIT 1
) latest ON true
WHERE plan.decision_hash = :decision_hash
  AND plan.portfolio = 'CHAMPION_PAPER'
  AND checkpoint.broker = 'ALPACA_PAPER'
  AND checkpoint.status = 'CLEAR'
  AND snapshot.is_complete = true
  AND snapshot.broker = 'ALPACA_PAPER'
  AND snapshot.broker_observed_at = checkpoint.broker_observed_at
FOR UPDATE OF plan, entry
"""

OUTSTANDING_DISPATCHES_SQL = """
SELECT dispatch.id AS dispatch_id, dispatch.order_intent_id, intent.purpose,
       dispatch.command_kind, dispatch.idempotency_key, dispatch.command_hash,
       dispatch.command_snapshot, dispatch.attempt_id, attempt.attempt_number,
       attempt.client_order_id AS attempt_client_order_id,
       outbox.state AS outbox_state,
       latest_event.event_type AS latest_attempt_event
FROM paper_dispatches dispatch
JOIN order_intents intent ON intent.id = dispatch.order_intent_id
JOIN paper_order_attempts attempt ON attempt.id = dispatch.attempt_id
JOIN outbox_actions outbox ON outbox.id = dispatch.outbox_action_id
LEFT JOIN LATERAL (
  SELECT event.event_type
  FROM paper_order_attempt_events event
  WHERE event.attempt_id = attempt.id
  ORDER BY event.event_sequence DESC
  LIMIT 1
) latest_event ON true
WHERE dispatch.trade_plan_id = :trade_plan_id
  AND (
    latest_event.event_type IS NULL
    OR latest_event.event_type IN ('SENT', 'UNKNOWN', 'ERROR')
  )
ORDER BY dispatch.created_at, dispatch.id
"""


class PersistenceConflict(RuntimeError):
    """Raised when an idempotency key is reused for different immutable content."""


class UnresolvedSubmission(RuntimeError):
    """Raised when an UNKNOWN attempt has not been reconciled with broker truth."""


@dataclass(frozen=True, slots=True)
class PersistResult:
    record_id: uuid.UUID
    created: bool
    conflict: bool = False


@dataclass(frozen=True, slots=True)
class KnownTerminalRecentOrders:
    """Sanitized identities proven by both journal and broker observations."""

    client_order_ids: tuple[str, ...]
    complete: bool
    snapshot_hash: str
    discrepancy_codes: tuple[str, ...]
    identities: tuple[PaperOrderSemanticIdentity, ...] = ()

    def __post_init__(self) -> None:
        _strict_bool(self.complete)
        if len(self.client_order_ids) != len(set(self.client_order_ids)):
            raise ValueError("Known recent Paper order identities must be unique.")
        if any(not value or len(value) > 48 for value in self.client_order_ids):
            raise ValueError("Known recent Paper order identity is invalid.")
        _decision_hash(self.snapshot_hash)
        if any(not value for value in self.discrepancy_codes):
            raise ValueError("Known recent Paper order discrepancy code is invalid.")
        if self.complete != (not self.discrepancy_codes):
            raise ValueError("Known recent Paper order completeness conflicts with discrepancies.")
        identity_ids = tuple(sorted(item.client_order_id for item in self.identities))
        if identity_ids != self.client_order_ids:
            raise ValueError("Known recent Paper order identities are incomplete.")
        if len({item.broker_order_id for item in self.identities}) != len(self.identities):
            raise ValueError("Known recent Paper broker order identities must be unique.")
        if any(
            classify_order_status(item.status)
            not in {
                AlpacaOrderStatusClass.FILLED,
                AlpacaOrderStatusClass.TERMINAL_UNFILLED,
                AlpacaOrderStatusClass.REPLACED,
            }
            for item in self.identities
        ):
            raise ValueError("Known recent Paper order identity is not terminal.")


@dataclass(frozen=True, slots=True)
class KnownOpenOrders:
    """Current open identities proven by immutable journal and broker facts."""

    client_order_ids: tuple[str, ...]
    complete: bool
    snapshot_hash: str
    discrepancy_codes: tuple[str, ...]
    identities: tuple[PaperOrderSemanticIdentity, ...] = ()

    def __post_init__(self) -> None:
        _strict_bool(self.complete)
        if len(self.client_order_ids) != len(set(self.client_order_ids)):
            raise ValueError("Known open Paper order identities must be unique.")
        if any(not value or len(value) > 48 for value in self.client_order_ids):
            raise ValueError("Known open Paper order identity is invalid.")
        _decision_hash(self.snapshot_hash)
        if any(not value for value in self.discrepancy_codes):
            raise ValueError("Known open Paper order discrepancy code is invalid.")
        if self.complete != (not self.discrepancy_codes):
            raise ValueError("Known open Paper order completeness conflicts with discrepancies.")
        identity_ids = tuple(sorted(item.client_order_id for item in self.identities))
        if identity_ids != self.client_order_ids:
            raise ValueError("Known open Paper order identities are incomplete.")
        if len({item.broker_order_id for item in self.identities}) != len(self.identities):
            raise ValueError("Known open Paper broker order identities must be unique.")
        terminal_classes = {
            AlpacaOrderStatusClass.FILLED,
            AlpacaOrderStatusClass.TERMINAL_UNFILLED,
            AlpacaOrderStatusClass.REPLACED,
        }
        if any(classify_order_status(item.status) in terminal_classes for item in self.identities):
            raise ValueError("Known open Paper order identity is terminal.")


@dataclass(frozen=True, slots=True)
class PortfolioCommitment:
    """Hash-bound expected holdings and reserved risk for active Paper plans."""

    portfolio_id: uuid.UUID
    positions: Mapping[uuid.UUID, Decimal]
    active_plan_count: int
    decision_hashes: tuple[str, ...]
    symbols: tuple[str, ...]
    signal_sessions: tuple[str, ...]
    planned_risk: Decimal
    maximum_notional: Decimal
    complete: bool
    snapshot_hash: str
    discrepancy_codes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.portfolio_id.int == 0:
            raise ValueError("Portfolio commitment requires a non-zero portfolio UUID.")
        if self.active_plan_count < 0 or self.active_plan_count != len(self.decision_hashes):
            raise ValueError("Portfolio commitment active-plan count is invalid.")
        if not (len(self.decision_hashes) == len(self.symbols) == len(self.signal_sessions)):
            raise ValueError("Portfolio commitment identities are incomplete.")
        if len(self.decision_hashes) != len(set(self.decision_hashes)):
            raise ValueError("Portfolio commitment plan identities must be unique.")
        if len(self.symbols) != len(set(self.symbols)):
            raise ValueError("Portfolio commitment symbols must be unique.")
        for value in self.decision_hashes:
            _decision_hash(value)
        if any(not value for value in (*self.symbols, *self.signal_sessions)):
            raise ValueError("Portfolio commitment identity is empty.")
        if (
            not self.planned_risk.is_finite()
            or self.planned_risk < 0
            or not self.maximum_notional.is_finite()
            or self.maximum_notional < 0
        ):
            raise ValueError("Portfolio commitment totals must be finite and non-negative.")
        for instrument_id, quantity in self.positions.items():
            if (
                not isinstance(instrument_id, uuid.UUID)
                or instrument_id.int == 0
                or not quantity.is_finite()
                or quantity <= 0
            ):
                raise ValueError("Portfolio commitment position is invalid.")
        _strict_bool(self.complete)
        if self.complete != (not self.discrepancy_codes):
            raise ValueError("Portfolio commitment completeness conflicts with discrepancies.")
        _decision_hash(self.snapshot_hash)


@dataclass(frozen=True, slots=True)
class ClaimableEntryPlan:
    trade_plan_id: uuid.UUID
    decision_hash: str
    quantity: int
    entry_trigger: Decimal
    maximum_entry: Decimal
    initial_stop: Decimal
    valid_from: datetime
    expires_at: datetime
    published_at: datetime
    paper_trade_plan: PaperTradePlan
    checkpoint_id: uuid.UUID

    def __post_init__(self) -> None:
        _decision_hash(self.decision_hash)
        if self.quantity < 2:
            raise ValueError("A claimable Champion plan requires at least two shares.")
        if self.initial_stop <= 0 or self.initial_stop >= self.entry_trigger:
            raise ValueError("A claimable Champion plan has an invalid stop boundary.")
        if self.maximum_entry < self.entry_trigger:
            raise ValueError("A claimable Champion plan has an invalid entry boundary.")
        _aware(self.valid_from, "valid_from")
        _aware(self.expires_at, "expires_at")
        _aware(self.published_at, "published_at")
        if self.valid_from >= self.expires_at:
            raise ValueError("A claimable Champion plan has an empty activation window.")
        if self.paper_trade_plan.decision_hash != self.decision_hash:
            raise ValueError("Hydrated Paper Trade Plan identity does not match its row.")


@dataclass(frozen=True, slots=True)
class PendingEntryPlan:
    """A read-only pre-checkpoint Champion candidate with verified plan content."""

    trade_plan_id: uuid.UUID
    decision_hash: str
    published_at: datetime
    paper_trade_plan: PaperTradePlan

    def __post_init__(self) -> None:
        _decision_hash(self.decision_hash)
        _aware(self.published_at, "published_at")
        if self.paper_trade_plan.decision_hash != self.decision_hash:
            raise ValueError("Hydrated Paper Trade Plan identity does not match its row.")

    @property
    def plan(self) -> PaperTradePlan:
        return self.paper_trade_plan


@dataclass(frozen=True, slots=True)
class ClaimedEntryIntent:
    plan: ClaimableEntryPlan
    order_intent_id: uuid.UUID
    idempotency_key: str
    client_order_id: str
    created: bool

    @property
    def paper_trade_plan(self) -> PaperTradePlan:
        """Return the complete, hash-verified domain plan for worker execution."""
        return self.plan.paper_trade_plan


@dataclass(frozen=True, slots=True)
class AccountSnapshotDraft:
    """Sanitized Paper account truth; provider payloads and identifiers are excluded."""

    portfolio_id: uuid.UUID
    broker: str
    is_complete: bool
    cash: Decimal
    equity: Decimal
    non_marginable_buying_power: Decimal
    trading_blocked: bool
    account_blocked: bool
    trade_suspended_by_user: bool
    broker_observed_at: datetime
    ingested_at: datetime

    def __post_init__(self) -> None:
        _nonempty(self.broker, "broker")
        for value, field in (
            (self.cash, "cash"),
            (self.equity, "equity"),
            (self.non_marginable_buying_power, "non_marginable_buying_power"),
        ):
            if not value.is_finite() or value < 0:
                raise ValueError(f"{field} must be finite and non-negative.")
        _aware(self.broker_observed_at, "broker_observed_at")
        _aware(self.ingested_at, "ingested_at")


@dataclass(frozen=True, slots=True)
class PreEntryBrokerCheckpointDraft:
    """One sanitized, correlated account and complete-position broker read."""

    portfolio_id: uuid.UUID
    broker: str
    account_status: str
    currency: str
    cash: Decimal
    equity: Decimal
    non_marginable_buying_power: Decimal
    trading_blocked: bool
    account_blocked: bool
    trade_suspended_by_user: bool
    account_is_complete: bool
    positions_are_complete: bool
    open_orders_are_complete: bool
    recent_orders_are_complete: bool
    positions: tuple[PositionLine, ...]
    expected_positions: Mapping[uuid.UUID, Decimal]
    open_order_client_ids: tuple[str, ...]
    recent_order_client_ids: tuple[str, ...]
    required_notional: Decimal
    broker_observed_at: datetime
    recorded_at: datetime
    idempotency_key: str
    known_terminal_recent_order_client_ids: tuple[str, ...] = ()
    known_terminal_recent_orders_are_complete: bool = False
    known_terminal_recent_orders_snapshot_hash: str | None = None
    known_terminal_recent_orders_observed_after: datetime | None = None
    known_terminal_recent_orders_observed_through: datetime | None = None
    recent_order_semantic_identities: tuple[PaperOrderSemanticIdentity, ...] = ()
    recent_order_semantic_snapshot_hash: str | None = None
    known_open_order_semantic_identities: tuple[PaperOrderSemanticIdentity, ...] = ()
    known_open_orders_are_complete: bool = False
    known_open_orders_snapshot_hash: str | None = None
    portfolio_commitment_snapshot_hash: str | None = None

    def __post_init__(self) -> None:
        _nonempty(self.broker, "broker")
        _nonempty(self.account_status, "account_status")
        _nonempty(self.currency, "currency")
        _nonempty(self.idempotency_key, "idempotency_key")
        for flag in (
            self.trading_blocked,
            self.account_blocked,
            self.trade_suspended_by_user,
            self.account_is_complete,
            self.positions_are_complete,
            self.open_orders_are_complete,
            self.recent_orders_are_complete,
            self.known_terminal_recent_orders_are_complete,
            self.known_open_orders_are_complete,
        ):
            _strict_bool(flag)
        _aware(self.broker_observed_at, "broker_observed_at")
        _aware(self.recorded_at, "recorded_at")
        if self.recorded_at < self.broker_observed_at:
            raise ValueError("recorded_at cannot precede broker_observed_at.")
        for value, field in (
            (self.cash, "cash"),
            (self.equity, "equity"),
            (self.non_marginable_buying_power, "non_marginable_buying_power"),
            (self.required_notional, "required_notional"),
        ):
            if not value.is_finite() or value < 0:
                raise ValueError(f"{field} must be finite and non-negative.")
        ids = [line.instrument_id for line in self.positions]
        if len(ids) != len(set(ids)):
            raise ValueError("A checkpoint cannot contain duplicate instruments.")
        if len(self.open_order_client_ids) != len(set(self.open_order_client_ids)):
            raise ValueError("A checkpoint cannot contain duplicate open orders.")
        if len(self.recent_order_client_ids) != len(set(self.recent_order_client_ids)):
            raise ValueError("A checkpoint cannot contain duplicate recent orders.")
        if len(self.known_terminal_recent_order_client_ids) != len(
            set(self.known_terminal_recent_order_client_ids)
        ):
            raise ValueError("A checkpoint cannot contain duplicate known recent orders.")
        for client_order_id in self.open_order_client_ids:
            _nonempty(client_order_id, "open_order_client_id")
        for client_order_id in self.recent_order_client_ids:
            _nonempty(client_order_id, "recent_order_client_id")
        for client_order_id in self.known_terminal_recent_order_client_ids:
            _nonempty(client_order_id, "known_terminal_recent_order_client_id")
        known_window = (
            self.known_terminal_recent_orders_observed_after,
            self.known_terminal_recent_orders_observed_through,
        )
        if any(value is None for value in known_window):
            if any(value is not None for value in known_window):
                raise ValueError("Known recent-order evidence window must be complete.")
        else:
            assert known_window[0] is not None and known_window[1] is not None
            _aware(known_window[0], "known_terminal_recent_orders_observed_after")
            _aware(known_window[1], "known_terminal_recent_orders_observed_through")
            if known_window[0] >= known_window[1]:
                raise ValueError("Known recent-order evidence window must be non-empty.")
        if self.known_terminal_recent_orders_snapshot_hash is not None:
            _decision_hash(self.known_terminal_recent_orders_snapshot_hash)
        semantic_client_ids = tuple(
            sorted(identity.client_order_id for identity in self.recent_order_semantic_identities)
        )
        if semantic_client_ids != tuple(sorted(self.recent_order_client_ids)):
            raise ValueError("Recent-order semantic identities are incomplete.")
        if len({item.broker_order_id for item in self.recent_order_semantic_identities}) != len(
            self.recent_order_semantic_identities
        ):
            raise ValueError("Recent-order semantic broker identities must be unique.")
        if self.recent_order_semantic_snapshot_hash is not None:
            _decision_hash(self.recent_order_semantic_snapshot_hash)
        known_open_client_ids = tuple(
            sorted(
                identity.client_order_id for identity in self.known_open_order_semantic_identities
            )
        )
        if known_open_client_ids != tuple(sorted(self.open_order_client_ids)):
            raise ValueError("Known open-order semantic identities are incomplete.")
        if len(
            {identity.broker_order_id for identity in self.known_open_order_semantic_identities}
        ) != len(self.known_open_order_semantic_identities):
            raise ValueError("Known open-order broker identities must be unique.")
        if self.known_open_orders_snapshot_hash is not None:
            _decision_hash(self.known_open_orders_snapshot_hash)
        if self.portfolio_commitment_snapshot_hash is not None:
            _decision_hash(self.portfolio_commitment_snapshot_hash)
        for instrument_id, quantity in self.expected_positions.items():
            if not isinstance(instrument_id, uuid.UUID):
                raise ValueError("Expected-position keys must be instrument UUIDs.")
            if not quantity.is_finite() or quantity < 0:
                raise ValueError("Expected position quantities must be finite and non-negative.")


@dataclass(frozen=True, slots=True)
class BrokerCheckpointResult:
    checkpoint_id: uuid.UUID
    status: str
    discrepancy_codes: tuple[str, ...]
    created: bool
    known_terminal_recent_orders_snapshot_hash: str | None = None
    recent_order_semantic_snapshot_hash: str | None = None
    known_open_orders_snapshot_hash: str | None = None
    portfolio_commitment_snapshot_hash: str | None = None


@dataclass(frozen=True, slots=True)
class OutstandingDispatch:
    dispatch_id: uuid.UUID
    order_intent_id: uuid.UUID
    purpose: str
    command: ExecutionCommand
    attempt_id: uuid.UUID
    attempt_number: int
    latest_attempt_event: str | None
    outbox_state: str
    should_dispatch: bool
    requires_lookup: bool


@dataclass(frozen=True, slots=True)
class RecoverablePaperWork:
    order_intent_id: uuid.UUID
    trade_plan_id: uuid.UUID
    plan: PaperTradePlan
    execution: PaperExecution
    latest_intent_state: str
    outstanding_dispatches: tuple[OutstandingDispatch, ...]


@dataclass(frozen=True, slots=True)
class IntentRecoveryState:
    order_intent_id: uuid.UUID
    trade_plan_id: uuid.UUID
    idempotency_key: str
    client_order_id: str | None
    created_at: datetime
    latest_state: str
    state_version: int
    latest_attempt_id: uuid.UUID | None
    latest_attempt_number: int | None
    latest_attempt_event: str | None
    has_unresolved_unknown: bool

    def __post_init__(self) -> None:
        if self.latest_state not in INTENT_TRANSITIONS:
            raise ValueError("Recovered order-intent state is unknown.")
        if self.state_version < 0:
            raise ValueError("Recovered order-intent event version cannot be negative.")
        if self.latest_attempt_number is not None and self.latest_attempt_number <= 0:
            raise ValueError("Recovered attempt number must be positive.")


@dataclass(frozen=True, slots=True)
class OrderIntentDraft:
    trade_plan_id: uuid.UUID
    purpose: str
    idempotency_key: str
    request_snapshot: Mapping[str, object]
    created_at: datetime
    client_order_id: str | None = None

    def __post_init__(self) -> None:
        _nonempty(self.purpose, "purpose")
        _nonempty(self.idempotency_key, "idempotency_key")
        _aware(self.created_at, "created_at")
        if self.client_order_id is not None:
            _nonempty(self.client_order_id, "client_order_id")
            if len(self.client_order_id) > 48:
                raise ValueError("client_order_id must be at most 48 characters.")
        canonical_hash(self.request_snapshot)


@dataclass(frozen=True, slots=True)
class IntentStateEvent:
    order_intent_id: uuid.UUID
    state: str
    reason_code: str
    idempotency_key: str
    event_data: Mapping[str, object]
    occurred_at: datetime

    def __post_init__(self) -> None:
        if self.state not in INTENT_TRANSITIONS:
            raise ValueError(f"Unsupported order-intent state: {self.state}")
        _nonempty(self.reason_code, "reason_code")
        _nonempty(self.idempotency_key, "idempotency_key")
        _aware(self.occurred_at, "occurred_at")
        canonical_hash(self.event_data)


@dataclass(frozen=True, slots=True)
class OrderAttemptDraft:
    order_intent_id: uuid.UUID
    attempt_number: int
    client_order_id: str
    idempotency_key: str
    request_snapshot: Mapping[str, object]
    prepared_at: datetime

    def __post_init__(self) -> None:
        if self.attempt_number <= 0:
            raise ValueError("attempt_number must be positive.")
        _nonempty(self.client_order_id, "client_order_id")
        if len(self.client_order_id) > 48:
            raise ValueError("client_order_id must be at most 48 characters.")
        _nonempty(self.idempotency_key, "idempotency_key")
        _aware(self.prepared_at, "prepared_at")
        canonical_hash(self.request_snapshot)


@dataclass(frozen=True, slots=True)
class AttemptEvent:
    attempt_id: uuid.UUID
    event_type: str
    idempotency_key: str
    event_data: Mapping[str, object]
    observed_at: datetime

    def __post_init__(self) -> None:
        if self.event_type not in ATTEMPT_EVENT_TYPES:
            raise ValueError(f"Unsupported attempt event type: {self.event_type}")
        _nonempty(self.idempotency_key, "idempotency_key")
        _aware(self.observed_at, "observed_at")
        canonical_hash(self.event_data)


@dataclass(frozen=True, slots=True)
class OrderObservation:
    order_intent_id: uuid.UUID
    broker: str
    broker_order_id: str
    status: str
    side: str
    order_type: str
    requested_quantity: Decimal
    cumulative_filled_quantity: Decimal
    limit_price: Decimal | None
    stop_price: Decimal | None
    broker_updated_at: datetime
    observed_at: datetime
    raw_snapshot: Mapping[str, object]

    def __post_init__(self) -> None:
        for value, field in (
            (self.broker, "broker"),
            (self.broker_order_id, "broker_order_id"),
            (self.status, "status"),
            (self.order_type, "order_type"),
        ):
            _nonempty(value, field)
        if self.side not in {"BUY", "SELL"}:
            raise ValueError("side must be BUY or SELL.")
        if self.requested_quantity <= 0:
            raise ValueError("requested_quantity must be positive.")
        if not Decimal("0") <= self.cumulative_filled_quantity <= self.requested_quantity:
            raise ValueError("cumulative_filled_quantity must be within the requested quantity.")
        if self.limit_price is not None and self.limit_price <= 0:
            raise ValueError("limit_price must be positive when present.")
        if self.stop_price is not None and self.stop_price <= 0:
            raise ValueError("stop_price must be positive when present.")
        _aware(self.broker_updated_at, "broker_updated_at")
        _aware(self.observed_at, "observed_at")
        canonical_hash(self.raw_snapshot)


@dataclass(frozen=True, slots=True)
class FillObservation:
    order_intent_id: uuid.UUID
    broker: str
    broker_order_id: str
    broker_fill_id: str
    quantity: Decimal
    price: Decimal
    executed_at: datetime
    observed_at: datetime
    raw_snapshot: Mapping[str, object]

    def __post_init__(self) -> None:
        for value, field in (
            (self.broker, "broker"),
            (self.broker_order_id, "broker_order_id"),
            (self.broker_fill_id, "broker_fill_id"),
        ):
            _nonempty(value, field)
        if self.quantity <= 0 or self.price <= 0:
            raise ValueError("Fill quantity and price must be positive.")
        _aware(self.executed_at, "executed_at")
        _aware(self.observed_at, "observed_at")
        canonical_hash(self.raw_snapshot)


@dataclass(frozen=True, slots=True)
class PositionLine:
    instrument_id: uuid.UUID
    quantity: Decimal
    average_entry: Decimal
    available_quantity: Decimal

    def __post_init__(self) -> None:
        if self.quantity < 0 or self.average_entry < 0:
            raise ValueError("Position quantity and average entry must be non-negative.")
        if not Decimal("0") <= self.available_quantity <= self.quantity:
            raise ValueError("available_quantity must be within the observed quantity.")


@dataclass(frozen=True, slots=True)
class PositionSnapshotDraft:
    portfolio_id: uuid.UUID
    broker: str
    is_complete: bool
    broker_observed_at: datetime
    ingested_at: datetime
    positions: tuple[PositionLine, ...]
    raw_snapshot: Mapping[str, object]

    def __post_init__(self) -> None:
        _nonempty(self.broker, "broker")
        _aware(self.broker_observed_at, "broker_observed_at")
        _aware(self.ingested_at, "ingested_at")
        ids = [position.instrument_id for position in self.positions]
        if len(ids) != len(set(ids)):
            raise ValueError("A position snapshot cannot contain duplicate instruments.")
        canonical_hash(self.raw_snapshot)


@dataclass(frozen=True, slots=True)
class PositionReconciliation:
    portfolio_id: uuid.UUID
    observed_snapshot_id: uuid.UUID
    status: str
    expected_positions: Mapping[str, object]
    discrepancies: tuple[Mapping[str, object], ...]
    actions: tuple[Mapping[str, object], ...]
    idempotency_key: str
    reconciled_at: datetime

    def __post_init__(self) -> None:
        if self.status not in RECONCILIATION_STATUSES:
            raise ValueError(f"Unsupported reconciliation status: {self.status}")
        _nonempty(self.idempotency_key, "idempotency_key")
        _aware(self.reconciled_at, "reconciled_at")
        canonical_hash(self.expected_positions)
        canonical_hash(self.discrepancies)
        canonical_hash(self.actions)
        if self.status == "CLEAR" and self.discrepancies:
            raise ValueError("A CLEAR reconciliation cannot contain discrepancies.")
        if self.status == "MISMATCH" and not self.discrepancies:
            raise ValueError("A MISMATCH reconciliation requires a discrepancy.")


@dataclass(frozen=True, slots=True)
class CircuitBreakerEvent:
    scope_type: str
    scope_key: str
    breaker_type: str
    state: str
    reason_code: str
    evidence: Mapping[str, object]
    idempotency_key: str
    occurred_at: datetime

    def __post_init__(self) -> None:
        for value, field in (
            (self.scope_type, "scope_type"),
            (self.scope_key, "scope_key"),
            (self.breaker_type, "breaker_type"),
            (self.reason_code, "reason_code"),
            (self.idempotency_key, "idempotency_key"),
        ):
            _nonempty(value, field)
        if self.state not in CIRCUIT_STATES:
            raise ValueError(f"Unsupported circuit-breaker state: {self.state}")
        _aware(self.occurred_at, "occurred_at")
        canonical_hash(self.evidence)


@dataclass(frozen=True, slots=True)
class CircuitBreakerState:
    state: str
    reason_code: str
    event_version: int
    occurred_at: datetime


class PostgresPaperExecutionRepository:
    """Persist Paper execution facts without performing any external side effect."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def ensure_champion_portfolio(self, *, created_at: datetime) -> uuid.UUID:
        """Idempotently create the metadata-only Paper portfolio.

        This does not invent cash, equity, positions, or reconciliation truth.
        Those values must be recorded from complete broker reads.
        """
        _aware(created_at, "created_at")
        portfolio_id = stable_id("portfolio:CHAMPION_PAPER")
        with self._factory.begin() as session:
            session.execute(
                text(
                    """
                    INSERT INTO portfolios
                      (id, portfolio_key, environment, broker, execution_mode,
                       policy_version, created_at)
                    VALUES (:id, 'CHAMPION_PAPER', 'PAPER', 'ALPACA_PAPER',
                            'JOURNAL_FIRST', :policy_version, :created_at)
                    ON CONFLICT (portfolio_key) DO NOTHING
                    """
                ),
                {
                    "id": portfolio_id,
                    "policy_version": CHAMPION_PORTFOLIO_POLICY_VERSION,
                    "created_at": created_at.astimezone(UTC),
                },
            )
            stored = (
                session.execute(
                    text(
                        "SELECT id, environment, broker, execution_mode, policy_version "
                        "FROM portfolios WHERE portfolio_key = 'CHAMPION_PAPER'"
                    )
                )
                .mappings()
                .one()
            )
            if (
                stored["environment"] != "PAPER"
                or stored["broker"] != "ALPACA_PAPER"
                or stored["execution_mode"] != "JOURNAL_FIRST"
                or stored["policy_version"] != CHAMPION_PORTFOLIO_POLICY_VERSION
            ):
                raise PersistenceConflict(
                    "CHAMPION_PAPER portfolio metadata conflicts with Paper policy."
                )
            return cast(uuid.UUID, stored["id"])

    def record_account_snapshot(self, draft: AccountSnapshotDraft) -> PersistResult:
        """Append sanitized, complete/incomplete broker account truth."""
        content = {
            "portfolio_id": draft.portfolio_id,
            "broker": draft.broker,
            "is_complete": draft.is_complete,
            "cash": draft.cash,
            "equity": draft.equity,
            "non_marginable_buying_power": draft.non_marginable_buying_power,
            "trading_blocked": draft.trading_blocked,
            "account_blocked": draft.account_blocked,
            "trade_suspended_by_user": draft.trade_suspended_by_user,
            "broker_observed_at": draft.broker_observed_at,
        }
        content_hash = canonical_hash(content)
        record_id = stable_id(
            f"account-snapshot:{draft.portfolio_id}:{draft.broker}:{content_hash}"
        )
        with self._factory.begin() as session:
            inserted = session.execute(
                text(
                    """
                    INSERT INTO paper_account_observations
                      (id, portfolio_id, broker, is_complete, cash, equity,
                       non_marginable_buying_power, trading_blocked, account_blocked,
                       trade_suspended_by_user, broker_observed_at, ingested_at,
                       content_hash)
                    VALUES (:id, :portfolio_id, :broker, :is_complete, :cash, :equity,
                            :buying_power, :trading_blocked, :account_blocked,
                            :trade_suspended, :broker_observed_at, :ingested_at,
                            :content_hash)
                    ON CONFLICT (portfolio_id, broker, content_hash) DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "id": record_id,
                    "portfolio_id": draft.portfolio_id,
                    "broker": draft.broker,
                    "is_complete": draft.is_complete,
                    "cash": draft.cash,
                    "equity": draft.equity,
                    "buying_power": draft.non_marginable_buying_power,
                    "trading_blocked": draft.trading_blocked,
                    "account_blocked": draft.account_blocked,
                    "trade_suspended": draft.trade_suspended_by_user,
                    "broker_observed_at": draft.broker_observed_at.astimezone(UTC),
                    "ingested_at": draft.ingested_at.astimezone(UTC),
                    "content_hash": content_hash,
                },
            ).scalar_one_or_none()
            if inserted is None:
                existing = session.execute(
                    text(
                        "SELECT id FROM paper_account_observations "
                        "WHERE portfolio_id = :portfolio_id AND broker = :broker "
                        "AND content_hash = :content_hash"
                    ),
                    {
                        "portfolio_id": draft.portfolio_id,
                        "broker": draft.broker,
                        "content_hash": content_hash,
                    },
                ).scalar_one()
                return PersistResult(existing, False)
            _append_audit(
                session,
                entity_type="portfolio",
                entity_id=draft.portfolio_id,
                action="PAPER_ACCOUNT_SNAPSHOT_RECORDED",
                idempotency_key=f"paper-account-snapshot:{content_hash}",
                data={
                    "broker": draft.broker,
                    "is_complete": draft.is_complete,
                    "content_hash": content_hash,
                },
                occurred_at=draft.ingested_at.astimezone(UTC),
            )
            return PersistResult(record_id, True)

    def record_pre_entry_checkpoint(
        self,
        draft: PreEntryBrokerCheckpointDraft,
        *,
        freshness_seconds: int = 60,
    ) -> BrokerCheckpointResult:
        """Atomically persist and evaluate one pre-entry broker checkpoint."""
        _reconciliation_age(freshness_seconds)
        if draft.broker != "ALPACA_PAPER":
            raise PersistenceConflict("Pre-entry checkpoint must come from ALPACA_PAPER.")
        known_snapshot: KnownTerminalRecentOrders | None = None
        known_after = draft.known_terminal_recent_orders_observed_after
        known_through = draft.known_terminal_recent_orders_observed_through
        if known_after is not None and known_through is not None:
            known_snapshot = self.list_known_terminal_recent_orders(
                portfolio_id=draft.portfolio_id,
                observed_after=known_after,
                observed_through=known_through,
            )
        known_open = self.list_known_open_orders(
            portfolio_id=draft.portfolio_id,
            observed_through=draft.broker_observed_at,
        )
        commitment = self.portfolio_commitment(portfolio_id=draft.portfolio_id)
        open_semantic_identities = tuple(
            sorted(
                draft.known_open_order_semantic_identities,
                key=lambda identity: identity.client_order_id,
            )
        )
        open_semantic_snapshot = tuple(
            identity.as_snapshot() for identity in open_semantic_identities
        )
        semantic_identities = tuple(
            sorted(
                draft.recent_order_semantic_identities,
                key=lambda identity: identity.client_order_id,
            )
        )
        semantic_snapshot = tuple(identity.as_snapshot() for identity in semantic_identities)
        semantic_snapshot_hash = canonical_hash(
            {
                "broker": "ALPACA_PAPER",
                "broker_observed_at": draft.broker_observed_at,
                "orders": semantic_snapshot,
            }
        )
        actual = {
            str(line.instrument_id): line.quantity
            for line in sorted(draft.positions, key=lambda item: str(item.instrument_id))
        }
        expected = {
            str(instrument_id): quantity
            for instrument_id, quantity in sorted(
                draft.expected_positions.items(), key=lambda item: str(item[0])
            )
        }
        codes: list[str] = []
        if not draft.account_is_complete:
            codes.append("ACCOUNT_SNAPSHOT_INCOMPLETE")
        if not draft.positions_are_complete:
            codes.append("POSITION_SNAPSHOT_INCOMPLETE")
        if not draft.open_orders_are_complete:
            codes.append("OPEN_ORDERS_SNAPSHOT_INCOMPLETE")
        if not draft.recent_orders_are_complete:
            codes.append("RECENT_ORDERS_SNAPSHOT_INCOMPLETE")
        if not draft.known_open_orders_are_complete or not known_open.complete:
            codes.append("KNOWN_OPEN_ORDERS_INCOMPLETE")
        if (
            draft.known_open_orders_snapshot_hash != known_open.snapshot_hash
            or open_semantic_identities != known_open.identities
        ):
            codes.append("KNOWN_OPEN_ORDER_SNAPSHOT_MISMATCH")
        if (
            not commitment.complete
            or draft.portfolio_commitment_snapshot_hash != commitment.snapshot_hash
            or draft.expected_positions != commitment.positions
        ):
            codes.append("PORTFOLIO_COMMITMENT_SNAPSHOT_MISMATCH")
        if (
            not draft.known_terminal_recent_orders_are_complete
            or known_snapshot is None
            or not known_snapshot.complete
        ):
            codes.append("KNOWN_TERMINAL_RECENT_ORDERS_INCOMPLETE")
        if known_through != draft.broker_observed_at:
            codes.append("KNOWN_RECENT_ORDER_WINDOW_MISMATCH")
        if known_snapshot is not None and (
            draft.known_terminal_recent_orders_snapshot_hash != known_snapshot.snapshot_hash
            or tuple(sorted(draft.known_terminal_recent_order_client_ids))
            != known_snapshot.client_order_ids
        ):
            codes.append("KNOWN_RECENT_ORDER_SNAPSHOT_MISMATCH")
        if draft.recent_order_semantic_snapshot_hash != semantic_snapshot_hash:
            codes.append("RECENT_ORDER_SEMANTIC_SNAPSHOT_HASH_MISMATCH")
        if (
            known_snapshot is not None
            and known_snapshot.complete
            and (semantic_identities != known_snapshot.identities)
        ):
            codes.append("BROKER_JOURNAL_RECENT_ORDER_SEMANTIC_MISMATCH")
        if draft.account_status != "ACTIVE":
            codes.append("ACCOUNT_NOT_ACTIVE")
        if draft.currency != "USD":
            codes.append("ACCOUNT_CURRENCY_NOT_USD")
        if draft.trading_blocked or draft.account_blocked or draft.trade_suspended_by_user:
            codes.append("ACCOUNT_TRADING_BLOCKED")
        if draft.equity <= 0:
            codes.append("ACCOUNT_EQUITY_NOT_POSITIVE")
        if draft.cash < draft.required_notional:
            codes.append("INSUFFICIENT_CASH")
        if draft.non_marginable_buying_power < draft.required_notional:
            codes.append("INSUFFICIENT_NON_MARGINABLE_BUYING_POWER")
        if actual != expected:
            codes.append("POSITION_CONTENT_MISMATCH")
        if tuple(sorted(draft.open_order_client_ids)) != known_open.client_order_ids:
            codes.append("OPEN_ORDER_CONTENT_MISMATCH")
        verified_known_ids = (
            frozenset(known_snapshot.client_order_ids)
            if known_snapshot is not None and known_snapshot.complete
            else frozenset()
        )
        if any(
            client_order_id not in verified_known_ids
            for client_order_id in draft.recent_order_client_ids
        ):
            codes.append("UNKNOWN_RECENT_ORDERS_PRESENT")
        age = (draft.recorded_at - draft.broker_observed_at).total_seconds()
        if age > freshness_seconds:
            codes.append("BROKER_CHECKPOINT_STALE")
        status = "CLEAR" if not codes else "MISMATCH"
        content = {
            "portfolio_id": draft.portfolio_id,
            "broker": draft.broker,
            "account_status": draft.account_status,
            "currency": draft.currency,
            "cash": draft.cash,
            "equity": draft.equity,
            "non_marginable_buying_power": draft.non_marginable_buying_power,
            "trading_blocked": draft.trading_blocked,
            "account_blocked": draft.account_blocked,
            "trade_suspended_by_user": draft.trade_suspended_by_user,
            "account_is_complete": draft.account_is_complete,
            "positions_are_complete": draft.positions_are_complete,
            "open_orders_are_complete": draft.open_orders_are_complete,
            "recent_orders_are_complete": draft.recent_orders_are_complete,
            "required_notional": draft.required_notional,
            "actual_positions": actual,
            "expected_positions": expected,
            "open_order_client_ids": draft.open_order_client_ids,
            "known_open_order_semantic_snapshot": open_semantic_snapshot,
            "known_open_orders_are_complete": draft.known_open_orders_are_complete,
            "known_open_orders_snapshot_hash": draft.known_open_orders_snapshot_hash,
            "portfolio_commitment_snapshot_hash": (draft.portfolio_commitment_snapshot_hash),
            "recent_order_client_ids": draft.recent_order_client_ids,
            "recent_order_semantic_snapshot": semantic_snapshot,
            "recent_order_semantic_snapshot_hash": semantic_snapshot_hash,
            "known_terminal_recent_order_client_ids": (
                draft.known_terminal_recent_order_client_ids
            ),
            "known_terminal_recent_orders_are_complete": (
                draft.known_terminal_recent_orders_are_complete
            ),
            "known_terminal_recent_orders_snapshot_hash": (
                draft.known_terminal_recent_orders_snapshot_hash
            ),
            "known_terminal_recent_orders_observed_after": known_after,
            "known_terminal_recent_orders_observed_through": known_through,
            "broker_observed_at": draft.broker_observed_at,
            "status": status,
            "discrepancy_codes": codes,
        }
        checkpoint_hash = canonical_hash(content)
        checkpoint_id = stable_id(f"broker-checkpoint:{draft.idempotency_key}")
        account_hash = canonical_hash(
            {
                key: value
                for key, value in content.items()
                if key
                in {
                    "portfolio_id",
                    "broker",
                    "account_status",
                    "currency",
                    "cash",
                    "equity",
                    "non_marginable_buying_power",
                    "trading_blocked",
                    "account_blocked",
                    "trade_suspended_by_user",
                    "account_is_complete",
                    "broker_observed_at",
                }
            }
        )
        account_id = stable_id(f"checkpoint-account:{account_hash}")
        position_hash = canonical_hash(
            {
                "portfolio_id": draft.portfolio_id,
                "broker": draft.broker,
                "broker_observed_at": draft.broker_observed_at,
                "positions_are_complete": draft.positions_are_complete,
                "positions": actual,
            }
        )
        position_id = stable_id(f"checkpoint-position:{position_hash}")
        reconciliation_id = stable_id(f"checkpoint-reconciliation:{checkpoint_hash}")
        with self._factory.begin() as session:
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            _advisory_lock(session, "portfolio-entry-claim:CHAMPION_PAPER")
            if status == "CLEAR":
                assert known_after is not None and known_through is not None
                atomic_commitment = _portfolio_commitment_from_session(
                    session, portfolio_id=draft.portfolio_id
                )
                atomic_open = _known_open_orders_from_session(
                    session,
                    portfolio_id=draft.portfolio_id,
                    observed_through=draft.broker_observed_at,
                    limit=500,
                )
                atomic_known = _known_terminal_recent_orders_from_session(
                    session,
                    portfolio_id=draft.portfolio_id,
                    observed_after=known_after,
                    observed_through=known_through,
                    limit=500,
                )
                if (
                    not atomic_commitment.complete
                    or atomic_commitment.snapshot_hash != draft.portfolio_commitment_snapshot_hash
                    or atomic_commitment.positions != draft.expected_positions
                    or not atomic_open.complete
                    or atomic_open.snapshot_hash != draft.known_open_orders_snapshot_hash
                    or atomic_open.identities != open_semantic_identities
                    or not atomic_known.complete
                    or atomic_known.snapshot_hash
                    != draft.known_terminal_recent_orders_snapshot_hash
                    or atomic_known.client_order_ids
                    != tuple(sorted(draft.known_terminal_recent_order_client_ids))
                    or atomic_known.identities != semantic_identities
                    or any(
                        value not in frozenset(atomic_known.client_order_ids)
                        for value in draft.recent_order_client_ids
                    )
                ):
                    raise PersistenceConflict(
                        "Portfolio or order evidence changed before checkpoint commit."
                    )
            _advisory_lock(session, f"checkpoint:{draft.idempotency_key}")
            replay = (
                session.execute(
                    text(
                        "SELECT id, checkpoint_hash, status, discrepancy_codes "
                        "FROM paper_broker_checkpoints WHERE idempotency_key = :key"
                    ),
                    {"key": draft.idempotency_key},
                )
                .mappings()
                .one_or_none()
            )
            if replay is not None:
                if replay["checkpoint_hash"] != checkpoint_hash:
                    raise PersistenceConflict(
                        "Checkpoint idempotency key changed immutable broker truth."
                    )
                return BrokerCheckpointResult(
                    replay["id"],
                    str(replay["status"]),
                    tuple(str(code) for code in replay["discrepancy_codes"]),
                    False,
                    draft.known_terminal_recent_orders_snapshot_hash,
                    semantic_snapshot_hash,
                    draft.known_open_orders_snapshot_hash,
                    draft.portfolio_commitment_snapshot_hash,
                )
            content_replay = (
                session.execute(
                    text(
                        "SELECT id, status, discrepancy_codes "
                        "FROM paper_broker_checkpoints WHERE checkpoint_hash = :hash"
                    ),
                    {"hash": checkpoint_hash},
                )
                .mappings()
                .one_or_none()
            )
            if content_replay is not None:
                return BrokerCheckpointResult(
                    content_replay["id"],
                    str(content_replay["status"]),
                    tuple(str(code) for code in content_replay["discrepancy_codes"]),
                    False,
                    draft.known_terminal_recent_orders_snapshot_hash,
                    semantic_snapshot_hash,
                    draft.known_open_orders_snapshot_hash,
                    draft.portfolio_commitment_snapshot_hash,
                )
            portfolio = (
                session.execute(
                    text(
                        "SELECT environment, broker, execution_mode, policy_version "
                        "FROM portfolios "
                        "WHERE id = :portfolio_id AND portfolio_key = 'CHAMPION_PAPER'"
                    ),
                    {"portfolio_id": draft.portfolio_id},
                )
                .mappings()
                .one()
            )
            if (
                portfolio["environment"] != "PAPER"
                or portfolio["broker"] != "ALPACA_PAPER"
                or portfolio["execution_mode"] != "JOURNAL_FIRST"
                or portfolio["policy_version"] != CHAMPION_PORTFOLIO_POLICY_VERSION
            ):
                raise PersistenceConflict("Checkpoint portfolio violates Paper policy.")
            session.execute(
                text(
                    """
                    INSERT INTO paper_account_observations
                      (id, portfolio_id, broker, is_complete, cash, equity,
                       non_marginable_buying_power, trading_blocked, account_blocked,
                       trade_suspended_by_user, broker_observed_at, ingested_at,
                       content_hash)
                    VALUES (:id, :portfolio_id, 'ALPACA_PAPER', :is_complete, :cash, :equity,
                            :buying_power, :trading_blocked, :account_blocked,
                            :trade_suspended, :observed_at, :recorded_at, :content_hash)
                    ON CONFLICT (portfolio_id, broker, content_hash) DO NOTHING
                    """
                ),
                {
                    "id": account_id,
                    "portfolio_id": draft.portfolio_id,
                    "is_complete": draft.account_is_complete,
                    "cash": draft.cash,
                    "equity": draft.equity,
                    "buying_power": draft.non_marginable_buying_power,
                    "trading_blocked": draft.trading_blocked,
                    "account_blocked": draft.account_blocked,
                    "trade_suspended": draft.trade_suspended_by_user,
                    "observed_at": draft.broker_observed_at.astimezone(UTC),
                    "recorded_at": draft.recorded_at.astimezone(UTC),
                    "content_hash": account_hash,
                },
            )
            session.execute(
                text(
                    """
                    INSERT INTO paper_position_snapshots
                      (id, portfolio_id, broker, is_complete, broker_observed_at,
                       ingested_at, content_hash, raw_snapshot)
                    VALUES (:id, :portfolio_id, 'ALPACA_PAPER', :is_complete, :observed_at,
                            :recorded_at, :content_hash, '{}'::jsonb)
                    ON CONFLICT (portfolio_id, broker, content_hash) DO NOTHING
                    """
                ),
                {
                    "id": position_id,
                    "portfolio_id": draft.portfolio_id,
                    "is_complete": draft.positions_are_complete,
                    "observed_at": draft.broker_observed_at.astimezone(UTC),
                    "recorded_at": draft.recorded_at.astimezone(UTC),
                    "content_hash": position_hash,
                },
            )
            for line in draft.positions:
                session.execute(
                    text(
                        """
                        INSERT INTO paper_position_snapshot_items
                          (id, snapshot_id, instrument_id, quantity, average_entry,
                           available_quantity)
                        VALUES (:id, :snapshot_id, :instrument_id, :quantity,
                                :average_entry, :available_quantity)
                        ON CONFLICT (snapshot_id, instrument_id) DO NOTHING
                        """
                    ),
                    {
                        "id": stable_id(
                            f"checkpoint-position-item:{position_id}:{line.instrument_id}"
                        ),
                        "snapshot_id": position_id,
                        "instrument_id": line.instrument_id,
                        "quantity": line.quantity,
                        "average_entry": line.average_entry,
                        "available_quantity": line.available_quantity,
                    },
                )
            discrepancy_rows = tuple({"code": code} for code in codes)
            expected_hash = canonical_hash(expected)
            reconciliation_hash = canonical_hash(
                {
                    "checkpoint_hash": checkpoint_hash,
                    "status": status,
                    "expected_positions": expected,
                    "actual_positions": actual,
                }
            )
            session.execute(
                text(
                    """
                    INSERT INTO paper_position_reconciliations
                      (id, portfolio_id, observed_snapshot_id, status, expected_hash,
                       record_hash, expected_positions, discrepancies, actions,
                       idempotency_key, reconciled_at)
                    VALUES (:id, :portfolio_id, :snapshot_id, :status, :expected_hash,
                            :record_hash, CAST(:expected AS jsonb),
                            CAST(:discrepancies AS jsonb), '[]'::jsonb, :key, :recorded_at)
                    """
                ),
                {
                    "id": reconciliation_id,
                    "portfolio_id": draft.portfolio_id,
                    "snapshot_id": position_id,
                    "status": status,
                    "expected_hash": expected_hash,
                    "record_hash": reconciliation_hash,
                    "expected": canonical_json(expected),
                    "discrepancies": canonical_json(discrepancy_rows),
                    "key": f"checkpoint:{draft.idempotency_key}",
                    "recorded_at": draft.recorded_at.astimezone(UTC),
                },
            )
            session.execute(
                text(
                    """
                    INSERT INTO paper_broker_checkpoints
                      (id, portfolio_id, account_observation_id, position_snapshot_id,
                       broker, account_status, currency, required_notional, status,
                       expected_positions, actual_positions, discrepancy_codes,
                       open_order_client_ids, open_orders_complete, checkpoint_hash,
                       recent_order_client_ids, recent_orders_complete,
                       known_terminal_recent_order_client_ids,
                       known_terminal_recent_orders_complete,
                       known_terminal_recent_orders_snapshot_hash,
                       known_terminal_recent_orders_observed_after,
                       known_terminal_recent_orders_observed_through,
                       recent_order_semantic_snapshot,
                       recent_order_semantic_snapshot_hash,
                       known_open_order_semantic_snapshot,
                       known_open_orders_complete,
                       known_open_orders_snapshot_hash,
                       portfolio_commitment_snapshot_hash,
                       idempotency_key,
                       broker_observed_at, recorded_at)
                    VALUES (:id, :portfolio_id, :account_id, :position_id,
                            'ALPACA_PAPER', :account_status, :currency,
                            :required_notional, :status, CAST(:expected AS jsonb),
                            CAST(:actual AS jsonb), CAST(:codes AS jsonb),
                            CAST(:open_orders AS jsonb), :open_orders_complete,
                            :checkpoint_hash, CAST(:recent_orders AS jsonb),
                            :recent_orders_complete,
                            CAST(:known_recent_orders AS jsonb),
                            :known_recent_orders_complete,
                            :known_recent_orders_snapshot_hash,
                            :known_recent_orders_observed_after,
                            :known_recent_orders_observed_through,
                            CAST(:recent_order_semantic_snapshot AS jsonb),
                            :recent_order_semantic_snapshot_hash,
                            CAST(:known_open_order_semantic_snapshot AS jsonb),
                            :known_open_orders_complete,
                            :known_open_orders_snapshot_hash,
                            :portfolio_commitment_snapshot_hash,
                            :key, :observed_at, :recorded_at)
                    """
                ),
                {
                    "id": checkpoint_id,
                    "portfolio_id": draft.portfolio_id,
                    "account_id": account_id,
                    "position_id": position_id,
                    "account_status": draft.account_status,
                    "currency": draft.currency,
                    "required_notional": draft.required_notional,
                    "status": status,
                    "expected": canonical_json(expected),
                    "actual": canonical_json(actual),
                    "codes": canonical_json(codes),
                    "open_orders": canonical_json(draft.open_order_client_ids),
                    "open_orders_complete": draft.open_orders_are_complete,
                    "recent_orders": canonical_json(draft.recent_order_client_ids),
                    "recent_orders_complete": draft.recent_orders_are_complete,
                    "known_recent_orders": canonical_json(
                        draft.known_terminal_recent_order_client_ids
                    ),
                    "known_recent_orders_complete": (
                        draft.known_terminal_recent_orders_are_complete
                    ),
                    "known_recent_orders_snapshot_hash": (
                        draft.known_terminal_recent_orders_snapshot_hash
                    ),
                    "known_recent_orders_observed_after": known_after,
                    "known_recent_orders_observed_through": known_through,
                    "recent_order_semantic_snapshot": canonical_json(semantic_snapshot),
                    "recent_order_semantic_snapshot_hash": semantic_snapshot_hash,
                    "known_open_order_semantic_snapshot": canonical_json(open_semantic_snapshot),
                    "known_open_orders_complete": draft.known_open_orders_are_complete,
                    "known_open_orders_snapshot_hash": draft.known_open_orders_snapshot_hash,
                    "portfolio_commitment_snapshot_hash": (
                        draft.portfolio_commitment_snapshot_hash
                    ),
                    "checkpoint_hash": checkpoint_hash,
                    "key": draft.idempotency_key,
                    "observed_at": draft.broker_observed_at.astimezone(UTC),
                    "recorded_at": draft.recorded_at.astimezone(UTC),
                },
            )
            _append_audit(
                session,
                entity_type="paper_broker_checkpoint",
                entity_id=checkpoint_id,
                action="PAPER_PRE_ENTRY_CHECKPOINT_RECORDED",
                idempotency_key=f"paper-checkpoint:{draft.idempotency_key}",
                data={
                    "status": status,
                    "checkpoint_hash": checkpoint_hash,
                    "discrepancy_codes": codes,
                },
                occurred_at=draft.recorded_at.astimezone(UTC),
            )
            return BrokerCheckpointResult(
                checkpoint_id,
                status,
                tuple(codes),
                True,
                draft.known_terminal_recent_orders_snapshot_hash,
                semantic_snapshot_hash,
                draft.known_open_orders_snapshot_hash,
                draft.portfolio_commitment_snapshot_hash,
            )

    def list_known_terminal_recent_orders(
        self,
        *,
        portfolio_id: uuid.UUID,
        observed_after: datetime,
        observed_through: datetime,
        limit: int = 500,
    ) -> KnownTerminalRecentOrders:
        """Return only recent identities proven by immutable journal and broker facts."""
        _aware(observed_after, "observed_after")
        _aware(observed_through, "observed_through")
        if observed_after >= observed_through:
            raise ValueError("Recent-order evidence window must be non-empty.")
        if not 1 <= limit <= 500:
            raise ValueError("Recent-order evidence limit must be between 1 and 500.")
        with self._factory.begin() as session:
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            return _known_terminal_recent_orders_from_session(
                session,
                portfolio_id=portfolio_id,
                observed_after=observed_after,
                observed_through=observed_through,
                limit=limit,
            )

    def list_known_open_orders(
        self,
        *,
        portfolio_id: uuid.UUID,
        observed_through: datetime,
        limit: int = 500,
    ) -> KnownOpenOrders:
        """Return every current journal-owned broker order that must remain open."""
        _aware(observed_through, "observed_through")
        if not 1 <= limit <= 500:
            raise ValueError("Open-order evidence limit must be between 1 and 500.")
        with self._factory.begin() as session:
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            return _known_open_orders_from_session(
                session,
                portfolio_id=portfolio_id,
                observed_through=observed_through,
                limit=limit,
            )

    def portfolio_commitment(self, *, portfolio_id: uuid.UUID) -> PortfolioCommitment:
        """Return hash-verified active-plan holdings and conservative reservations."""
        with self._factory.begin() as session:
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            return _portfolio_commitment_from_session(session, portfolio_id=portfolio_id)

    def list_pending_entry_plans(
        self, *, now: datetime, limit: int = 25
    ) -> tuple[PendingEntryPlan, ...]:
        """Read hash-verified candidates without requiring or creating a checkpoint."""
        _aware(now, "now")
        _bounded_limit(limit)
        with self._factory() as session:
            rows = (
                session.execute(
                    text(LIST_PENDING_ENTRY_PLANS_SQL),
                    {"now": now.astimezone(UTC), "limit": limit},
                )
                .mappings()
                .all()
            )
        return tuple(_pending_plan(row) for row in rows)

    def cancel_pending_entry_plan(
        self,
        *,
        decision_hash: str,
        reason_codes: tuple[str, ...],
        activation_evidence: Mapping[str, object],
        activation_evidence_hash: str,
        canceled_at: datetime,
    ) -> bool:
        """Irreversibly cancel one unsubmitted plan from bound activation evidence."""
        _decision_hash(decision_hash)
        _decision_hash(activation_evidence_hash)
        _aware(canceled_at, "canceled_at")
        if not reason_codes or any(
            not code or len(code) > 96 or not code.isascii() for code in reason_codes
        ):
            raise ValueError("Permanent cancellation requires bounded ASCII reason codes.")
        evidence = dict(activation_evidence)
        if canonical_hash(evidence) != activation_evidence_hash:
            raise ValueError("Permanent cancellation evidence hash does not match its payload.")
        recorded_at = canceled_at.astimezone(UTC)
        with self._factory.begin() as session:
            canceled_id = session.execute(
                text(
                    """
                    UPDATE trade_plans plan
                    SET state = 'CANCELED'
                    WHERE plan.decision_hash = :decision_hash
                      AND plan.portfolio = 'CHAMPION_PAPER'
                      AND plan.state = 'PUBLISHED_NO_SUBMISSION'
                      AND NOT EXISTS (
                        SELECT 1 FROM order_intents intent
                        WHERE intent.trade_plan_id = plan.id
                          AND intent.purpose = 'ENTRY'
                      )
                    RETURNING plan.id
                    """
                ),
                {"decision_hash": decision_hash},
            ).scalar_one_or_none()
            if canceled_id is None:
                state = session.execute(
                    text(
                        "SELECT state FROM trade_plans "
                        "WHERE decision_hash = :decision_hash "
                        "AND portfolio = 'CHAMPION_PAPER'"
                    ),
                    {"decision_hash": decision_hash},
                ).scalar_one_or_none()
                if state == "CANCELED":
                    return False
                raise PersistenceConflict(
                    "Only an unsubmitted published Champion plan may be canceled."
                )
            _append_audit(
                session,
                entity_type="trade_plan",
                entity_id=cast(uuid.UUID, canceled_id),
                action="PAPER_TRADE_PLAN_CANCELED_BEFORE_SUBMISSION",
                idempotency_key=f"paper-plan-permanent-cancel:{canceled_id}",
                data={
                    "decision_hash": decision_hash,
                    "reason_codes": reason_codes,
                    "activation_evidence_hash": activation_evidence_hash,
                    "activation_evidence": evidence,
                },
                occurred_at=recorded_at,
            )
            return True

    def list_claimable_entry_plans(
        self, *, now: datetime, limit: int = 25, reconciliation_max_age_seconds: int = 60
    ) -> tuple[ClaimableEntryPlan, ...]:
        """List plans that pass durable time, reconciliation, and breaker gates.

        This method is observational only. Call ``claim_next_entry_intent`` to
        atomically lock a plan and create its one permitted ENTRY intent.
        """
        _aware(now, "now")
        _bounded_limit(limit)
        _reconciliation_age(reconciliation_max_age_seconds)
        utc_now = now.astimezone(UTC)
        with self._factory() as session:
            rows = (
                session.execute(
                    text(LIST_CLAIMABLE_ENTRY_PLANS_SQL),
                    {
                        "now": utc_now,
                        "reconciliation_fresh_after": utc_now
                        - timedelta(seconds=reconciliation_max_age_seconds),
                        "limit": limit,
                    },
                )
                .mappings()
                .all()
            )
        return tuple(_claimable_plan(row) for row in rows)

    def claim_next_entry_intent(
        self,
        *,
        now: datetime,
        submission_enabled: bool,
        reconciliation_max_age_seconds: int = 60,
    ) -> ClaimedEntryIntent | None:
        """Atomically create one ENTRY intent, or fail closed with no side effect.

        ``submission_enabled`` must come from the explicit Paper submission
        safety gate. A false value returns before opening a database transaction.
        """
        _aware(now, "now")
        _reconciliation_age(reconciliation_max_age_seconds)
        if not submission_enabled:
            return None
        raise PersistenceConflict(
            "Unsafe pre-trigger claiming is disabled; use claim_triggered_entry_intent."
        )

    def claim_triggered_entry_intent(
        self,
        *,
        decision_hash: str,
        checkpoint_id: uuid.UUID,
        activation_evidence_hash: str,
        known_terminal_recent_orders_snapshot_hash: str,
        recent_order_semantic_snapshot_hash: str,
        known_open_orders_snapshot_hash: str,
        portfolio_commitment_snapshot_hash: str,
        initial_execution: PaperExecution,
        activated_at: datetime,
        submission_enabled: bool,
        reconciliation_max_age_seconds: int = 60,
    ) -> ClaimedEntryIntent | None:
        """Atomically claim one exact triggered plan against one exact checkpoint."""
        _decision_hash(decision_hash)
        _decision_hash(activation_evidence_hash)
        _decision_hash(known_terminal_recent_orders_snapshot_hash)
        _decision_hash(recent_order_semantic_snapshot_hash)
        _decision_hash(known_open_orders_snapshot_hash)
        _decision_hash(portfolio_commitment_snapshot_hash)
        _aware(activated_at, "activated_at")
        _reconciliation_age(reconciliation_max_age_seconds)
        if not submission_enabled:
            return None
        recorded_at = activated_at.astimezone(UTC)
        with self._factory.begin() as session:
            _advisory_lock(session, "portfolio-entry-claim:CHAMPION_PAPER")
            replay = (
                session.execute(text(CLAIMED_ENTRY_REPLAY_SQL), {"decision_hash": decision_hash})
                .mappings()
                .one_or_none()
            )
            if replay is not None:
                plan = _claimable_plan(replay)
                stored_request = replay["request_snapshot"]
                if not isinstance(stored_request, dict):
                    raise PersistenceConflict("Stored ENTRY request snapshot is invalid.")
                if (
                    plan.checkpoint_id != checkpoint_id
                    or stored_request.get("checkpoint_id") != str(checkpoint_id)
                    or stored_request.get("activation_evidence_hash") != activation_evidence_hash
                    or stored_request.get("known_terminal_recent_orders_snapshot_hash")
                    != known_terminal_recent_orders_snapshot_hash
                    or stored_request.get("recent_order_semantic_snapshot_hash")
                    != recent_order_semantic_snapshot_hash
                    or stored_request.get("known_open_orders_snapshot_hash")
                    != known_open_orders_snapshot_hash
                    or stored_request.get("portfolio_commitment_snapshot_hash")
                    != portfolio_commitment_snapshot_hash
                ):
                    raise PersistenceConflict(
                        "Triggered ENTRY replay changed its checkpoint or activation evidence."
                    )
                _validate_initial_execution(plan.paper_trade_plan, initial_execution)
                stored_execution = _hydrate_paper_execution(
                    replay["execution_snapshot"],
                    str(replay["execution_hash"]),
                    plan.paper_trade_plan,
                )
                if stored_execution != initial_execution:
                    raise PersistenceConflict(
                        "Triggered ENTRY replay changed its initial execution."
                    )
                return ClaimedEntryIntent(
                    plan,
                    replay["order_intent_id"],
                    str(replay["idempotency_key"]),
                    str(replay["client_order_id"]),
                    False,
                )
            row = (
                session.execute(
                    text(CLAIM_TRIGGERED_ENTRY_PLAN_SQL),
                    {
                        "decision_hash": decision_hash,
                        "checkpoint_id": checkpoint_id,
                        "known_terminal_recent_orders_snapshot_hash": (
                            known_terminal_recent_orders_snapshot_hash
                        ),
                        "recent_order_semantic_snapshot_hash": (
                            recent_order_semantic_snapshot_hash
                        ),
                        "known_open_orders_snapshot_hash": known_open_orders_snapshot_hash,
                        "portfolio_commitment_snapshot_hash": (portfolio_commitment_snapshot_hash),
                        "now": recorded_at,
                        "reconciliation_fresh_after": recorded_at
                        - timedelta(seconds=reconciliation_max_age_seconds),
                    },
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise PersistenceConflict(
                    "Triggered plan or its exact broker checkpoint is no longer eligible."
                )
            plan = _claimable_plan(row)
            if plan.checkpoint_id != checkpoint_id:
                raise PersistenceConflict("Claim returned a different broker checkpoint.")
            current_identities = _checkpoint_recent_order_semantics(
                row, recent_order_semantic_snapshot_hash
            )
            if current_identities is None:
                raise PersistenceConflict(
                    "Triggered ENTRY checkpoint semantic snapshot is corrupt."
                )
            current_open_identities = _checkpoint_open_order_semantics(row)
            if current_open_identities is None:
                raise PersistenceConflict(
                    "Triggered ENTRY checkpoint open-order snapshot is corrupt."
                )
            known_after = row["known_terminal_recent_orders_observed_after"]
            known_through = row["known_terminal_recent_orders_observed_through"]
            if not isinstance(known_after, datetime) or not isinstance(known_through, datetime):
                raise PersistenceConflict(
                    "Triggered ENTRY checkpoint journal evidence window is corrupt."
                )
            atomic_known = _known_terminal_recent_orders_from_session(
                session,
                portfolio_id=cast(uuid.UUID, row["checkpoint_portfolio_id"]),
                observed_after=known_after,
                observed_through=known_through,
                limit=500,
            )
            atomic_open = _known_open_orders_from_session(
                session,
                portfolio_id=cast(uuid.UUID, row["checkpoint_portfolio_id"]),
                observed_through=cast(datetime, row["checkpoint_broker_observed_at"]),
                limit=500,
            )
            atomic_commitment = _portfolio_commitment_from_session(
                session,
                portfolio_id=cast(uuid.UUID, row["checkpoint_portfolio_id"]),
            )
            if (
                not bool(row["known_terminal_recent_orders_complete"])
                or not atomic_known.complete
                or atomic_known.snapshot_hash != known_terminal_recent_orders_snapshot_hash
                or atomic_known.snapshot_hash != row["known_terminal_recent_orders_snapshot_hash"]
                or atomic_known.client_order_ids
                != tuple(row["known_terminal_recent_order_client_ids"])
                or atomic_known.identities != current_identities
                or not bool(row["known_open_orders_complete"])
                or not atomic_open.complete
                or atomic_open.snapshot_hash != known_open_orders_snapshot_hash
                or atomic_open.snapshot_hash != row["known_open_orders_snapshot_hash"]
                or atomic_open.identities != current_open_identities
                or not atomic_commitment.complete
                or atomic_commitment.snapshot_hash != portfolio_commitment_snapshot_hash
                or atomic_commitment.snapshot_hash != row["portfolio_commitment_snapshot_hash"]
            ):
                raise PersistenceConflict(
                    "Triggered ENTRY portfolio or order evidence changed before claim."
                )
            _validate_initial_execution(plan.paper_trade_plan, initial_execution)
            _validate_portfolio_claim(row, plan.paper_trade_plan, atomic_commitment)
            session.execute(
                text(
                    "UPDATE trade_plans SET state = 'ACTIVE' "
                    "WHERE id = :plan_id AND state = 'PUBLISHED_NO_SUBMISSION'"
                ),
                {"plan_id": plan.trade_plan_id},
            )
            idempotency_key = entry_intent_idempotency_key(plan.decision_hash)
            client_order_id = entry_client_order_id(plan.decision_hash)
            request_snapshot: dict[str, object] = {
                "schema_version": "1.0",
                "action": "SUBMIT_BOUNDED_LIMIT_BUY",
                "broker": "ALPACA_PAPER",
                "trade_plan_id": plan.trade_plan_id,
                "plan_decision_hash": plan.decision_hash,
                "quantity": plan.quantity,
                "entry_trigger": plan.entry_trigger,
                "maximum_entry": plan.maximum_entry,
                "initial_stop": plan.initial_stop,
                "valid_from": plan.valid_from,
                "expires_at": plan.expires_at,
                "client_order_id": client_order_id,
                "checkpoint_id": checkpoint_id,
                "activation_evidence_hash": activation_evidence_hash,
                "known_terminal_recent_orders_snapshot_hash": (
                    known_terminal_recent_orders_snapshot_hash
                ),
                "recent_order_semantic_snapshot_hash": recent_order_semantic_snapshot_hash,
                "known_open_orders_snapshot_hash": known_open_orders_snapshot_hash,
                "portfolio_commitment_snapshot_hash": portfolio_commitment_snapshot_hash,
            }
            request_hash = _intent_request_hash(
                trade_plan_id=plan.trade_plan_id,
                purpose="ENTRY",
                client_order_id=client_order_id,
                request_snapshot=request_snapshot,
            )
            intent_id = stable_id(f"intent:{idempotency_key}")
            inserted = session.execute(
                text(
                    """
                    INSERT INTO order_intents
                      (id, trade_plan_id, purpose, state, idempotency_key, request_snapshot,
                       created_at, updated_at, request_hash, client_order_id)
                    VALUES (:id, :trade_plan_id, 'ENTRY', 'PROPOSED', :idempotency_key,
                            CAST(:snapshot AS jsonb), :created_at, :created_at, :request_hash,
                            :client_order_id)
                    ON CONFLICT DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "id": intent_id,
                    "trade_plan_id": plan.trade_plan_id,
                    "idempotency_key": idempotency_key,
                    "snapshot": canonical_json(request_snapshot),
                    "created_at": recorded_at,
                    "request_hash": request_hash,
                    "client_order_id": client_order_id,
                },
            ).scalar_one_or_none()
            if inserted is None:
                existing = (
                    session.execute(
                        text(
                            """
                        SELECT id, idempotency_key, request_hash, client_order_id
                        FROM order_intents
                        WHERE trade_plan_id = :trade_plan_id AND purpose = 'ENTRY'
                        """
                        ),
                        {"trade_plan_id": plan.trade_plan_id},
                    )
                    .mappings()
                    .one()
                )
                if (
                    existing["idempotency_key"] != idempotency_key
                    or existing["request_hash"] != request_hash
                    or existing["client_order_id"] != client_order_id
                ):
                    raise PersistenceConflict(
                        "Trade Plan already has a different immutable ENTRY intent."
                    )
                return ClaimedEntryIntent(
                    plan,
                    existing["id"],
                    idempotency_key,
                    client_order_id,
                    False,
                )
            initial_hash = canonical_hash({"state": "PROPOSED", "request_hash": request_hash})
            session.execute(
                text(
                    """
                    INSERT INTO order_intent_events
                      (id, order_intent_id, event_version, state, reason_code, event_hash,
                       event_data, idempotency_key, occurred_at)
                    VALUES (:id, :intent_id, 1, 'PROPOSED', 'PLAN_CLAIMED', :event_hash,
                            CAST(:event_data AS jsonb), :event_key, :occurred_at)
                    """
                ),
                {
                    "id": stable_id(f"intent-event:{idempotency_key}:claimed"),
                    "intent_id": intent_id,
                    "event_hash": initial_hash,
                    "event_data": canonical_json(
                        {"plan_decision_hash": plan.decision_hash, "request_hash": request_hash}
                    ),
                    "event_key": f"intent-claimed:{idempotency_key}",
                    "occurred_at": recorded_at,
                },
            )
            execution_snapshot = _paper_execution_snapshot(initial_execution)
            execution_hash = canonical_hash(execution_snapshot)
            session.execute(
                text(
                    """
                    INSERT INTO paper_execution_events
                      (id, order_intent_id, plan_decision_hash, event_version, state,
                       execution_hash, execution_snapshot, discrepancy_codes,
                       idempotency_key, occurred_at)
                    VALUES (:id, :intent_id, :decision_hash, 1, 'PUBLISHED',
                            :execution_hash, CAST(:snapshot AS jsonb), '[]'::jsonb,
                            :key, :occurred_at)
                    ON CONFLICT (idempotency_key) DO NOTHING
                    """
                ),
                {
                    "id": stable_id(f"claimed-execution:{intent_id}:{execution_hash}"),
                    "intent_id": intent_id,
                    "decision_hash": decision_hash,
                    "execution_hash": execution_hash,
                    "snapshot": canonical_json(execution_snapshot),
                    "key": f"claimed-execution:{intent_id}:{execution_hash}",
                    "occurred_at": recorded_at,
                },
            )
            _append_audit(
                session,
                entity_type="order_intent",
                entity_id=intent_id,
                action="PAPER_ENTRY_PLAN_CLAIMED",
                idempotency_key=f"paper-entry-claim:{plan.decision_hash}",
                data={
                    "trade_plan_id": str(plan.trade_plan_id),
                    "plan_decision_hash": plan.decision_hash,
                    "request_hash": request_hash,
                    "checkpoint_id": str(checkpoint_id),
                    "activation_evidence_hash": activation_evidence_hash,
                    "known_terminal_recent_orders_snapshot_hash": (
                        known_terminal_recent_orders_snapshot_hash
                    ),
                },
                occurred_at=recorded_at,
            )
            return ClaimedEntryIntent(plan, intent_id, idempotency_key, client_order_id, True)

    def list_recoverable_paper_work(self, *, limit: int = 100) -> tuple[RecoverablePaperWork, ...]:
        """Hydrate complete active work and fail closed on any corrupt journal fact."""
        _bounded_limit(limit)
        recovered: list[RecoverablePaperWork] = []
        with self._factory.begin() as session:
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            rows = (
                session.execute(text(RECOVERABLE_PAPER_WORK_SQL), {"limit": limit}).mappings().all()
            )
            for source_row in rows:
                row = dict(source_row)
                try:
                    row["checkpoint_id"] = uuid.UUID(str(row["checkpoint_id"]))
                except (TypeError, ValueError) as error:
                    raise PersistenceConflict(
                        "Recoverable ENTRY is not bound to a valid broker checkpoint."
                    ) from error
                claimable = _claimable_plan(cast(RowMapping, row))
                execution = _hydrate_paper_execution(
                    row["execution_snapshot"],
                    str(row["execution_hash"]),
                    claimable.paper_trade_plan,
                )
                dispatch_rows = (
                    session.execute(
                        text(OUTSTANDING_DISPATCHES_SQL),
                        {"trade_plan_id": row["trade_plan_id"]},
                    )
                    .mappings()
                    .all()
                )
                dispatches = tuple(_outstanding_dispatch(item) for item in dispatch_rows)
                recovered.append(
                    RecoverablePaperWork(
                        order_intent_id=row["order_intent_id"],
                        trade_plan_id=row["trade_plan_id"],
                        plan=claimable.paper_trade_plan,
                        execution=execution,
                        latest_intent_state=str(row["latest_intent_state"]),
                        outstanding_dispatches=dispatches,
                    )
                )
        return tuple(recovered)

    def terminalize_unsubmitted_claim(
        self,
        *,
        intent_id: uuid.UUID,
        terminal_state: str,
        reason_code: str,
        occurred_at: datetime,
    ) -> bool:
        """Release an ACTIVE claim only when no attempt may have reached Alpaca."""
        if terminal_state not in {"CANCELED", "EXPIRED"}:
            raise ValueError("terminal_state must be CANCELED or EXPIRED.")
        _nonempty(reason_code, "reason_code")
        _aware(occurred_at, "occurred_at")
        now = occurred_at.astimezone(UTC)
        with self._factory.begin() as session:
            row = (
                session.execute(text(TERMINALIZE_UNSUBMITTED_CLAIM_SQL), {"intent_id": intent_id})
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise PersistenceConflict("ENTRY claim does not exist.")
            latest_state = str(row["latest_state"])
            if latest_state in {"CANCELED", "EXPIRED"}:
                return False
            if bool(row["may_have_reached_broker"]) or bool(row["has_broker_observation"]):
                raise PersistenceConflict(
                    "Claim may have reached the broker and must be looked up before release."
                )
            if latest_state not in {"PROPOSED", "RISK_ACCEPTED", "OUTBOXED", "SUBMITTING"}:
                raise PersistenceConflict("Claim state is not safe for unsubmitted release.")
            version = int(row["event_version"]) + 1
            _insert_terminal_intent_event(
                session,
                intent_id=intent_id,
                version=version,
                state=terminal_state,
                reason_code=reason_code,
                occurred_at=now,
            )
            plan_state = "EXPIRED" if terminal_state == "EXPIRED" else "CLOSED"
            session.execute(
                text(
                    "UPDATE trade_plans SET state = :state WHERE id = :plan_id AND state = 'ACTIVE'"
                ),
                {"state": plan_state, "plan_id": row["trade_plan_id"]},
            )
            _append_audit(
                session,
                entity_type="trade_plan",
                entity_id=row["trade_plan_id"],
                action="PAPER_UNSUBMITTED_CLAIM_TERMINALIZED",
                idempotency_key=f"terminalize-unsubmitted:{intent_id}:{terminal_state}",
                data={"intent_id": intent_id, "reason_code": reason_code},
                occurred_at=now,
            )
            return True

    def close_active_plan_if_flat(
        self,
        *,
        decision_hash: str,
        checkpoint_id: uuid.UUID,
        occurred_at: datetime,
        checkpoint_max_age_seconds: int = 60,
    ) -> bool:
        """Close a formerly filled ACTIVE plan from one exact, fresh flat checkpoint."""
        _decision_hash(decision_hash)
        _aware(occurred_at, "occurred_at")
        _reconciliation_age(checkpoint_max_age_seconds)
        now = occurred_at.astimezone(UTC)
        with self._factory.begin() as session:
            row = (
                session.execute(
                    text(CLOSE_ACTIVE_PLAN_IF_FLAT_SQL),
                    {"decision_hash": decision_hash, "checkpoint_id": checkpoint_id},
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise PersistenceConflict("Plan and checkpoint do not form a trusted pair.")
            observed_at = row["broker_observed_at"]
            age = (now - observed_at).total_seconds()
            if not 0 <= age <= checkpoint_max_age_seconds:
                raise PersistenceConflict("Flat checkpoint is stale or future-dated.")
            if row["plan_state"] == "CLOSED":
                return False
            if row["plan_state"] != "ACTIVE":
                raise PersistenceConflict("Only an ACTIVE plan may be closed as flat.")
            if not bool(row["formerly_filled"]):
                raise PersistenceConflict("Plan has no durable evidence of an earlier fill.")
            if Decimal(row["broker_quantity"]) != 0:
                raise PersistenceConflict("Broker-authoritative position is not flat.")
            latest_state = str(row["latest_state"])
            if latest_state != "CLOSED":
                _insert_terminal_intent_event(
                    session,
                    intent_id=row["order_intent_id"],
                    version=int(row["event_version"]) + 1,
                    state="CLOSED",
                    reason_code="BROKER_AUTHORITATIVE_POSITION_FLAT",
                    occurred_at=now,
                )
            session.execute(
                text("UPDATE trade_plans SET state = 'CLOSED' WHERE id = :plan_id"),
                {"plan_id": row["trade_plan_id"]},
            )
            _append_audit(
                session,
                entity_type="trade_plan",
                entity_id=row["trade_plan_id"],
                action="PAPER_ACTIVE_PLAN_CLOSED_FLAT",
                idempotency_key=f"close-flat:{decision_hash}:{checkpoint_id}",
                data={"checkpoint_id": checkpoint_id},
                occurred_at=now,
            )
            return True

    def list_recoverable_entry_intents(
        self, *, limit: int = 100
    ) -> tuple[IntentRecoveryState, ...]:
        """Read nonterminal ENTRY state without returning stored provider payloads."""
        _bounded_limit(limit)
        with self._factory() as session:
            rows = (
                session.execute(
                    text(RECOVERABLE_ENTRY_INTENTS_SQL),
                    {"intent_id": None, "include_terminal": False, "limit": limit},
                )
                .mappings()
                .all()
            )
        return tuple(_recovery_state(row) for row in rows)

    def get_entry_intent_state(self, intent_id: uuid.UUID) -> IntentRecoveryState | None:
        """Read the latest state for one ENTRY intent, including terminal states."""
        with self._factory() as session:
            row = (
                session.execute(
                    text(RECOVERABLE_ENTRY_INTENTS_SQL),
                    {"intent_id": intent_id, "include_terminal": True, "limit": 1},
                )
                .mappings()
                .one_or_none()
            )
        return _recovery_state(row) if row is not None else None

    def create_intent(self, draft: OrderIntentDraft) -> PersistResult:
        request_hash = _intent_request_hash(
            trade_plan_id=draft.trade_plan_id,
            purpose=draft.purpose,
            client_order_id=draft.client_order_id,
            request_snapshot=draft.request_snapshot,
        )
        record_id = stable_id(f"intent:{draft.idempotency_key}")
        now = draft.created_at.astimezone(UTC)
        with self._factory.begin() as session:
            existing = _intent_by_key(session, draft.idempotency_key)
            if existing is not None:
                return _match_or_conflict(
                    session,
                    record_id=existing["id"],
                    stored_hash=existing["request_hash"],
                    incoming_hash=request_hash,
                    audit_key=f"intent-conflict:{draft.idempotency_key}:{request_hash}",
                    occurred_at=now,
                )
            inserted = session.execute(
                text(
                    """
                    INSERT INTO order_intents
                      (id, trade_plan_id, purpose, state, idempotency_key, request_snapshot,
                       created_at, updated_at, request_hash, client_order_id)
                    VALUES (:id, :trade_plan_id, :purpose, 'PROPOSED', :idempotency_key,
                            CAST(:snapshot AS jsonb), :created_at, :created_at, :request_hash,
                            :client_order_id)
                    ON CONFLICT (idempotency_key) DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "id": record_id,
                    "trade_plan_id": draft.trade_plan_id,
                    "purpose": draft.purpose,
                    "idempotency_key": draft.idempotency_key,
                    "snapshot": canonical_json(draft.request_snapshot),
                    "created_at": now,
                    "request_hash": request_hash,
                    "client_order_id": draft.client_order_id,
                },
            ).scalar_one_or_none()
            if inserted is None:
                concurrent = _intent_by_key(session, draft.idempotency_key)
                assert concurrent is not None
                return _match_or_conflict(
                    session,
                    record_id=concurrent["id"],
                    stored_hash=concurrent["request_hash"],
                    incoming_hash=request_hash,
                    audit_key=f"intent-conflict:{draft.idempotency_key}:{request_hash}",
                    occurred_at=now,
                )
            initial_hash = canonical_hash({"state": "PROPOSED", "request_hash": request_hash})
            session.execute(
                text(
                    """
                    INSERT INTO order_intent_events
                      (id, order_intent_id, event_version, state, reason_code, event_hash,
                       event_data, idempotency_key, occurred_at)
                    VALUES (:id, :intent_id, 1, 'PROPOSED', 'INTENT_CREATED', :event_hash,
                            CAST(:event_data AS jsonb), :event_key, :occurred_at)
                    ON CONFLICT (idempotency_key) DO NOTHING
                    """
                ),
                {
                    "id": stable_id(f"intent-event:{draft.idempotency_key}:created"),
                    "intent_id": record_id,
                    "event_hash": initial_hash,
                    "event_data": canonical_json({"request_hash": request_hash}),
                    "event_key": f"intent-created:{draft.idempotency_key}",
                    "occurred_at": now,
                },
            )
            _append_audit(
                session,
                entity_type="order_intent",
                entity_id=record_id,
                action="PAPER_ORDER_INTENT_CREATED",
                idempotency_key=f"paper-intent:{draft.idempotency_key}",
                data={"purpose": draft.purpose, "request_hash": request_hash},
                occurred_at=now,
            )
            return PersistResult(record_id, True)

    def append_intent_state(self, event: IntentStateEvent) -> PersistResult:
        event_hash = canonical_hash(
            {
                "order_intent_id": event.order_intent_id,
                "state": event.state,
                "reason_code": event.reason_code,
                "data": event.event_data,
            }
        )
        now = event.occurred_at.astimezone(UTC)
        with self._factory.begin() as session:
            _advisory_lock(session, f"idempotency:intent-event:{event.idempotency_key}")
            _advisory_lock(session, f"intent:{event.order_intent_id}")
            replay = (
                session.execute(
                    text(
                        "SELECT id, event_hash FROM order_intent_events "
                        "WHERE idempotency_key = :key"
                    ),
                    {"key": event.idempotency_key},
                )
                .mappings()
                .one_or_none()
            )
            if replay is not None:
                if replay["event_hash"] != event_hash:
                    raise PersistenceConflict("Intent event idempotency key changed content.")
                return PersistResult(replay["id"], False)
            latest = (
                session.execute(
                    text(
                        """
                    SELECT state, event_version FROM order_intent_events
                    WHERE order_intent_id = :intent_id
                    ORDER BY event_version DESC LIMIT 1
                    """
                    ),
                    {"intent_id": event.order_intent_id},
                )
                .mappings()
                .one_or_none()
            )
            if latest is None:
                base_state = session.execute(
                    text("SELECT state FROM order_intents WHERE id = :intent_id"),
                    {"intent_id": event.order_intent_id},
                ).scalar_one()
                previous_state, version = str(base_state), 0
            else:
                previous_state, version = str(latest["state"]), int(latest["event_version"])
            validate_intent_transition(previous_state, event.state)
            record_id = stable_id(f"intent-event:{event.idempotency_key}")
            session.execute(
                text(
                    """
                    INSERT INTO order_intent_events
                      (id, order_intent_id, event_version, state, reason_code, event_hash,
                       event_data, idempotency_key, occurred_at)
                    VALUES (:id, :intent_id, :version, :state, :reason_code, :event_hash,
                            CAST(:event_data AS jsonb), :key, :occurred_at)
                    """
                ),
                {
                    "id": record_id,
                    "intent_id": event.order_intent_id,
                    "version": version + 1,
                    "state": event.state,
                    "reason_code": event.reason_code,
                    "event_hash": event_hash,
                    "event_data": canonical_json(event.event_data),
                    "key": event.idempotency_key,
                    "occurred_at": now,
                },
            )
            _append_audit(
                session,
                entity_type="order_intent",
                entity_id=event.order_intent_id,
                action="PAPER_ORDER_INTENT_STATE_RECORDED",
                idempotency_key=f"paper-intent-state:{event.idempotency_key}",
                data={
                    "previous_state": previous_state,
                    "state": event.state,
                    "reason_code": event.reason_code,
                },
                occurred_at=now,
            )
            return PersistResult(record_id, True)

    def prepare_attempt(self, draft: OrderAttemptDraft) -> PersistResult:
        request_hash = canonical_hash(
            {
                "order_intent_id": draft.order_intent_id,
                "attempt_number": draft.attempt_number,
                "client_order_id": draft.client_order_id,
                "request_snapshot": draft.request_snapshot,
            }
        )
        record_id = stable_id(f"paper-attempt:{draft.idempotency_key}")
        now = draft.prepared_at.astimezone(UTC)
        with self._factory.begin() as session:
            _advisory_lock(session, f"idempotency:attempt:{draft.idempotency_key}")
            _advisory_lock(session, f"intent-attempt:{draft.order_intent_id}")
            replay = (
                session.execute(
                    text(
                        "SELECT id, request_hash FROM paper_order_attempts "
                        "WHERE idempotency_key = :key"
                    ),
                    {"key": draft.idempotency_key},
                )
                .mappings()
                .one_or_none()
            )
            if replay is not None:
                if replay["request_hash"] != request_hash:
                    raise PersistenceConflict("Attempt idempotency key changed request content.")
                return PersistResult(replay["id"], False)
            unresolved = session.execute(
                text(
                    """
                    SELECT 1
                    FROM paper_order_attempts attempt
                    JOIN paper_order_attempt_events unknown_event
                      ON unknown_event.attempt_id = attempt.id
                     AND unknown_event.event_type = 'UNKNOWN'
                    WHERE attempt.order_intent_id = :intent_id
                      AND NOT EXISTS (
                        SELECT 1 FROM paper_order_attempt_events resolution
                        WHERE resolution.attempt_id = attempt.id
                          AND resolution.event_sequence > unknown_event.event_sequence
                          AND resolution.event_type IN (
                            'ACKNOWLEDGED', 'REJECTED', 'LOOKUP_CONFIRMED_ORDER',
                            'LOOKUP_CONFIRMED_ABSENT'
                          )
                      )
                    LIMIT 1
                    """
                ),
                {"intent_id": draft.order_intent_id},
            ).scalar_one_or_none()
            if unresolved is not None:
                raise UnresolvedSubmission(
                    "A prior Paper submission is UNKNOWN; reconcile it before another attempt."
                )
            session.execute(
                text(
                    """
                    INSERT INTO paper_order_attempts
                      (id, order_intent_id, attempt_number, client_order_id, request_hash,
                       request_snapshot, idempotency_key, prepared_at)
                    VALUES (:id, :intent_id, :number, :client_order_id, :request_hash,
                            CAST(:snapshot AS jsonb), :key, :prepared_at)
                    """
                ),
                {
                    "id": record_id,
                    "intent_id": draft.order_intent_id,
                    "number": draft.attempt_number,
                    "client_order_id": draft.client_order_id,
                    "request_hash": request_hash,
                    "snapshot": canonical_json(draft.request_snapshot),
                    "key": draft.idempotency_key,
                    "prepared_at": now,
                },
            )
            _append_audit(
                session,
                entity_type="paper_order_attempt",
                entity_id=record_id,
                action="PAPER_ORDER_ATTEMPT_PREPARED",
                idempotency_key=f"paper-attempt:{draft.idempotency_key}",
                data={"attempt_number": draft.attempt_number, "request_hash": request_hash},
                occurred_at=now,
            )
            return PersistResult(record_id, True)

    def append_attempt_event(self, event: AttemptEvent) -> PersistResult:
        event_hash = canonical_hash(
            {
                "attempt_id": event.attempt_id,
                "type": event.event_type,
                "data": event.event_data,
            }
        )
        now = event.observed_at.astimezone(UTC)
        with self._factory.begin() as session:
            _advisory_lock(session, f"idempotency:attempt-event:{event.idempotency_key}")
            _advisory_lock(session, f"attempt:{event.attempt_id}")
            replay = (
                session.execute(
                    text(
                        "SELECT id, event_hash FROM paper_order_attempt_events "
                        "WHERE idempotency_key = :key"
                    ),
                    {"key": event.idempotency_key},
                )
                .mappings()
                .one_or_none()
            )
            if replay is not None:
                if replay["event_hash"] != event_hash:
                    raise PersistenceConflict("Attempt event idempotency key changed content.")
                return PersistResult(replay["id"], False)
            sequence = (
                int(
                    session.execute(
                        text(
                            "SELECT COALESCE(MAX(event_sequence), 0) "
                            "FROM paper_order_attempt_events WHERE attempt_id = :attempt_id"
                        ),
                        {"attempt_id": event.attempt_id},
                    ).scalar_one()
                )
                + 1
            )
            record_id = stable_id(f"attempt-event:{event.idempotency_key}")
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
                    "attempt_id": event.attempt_id,
                    "sequence": sequence,
                    "event_type": event.event_type,
                    "event_hash": event_hash,
                    "event_data": canonical_json(event.event_data),
                    "key": event.idempotency_key,
                    "observed_at": now,
                },
            )
            _append_audit(
                session,
                entity_type="paper_order_attempt",
                entity_id=event.attempt_id,
                action="PAPER_ORDER_ATTEMPT_EVENT_RECORDED",
                idempotency_key=f"paper-attempt-event:{event.idempotency_key}",
                data={"event_type": event.event_type, "event_sequence": sequence},
                occurred_at=now,
            )
            return PersistResult(record_id, True)

    def record_order_observation(self, observation: OrderObservation) -> PersistResult:
        canonical = _order_observation_content(observation)
        content_hash = canonical_hash(canonical)
        record_id = stable_id(
            f"order-observation:{observation.broker}:{observation.broker_order_id}:{content_hash}"
        )
        with self._factory.begin() as session:
            _advisory_lock(
                session, f"broker-order:{observation.broker}:{observation.broker_order_id}"
            )
            replay = session.execute(
                text(
                    """
                    SELECT id FROM paper_order_observations
                    WHERE broker = :broker AND broker_order_id = :broker_order_id
                      AND content_hash = :content_hash
                    """
                ),
                {
                    "broker": observation.broker,
                    "broker_order_id": observation.broker_order_id,
                    "content_hash": content_hash,
                },
            ).scalar_one_or_none()
            if replay is not None:
                return PersistResult(replay, False)
            latest = (
                session.execute(
                    text(
                        """
                    SELECT broker_updated_at, content_hash FROM paper_order_observations
                    WHERE broker = :broker AND broker_order_id = :broker_order_id
                    ORDER BY broker_updated_at DESC, observed_at DESC LIMIT 1
                    """
                    ),
                    {"broker": observation.broker, "broker_order_id": observation.broker_order_id},
                )
                .mappings()
                .one_or_none()
            )
            quality = "CURRENT"
            if latest is not None:
                latest_at = latest["broker_updated_at"]
                if observation.broker_updated_at < latest_at:
                    quality = "STALE"
                elif (
                    observation.broker_updated_at == latest_at
                    and latest["content_hash"] != content_hash
                ):
                    quality = "CONFLICT"
            session.execute(
                text(
                    """
                    INSERT INTO paper_order_observations
                      (id, order_intent_id, broker, broker_order_id, status, side, order_type,
                       requested_quantity, cumulative_filled_quantity, limit_price, stop_price,
                       broker_updated_at, observed_at, observation_quality, content_hash,
                       raw_snapshot)
                    VALUES (:id, :intent_id, :broker, :broker_order_id, :status, :side,
                            :order_type, :requested_quantity, :filled_quantity, :limit_price,
                            :stop_price, :broker_updated_at, :observed_at, :quality,
                            :content_hash, CAST(:raw_snapshot AS jsonb))
                    """
                ),
                {
                    "id": record_id,
                    "intent_id": observation.order_intent_id,
                    "broker": observation.broker,
                    "broker_order_id": observation.broker_order_id,
                    "status": observation.status,
                    "side": observation.side,
                    "order_type": observation.order_type,
                    "requested_quantity": observation.requested_quantity,
                    "filled_quantity": observation.cumulative_filled_quantity,
                    "limit_price": observation.limit_price,
                    "stop_price": observation.stop_price,
                    "broker_updated_at": observation.broker_updated_at.astimezone(UTC),
                    "observed_at": observation.observed_at.astimezone(UTC),
                    "quality": quality,
                    "content_hash": content_hash,
                    "raw_snapshot": canonical_json(observation.raw_snapshot),
                },
            )
            if observation.broker == "ALPACA_PAPER" and quality == "CURRENT":
                _append_terminal_observation_intent_fact(
                    session,
                    intent_id=observation.order_intent_id,
                    broker_order_id=observation.broker_order_id,
                    broker_status=observation.status,
                    observed_at=observation.observed_at,
                )
            _append_audit(
                session,
                entity_type="order_intent",
                entity_id=observation.order_intent_id,
                action="PAPER_BROKER_ORDER_OBSERVED",
                idempotency_key=f"paper-order-observation:{content_hash}",
                data={
                    "broker": observation.broker,
                    "broker_order_id": observation.broker_order_id,
                    "status": observation.status,
                    "quality": quality,
                    "content_hash": content_hash,
                },
                occurred_at=observation.observed_at.astimezone(UTC),
            )
            return PersistResult(record_id, True, conflict=quality == "CONFLICT")

    def record_fill(self, fill: FillObservation) -> PersistResult:
        content_hash = canonical_hash(_fill_content(fill))
        record_id = stable_id(f"fill:{fill.broker}:{fill.broker_fill_id}")
        with self._factory.begin() as session:
            _advisory_lock(session, f"broker-fill:{fill.broker}:{fill.broker_fill_id}")
            existing = (
                session.execute(
                    text(
                        """
                    SELECT id, content_hash FROM paper_fill_observations
                    WHERE broker = :broker AND broker_fill_id = :broker_fill_id
                    """
                    ),
                    {"broker": fill.broker, "broker_fill_id": fill.broker_fill_id},
                )
                .mappings()
                .one_or_none()
            )
            if existing is not None:
                if existing["content_hash"] == content_hash:
                    return PersistResult(existing["id"], False)
                _append_audit(
                    session,
                    entity_type="order_intent",
                    entity_id=fill.order_intent_id,
                    action="PAPER_FILL_CONFLICT_QUARANTINED",
                    idempotency_key=f"paper-fill-conflict:{fill.broker}:{fill.broker_fill_id}:{content_hash}",
                    data={"broker": fill.broker, "broker_fill_id": fill.broker_fill_id},
                    occurred_at=fill.observed_at.astimezone(UTC),
                )
                return PersistResult(existing["id"], False, conflict=True)
            session.execute(
                text(
                    """
                    INSERT INTO paper_fill_observations
                      (id, order_intent_id, broker, broker_order_id, broker_fill_id, quantity,
                       price, executed_at, observed_at, content_hash, raw_snapshot)
                    VALUES (:id, :intent_id, :broker, :broker_order_id, :broker_fill_id,
                            :quantity, :price, :executed_at, :observed_at, :content_hash,
                            CAST(:raw_snapshot AS jsonb))
                    """
                ),
                {
                    "id": record_id,
                    "intent_id": fill.order_intent_id,
                    "broker": fill.broker,
                    "broker_order_id": fill.broker_order_id,
                    "broker_fill_id": fill.broker_fill_id,
                    "quantity": fill.quantity,
                    "price": fill.price,
                    "executed_at": fill.executed_at.astimezone(UTC),
                    "observed_at": fill.observed_at.astimezone(UTC),
                    "content_hash": content_hash,
                    "raw_snapshot": canonical_json(fill.raw_snapshot),
                },
            )
            _append_audit(
                session,
                entity_type="order_intent",
                entity_id=fill.order_intent_id,
                action="PAPER_FILL_OBSERVED",
                idempotency_key=f"paper-fill:{fill.broker}:{fill.broker_fill_id}",
                data={"broker": fill.broker, "broker_fill_id": fill.broker_fill_id},
                occurred_at=fill.observed_at.astimezone(UTC),
            )
            return PersistResult(record_id, True)

    def record_position_snapshot(self, draft: PositionSnapshotDraft) -> PersistResult:
        snapshot_content = {
            "portfolio_id": draft.portfolio_id,
            "broker": draft.broker,
            "is_complete": draft.is_complete,
            "broker_observed_at": draft.broker_observed_at,
            "positions": sorted(
                (
                    {
                        "instrument_id": line.instrument_id,
                        "quantity": line.quantity,
                        "average_entry": line.average_entry,
                        "available_quantity": line.available_quantity,
                    }
                    for line in draft.positions
                ),
                key=lambda value: str(value["instrument_id"]),
            ),
            "raw_snapshot": draft.raw_snapshot,
        }
        content_hash = canonical_hash(snapshot_content)
        record_id = stable_id(
            f"position-snapshot:{draft.portfolio_id}:{draft.broker}:{content_hash}"
        )
        now = draft.ingested_at.astimezone(UTC)
        with self._factory.begin() as session:
            inserted = session.execute(
                text(
                    """
                    INSERT INTO paper_position_snapshots
                      (id, portfolio_id, broker, is_complete, broker_observed_at, ingested_at,
                       content_hash, raw_snapshot)
                    VALUES (:id, :portfolio_id, :broker, :is_complete, :broker_observed_at,
                            :ingested_at, :content_hash, CAST(:raw_snapshot AS jsonb))
                    ON CONFLICT (portfolio_id, broker, content_hash) DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "id": record_id,
                    "portfolio_id": draft.portfolio_id,
                    "broker": draft.broker,
                    "is_complete": draft.is_complete,
                    "broker_observed_at": draft.broker_observed_at.astimezone(UTC),
                    "ingested_at": now,
                    "content_hash": content_hash,
                    "raw_snapshot": canonical_json(draft.raw_snapshot),
                },
            ).scalar_one_or_none()
            if inserted is None:
                existing_id = session.execute(
                    text(
                        """
                        SELECT id FROM paper_position_snapshots
                        WHERE portfolio_id = :portfolio_id AND broker = :broker
                          AND content_hash = :content_hash
                        """
                    ),
                    {
                        "portfolio_id": draft.portfolio_id,
                        "broker": draft.broker,
                        "content_hash": content_hash,
                    },
                ).scalar_one()
                return PersistResult(existing_id, False)
            for line in draft.positions:
                session.execute(
                    text(
                        """
                        INSERT INTO paper_position_snapshot_items
                          (id, snapshot_id, instrument_id, quantity, average_entry,
                           available_quantity)
                        VALUES (:id, :snapshot_id, :instrument_id, :quantity, :average_entry,
                                :available_quantity)
                        """
                    ),
                    {
                        "id": stable_id(f"position-item:{record_id}:{line.instrument_id}"),
                        "snapshot_id": record_id,
                        "instrument_id": line.instrument_id,
                        "quantity": line.quantity,
                        "average_entry": line.average_entry,
                        "available_quantity": line.available_quantity,
                    },
                )
            _append_audit(
                session,
                entity_type="portfolio",
                entity_id=draft.portfolio_id,
                action="PAPER_POSITION_SNAPSHOT_RECORDED",
                idempotency_key=f"paper-position-snapshot:{content_hash}",
                data={
                    "broker": draft.broker,
                    "is_complete": draft.is_complete,
                    "position_count": len(draft.positions),
                    "content_hash": content_hash,
                },
                occurred_at=now,
            )
            return PersistResult(record_id, True)

    def record_reconciliation(self, record: PositionReconciliation) -> PersistResult:
        expected_hash = canonical_hash(record.expected_positions)
        record_hash = canonical_hash(
            {
                "portfolio_id": record.portfolio_id,
                "observed_snapshot_id": record.observed_snapshot_id,
                "status": record.status,
                "expected_hash": expected_hash,
                "discrepancies": record.discrepancies,
                "actions": record.actions,
            }
        )
        record_id = stable_id(f"reconciliation:{record.idempotency_key}")
        now = record.reconciled_at.astimezone(UTC)
        with self._factory.begin() as session:
            _advisory_lock(session, f"idempotency:reconciliation:{record.idempotency_key}")
            existing = (
                session.execute(
                    text(
                        """
                    SELECT id, record_hash FROM paper_position_reconciliations
                    WHERE idempotency_key = :key
                    """
                    ),
                    {"key": record.idempotency_key},
                )
                .mappings()
                .one_or_none()
            )
            if existing is not None:
                if existing["record_hash"] != record_hash:
                    raise PersistenceConflict("Reconciliation idempotency key changed content.")
                return PersistResult(existing["id"], False)
            snapshot = (
                session.execute(
                    text(
                        """
                    SELECT portfolio_id, is_complete FROM paper_position_snapshots
                    WHERE id = :snapshot_id
                    """
                    ),
                    {"snapshot_id": record.observed_snapshot_id},
                )
                .mappings()
                .one()
            )
            if snapshot["portfolio_id"] != record.portfolio_id:
                raise PersistenceConflict(
                    "Observed position snapshot belongs to a different portfolio."
                )
            if not snapshot["is_complete"] and record.status not in {
                "INCOMPLETE",
                "QUARANTINED",
            }:
                raise PersistenceConflict(
                    "An incomplete broker snapshot cannot produce a clear reconciliation."
                )
            session.execute(
                text(
                    """
                    INSERT INTO paper_position_reconciliations
                      (id, portfolio_id, observed_snapshot_id, status, expected_hash, record_hash,
                       expected_positions, discrepancies, actions, idempotency_key, reconciled_at)
                    VALUES (:id, :portfolio_id, :snapshot_id, :status, :expected_hash,
                            :record_hash, CAST(:expected AS jsonb),
                            CAST(:discrepancies AS jsonb), CAST(:actions AS jsonb), :key,
                            :reconciled_at)
                    """
                ),
                {
                    "id": record_id,
                    "portfolio_id": record.portfolio_id,
                    "snapshot_id": record.observed_snapshot_id,
                    "status": record.status,
                    "expected_hash": expected_hash,
                    "record_hash": record_hash,
                    "expected": canonical_json(record.expected_positions),
                    "discrepancies": canonical_json(record.discrepancies),
                    "actions": canonical_json(record.actions),
                    "key": record.idempotency_key,
                    "reconciled_at": now,
                },
            )
            _append_audit(
                session,
                entity_type="portfolio",
                entity_id=record.portfolio_id,
                action="PAPER_POSITION_RECONCILED",
                idempotency_key=f"paper-reconciliation:{record.idempotency_key}",
                data={"status": record.status, "record_hash": record_hash},
                occurred_at=now,
            )
            return PersistResult(record_id, True)

    def append_circuit_breaker_event(self, event: CircuitBreakerEvent) -> PersistResult:
        event_hash = canonical_hash(
            {
                "scope_type": event.scope_type,
                "scope_key": event.scope_key,
                "breaker_type": event.breaker_type,
                "state": event.state,
                "reason_code": event.reason_code,
                "evidence": event.evidence,
            }
        )
        record_id = stable_id(f"circuit-event:{event.idempotency_key}")
        scope = f"{event.scope_type}:{event.scope_key}:{event.breaker_type}"
        now = event.occurred_at.astimezone(UTC)
        with self._factory.begin() as session:
            _advisory_lock(session, f"idempotency:circuit:{event.idempotency_key}")
            _advisory_lock(session, f"circuit:{scope}")
            replay = (
                session.execute(
                    text(
                        "SELECT id, event_hash FROM circuit_breaker_events "
                        "WHERE idempotency_key = :key"
                    ),
                    {"key": event.idempotency_key},
                )
                .mappings()
                .one_or_none()
            )
            if replay is not None:
                if replay["event_hash"] != event_hash:
                    raise PersistenceConflict("Circuit-breaker idempotency key changed content.")
                return PersistResult(replay["id"], False)
            latest = (
                session.execute(
                    text(
                        """
                    SELECT state, event_version FROM circuit_breaker_events
                    WHERE scope_type = :scope_type AND scope_key = :scope_key
                      AND breaker_type = :breaker_type
                    ORDER BY event_version DESC LIMIT 1
                    """
                    ),
                    {
                        "scope_type": event.scope_type,
                        "scope_key": event.scope_key,
                        "breaker_type": event.breaker_type,
                    },
                )
                .mappings()
                .one_or_none()
            )
            previous = str(latest["state"]) if latest is not None else None
            version = int(latest["event_version"]) + 1 if latest is not None else 1
            validate_circuit_transition(previous, event.state)
            session.execute(
                text(
                    """
                    INSERT INTO circuit_breaker_events
                      (id, scope_type, scope_key, breaker_type, event_version, state,
                       reason_code, event_hash, evidence, idempotency_key, occurred_at)
                    VALUES (:id, :scope_type, :scope_key, :breaker_type, :version, :state,
                            :reason_code, :event_hash, CAST(:evidence AS jsonb), :key,
                            :occurred_at)
                    """
                ),
                {
                    "id": record_id,
                    "scope_type": event.scope_type,
                    "scope_key": event.scope_key,
                    "breaker_type": event.breaker_type,
                    "version": version,
                    "state": event.state,
                    "reason_code": event.reason_code,
                    "event_hash": event_hash,
                    "evidence": canonical_json(event.evidence),
                    "key": event.idempotency_key,
                    "occurred_at": now,
                },
            )
            _append_audit(
                session,
                entity_type="circuit_breaker",
                entity_id=record_id,
                action="PAPER_CIRCUIT_BREAKER_STATE_RECORDED",
                idempotency_key=f"paper-circuit:{event.idempotency_key}",
                data={
                    "scope": scope,
                    "previous_state": previous,
                    "state": event.state,
                    "reason_code": event.reason_code,
                },
                occurred_at=now,
            )
            return PersistResult(record_id, True)

    def get_circuit_breaker_state(
        self, *, scope_type: str, scope_key: str, breaker_type: str
    ) -> CircuitBreakerState | None:
        with self._factory() as session:
            row = (
                session.execute(
                    text(
                        """
                    SELECT state, reason_code, event_version, occurred_at
                    FROM circuit_breaker_events
                    WHERE scope_type = :scope_type AND scope_key = :scope_key
                      AND breaker_type = :breaker_type
                    ORDER BY event_version DESC LIMIT 1
                    """
                    ),
                    {
                        "scope_type": scope_type,
                        "scope_key": scope_key,
                        "breaker_type": breaker_type,
                    },
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return None
        return CircuitBreakerState(
            state=str(row["state"]),
            reason_code=str(row["reason_code"]),
            event_version=int(row["event_version"]),
            occurred_at=row["occurred_at"],
        )


def validate_intent_transition(previous: str, requested: str) -> None:
    if previous not in INTENT_TRANSITIONS or requested not in INTENT_TRANSITIONS:
        raise ValueError("Unknown order-intent state.")
    if requested not in INTENT_TRANSITIONS[previous]:
        raise ValueError(f"Invalid order-intent transition: {previous} -> {requested}")


def validate_circuit_transition(previous: str | None, requested: str) -> None:
    if requested not in CIRCUIT_STATES:
        raise ValueError("Unknown circuit-breaker state.")
    if previous is None:
        if requested not in {"OPEN", "CLOSED"}:
            raise ValueError("A circuit breaker must start OPEN or CLOSED.")
        return
    allowed = {
        "OPEN": {"HALF_OPEN", "CLOSED"},
        "HALF_OPEN": {"OPEN", "CLOSED"},
        "CLOSED": {"OPEN"},
    }
    if requested not in allowed[previous]:
        raise ValueError(f"Invalid circuit-breaker transition: {previous} -> {requested}")


def canonical_json(value: object) -> str:
    return json.dumps(_json_safe(value), sort_keys=True, separators=(",", ":"))


def canonical_hash(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _checkpoint_recent_order_semantics(
    row: Mapping[Any, Any], expected_hash: str
) -> tuple[PaperOrderSemanticIdentity, ...] | None:
    """Recompute the immutable current-broker snapshot commitment at claim time."""
    snapshot = row.get("recent_order_semantic_snapshot")
    observed_at = row.get("checkpoint_broker_observed_at")
    stored_hash = row.get("recent_order_semantic_snapshot_hash")
    if (
        row.get("checkpoint_broker") != "ALPACA_PAPER"
        or not isinstance(snapshot, list)
        or not isinstance(observed_at, datetime)
        or observed_at.tzinfo is None
        or observed_at.utcoffset() is None
        or stored_hash != expected_hash
    ):
        return None
    if (
        canonical_hash(
            {
                "broker": "ALPACA_PAPER",
                "broker_observed_at": observed_at,
                "orders": tuple(snapshot),
            }
        )
        != expected_hash
    ):
        return None
    required_fields = {
        "broker_order_id",
        "client_order_id",
        "symbol",
        "quantity",
        "filled_quantity",
        "side",
        "order_type",
        "time_in_force",
        "status",
        "limit_price",
        "stop_price",
    }
    try:
        identities = tuple(
            sorted(
                (
                    PaperOrderSemanticIdentity(
                        broker_order_id=str(item["broker_order_id"]),
                        client_order_id=str(item["client_order_id"]),
                        symbol=str(item["symbol"]),
                        quantity=Decimal(str(item["quantity"])),
                        filled_quantity=Decimal(str(item["filled_quantity"])),
                        side=PaperOrderSide(str(item["side"])),
                        order_type=str(item["order_type"]),
                        time_in_force=str(item["time_in_force"]),
                        status=str(item["status"]),
                        limit_price=_optional_decimal(item["limit_price"]),
                        stop_price=_optional_decimal(item["stop_price"]),
                    )
                    for item in snapshot
                    if isinstance(item, dict) and set(item) == required_fields
                ),
                key=lambda identity: identity.client_order_id,
            )
        )
    except (ArithmeticError, TypeError, ValueError):
        return None
    if len(identities) != len(snapshot):
        return None
    if len({item.client_order_id for item in identities}) != len(identities):
        return None
    if len({item.broker_order_id for item in identities}) != len(identities):
        return None
    try:
        if any(
            classify_order_status(item.status)
            not in {
                AlpacaOrderStatusClass.FILLED,
                AlpacaOrderStatusClass.TERMINAL_UNFILLED,
                AlpacaOrderStatusClass.REPLACED,
            }
            for item in identities
        ):
            return None
    except ValueError:
        return None
    return identities


def _checkpoint_open_order_semantics(
    row: Mapping[Any, Any],
) -> tuple[PaperOrderSemanticIdentity, ...] | None:
    snapshot = row.get("known_open_order_semantic_snapshot")
    if row.get("checkpoint_broker") != "ALPACA_PAPER" or not isinstance(snapshot, list):
        return None
    identities = _semantic_identities_from_snapshot(snapshot)
    if identities is None:
        return None
    terminal_classes = {
        AlpacaOrderStatusClass.FILLED,
        AlpacaOrderStatusClass.TERMINAL_UNFILLED,
        AlpacaOrderStatusClass.REPLACED,
    }
    try:
        if any(classify_order_status(item.status) in terminal_classes for item in identities):
            return None
    except ValueError:
        return None
    return identities


def _semantic_identities_from_snapshot(
    snapshot: list[object],
) -> tuple[PaperOrderSemanticIdentity, ...] | None:
    required_fields = {
        "broker_order_id",
        "client_order_id",
        "symbol",
        "quantity",
        "filled_quantity",
        "side",
        "order_type",
        "time_in_force",
        "status",
        "limit_price",
        "stop_price",
    }
    try:
        identities = tuple(
            sorted(
                (
                    PaperOrderSemanticIdentity(
                        broker_order_id=str(item["broker_order_id"]),
                        client_order_id=str(item["client_order_id"]),
                        symbol=str(item["symbol"]),
                        quantity=Decimal(str(item["quantity"])),
                        filled_quantity=Decimal(str(item["filled_quantity"])),
                        side=PaperOrderSide(str(item["side"])),
                        order_type=str(item["order_type"]),
                        time_in_force=str(item["time_in_force"]),
                        status=str(item["status"]),
                        limit_price=_optional_decimal(item["limit_price"]),
                        stop_price=_optional_decimal(item["stop_price"]),
                    )
                    for item in snapshot
                    if isinstance(item, dict) and set(item) == required_fields
                ),
                key=lambda identity: identity.client_order_id,
            )
        )
    except (ArithmeticError, TypeError, ValueError):
        return None
    if (
        len(identities) != len(snapshot)
        or len({item.client_order_id for item in identities}) != len(identities)
        or len({item.broker_order_id for item in identities}) != len(identities)
    ):
        return None
    return identities


def _validate_portfolio_claim(
    row: RowMapping,
    plan: PaperTradePlan,
    commitment: PortfolioCommitment,
) -> None:
    try:
        equity = Decimal(row["checkpoint_equity"])
        cash = Decimal(row["checkpoint_cash"])
        buying_power = Decimal(row["checkpoint_buying_power"])
        signal_session = str(row["signal_session"])
    except (ArithmeticError, KeyError, TypeError, ValueError) as error:
        raise PersistenceConflict("Portfolio claim account facts are invalid.") from error
    if (
        plan.portfolio_policy_version != CHAMPION_PORTFOLIO_POLICY_VERSION
        or commitment.active_plan_count >= MAX_ACTIVE_OR_PENDING_POSITIONS
        or plan.symbol in commitment.symbols
        or commitment.signal_sessions
        and any(value != signal_session for value in commitment.signal_sessions)
        or commitment.planned_risk + plan.planned_risk
        > equity * MAX_PORTFOLIO_PLANNED_RISK_FRACTION
        or commitment.maximum_notional + plan.maximum_notional
        > equity * MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION
        or cash < plan.maximum_notional
        or buying_power < plan.maximum_notional
    ):
        raise PersistenceConflict("Triggered ENTRY violates the Paper research portfolio policy.")


def stable_id(name: str) -> uuid.UUID:
    return uuid.uuid5(NAMESPACE, name)


def entry_intent_idempotency_key(decision_hash: str) -> str:
    _decision_hash(decision_hash)
    return f"paper-entry:{decision_hash}"


def entry_client_order_id(decision_hash: str) -> str:
    return client_order_id_for(entry_intent_idempotency_key(decision_hash))


def _intent_request_hash(
    *,
    trade_plan_id: uuid.UUID,
    purpose: str,
    client_order_id: str | None,
    request_snapshot: Mapping[str, object],
) -> str:
    return canonical_hash(
        {
            "trade_plan_id": trade_plan_id,
            "purpose": purpose,
            "client_order_id": client_order_id,
            "request_snapshot": request_snapshot,
        }
    )


def _claimable_plan(row: RowMapping) -> ClaimableEntryPlan:
    try:
        plan = _hydrate_paper_trade_plan(row)
        claimable = ClaimableEntryPlan(
            trade_plan_id=row["id"],
            decision_hash=str(row["decision_hash"]),
            quantity=int(row["quantity"]),
            entry_trigger=Decimal(row["entry_trigger"]),
            maximum_entry=Decimal(row["maximum_entry"]),
            initial_stop=Decimal(row["initial_stop"]),
            valid_from=row["valid_from"],
            expires_at=row["expires_at"],
            published_at=row["published_at"],
            paper_trade_plan=plan,
            checkpoint_id=row["checkpoint_id"],
        )
    except (KeyError, TypeError, ValueError) as error:
        raise PersistenceConflict("Stored Paper Trade Plan snapshot is invalid.") from error
    _validate_hydrated_plan_columns(row, plan)
    return claimable


def _pending_plan(row: RowMapping) -> PendingEntryPlan:
    try:
        plan = _hydrate_paper_trade_plan(row)
        pending = PendingEntryPlan(
            trade_plan_id=row["id"],
            decision_hash=str(row["decision_hash"]),
            published_at=row["published_at"],
            paper_trade_plan=plan,
        )
    except (KeyError, TypeError, ValueError) as error:
        raise PersistenceConflict("Stored Paper Trade Plan snapshot is invalid.") from error
    _validate_hydrated_plan_columns(row, plan)
    return pending


def _validate_hydrated_plan_columns(row: RowMapping, plan: PaperTradePlan) -> None:
    if (
        int(row["quantity"]) != plan.quantity
        or Decimal(row["entry_trigger"]) != plan.entry_trigger
        or Decimal(row["maximum_entry"]) != plan.maximum_entry
        or Decimal(row["initial_stop"]) != plan.initial_stop
        or row["valid_from"] != plan.valid_from
        or row["expires_at"] != plan.expires_at
    ):
        raise PersistenceConflict("Stored Paper Trade Plan columns conflict with its snapshot.")


def _hydrate_paper_trade_plan(row: RowMapping) -> PaperTradePlan:
    raw = row["decision_snapshot"]
    if not isinstance(raw, dict):
        raise TypeError("decision_snapshot must be an object")
    required = {
        "strategy_id",
        "strategy_version",
        "portfolio_policy_version",
        "portfolio",
        "symbol",
        "side",
        "effective_regime",
        "portfolio_equity",
        "settled_unreserved_cash",
        "risk_budget",
        "notional_cap",
        "sizing_risk_per_share",
        "quantity",
        "entry_order_type",
        "entry_trigger",
        "maximum_entry",
        "initial_stop",
        "pullback_low",
        "planned_risk",
        "maximum_notional",
        "valid_from",
        "expires_at",
        "exit_lifecycle",
        "setup_key",
        "decision_hash",
        "state",
    }
    if set(raw) != required:
        raise ValueError("decision_snapshot fields do not match the plan schema")
    decision_hash = str(raw["decision_hash"])
    _decision_hash(decision_hash)
    if decision_hash != str(row["decision_hash"]):
        raise ValueError("decision hash differs from the indexed column")
    decision_input = {
        key: value
        for key, value in raw.items()
        if key
        not in {
            "decision_hash",
            "state",
            "pullback_low",
            "planned_risk",
            "maximum_notional",
        }
    }
    if canonical_hash(decision_input) != decision_hash:
        raise ValueError("decision snapshot hash does not verify")
    if raw["symbol"] != row["symbol"]:
        raise ValueError("decision snapshot symbol differs from its instrument")
    lifecycle = raw["exit_lifecycle"]
    if not isinstance(lifecycle, dict):
        raise TypeError("exit_lifecycle must be an object")
    plan = PaperTradePlan(
        strategy_id=str(raw["strategy_id"]),
        strategy_version=str(raw["strategy_version"]),
        portfolio_policy_version=str(raw["portfolio_policy_version"]),
        portfolio=str(raw["portfolio"]),
        symbol=str(raw["symbol"]),
        side=str(raw["side"]),
        effective_regime=Regime(str(raw["effective_regime"])),
        portfolio_equity=Decimal(str(raw["portfolio_equity"])),
        settled_unreserved_cash=Decimal(str(raw["settled_unreserved_cash"])),
        risk_budget=Decimal(str(raw["risk_budget"])),
        notional_cap=Decimal(str(raw["notional_cap"])),
        sizing_risk_per_share=Decimal(str(raw["sizing_risk_per_share"])),
        quantity=int(raw["quantity"]),
        entry_order_type=str(raw["entry_order_type"]),
        entry_trigger=Decimal(str(raw["entry_trigger"])),
        maximum_entry=Decimal(str(raw["maximum_entry"])),
        initial_stop=Decimal(str(raw["initial_stop"])),
        pullback_low=Decimal(str(raw["pullback_low"])),
        planned_risk=Decimal(str(raw["planned_risk"])),
        maximum_notional=Decimal(str(raw["maximum_notional"])),
        valid_from=datetime.fromisoformat(str(raw["valid_from"])),
        expires_at=datetime.fromisoformat(str(raw["expires_at"])),
        exit_lifecycle=ExitLifecycle(**lifecycle),
        setup_key=str(raw["setup_key"]),
        decision_hash=decision_hash,
        state=str(raw["state"]),
    )
    _aware(plan.valid_from, "valid_from")
    _aware(plan.expires_at, "expires_at")
    if (
        plan.portfolio != "CHAMPION_PAPER"
        or plan.portfolio_policy_version != CHAMPION_PORTFOLIO_POLICY_VERSION
        or plan.side != "BUY_LONG"
        or plan.entry_order_type != "BOUNDED_MARKETABLE_LIMIT"
        or plan.state != "PUBLISHED_NO_SUBMISSION"
        or plan.pullback_low != Decimal(plan.exit_lifecycle.pullback_low)
        or plan.initial_stop != Decimal(plan.exit_lifecycle.initial_stop)
        or plan.planned_risk != Decimal(plan.quantity) * (plan.maximum_entry - plan.initial_stop)
        or plan.maximum_notional != Decimal(plan.quantity) * plan.maximum_entry
    ):
        raise ValueError("decision snapshot violates the Paper execution policy")
    return plan


def _paper_execution_snapshot(execution: PaperExecution) -> dict[str, object]:
    return {
        "setup_key": execution.setup_key,
        "plan_decision_hash": execution.plan_decision_hash,
        "client_order_id": execution.client_order_id,
        "requested_quantity": execution.requested_quantity,
        "state": execution.state,
        "submission_requested": execution.submission_requested,
        "broker_order_id": execution.broker_order_id,
        "filled_quantity": execution.filled_quantity,
        "protected_quantity": execution.protected_quantity,
        "cancel_requested": execution.cancel_requested,
        "risk_increase_frozen": execution.risk_increase_frozen,
        "last_broker_observed_at": execution.last_broker_observed_at,
        "last_broker_status": execution.last_broker_status,
        "discrepancy_codes": execution.discrepancy_codes,
    }


def _validate_initial_execution(plan: PaperTradePlan, execution: PaperExecution) -> None:
    if (
        execution.setup_key != plan.setup_key
        or execution.plan_decision_hash != plan.decision_hash
        or execution.client_order_id != entry_client_order_id(plan.decision_hash)
        or execution.requested_quantity != plan.quantity
        or execution.state is not PaperExecutionState.PUBLISHED
        or execution.submission_requested
        or execution.broker_order_id is not None
        or execution.filled_quantity != 0
        or execution.protected_quantity != 0
        or execution.cancel_requested
        or execution.risk_increase_frozen
        or execution.last_broker_observed_at is not None
        or execution.last_broker_status is not None
        or execution.discrepancy_codes
    ):
        raise PersistenceConflict(
            "Initial Paper execution is not the pristine state for this Trade Plan."
        )


def _hydrate_paper_execution(
    raw: object, execution_hash: str, plan: PaperTradePlan
) -> PaperExecution:
    if not isinstance(raw, dict):
        raise PersistenceConflict("Stored Paper execution snapshot is missing or invalid.")
    required = {
        "setup_key",
        "plan_decision_hash",
        "client_order_id",
        "requested_quantity",
        "state",
        "submission_requested",
        "broker_order_id",
        "filled_quantity",
        "protected_quantity",
        "cancel_requested",
        "risk_increase_frozen",
        "last_broker_observed_at",
        "last_broker_status",
        "discrepancy_codes",
    }
    if set(raw) != required or canonical_hash(raw) != execution_hash:
        raise PersistenceConflict("Stored Paper execution snapshot does not verify.")
    try:
        observed_at = (
            datetime.fromisoformat(str(raw["last_broker_observed_at"]))
            if raw["last_broker_observed_at"] is not None
            else None
        )
        if observed_at is not None:
            _aware(observed_at, "last_broker_observed_at")
        status = (
            BrokerOrderStatus(str(raw["last_broker_status"]))
            if raw["last_broker_status"] is not None
            else None
        )
        codes = raw["discrepancy_codes"]
        if not isinstance(codes, list | tuple) or not all(
            isinstance(code, str) and code for code in codes
        ):
            raise ValueError("invalid discrepancy codes")
        execution = PaperExecution(
            setup_key=str(raw["setup_key"]),
            plan_decision_hash=str(raw["plan_decision_hash"]),
            client_order_id=str(raw["client_order_id"]),
            requested_quantity=int(raw["requested_quantity"]),
            state=PaperExecutionState(str(raw["state"])),
            submission_requested=_strict_bool(raw["submission_requested"]),
            broker_order_id=(
                str(raw["broker_order_id"]) if raw["broker_order_id"] is not None else None
            ),
            filled_quantity=int(raw["filled_quantity"]),
            protected_quantity=int(raw["protected_quantity"]),
            cancel_requested=_strict_bool(raw["cancel_requested"]),
            risk_increase_frozen=_strict_bool(raw["risk_increase_frozen"]),
            last_broker_observed_at=observed_at,
            last_broker_status=status,
            discrepancy_codes=tuple(codes),
        )
    except (TypeError, ValueError) as error:
        raise PersistenceConflict("Stored Paper execution snapshot is invalid.") from error
    if (
        execution.setup_key != plan.setup_key
        or execution.plan_decision_hash != plan.decision_hash
        or execution.client_order_id != entry_client_order_id(plan.decision_hash)
        or execution.requested_quantity != plan.quantity
        or not 0 <= execution.filled_quantity <= execution.requested_quantity
        or not 0 <= execution.protected_quantity <= execution.filled_quantity
    ):
        raise PersistenceConflict("Stored Paper execution conflicts with its Trade Plan.")
    return execution


def _hydrate_execution_command(row: RowMapping) -> ExecutionCommand:
    raw = row["command_snapshot"]
    if not isinstance(raw, dict):
        raise PersistenceConflict("Stored dispatch command snapshot is invalid.")
    required = {
        "kind",
        "idempotency_key",
        "quantity",
        "maximum_limit_price",
        "broker_order_id",
        "order_type",
        "time_in_force",
        "order_class",
        "protective_stop_price",
        "lookup_client_order_id",
    }
    if set(raw) != required or canonical_hash(raw) != str(row["command_hash"]):
        raise PersistenceConflict("Stored dispatch command snapshot does not verify.")
    try:
        command = ExecutionCommand(
            kind=CommandKind(str(raw["kind"])),
            idempotency_key=str(raw["idempotency_key"]),
            quantity=int(raw["quantity"]),
            maximum_limit_price=_optional_decimal(raw["maximum_limit_price"]),
            broker_order_id=_optional_string(raw["broker_order_id"]),
            order_type=_optional_string(raw["order_type"]),
            time_in_force=_optional_string(raw["time_in_force"]),
            order_class=_optional_string(raw["order_class"]),
            protective_stop_price=_optional_decimal(raw["protective_stop_price"]),
            lookup_client_order_id=_optional_string(raw["lookup_client_order_id"]),
        )
        attempt_id = uuid.UUID(str(row["attempt_id"]))
        attempt_number = int(row["attempt_number"])
    except (TypeError, ValueError) as error:
        raise PersistenceConflict("Stored dispatch command snapshot is invalid.") from error
    if (
        command.idempotency_key != str(row["idempotency_key"])
        or command.kind.value != str(row["command_kind"])
        or command.quantity <= 0
        or attempt_id.int == 0
        or attempt_number != 1
        or str(row["attempt_client_order_id"]) != client_order_id_for(command.idempotency_key)
    ):
        raise PersistenceConflict("Stored dispatch columns conflict with its command.")
    return command


def _outstanding_dispatch(row: RowMapping) -> OutstandingDispatch:
    command = _hydrate_execution_command(row)
    latest = str(row["latest_attempt_event"]) if row["latest_attempt_event"] else None
    outbox_state = str(row["outbox_state"])
    if latest is None:
        if outbox_state != "PENDING":
            raise PersistenceConflict(
                "Dispatch without an attempt event is not in the durable PENDING state."
            )
        should_dispatch, requires_lookup = True, False
    elif latest in {"SENT", "UNKNOWN", "ERROR"}:
        should_dispatch, requires_lookup = False, True
    else:
        raise PersistenceConflict("Outstanding dispatch has an unsupported attempt event.")
    return OutstandingDispatch(
        dispatch_id=row["dispatch_id"],
        order_intent_id=row["order_intent_id"],
        purpose=str(row["purpose"]),
        command=command,
        attempt_id=row["attempt_id"],
        attempt_number=int(row["attempt_number"]),
        latest_attempt_event=latest,
        outbox_state=outbox_state,
        should_dispatch=should_dispatch,
        requires_lookup=requires_lookup,
    )


def _insert_terminal_intent_event(
    session: Session,
    *,
    intent_id: uuid.UUID,
    version: int,
    state: str,
    reason_code: str,
    occurred_at: datetime,
) -> None:
    key = f"intent-terminal:{intent_id}:{state}"
    data = {"reason_code": reason_code}
    session.execute(
        text(
            """
            INSERT INTO order_intent_events
              (id, order_intent_id, event_version, state, reason_code, event_hash,
               event_data, idempotency_key, occurred_at)
            VALUES (:id, :intent_id, :version, :state, :reason_code, :event_hash,
                    CAST(:data AS jsonb), :key, :occurred_at)
            ON CONFLICT (idempotency_key) DO NOTHING
            """
        ),
        {
            "id": stable_id(key),
            "intent_id": intent_id,
            "version": version,
            "state": state,
            "reason_code": reason_code,
            "event_hash": canonical_hash(
                {"intent_id": intent_id, "state": state, "reason_code": reason_code}
            ),
            "data": canonical_json(data),
            "key": key,
            "occurred_at": occurred_at,
        },
    )


def _append_terminal_observation_intent_fact(
    session: Session,
    *,
    intent_id: uuid.UUID,
    broker_order_id: str,
    broker_status: str,
    observed_at: datetime,
) -> None:
    status_class = classify_order_status(broker_status)
    if status_class is AlpacaOrderStatusClass.FILLED:
        target = "FILLED"
    elif status_class in {
        AlpacaOrderStatusClass.TERMINAL_UNFILLED,
        AlpacaOrderStatusClass.REPLACED,
    }:
        normalized = broker_status.strip().lower()
        target = (
            "REJECTED"
            if normalized == "rejected"
            else "EXPIRED"
            if normalized == "expired"
            else "CANCELED"
        )
    else:
        return
    row = (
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
    current = str(row["state"])
    version = int(row["event_version"])
    if current in {target, "CLOSED"} or (
        current in {"PROTECTED", "QUARANTINED"} and target == "FILLED"
    ):
        return
    path = (
        ("ACKNOWLEDGED", target)
        if current in {"SUBMITTING", "UNKNOWN"} and target in {"FILLED", "CANCELED", "EXPIRED"}
        else (target,)
    )
    for state in path:
        validate_intent_transition(current, state)
        version += 1
        data = {
            "broker": "ALPACA_PAPER",
            "broker_order_id": broker_order_id,
            "broker_status": broker_status,
        }
        key = f"broker-terminal-observation:{intent_id}:{state}:{broker_order_id}"
        event_hash = canonical_hash(
            {
                "order_intent_id": intent_id,
                "state": state,
                "reason_code": "BROKER_TERMINAL_ORDER_OBSERVED",
                "data": data,
            }
        )
        session.execute(
            text(
                """
                INSERT INTO order_intent_events
                  (id, order_intent_id, event_version, state, reason_code,
                   event_hash, event_data, idempotency_key, occurred_at)
                VALUES (:id, :intent_id, :version, :state, :reason_code,
                        :event_hash, CAST(:data AS jsonb), :key, :occurred_at)
                ON CONFLICT (idempotency_key) DO NOTHING
                """
            ),
            {
                "id": stable_id(key),
                "intent_id": intent_id,
                "version": version,
                "state": state,
                "reason_code": "BROKER_TERMINAL_ORDER_OBSERVED",
                "event_hash": event_hash,
                "data": canonical_json(data),
                "key": key,
                "occurred_at": observed_at.astimezone(UTC),
            },
        )
        current = state


def _strict_bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("boolean field is not a boolean")
    return value


def _optional_string(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("optional string field is not a string")
    return value


def _optional_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("decimal field is not finite")
    return result


def _recovery_state(row: RowMapping) -> IntentRecoveryState:
    return IntentRecoveryState(
        order_intent_id=row["order_intent_id"],
        trade_plan_id=row["trade_plan_id"],
        idempotency_key=str(row["idempotency_key"]),
        client_order_id=(
            str(row["client_order_id"]) if row["client_order_id"] is not None else None
        ),
        created_at=row["created_at"],
        latest_state=str(row["latest_state"]),
        state_version=int(row["state_version"]),
        latest_attempt_id=row["latest_attempt_id"],
        latest_attempt_number=(
            int(row["latest_attempt_number"]) if row["latest_attempt_number"] is not None else None
        ),
        latest_attempt_event=(
            str(row["latest_attempt_event"]) if row["latest_attempt_event"] is not None else None
        ),
        has_unresolved_unknown=bool(row["has_unresolved_unknown"]),
    )


def _order_observation_content(observation: OrderObservation) -> dict[str, object]:
    return {
        "order_intent_id": observation.order_intent_id,
        "broker": observation.broker,
        "broker_order_id": observation.broker_order_id,
        "status": observation.status,
        "side": observation.side,
        "order_type": observation.order_type,
        "requested_quantity": observation.requested_quantity,
        "cumulative_filled_quantity": observation.cumulative_filled_quantity,
        "limit_price": observation.limit_price,
        "stop_price": observation.stop_price,
        "broker_updated_at": observation.broker_updated_at,
        "raw_snapshot": observation.raw_snapshot,
    }


def _known_terminal_recent_orders_from_session(
    session: Session,
    *,
    portfolio_id: uuid.UUID,
    observed_after: datetime,
    observed_through: datetime,
    limit: int,
) -> KnownTerminalRecentOrders:
    codes: list[str] = []
    portfolio = (
        session.execute(
            text(
                "SELECT portfolio_key, environment, broker, execution_mode "
                "FROM portfolios WHERE id = :portfolio_id"
            ),
            {"portfolio_id": portfolio_id},
        )
        .mappings()
        .one_or_none()
    )
    if portfolio is None or (
        str(portfolio["portfolio_key"]) != "CHAMPION_PAPER"
        or str(portfolio["environment"]) != "PAPER"
        or str(portfolio["broker"]) != "ALPACA_PAPER"
        or str(portfolio["execution_mode"]) != "JOURNAL_FIRST"
    ):
        codes.append("PAPER_PORTFOLIO_POLICY_INVALID")
        rows: list[RowMapping] = []
    else:
        rows = list(
            session.execute(
                text(KNOWN_TERMINAL_RECENT_ORDERS_SQL),
                {
                    "portfolio_id": portfolio_id,
                    "observed_after": observed_after.astimezone(UTC),
                    "observed_through": observed_through.astimezone(UTC),
                    "row_limit": limit + 1,
                },
            )
            .mappings()
            .all()
        )
    return _known_terminal_recent_orders_from_rows(
        portfolio_id=portfolio_id,
        observed_after=observed_after,
        observed_through=observed_through,
        limit=limit,
        rows=rows,
        initial_codes=tuple(codes),
    )


def _portfolio_commitment_from_session(
    session: Session, *, portfolio_id: uuid.UUID
) -> PortfolioCommitment:
    """Verify the latest immutable exit state for every active Champion plan."""
    codes: list[str] = []
    portfolio = (
        session.execute(
            text(
                "SELECT portfolio_key, environment, broker, execution_mode, policy_version "
                "FROM portfolios WHERE id = :portfolio_id"
            ),
            {"portfolio_id": portfolio_id},
        )
        .mappings()
        .one_or_none()
    )
    if portfolio is None or (
        str(portfolio["portfolio_key"]) != "CHAMPION_PAPER"
        or str(portfolio["environment"]) != "PAPER"
        or str(portfolio["broker"]) != "ALPACA_PAPER"
        or str(portfolio["execution_mode"]) != "JOURNAL_FIRST"
        or str(portfolio["policy_version"]) != CHAMPION_PORTFOLIO_POLICY_VERSION
    ):
        codes.append("PAPER_PORTFOLIO_POLICY_INVALID")
        rows: list[RowMapping] = []
    else:
        rows = list(session.execute(text(PORTFOLIO_COMMITMENT_SQL)).mappings().all())
    if len(rows) > MAX_ACTIVE_OR_PENDING_POSITIONS:
        codes.append("PORTFOLIO_ACTIVE_PLAN_LIMIT_EXCEEDED")

    positions: dict[uuid.UUID, Decimal] = {}
    identities: list[tuple[str, str, str]] = []
    planned_risk = Decimal("0")
    maximum_notional = Decimal("0")
    evidence: list[dict[str, object]] = []
    required_exit_fields = {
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
    for row in rows:
        try:
            plan = _hydrate_paper_trade_plan(row)
            _validate_hydrated_plan_columns(row, plan)
            exit_snapshot = row["exit_snapshot"]
            if (
                plan.portfolio_policy_version != CHAMPION_PORTFOLIO_POLICY_VERSION
                or str(row["state"]) != "ACTIVE"
                or not isinstance(exit_snapshot, dict)
                or set(exit_snapshot) != required_exit_fields
                or canonical_hash(exit_snapshot) != str(row["exit_hash"])
                or str(exit_snapshot["plan_decision_hash"]) != plan.decision_hash
                or str(exit_snapshot["symbol"]) != plan.symbol
                or str(exit_snapshot["phase"]) != str(row["exit_phase"])
                or str(row["exit_phase"]) in {"CLOSED", "QUARANTINED"}
                or int(row["exit_event_version"]) <= 0
            ):
                raise ValueError("active plan or exit snapshot does not verify")
            quantity_raw = exit_snapshot["last_broker_position_quantity"]
            observed_raw = exit_snapshot["last_observed_at"]
            if quantity_raw is None or observed_raw is None:
                raise ValueError("active exit lacks a broker position observation")
            quantity = Decimal(str(quantity_raw))
            if not quantity.is_finite() or quantity < 0 or quantity != quantity.to_integral_value():
                raise ValueError("active exit position quantity is invalid")
            observed_at = datetime.fromisoformat(str(observed_raw))
            _aware(observed_at, "last_observed_at")
            instrument_id = cast(uuid.UUID, row["instrument_id"])
            if instrument_id.int == 0:
                raise ValueError("active plan instrument is invalid")
            if quantity > 0:
                if instrument_id in positions:
                    raise ValueError("active positions contain a duplicate instrument")
                positions[instrument_id] = quantity
            signal_session = str(row["signal_session"])
            identities.append((plan.decision_hash, plan.symbol, signal_session))
            planned_risk += plan.planned_risk
            maximum_notional += plan.maximum_notional
            evidence.append(
                {
                    "decision_hash": plan.decision_hash,
                    "symbol": plan.symbol,
                    "signal_session": signal_session,
                    "instrument_id": instrument_id,
                    "planned_risk": plan.planned_risk,
                    "maximum_notional": plan.maximum_notional,
                    "exit_hash": row["exit_hash"],
                    "exit_phase": row["exit_phase"],
                    "last_broker_position_quantity": quantity,
                    "last_observed_at": observed_at,
                }
            )
        except (ArithmeticError, KeyError, TypeError, ValueError, PersistenceConflict):
            codes.append("PORTFOLIO_ACTIVE_PLAN_EVIDENCE_INVALID")

    if len(identities) != len(rows):
        codes.append("PORTFOLIO_ACTIVE_PLAN_SET_INCOMPLETE")
    decision_hashes = tuple(item[0] for item in identities)
    symbols = tuple(item[1] for item in identities)
    signal_sessions = tuple(item[2] for item in identities)
    if len(symbols) != len(set(symbols)):
        codes.append("PORTFOLIO_ACTIVE_SYMBOL_DUPLICATE")
    unique_codes = tuple(dict.fromkeys(codes))
    complete = not unique_codes
    snapshot_hash = canonical_hash(
        {
            "portfolio_id": portfolio_id,
            "policy_version": CHAMPION_PORTFOLIO_POLICY_VERSION,
            "positions": positions,
            "active_plans": tuple(evidence),
            "complete": complete,
            "discrepancy_codes": unique_codes,
        }
    )
    return PortfolioCommitment(
        portfolio_id=portfolio_id,
        positions=positions,
        active_plan_count=len(identities),
        decision_hashes=decision_hashes,
        symbols=symbols,
        signal_sessions=signal_sessions,
        planned_risk=planned_risk,
        maximum_notional=maximum_notional,
        complete=complete,
        snapshot_hash=snapshot_hash,
        discrepancy_codes=unique_codes,
    )


def _known_open_orders_from_session(
    session: Session,
    *,
    portfolio_id: uuid.UUID,
    observed_through: datetime,
    limit: int,
) -> KnownOpenOrders:
    codes: list[str] = []
    portfolio = (
        session.execute(
            text(
                "SELECT portfolio_key, environment, broker, execution_mode, policy_version "
                "FROM portfolios WHERE id = :portfolio_id"
            ),
            {"portfolio_id": portfolio_id},
        )
        .mappings()
        .one_or_none()
    )
    if portfolio is None or (
        str(portfolio["portfolio_key"]) != "CHAMPION_PAPER"
        or str(portfolio["environment"]) != "PAPER"
        or str(portfolio["broker"]) != "ALPACA_PAPER"
        or str(portfolio["execution_mode"]) != "JOURNAL_FIRST"
        or str(portfolio["policy_version"]) != CHAMPION_PORTFOLIO_POLICY_VERSION
    ):
        codes.append("PAPER_PORTFOLIO_POLICY_INVALID")
        rows: list[RowMapping] = []
    else:
        rows = list(
            session.execute(
                text(KNOWN_OPEN_ORDERS_SQL),
                {
                    "portfolio_id": portfolio_id,
                    "observed_after": datetime(1970, 1, 1, tzinfo=UTC),
                    "observed_through": observed_through.astimezone(UTC),
                    "row_limit": limit + 1,
                },
            )
            .mappings()
            .all()
        )
    verified_ids: list[str] = []
    verified_identities: list[PaperOrderSemanticIdentity] = []
    evidence_commitments: list[tuple[str, str]] = []
    if len(rows) > limit:
        codes.append("OPEN_ORDER_JOURNAL_SATURATED")
        rows = rows[:limit]
    for row in rows:
        row_codes = _known_open_order_codes(row)
        codes.extend(row_codes)
        if not row_codes:
            client_order_id = str(row["client_order_id"])
            verified_ids.append(client_order_id)
            verified_identities.append(_known_terminal_order_identity(row))
            evidence_commitments.append((client_order_id, _known_terminal_order_evidence_hash(row)))
    if len(verified_ids) != len(set(verified_ids)):
        codes.append("OPEN_ORDER_CLIENT_ID_DUPLICATE")
    ordered_ids = tuple(sorted(set(verified_ids)))
    unique_codes = tuple(dict.fromkeys(codes))
    complete = not unique_codes
    snapshot_hash = canonical_hash(
        {
            "portfolio_id": portfolio_id,
            "broker": "ALPACA_PAPER",
            "observed_through": observed_through,
            "limit": limit,
            "client_order_ids": ordered_ids,
            "evidence_commitments": tuple(sorted(evidence_commitments)),
            "complete": complete,
            "discrepancy_codes": unique_codes,
        }
    )
    return KnownOpenOrders(
        client_order_ids=ordered_ids,
        complete=complete,
        snapshot_hash=snapshot_hash,
        discrepancy_codes=unique_codes,
        identities=tuple(
            sorted(verified_identities, key=lambda identity: identity.client_order_id)
        ),
    )


def _known_terminal_recent_orders_from_rows(
    *,
    portfolio_id: uuid.UUID,
    observed_after: datetime,
    observed_through: datetime,
    limit: int,
    rows: list[RowMapping],
    initial_codes: tuple[str, ...] = (),
) -> KnownTerminalRecentOrders:
    """Verify one bounded SQL snapshot without weakening any evidence requirement."""
    codes = list(initial_codes)
    verified_ids: list[str] = []
    verified_identities: list[PaperOrderSemanticIdentity] = []
    evidence_commitments: list[tuple[str, str]] = []
    if len(rows) > limit:
        codes.append("RECENT_ORDER_JOURNAL_SATURATED")
        rows = rows[:limit]
    for row in rows:
        row_codes = _known_terminal_order_codes(row)
        codes.extend(row_codes)
        if not row_codes:
            verified_client_id = str(row["client_order_id"])
            verified_ids.append(verified_client_id)
            verified_identities.append(_known_terminal_order_identity(row))
            evidence_commitments.append(
                (verified_client_id, _known_terminal_order_evidence_hash(row))
            )
    if len(verified_ids) != len(set(verified_ids)):
        codes.append("RECENT_ORDER_CLIENT_ID_DUPLICATE")
    ordered_ids = tuple(sorted(set(verified_ids)))
    unique_codes = tuple(dict.fromkeys(codes))
    complete = not unique_codes
    snapshot_hash = canonical_hash(
        {
            "portfolio_id": portfolio_id,
            "broker": "ALPACA_PAPER",
            "observed_after": observed_after,
            "observed_through": observed_through,
            "limit": limit,
            "client_order_ids": ordered_ids,
            "evidence_commitments": tuple(sorted(evidence_commitments)),
            "complete": complete,
            "discrepancy_codes": unique_codes,
        }
    )
    return KnownTerminalRecentOrders(
        client_order_ids=ordered_ids,
        complete=complete,
        snapshot_hash=snapshot_hash,
        discrepancy_codes=unique_codes,
        identities=tuple(
            sorted(verified_identities, key=lambda identity: identity.client_order_id)
        ),
    )


def _known_terminal_order_identity(row: RowMapping) -> PaperOrderSemanticIdentity:
    return PaperOrderSemanticIdentity(
        broker_order_id=str(row["broker_order_id"]),
        client_order_id=str(row["client_order_id"]),
        symbol=str(row["plan_symbol"]),
        quantity=Decimal(row["requested_quantity"]),
        filled_quantity=Decimal(row["cumulative_filled_quantity"]),
        side=PaperOrderSide(str(row["broker_side"]).lower()),
        order_type=str(row["broker_order_type"]).lower(),
        time_in_force=str(row["raw_snapshot"]["time_in_force"]).lower(),
        status=str(row["broker_status"]).lower(),
        limit_price=_optional_decimal(row["limit_price"]),
        stop_price=_optional_decimal(row["stop_price"]),
    )


def _known_terminal_order_evidence_hash(row: RowMapping) -> str:
    return canonical_hash(
        {
            "client_order_id": row["client_order_id"],
            "intent_request_hash": row["intent_request_hash"],
            "latest_intent_hash": row["latest_intent_hash"],
            "latest_intent_version": row["latest_intent_version"],
            "intent_event_count": row["intent_event_count"],
            "attempt_id": row["attempt_id"],
            "attempt_request_hash": row["attempt_request_hash"],
            "latest_attempt_hash": row["latest_attempt_hash"],
            "latest_attempt_sequence": row["latest_attempt_sequence"],
            "attempt_event_count": row["attempt_event_count"],
            "broker_order_id": row["broker_order_id"],
            "broker_status": row["broker_status"],
            "broker_updated_at": row["broker_updated_at"],
            "observed_at": row["observed_at"],
            "observation_content_hash": row["content_hash"],
        }
    )


def _known_terminal_order_codes(row: RowMapping) -> tuple[str, ...]:
    return _known_order_codes(row, terminal=True)


def _known_open_order_codes(row: RowMapping) -> tuple[str, ...]:
    return _known_order_codes(row, terminal=False)


def _known_order_codes(row: RowMapping, *, terminal: bool) -> tuple[str, ...]:
    codes: list[str] = []
    client_order_id = row["client_order_id"]
    request_snapshot = row["intent_request_snapshot"]
    expected_intent_hash = canonical_hash(
        {
            "trade_plan_id": row["trade_plan_id"],
            "purpose": row["purpose"],
            "client_order_id": client_order_id,
            "request_snapshot": request_snapshot,
        }
    )
    if (
        not isinstance(client_order_id, str)
        or not client_order_id
        or len(client_order_id) > 48
        or not isinstance(request_snapshot, dict)
        or str(row["intent_request_hash"]) != expected_intent_hash
    ):
        codes.append("RECENT_ORDER_INTENT_CORRUPT")

    intent_data = row["latest_intent_data"]
    intent_version = row["latest_intent_version"]
    intent_count = row["intent_event_count"]
    if (
        intent_version is None
        or intent_count is None
        or int(intent_version) <= 0
        or int(intent_count) != int(intent_version)
        or not isinstance(intent_data, dict)
        or not _intent_event_hash_matches(row)
    ):
        codes.append("RECENT_ORDER_INTENT_HISTORY_INCOMPLETE")
    terminal_intent_states = {
        "CLOSED",
        "FILLED",
        "PROTECTED",
        "REJECTED",
        "EXPIRED",
        "CANCELED",
    }
    intent_is_terminal = str(row["latest_intent_state"]) in terminal_intent_states
    if intent_is_terminal is not terminal:
        codes.append(
            "RECENT_ORDER_INTENT_NOT_TERMINAL" if terminal else "OPEN_ORDER_INTENT_NOT_OPEN"
        )

    attempt_id = row["attempt_id"]
    attempt_snapshot = row["attempt_request_snapshot"]
    if (
        attempt_id is None
        or row["attempt_number"] is None
        or int(row["attempt_number"]) <= 0
        or row["attempt_client_order_id"] != client_order_id
        or not isinstance(attempt_snapshot, dict)
        or canonical_hash(attempt_snapshot) != str(row["attempt_request_hash"])
    ):
        codes.append("RECENT_ORDER_ATTEMPT_CORRUPT")
    attempt_sequence = row["latest_attempt_sequence"]
    attempt_count = row["attempt_event_count"]
    attempt_data = row["latest_attempt_data"]
    if (
        attempt_id is None
        or attempt_sequence is None
        or attempt_count is None
        or int(attempt_sequence) <= 0
        or int(attempt_count) != int(attempt_sequence)
        or not isinstance(attempt_data, dict)
        or not _attempt_event_hash_matches(row)
    ):
        codes.append("RECENT_ORDER_ATTEMPT_HISTORY_INCOMPLETE")
    if str(row["latest_attempt_event"]) not in {
        "ACKNOWLEDGED",
        "LOOKUP_CONFIRMED_ORDER",
    }:
        codes.append("RECENT_ORDER_BROKER_OUTCOME_UNVERIFIED")

    raw = row["raw_snapshot"]
    if not _recent_order_observation_matches(row, raw, client_order_id):
        codes.append("RECENT_ORDER_BROKER_OBSERVATION_CORRUPT")
    if not _recent_order_request_semantics_match(row, raw, client_order_id):
        codes.append("RECENT_ORDER_REQUEST_SEMANTIC_MISMATCH")
    if not _attempt_outcome_identity_matches(row, raw, client_order_id):
        codes.append("RECENT_ORDER_ATTEMPT_OUTCOME_IDENTITY_MISMATCH")
    try:
        status_class = classify_order_status(str(row["broker_status"]))
    except ValueError:
        status_class = AlpacaOrderStatusClass.SPECIAL_REVIEW
    terminal_status_classes = {
        AlpacaOrderStatusClass.FILLED,
        AlpacaOrderStatusClass.TERMINAL_UNFILLED,
        AlpacaOrderStatusClass.REPLACED,
    }
    if (status_class in terminal_status_classes) is not terminal:
        codes.append(
            "RECENT_ORDER_BROKER_STATUS_NOT_TERMINAL"
            if terminal
            else "OPEN_ORDER_BROKER_STATUS_NOT_OPEN"
        )
    return tuple(dict.fromkeys(codes))


def _intent_event_hash_matches(row: RowMapping) -> bool:
    data = row["latest_intent_data"]
    state = str(row["latest_intent_state"])
    reason = str(row["latest_intent_reason"])
    intent_id = row["order_intent_id"]
    candidates = (
        {"state": state, "request_hash": row["intent_request_hash"]},
        {
            "order_intent_id": intent_id,
            "state": state,
            "reason_code": reason,
            "data": data,
        },
        {"intent_id": intent_id, "state": state, "reason": reason, "data": data},
        {"intent_id": intent_id, "state": state, "data": data},
        {"intent_id": intent_id, "state": state, "reason_code": reason},
    )
    return str(row["latest_intent_hash"]) in {canonical_hash(candidate) for candidate in candidates}


def _attempt_event_hash_matches(row: RowMapping) -> bool:
    attempt_id = row["attempt_id"]
    event_type = str(row["latest_attempt_event"])
    data = row["latest_attempt_data"]
    candidates = (
        {"attempt_id": attempt_id, "type": event_type, "data": data},
        {"attempt_id": attempt_id, "event_type": event_type, "data": data},
    )
    return str(row["latest_attempt_hash"]) in {
        canonical_hash(candidate) for candidate in candidates
    }


def _recent_order_observation_matches(
    row: RowMapping, raw: object, client_order_id: object
) -> bool:
    if not isinstance(raw, dict) or row["observation_quality"] != "CURRENT":
        return False
    required = {
        "broker_order_id",
        "client_order_id",
        "symbol",
        "quantity",
        "filled_quantity",
        "side",
        "order_type",
        "time_in_force",
        "status",
        "limit_price",
        "stop_price",
    }
    if not required.issubset(raw):
        return False
    try:
        expected_time_in_force = {
            "ENTRY": "day",
            "ENSURE_PROTECTIVE_STOP": "gtc",
            "EXIT_SUBMIT_MARKET_SELL": "day",
            "EXIT_SUBMIT_STOP_SELL": "gtc",
        }.get(str(row["purpose"]))
        raw_matches = (
            raw["broker_order_id"] == row["broker_order_id"]
            and raw["client_order_id"] == client_order_id
            and raw["symbol"] == row["plan_symbol"]
            and Decimal(str(raw["quantity"])) == Decimal(row["requested_quantity"])
            and Decimal(str(raw["filled_quantity"])) == Decimal(row["cumulative_filled_quantity"])
            and str(raw["side"]).upper() == str(row["broker_side"]).upper()
            and raw["order_type"] == row["broker_order_type"]
            and str(raw["status"]).upper() == str(row["broker_status"]).upper()
            and str(raw["time_in_force"]).lower() == expected_time_in_force
            and _optional_decimal(raw["limit_price"]) == _optional_decimal(row["limit_price"])
            and _optional_decimal(raw["stop_price"]) == _optional_decimal(row["stop_price"])
        )
    except (ArithmeticError, TypeError, ValueError):
        return False
    if not raw_matches:
        return False
    workflow_hash = canonical_hash(
        {
            "intent_id": row["order_intent_id"],
            "broker_order_id": row["broker_order_id"],
            "snapshot": raw,
        }
    )
    repository_hash = canonical_hash(
        {
            "order_intent_id": row["order_intent_id"],
            "broker": "ALPACA_PAPER",
            "broker_order_id": row["broker_order_id"],
            "status": row["broker_status"],
            "side": row["broker_side"],
            "order_type": row["broker_order_type"],
            "requested_quantity": row["requested_quantity"],
            "cumulative_filled_quantity": row["cumulative_filled_quantity"],
            "limit_price": row["limit_price"],
            "stop_price": row["stop_price"],
            "broker_updated_at": row["broker_updated_at"],
            "raw_snapshot": raw,
        }
    )
    return str(row["content_hash"]) in {workflow_hash, repository_hash}


def _recent_order_request_semantics_match(
    row: RowMapping, raw: object, client_order_id: object
) -> bool:
    if not isinstance(raw, dict) or not isinstance(client_order_id, str):
        return False
    intent = row["intent_request_snapshot"]
    attempt = row["attempt_request_snapshot"]
    if not isinstance(intent, dict) or not isinstance(attempt, dict):
        return False
    purpose = str(row["purpose"])
    if purpose != "ENTRY" and intent != attempt:
        return False
    try:
        if purpose == "ENTRY":
            command_fields = {
                "kind",
                "idempotency_key",
                "quantity",
                "maximum_limit_price",
                "broker_order_id",
                "order_type",
                "time_in_force",
                "order_class",
                "protective_stop_price",
                "lookup_client_order_id",
            }
            intent_fields = {
                "schema_version",
                "action",
                "broker",
                "trade_plan_id",
                "plan_decision_hash",
                "quantity",
                "entry_trigger",
                "maximum_entry",
                "initial_stop",
                "valid_from",
                "expires_at",
                "client_order_id",
                "checkpoint_id",
                "activation_evidence_hash",
                "known_terminal_recent_orders_snapshot_hash",
                "recent_order_semantic_snapshot_hash",
            }
            if (
                set(attempt) != command_fields
                or set(intent) != intent_fields
                or attempt.get("kind") != "SUBMIT_ENTRY"
                or client_order_id != client_order_id_for(str(attempt.get("idempotency_key")))
                or attempt.get("idempotency_key") != f"paper-entry:{row['plan_decision_hash']}"
                or Decimal(str(attempt.get("quantity"))) != Decimal(str(raw["quantity"]))
                or attempt.get("broker_order_id") is not None
                or attempt.get("order_type") != "LIMIT"
                or attempt.get("time_in_force") != "DAY"
                or attempt.get("order_class") is not None
                or attempt.get("protective_stop_price") is not None
                or attempt.get("lookup_client_order_id") is not None
            ):
                return False
            return (
                str(raw["side"]).upper() == "BUY"
                and str(raw["order_type"]).lower() == "limit"
                and str(raw["time_in_force"]).lower() == "day"
                and _optional_decimal(raw["limit_price"])
                == _optional_decimal(attempt.get("maximum_limit_price"))
                and _optional_decimal(raw["stop_price"]) is None
                and intent.get("schema_version") == "1.0"
                and intent.get("action") == "SUBMIT_BOUNDED_LIMIT_BUY"
                and intent.get("broker") == "ALPACA_PAPER"
                and str(intent.get("trade_plan_id")) == str(row["trade_plan_id"])
                and intent.get("plan_decision_hash") == row["plan_decision_hash"]
                and intent.get("client_order_id") == client_order_id
                and Decimal(str(intent.get("quantity"))) == Decimal(str(raw["quantity"]))
                and Decimal(str(raw["quantity"])) == Decimal(row["plan_quantity"])
                and _optional_decimal(intent.get("maximum_entry"))
                == _optional_decimal(raw["limit_price"])
                and _optional_decimal(raw["limit_price"])
                == _optional_decimal(row["plan_maximum_entry"])
                and _optional_decimal(intent.get("initial_stop"))
                == _optional_decimal(row["plan_initial_stop"])
            )
        if purpose == "ENSURE_PROTECTIVE_STOP":
            return (
                set(attempt)
                == {
                    "kind",
                    "idempotency_key",
                    "quantity",
                    "maximum_limit_price",
                    "broker_order_id",
                    "order_type",
                    "time_in_force",
                    "order_class",
                    "protective_stop_price",
                    "lookup_client_order_id",
                }
                and attempt.get("kind") == "ENSURE_PROTECTIVE_STOP"
                and client_order_id == client_order_id_for(str(attempt.get("idempotency_key")))
                and isinstance(attempt.get("broker_order_id"), str)
                and bool(str(attempt["broker_order_id"]).strip())
                and attempt.get("maximum_limit_price") is None
                and attempt.get("order_type") == "STOP_MARKET"
                and attempt.get("time_in_force") == "GTC"
                and attempt.get("order_class") is None
                and attempt.get("lookup_client_order_id") is None
                and Decimal(str(attempt.get("quantity"))) == Decimal(str(raw["quantity"]))
                and str(raw["side"]).upper() == "SELL"
                and str(raw["order_type"]).lower() == "stop"
                and str(raw["time_in_force"]).lower() == "gtc"
                and _optional_decimal(raw["limit_price"]) is None
                and _optional_decimal(raw["stop_price"])
                == _optional_decimal(attempt.get("protective_stop_price"))
                and _optional_decimal(raw["stop_price"])
                == _optional_decimal(row["plan_initial_stop"])
            )

        exit_expected_kind = {
            "EXIT_SUBMIT_MARKET_SELL": "SUBMIT_MARKET_SELL",
            "EXIT_SUBMIT_STOP_SELL": "SUBMIT_STOP_SELL",
        }.get(purpose)
        request = attempt.get("request")
        if exit_expected_kind is None or not isinstance(request, dict):
            return False
        return (
            set(attempt) == {"action_id", "kind", "command_id", "cancel_identity", "request"}
            and set(request)
            == {
                "symbol",
                "quantity",
                "side",
                "order_type",
                "time_in_force",
                "idempotency_key",
                "limit_price",
                "stop_price",
            }
            and attempt.get("action_id") == client_order_id
            and attempt.get("kind") == exit_expected_kind
            and isinstance(attempt.get("command_id"), str)
            and bool(str(attempt["command_id"]).strip())
            and attempt.get("cancel_identity") is None
            and client_order_id == client_order_id_for(str(request.get("idempotency_key")))
            and request.get("symbol") == row["plan_symbol"] == raw["symbol"]
            and str(request.get("side")).upper() == str(raw["side"]).upper() == "SELL"
            and Decimal(str(request.get("quantity"))) == Decimal(str(raw["quantity"]))
            and str(request.get("order_type")).lower() == str(raw["order_type"]).lower()
            and str(request.get("time_in_force")).lower() == str(raw["time_in_force"]).lower()
            and _optional_decimal(request.get("limit_price"))
            == _optional_decimal(raw["limit_price"])
            and _optional_decimal(request.get("stop_price")) == _optional_decimal(raw["stop_price"])
            and (
                purpose == "EXIT_SUBMIT_MARKET_SELL"
                and str(request.get("order_type")).lower() == "market"
                and str(request.get("time_in_force")).lower() == "day"
                and request.get("limit_price") is None
                and request.get("stop_price") is None
                or purpose == "EXIT_SUBMIT_STOP_SELL"
                and str(request.get("order_type")).lower() == "stop"
                and str(request.get("time_in_force")).lower() == "gtc"
                and request.get("limit_price") is None
                and _optional_decimal(request.get("stop_price")) is not None
            )
        )
    except (ArithmeticError, TypeError, ValueError):
        return False


def _attempt_outcome_identity_matches(
    row: RowMapping, raw: object, client_order_id: object
) -> bool:
    data = row["latest_attempt_data"]
    if not isinstance(data, dict) or not isinstance(raw, dict):
        return False
    nested = data.get("order")
    purpose_is_exit = str(row["purpose"]).startswith("EXIT_SUBMIT_")
    if isinstance(nested, dict):
        if not purpose_is_exit:
            return False
        if data.get("broker") != "ALPACA_PAPER":
            return False
        immutable_fields = (
            "broker_order_id",
            "client_order_id",
            "symbol",
            "quantity",
            "side",
            "order_type",
            "time_in_force",
            "limit_price",
            "stop_price",
        )
        try:
            return all(
                _broker_identity_value(field, nested[field])
                == _broker_identity_value(field, raw[field])
                for field in immutable_fields
            )
        except (ArithmeticError, KeyError, TypeError, ValueError):
            return False
    if purpose_is_exit:
        return False
    expected_outcome = {
        "ACKNOWLEDGED": "ACKNOWLEDGED",
        "LOOKUP_CONFIRMED_ORDER": "LOOKUP_ACKNOWLEDGED",
    }.get(str(row["latest_attempt_event"]))
    return (
        expected_outcome is not None
        and data.get("outcome") == expected_outcome
        and data.get("broker_order_id") == row["broker_order_id"]
        and isinstance(data.get("broker_status"), str)
        and bool(str(data["broker_status"]).strip())
        and raw.get("client_order_id") == client_order_id
    )


def _broker_identity_value(field: str, value: object) -> object:
    if field in {"quantity", "limit_price", "stop_price"}:
        return _optional_decimal(value)
    if field in {"side", "order_type", "time_in_force"}:
        return str(value).lower()
    return value


def _fill_content(fill: FillObservation) -> dict[str, object]:
    return {
        "order_intent_id": fill.order_intent_id,
        "broker": fill.broker,
        "broker_order_id": fill.broker_order_id,
        "broker_fill_id": fill.broker_fill_id,
        "quantity": fill.quantity,
        "price": fill.price,
        "executed_at": fill.executed_at,
        "raw_snapshot": fill.raw_snapshot,
    }


def _intent_by_key(session: Session, idempotency_key: str) -> RowMapping | None:
    return (
        session.execute(
            text(
                "SELECT id, request_hash, client_order_id FROM order_intents "
                "WHERE idempotency_key = :key"
            ),
            {"key": idempotency_key},
        )
        .mappings()
        .one_or_none()
    )


def _match_or_conflict(
    session: Session,
    *,
    record_id: uuid.UUID,
    stored_hash: str,
    incoming_hash: str,
    audit_key: str,
    occurred_at: datetime,
) -> PersistResult:
    if stored_hash == incoming_hash:
        return PersistResult(record_id, False)
    _append_audit(
        session,
        entity_type="order_intent",
        entity_id=record_id,
        action="PAPER_ORDER_INTENT_CONFLICT_QUARANTINED",
        idempotency_key=audit_key,
        data={"incoming_request_hash": incoming_hash},
        occurred_at=occurred_at,
    )
    return PersistResult(record_id, False, conflict=True)


def _advisory_lock(session: Session, scope: str) -> None:
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(CAST(:scope AS text), 0))"),
        {"scope": scope},
    )


def _append_audit(
    session: Session,
    *,
    entity_type: str,
    entity_id: uuid.UUID,
    action: str,
    idempotency_key: str,
    data: Mapping[str, object],
    occurred_at: datetime,
) -> None:
    session.execute(
        text(
            """
            INSERT INTO audit_events
              (id, actor, action, entity_type, entity_id, event_data, occurred_at,
               idempotency_key)
            VALUES (:id, 'system:paper-execution-worker', :action, :entity_type, :entity_id,
                    CAST(:event_data AS jsonb), :occurred_at, :idempotency_key)
            ON CONFLICT (idempotency_key) DO NOTHING
            """
        ),
        {
            "id": stable_id(f"audit:{idempotency_key}"),
            "action": action,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "event_data": canonical_json(data),
            "occurred_at": occurred_at,
            "idempotency_key": idempotency_key,
        },
    )


def _json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        _aware(value, "datetime")
        return value.astimezone(UTC).isoformat()
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _aware(value: datetime, field: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware.")


def _nonempty(value: str, field: str) -> None:
    if not value.strip():
        raise ValueError(f"{field} must not be empty.")


def _decision_hash(value: str) -> None:
    if len(value) != 64:
        raise ValueError("decision_hash must contain 64 lowercase hexadecimal characters.")
    try:
        int(value, 16)
    except ValueError as error:
        raise ValueError(
            "decision_hash must contain 64 lowercase hexadecimal characters."
        ) from error
    if value != value.lower():
        raise ValueError("decision_hash must contain 64 lowercase hexadecimal characters.")


def _bounded_limit(value: int) -> None:
    if not 1 <= value <= 1000:
        raise ValueError("limit must be between 1 and 1000.")


def _reconciliation_age(value: int) -> None:
    if not 1 <= value <= 300:
        raise ValueError("reconciliation_max_age_seconds must be between 1 and 300.")
