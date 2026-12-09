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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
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
    PaperExit,
    new_paper_execution,
    new_paper_exit,
)
from swing_trading_assistant.planning import ExitLifecycle, PaperTradePlan
from swing_trading_assistant.portfolio_policy import (
    ACCEPTED_PLAN_POLICY_VERSIONS,
    CHAMPION_PORTFOLIO_POLICY_VERSION,
    MAX_CHAMPION_ACTIVE_OR_PENDING_POSITIONS,
    MAX_PORTFOLIO_POLICY_EVIDENCE_BARS,
    RESEARCH_SIZING_POLICY,
    PortfolioPolicyEvidence,
    claim_limits_policy,
    incremental_portfolio_policy_reasons,
    portfolio_capacity_reasons,
    validate_frozen_sector,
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
    # CLOSED: the exit journal closed the plan flat (broker GTC protection is
    # tracked on the exit journal, so an ENTRY may never record PROTECTED).
    "FILLED": frozenset({"PROTECTED", "CLOSED", "QUARANTINED"}),
    "PROTECTED": frozenset({"CLOSED", "QUARANTINED"}),
    "CLOSED": frozenset(),
    "REJECTED": frozenset(),
    "EXPIRED": frozenset(),
    "CANCELED": frozenset(),
    "QUARANTINED": frozenset(),
}

CIRCUIT_STATES = frozenset({"OPEN", "HALF_OPEN", "CLOSED"})

# Intent purposes of exit orders the exit journal sends to the broker. A
# replace's intent owns the replacement order (its deterministic client ID).
EXIT_ORDER_PURPOSES = frozenset(
    {"EXIT_SUBMIT_MARKET_SELL", "EXIT_SUBMIT_STOP_SELL", "EXIT_REPLACE_STOP_SELL"}
)

# PS-102: intent reasons that close a broker-refused entry-side protective stop.
PS102_REJECTED_STOP_REASON = "BROKER_SUBMISSION_REJECTED"
PS102_REJECTED_STOP_RECONCILED_REASON = "BROKER_SUBMISSION_REJECTED_RECONCILED"
PS102_REJECTED_STOP_REASONS = frozenset(
    {PS102_REJECTED_STOP_REASON, PS102_REJECTED_STOP_RECONCILED_REASON}
)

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
    'EXIT_SUBMIT_MARKET_SELL', 'EXIT_SUBMIT_STOP_SELL', 'EXIT_REPLACE_STOP_SELL'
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
    "NOT IN ('FILLED', 'CLOSED', 'REJECTED', 'EXPIRED', 'CANCELED', 'QUARANTINED'))\n"
    "  )\n",
)

# PS-103: a QUARANTINED entry is a candidate only so its PS-101 terminal broker
# fact can be verified (``_verified_quarantined_entry_terminal``); without that
# exact fact it stays excluded, as before. Other purposes stay excluded.
KNOWN_TERMINAL_RECENT_ORDERS_SQL = KNOWN_TERMINAL_RECENT_ORDERS_SQL.replace(
    "       observation.raw_snapshot\nFROM order_intents intent\n",
    "       observation.raw_snapshot,\n"
    "       quarantine_fact.fact_count AS quarantine_fact_count,\n"
    "       quarantine_fact.fact_id AS quarantine_fact_id,\n"
    "       quarantine_fact.fact_key AS quarantine_fact_key,\n"
    "       quarantine_fact.fact_data AS quarantine_fact_data,\n"
    "       quarantine_fact.fact_entity_type AS quarantine_fact_entity_type\n"
    "FROM order_intents intent\n",
).replace(
    "WHERE intent.client_order_id IS NOT NULL\n",
    "LEFT JOIN LATERAL (\n"
    "  SELECT count(*) AS fact_count, min(fact.id::text) AS fact_id,\n"
    "         min(fact.idempotency_key) AS fact_key,\n"
    "         (array_agg(fact.event_data))[1] AS fact_data,\n"
    "         min(fact.entity_type) AS fact_entity_type\n"
    "  FROM audit_events fact\n"
    "  WHERE fact.entity_id = intent.id\n"
    "    AND fact.action = 'BROKER_TERMINAL_OBSERVED_WHILE_QUARANTINED'\n"
    "    AND fact.occurred_at <= :observed_through\n"
    ") quarantine_fact ON intent_event.state = 'QUARANTINED'\n"
    "WHERE intent.client_order_id IS NOT NULL\n",
).replace(
    "  AND intent.created_at <= :observed_through\n",
    "  AND intent.created_at <= :observed_through\n"
    "  AND (\n"
    "    COALESCE(intent_event.state, intent.state) IN ("
    "'CLOSED', 'FILLED', 'PROTECTED', 'REJECTED', 'EXPIRED', 'CANCELED')\n"
    "    OR (intent.purpose = 'ENTRY' AND intent_event.state = 'QUARANTINED')\n"
    "  )\n",
)

PORTFOLIO_COMMITMENT_SQL = """
SELECT plan.id, plan.decision_hash, plan.quantity, plan.entry_trigger,
       plan.maximum_entry, plan.initial_stop, plan.valid_from, plan.expires_at,
       plan.published_at, plan.decision_snapshot, plan.state, plan.planned_risk,
       plan.maximum_notional, instrument.id AS instrument_id, instrument.symbol,
       signal.signal_session, signal.setup_key AS signal_setup_key,
       signal.decision_hash AS signal_decision_hash,
       signal.decision_snapshot AS signal_decision_snapshot,
       evaluation.status AS evaluation_status,
       evaluation.decision_hash AS evaluation_decision_hash,
       evaluation.decision_snapshot AS evaluation_decision_snapshot,
       latest.phase AS exit_phase, latest.exit_hash, latest.exit_snapshot,
       latest.event_version AS exit_event_version
FROM trade_plans plan
JOIN signals signal ON signal.id = plan.signal_id
JOIN instruments instrument ON instrument.id = signal.instrument_id
JOIN strategy_evaluations evaluation
  ON evaluation.decision_hash = signal.decision_hash
 AND evaluation.instrument_id = signal.instrument_id
 AND evaluation.strategy_version_id = signal.strategy_version_id
 AND evaluation.signal_session = signal.signal_session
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
LIMIT :row_limit
"""

# The exact claim-side bucket/daily-bar lineage of one still-pending plan, so
# the candidate gate evaluates the same evidence the atomic claim will.
PENDING_ENTRY_POLICY_EVIDENCE_SQL = PORTFOLIO_COMMITMENT_SQL.replace(
    "  AND plan.state = 'ACTIVE'\n",
    "  AND plan.state = 'PUBLISHED_NO_SUBMISSION'\n  AND plan.decision_hash = :decision_hash\n",
)

PORTFOLIO_POLICY_BARS_SQL = """
WITH available AS (
  SELECT bar.session_date, bar.close, bar.raw_content_hash
  FROM daily_bars bar
  WHERE bar.instrument_id = :instrument_id
    AND bar.session_date <= :signal_session
    AND bar.provider = 'massive'
    AND bar.quality_status = 'VALID'
    AND bar.is_complete = true
  UNION ALL
  SELECT revision.session_date, revision.close, revision.raw_content_hash
  FROM daily_bar_revisions revision
  WHERE revision.instrument_id = :instrument_id
    AND revision.session_date <= :signal_session
    AND revision.provider = 'massive'
)
SELECT available.session_date, available.close, available.raw_content_hash
FROM available
WHERE available.raw_content_hash = ANY(CAST(:bar_hashes AS text[]))
ORDER BY available.session_date, available.raw_content_hash
"""

LIST_CLAIMABLE_ENTRY_PLANS_SQL = """
SELECT plan.id, plan.decision_hash, plan.quantity, plan.entry_trigger,
       plan.maximum_entry, plan.initial_stop, plan.valid_from, plan.expires_at,
       plan.published_at, plan.decision_snapshot, plan.planned_risk,
       plan.maximum_notional, instrument.id AS instrument_id, instrument.symbol,
       signal.signal_session, signal.setup_key AS signal_setup_key,
       signal.decision_hash AS signal_decision_hash,
       signal.decision_snapshot AS signal_decision_snapshot,
       evaluation.status AS evaluation_status,
       evaluation.decision_hash AS evaluation_decision_hash,
       evaluation.decision_snapshot AS evaluation_decision_snapshot,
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
JOIN strategy_evaluations evaluation
  ON evaluation.decision_hash = signal.decision_hash
 AND evaluation.instrument_id = signal.instrument_id
 AND evaluation.strategy_version_id = signal.strategy_version_id
 AND evaluation.signal_session = signal.signal_session
JOIN portfolios portfolio ON portfolio.portfolio_key = 'CHAMPION_PAPER'
JOIN LATERAL (
  SELECT candidate.id, candidate.portfolio_id, candidate.account_observation_id, candidate.broker,
         candidate.position_snapshot_id, candidate.required_notional,
         candidate.status, candidate.broker_observed_at,
         candidate.account_status, candidate.currency,
         candidate.open_orders_complete, candidate.recent_orders_complete,
         candidate.known_terminal_recent_order_client_ids,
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
  AND portfolio.policy_version = 'champion-paper-research-15-v2'
  AND plan.state = 'PUBLISHED_NO_SUBMISSION'
  AND plan.decision_hash IS NOT NULL
  AND plan.quantity >= 2
  AND plan.valid_from <= :now
  AND plan.expires_at > :now
  AND EXISTS (
    SELECT 1 FROM market_sessions entry_session
    WHERE entry_session.session_date = (CAST(:now AS timestamptz)
                                        AT TIME ZONE 'America/New_York')::date
      AND entry_session.open_at <= :now
      AND entry_session.close_at > :now
      AND (CAST(:now AS timestamptz) AT TIME ZONE 'America/New_York')::time >= TIME '09:45'
      AND (CAST(:now AS timestamptz) AT TIME ZONE 'America/New_York')::time < TIME '15:45'
  )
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
       plan.published_at, plan.decision_snapshot, instrument.symbol,
       instrument.asset_type AS instrument_asset_type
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

EXPIRE_UNSUBMITTED_ENTRY_PLANS_SQL = """
WITH expiring AS (
  SELECT plan.id
  FROM trade_plans plan
  WHERE plan.portfolio = 'CHAMPION_PAPER'
    AND plan.state = 'PUBLISHED_NO_SUBMISSION'
    AND plan.expires_at <= :expired_at
    AND NOT EXISTS (
      SELECT 1 FROM order_intents intent
      WHERE intent.trade_plan_id = plan.id AND intent.purpose = 'ENTRY'
    )
  ORDER BY plan.expires_at, plan.id
  FOR UPDATE OF plan SKIP LOCKED
)
UPDATE trade_plans plan
SET state = 'EXPIRED'
FROM expiring
WHERE plan.id = expiring.id
RETURNING plan.id, plan.decision_hash, plan.expires_at
"""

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

RECOVERABLE_PAPER_WORK_SQL = """
SELECT intent.id AS order_intent_id, intent.trade_plan_id, plan.id AS id,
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

OUTSTANDING_DISPATCHES_SQL = """
SELECT dispatch.id AS dispatch_id, dispatch.order_intent_id, intent.purpose,
       dispatch.command_kind, dispatch.idempotency_key, dispatch.command_hash,
       dispatch.command_snapshot, dispatch.attempt_id, attempt.attempt_number,
       attempt.client_order_id AS attempt_client_order_id,
       attempt.prepared_at AS attempt_prepared_at,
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


class IntentTransitionRefused(PersistenceConflict, ValueError):
    """PS-106: the journal refused an order-intent state change (typed, fail closed).

    Still a ``ValueError`` for existing callers; as a ``PersistenceConflict``
    the transaction rolls back and the worker isolates it to its plan.
    """

    code = "ENTRY_RECOVERY_JOURNAL_REFUSED"


class PortfolioPolicyClaimBlocked(PersistenceConflict):
    """The exact ENTRY claim is a portfolio-policy gate block, not a conflict.

    Raised only after every identity, checkpoint and concurrency check of the
    claim passed; the claim transaction rolls back, so nothing was claimed.
    """

    def __init__(self, reason_codes: tuple[str, ...]) -> None:
        if not reason_codes:
            raise ValueError("A portfolio-policy claim block requires reason codes.")
        super().__init__("Triggered ENTRY violates the Paper research portfolio policy.")
        self.reason_codes = reason_codes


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
    policy_evidence: tuple[PortfolioPolicyEvidence, ...] = ()
    # Frozen canonical sector of each active plan (aligned with policy_evidence);
    # None for a plan published before the sector policy or an unclassified ETF.
    # Empty means every plan predates the policy.
    policy_sectors: tuple[str | None, ...] = ()

    @property
    def frozen_policy_sectors(self) -> tuple[str | None, ...]:
        return self.policy_sectors or (None,) * len(self.policy_evidence)

    def __post_init__(self) -> None:
        if self.portfolio_id.int == 0:
            raise ValueError("Portfolio commitment requires a non-zero portfolio UUID.")
        if self.policy_sectors and len(self.policy_sectors) != len(self.policy_evidence):
            raise ValueError("Portfolio commitment sector evidence is incomplete.")
        for sector in self.policy_sectors:
            validate_frozen_sector(sector)
        if self.active_plan_count < 0 or self.active_plan_count != len(self.decision_hashes):
            raise ValueError("Portfolio commitment active-plan count is invalid.")
        if not (len(self.decision_hashes) == len(self.symbols) == len(self.signal_sessions)):
            raise ValueError("Portfolio commitment identities are incomplete.")
        if len(self.decision_hashes) != len(set(self.decision_hashes)):
            raise ValueError("Portfolio commitment plan identities must be unique.")
        if len(self.symbols) != len(set(self.symbols)):
            raise ValueError("Portfolio commitment symbols must be unique.")
        if self.active_plan_count != len(self.policy_evidence):
            raise ValueError("Portfolio commitment policy evidence is incomplete.")
        if tuple(item.symbol for item in self.policy_evidence) != self.symbols:
            raise ValueError("Portfolio commitment policy evidence order is inconsistent.")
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
    # Stored instrument type; None when the reader did not project it.
    instrument_asset_type: str | None = None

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
    checkpoint_hash: str | None = None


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
    # PS-107: when the durable attempt was prepared (bounds unsent recovery).
    prepared_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class RecoverablePaperWork:
    order_intent_id: uuid.UUID
    trade_plan_id: uuid.UUID
    plan: PaperTradePlan
    execution: PaperExecution
    latest_intent_state: str
    outstanding_dispatches: tuple[OutstandingDispatch, ...]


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
    # Display-only broker marks. Never used for execution authority or reconciliation.
    current_price: Decimal | None = None
    market_value: Decimal | None = None

    def __post_init__(self) -> None:
        if self.quantity < 0 or self.average_entry < 0:
            raise ValueError("Position quantity and average entry must be non-negative.")
        if not Decimal("0") <= self.available_quantity <= self.quantity:
            raise ValueError("available_quantity must be within the observed quantity.")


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
                    checkpoint_hash,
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
                    checkpoint_hash,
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
                           available_quantity, current_price, market_value)
                        VALUES (:id, :snapshot_id, :instrument_id, :quantity,
                                :average_entry, :available_quantity, :current_price, :market_value)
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
                        "current_price": line.current_price,
                        "market_value": line.market_value,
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
                checkpoint_hash,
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

    def entry_policy_evidence(self, *, decision_hash: str) -> PortfolioPolicyEvidence | None:
        """Claim-identical portfolio-policy evidence for one pending plan, or None."""
        _decision_hash(decision_hash)
        with self._factory.begin() as session:
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            return _pending_entry_policy_evidence_from_session(
                session, decision_hash=decision_hash
            )

    def entry_policy_sector(self, *, decision_hash: str) -> str | None:
        """Claim-identical frozen sector of one pending plan (None: legacy plan).

        Raises ValueError when the plan's sector evidence cannot be verified.
        """
        _decision_hash(decision_hash)
        with self._factory.begin() as session:
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            return _pending_entry_policy_sector_from_session(
                session, decision_hash=decision_hash
            )

    def list_pending_entry_plans(
        self, *, now: datetime, limit: int = 25
    ) -> tuple[PendingEntryPlan, ...]:
        """Expire stale unsubmitted plans, then read hash-verified candidates."""
        _aware(now, "now")
        _bounded_limit(limit)
        observed_at = now.astimezone(UTC)
        with self._factory.begin() as session:
            _expire_unsubmitted_entry_plans(session, expired_at=observed_at)
            rows = (
                session.execute(
                    text(LIST_PENDING_ENTRY_PLANS_SQL),
                    {"now": observed_at, "limit": limit},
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
            candidate_policy_evidence = _portfolio_policy_evidence_from_row(
                session, row=row, plan=plan.paper_trade_plan
            )
            _validate_portfolio_claim(
                row,
                plan.paper_trade_plan,
                atomic_commitment,
                candidate_policy_evidence=candidate_policy_evidence,
                candidate_sector=_portfolio_policy_sector_from_row(row),
            )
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

def validate_intent_transition(previous: str, requested: str) -> None:
    if previous not in INTENT_TRANSITIONS or requested not in INTENT_TRANSITIONS:
        raise IntentTransitionRefused("Unknown order-intent state.")
    if requested not in INTENT_TRANSITIONS[previous]:
        raise IntentTransitionRefused(
            f"Invalid order-intent transition: {previous} -> {requested}"
        )


def record_terminal_broker_fact_while_quarantined(
    session: Session,
    *,
    intent_id: uuid.UUID,
    broker_order_id: str,
    broker_status: str,
    target_state: str,
    observed_at: datetime,
) -> None:
    """PS-101: keep a QUARANTINED intent terminal and still journal the broker fact.

    Quarantine is terminal (no outgoing intent transition). A later terminal
    broker status for its order (canceled, expired, rejected, filled) is not a
    regression to replay: the caller has already appended the order
    observation, and this appends one idempotent audit fact naming the status.
    Nothing is rewound or edited.
    """
    _append_audit(
        session,
        entity_type="order_intent",
        entity_id=intent_id,
        action="BROKER_TERMINAL_OBSERVED_WHILE_QUARANTINED",
        idempotency_key=(
            f"broker-terminal-quarantined:{intent_id}:{target_state}:{broker_order_id}"
        ),
        data={
            "broker": "ALPACA_PAPER",
            "broker_order_id": broker_order_id,
            "broker_status": broker_status,
            "intent_state": "QUARANTINED",
            "unrecorded_target_state": target_state,
        },
        occurred_at=observed_at.astimezone(UTC),
    )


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


def entry_portfolio_policy_reasons(
    *,
    plan: PaperTradePlan,
    commitment: PortfolioCommitment,
    candidate_policy_evidence: PortfolioPolicyEvidence,
    candidate_sector: str | None = None,
) -> tuple[str, ...]:
    """Account-independent portfolio rules of the atomic ENTRY claim.

    The candidate gate and the claim gate both call this exact function (the
    claim through ``entry_portfolio_claim_reasons``), so a pending plan that
    the claim would reject is skipped as gate-blocked instead of triggered.
    ``candidate_sector`` is the plan's sector frozen at publication; the
    commitment carries each active plan's frozen sector, so a later remapping
    can neither free nor take an occupied sector slot.

    W-24 coexistence rule: the slot limit is that of ``claim_limits_policy``
    for the candidate's recorded policy version (20-v3 plans: 20; 15-v2 and
    legacy plans: 15), counted over every active plan of any version.
    """
    reasons: list[str] = []
    if not commitment.complete:
        reasons.append("PORTFOLIO_COMMITMENT_INCOMPLETE")
    if candidate_policy_evidence.symbol != plan.symbol:
        reasons.append("PORTFOLIO_POLICY_EVIDENCE_SYMBOL_MISMATCH")
    if plan.portfolio_policy_version not in ACCEPTED_PLAN_POLICY_VERSIONS:
        reasons.append("PORTFOLIO_PLAN_POLICY_VERSION_UNACCEPTED")
    if plan.symbol in commitment.symbols:
        reasons.append("PORTFOLIO_SYMBOL_DUPLICATE")
    limits = claim_limits_policy(plan.portfolio_policy_version)
    if commitment.active_plan_count >= limits.active_or_pending_positions:
        reasons.append("PORTFOLIO_SLOT_LIMIT")
    try:
        reasons.extend(
            incremental_portfolio_policy_reasons(
                commitment.policy_evidence,
                candidate_policy_evidence,
                existing_sectors=commitment.frozen_policy_sectors,
                candidate_sector=candidate_sector,
            )
        )
    except ValueError:
        reasons.append("PORTFOLIO_POLICY_EVIDENCE_INVALID")
    return tuple(dict.fromkeys(reasons))


def entry_portfolio_claim_reasons(
    *,
    plan: PaperTradePlan,
    commitment: PortfolioCommitment,
    candidate_policy_evidence: PortfolioPolicyEvidence,
    equity: Decimal,
    cash: Decimal,
    buying_power: Decimal,
    candidate_sector: str | None = None,
) -> tuple[str, ...]:
    """Every portfolio rule of the atomic ENTRY claim, given exact account facts.

    Slot and aggregate planned-risk limits follow the W-24 coexistence rule
    (``claim_limits_policy`` of the candidate's recorded version); committed
    risk is each active plan's recorded planned risk, whatever its version.
    """
    return tuple(
        dict.fromkeys(
            (
                *entry_portfolio_policy_reasons(
                    plan=plan,
                    commitment=commitment,
                    candidate_policy_evidence=candidate_policy_evidence,
                    candidate_sector=candidate_sector,
                ),
                *portfolio_capacity_reasons(
                    active_plan_count=commitment.active_plan_count,
                    committed_risk=commitment.planned_risk,
                    committed_notional=commitment.maximum_notional,
                    candidate_risk=plan.planned_risk,
                    candidate_notional=plan.maximum_notional,
                    equity=equity,
                    cash=cash,
                    buying_power=buying_power,
                    policy=claim_limits_policy(plan.portfolio_policy_version),
                ),
            )
        )
    )


def _validate_portfolio_claim(
    row: RowMapping,
    plan: PaperTradePlan,
    commitment: PortfolioCommitment,
    *,
    candidate_policy_evidence: PortfolioPolicyEvidence,
    candidate_sector: str | None = None,
) -> None:
    try:
        equity = Decimal(row["checkpoint_equity"])
        cash = Decimal(row["checkpoint_cash"])
        buying_power = Decimal(row["checkpoint_buying_power"])
    except (ArithmeticError, KeyError, TypeError, ValueError) as error:
        raise PersistenceConflict("Portfolio claim account facts are invalid.") from error
    reasons = entry_portfolio_claim_reasons(
        plan=plan,
        commitment=commitment,
        candidate_policy_evidence=candidate_policy_evidence,
        equity=equity,
        cash=cash,
        buying_power=buying_power,
        candidate_sector=candidate_sector,
    )
    if reasons:
        raise PortfolioPolicyClaimBlocked(reasons)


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
        asset_type = row.get("instrument_asset_type")
        pending = PendingEntryPlan(
            trade_plan_id=row["id"],
            decision_hash=str(row["decision_hash"]),
            published_at=row["published_at"],
            paper_trade_plan=plan,
            instrument_asset_type=None if asset_type is None else str(asset_type),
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
        or plan.portfolio_policy_version not in ACCEPTED_PLAN_POLICY_VERSIONS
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
        prepared_at=_aware_or_none(row.get("attempt_prepared_at")),
    )


def _aware_or_none(value: object) -> datetime | None:
    if isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None:
        return value
    return None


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


def _commitment_slot_bound(rows: Sequence[RowMapping]) -> int:
    """Largest claim slot limit among the active plans' recorded versions."""
    bound = RESEARCH_SIZING_POLICY.active_or_pending_positions
    for row in rows:
        snapshot = row.get("decision_snapshot")
        if isinstance(snapshot, Mapping):
            bound = max(
                bound,
                claim_limits_policy(
                    snapshot.get("portfolio_policy_version")
                ).active_or_pending_positions,
            )
    return bound


def _portfolio_commitment_from_session(
    session: Session, *, portfolio_id: uuid.UUID
) -> PortfolioCommitment:
    """Verify the latest immutable exit state for every active Champion plan."""
    from swing_trading_assistant.persistence.paper_exit import _hydrate_exit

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
        # One row beyond the largest accepted slot limit so an over-limit set
        # is detected instead of silently truncated (was a legacy 12+1 cap).
        rows = list(
            session.execute(
                text(PORTFOLIO_COMMITMENT_SQL),
                {"row_limit": MAX_CHAMPION_ACTIVE_OR_PENDING_POSITIONS + 1},
            )
            .mappings()
            .all()
        )
    # W-24: the ledger may hold as many active plans as the largest envelope
    # among its own plans' recorded versions (15 until a 20-v3 plan is active).
    slot_bound = _commitment_slot_bound(rows)
    if len(rows) > slot_bound:
        codes.append("PORTFOLIO_ACTIVE_PLAN_LIMIT_EXCEEDED")
        rows = rows[: slot_bound + 1]

    positions: dict[uuid.UUID, Decimal] = {}
    identities: list[tuple[str, str, str]] = []
    planned_risk = Decimal("0")
    maximum_notional = Decimal("0")
    evidence: list[dict[str, object]] = []
    policy_evidence: list[PortfolioPolicyEvidence] = []
    policy_sectors: list[str | None] = []
    for row in rows:
        try:
            plan = _hydrate_paper_trade_plan(row)
            _validate_hydrated_plan_columns(row, plan)
            exit_snapshot = row["exit_snapshot"]
            reservation = verified_unsent_entry_reservation(
                session, portfolio_id=portfolio_id, decision_hash=plan.decision_hash,
                observed_through=datetime.max.replace(tzinfo=UTC),
            )
            observed_at: datetime | None
            if reservation is not None:
                # This is reserved capacity with zero locally possible exposure,
                # not a fabricated broker observation. Bootstrap still requires
                # a fresh complete broker snapshot matching that absence.
                if (plan.portfolio_policy_version not in ACCEPTED_PLAN_POLICY_VERSIONS
                        or str(row["state"]) != "ACTIVE"):
                    raise ValueError("reservation plan does not verify")
                quantity = Decimal(0)
                observed_at = None
            else:
                if (
                    plan.portfolio_policy_version not in ACCEPTED_PLAN_POLICY_VERSIONS
                    or str(row["state"]) != "ACTIVE"
                    or not isinstance(exit_snapshot, dict)
                    or canonical_hash(exit_snapshot) != str(row["exit_hash"])
                    or str(exit_snapshot["plan_decision_hash"]) != plan.decision_hash
                    or str(exit_snapshot["symbol"]) != plan.symbol
                    or str(exit_snapshot["phase"]) != str(row["exit_phase"])
                    or str(row["exit_phase"]) in {"CLOSED", "QUARANTINED"}
                    or int(row["exit_event_version"]) <= 0
                ):
                    raise ValueError("active plan or exit snapshot does not verify")
                # Share the journal's strict legacy/versioned schema and state validation.
                _hydrate_exit(exit_snapshot, str(row["exit_hash"]), plan)
                quantity_raw = exit_snapshot["last_broker_position_quantity"]
                observed_raw = exit_snapshot["last_observed_at"]
                if quantity_raw is None or observed_raw is None:
                    raise ValueError("active exit lacks a broker position observation")
                quantity = Decimal(str(quantity_raw))
                if (not quantity.is_finite() or quantity < 0
                        or quantity != quantity.to_integral_value()):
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
            plan_policy_evidence = _portfolio_policy_evidence_from_row(
                session, row=row, plan=plan
            )
            plan_sector = _portfolio_policy_sector_from_row(row)
            identities.append((plan.decision_hash, plan.symbol, signal_session))
            policy_evidence.append(plan_policy_evidence)
            policy_sectors.append(plan_sector)
            planned_risk += plan.planned_risk
            maximum_notional += plan.maximum_notional
            plan_evidence: dict[str, object] = {
                "bucket": plan_policy_evidence.bucket,
                "sessions": plan_policy_evidence.sessions,
                "closes": plan_policy_evidence.closes,
                "bar_content_hashes": plan_policy_evidence.bar_content_hashes,
            }
            if plan_sector is not None:
                # Only sector-policy plans add the key: legacy snapshot hashes
                # of an unchanged commitment stay byte-identical.
                plan_evidence["canonical_sector"] = plan_sector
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
                    "unsent_reservation_hash": (
                        reservation.evidence_hash if reservation is not None else None
                    ),
                    "policy_evidence": plan_evidence,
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
        policy_evidence=tuple(policy_evidence),
        policy_sectors=tuple(policy_sectors),
    )


def _pending_entry_policy_rows(session: Session, *, decision_hash: str) -> RowMapping | None:
    rows = (
        session.execute(
            text(PENDING_ENTRY_POLICY_EVIDENCE_SQL),
            {"decision_hash": decision_hash, "row_limit": 2},
        )
        .mappings()
        .all()
    )
    return rows[0] if len(rows) == 1 else None


def _pending_entry_policy_sector_from_session(
    session: Session, *, decision_hash: str
) -> str | None:
    """One pending plan's frozen sector; ValueError if its evidence is unverifiable."""
    try:
        row = _pending_entry_policy_rows(session, decision_hash=decision_hash)
        if row is None:
            raise ValueError("Pending plan is not uniquely available.")
        plan = _hydrate_paper_trade_plan(row)
        _validate_hydrated_plan_columns(row, plan)
        # Verifies the hash-bound signal snapshot the sector is read from.
        _portfolio_policy_evidence_from_row(session, row=row, plan=plan)
        return _portfolio_policy_sector_from_row(row)
    except (ArithmeticError, KeyError, TypeError, PersistenceConflict) as error:
        raise ValueError("Pending plan sector evidence is unverifiable.") from error


def _portfolio_policy_sector_from_row(row: RowMapping) -> str | None:
    """A plan's canonical sector frozen in its hash-bound signal snapshot.

    Absent for a plan published before the sector policy (None: legacy rules).
    The caller verifies the snapshot hash (``_portfolio_policy_evidence_from_row``).
    """
    snapshot = row["signal_decision_snapshot"]
    selection = snapshot.get("portfolio_selection") if isinstance(snapshot, dict) else None
    features = snapshot.get("features") if isinstance(snapshot, dict) else None
    universe = features.get("universe") if isinstance(features, dict) else None
    if not isinstance(selection, dict) or not isinstance(universe, dict):
        raise PersistenceConflict("Portfolio-policy sector evidence is invalid.")
    if "canonical_sector" not in selection and "sector" not in universe:
        return None
    recorded = universe.get("sector")
    try:
        sector = validate_frozen_sector(selection.get("canonical_sector"))
    except ValueError as error:
        raise PersistenceConflict("Portfolio-policy sector evidence is invalid.") from error
    if (
        "canonical_sector" not in selection
        or not isinstance(recorded, dict)
        or recorded.get("canonical_sector") != sector
    ):
        raise PersistenceConflict("Portfolio-policy sector evidence is inconsistent.")
    return sector


def _pending_entry_policy_evidence_from_session(
    session: Session, *, decision_hash: str
) -> PortfolioPolicyEvidence | None:
    """Verify one pending plan's claim-side policy evidence; None if unverifiable."""
    try:
        row = _pending_entry_policy_rows(session, decision_hash=decision_hash)
        if row is None:
            return None
        plan = _hydrate_paper_trade_plan(row)
        _validate_hydrated_plan_columns(row, plan)
        evidence = _portfolio_policy_evidence_from_row(session, row=row, plan=plan)
        # The claim reads the frozen sector too; unverifiable sector evidence is
        # unverifiable policy evidence.
        _portfolio_policy_sector_from_row(row)
        return evidence
    except (ArithmeticError, KeyError, TypeError, ValueError, PersistenceConflict):
        return None


def _portfolio_policy_evidence_from_row(
    session: Session,
    *,
    row: RowMapping,
    plan: PaperTradePlan,
) -> PortfolioPolicyEvidence:
    """Verify one plan's immutable bucket and complete stored daily-bar lineage."""
    snapshot = row["signal_decision_snapshot"]
    if not isinstance(snapshot, dict):
        raise PersistenceConflict("Portfolio-policy evaluation snapshot is unavailable.")
    signal_hash = str(row["signal_decision_hash"])
    _decision_hash(signal_hash)
    selection = snapshot.get("portfolio_selection")
    candidate = snapshot.get("candidate")
    bar_hashes = snapshot.get("bar_content_hashes")
    features = snapshot.get("features")
    universe = features.get("universe") if isinstance(features, dict) else None
    if (
        canonical_hash(snapshot) != signal_hash
        or row["evaluation_status"] != "ACCEPTED"
        or row["evaluation_decision_hash"] != signal_hash
        or row["evaluation_decision_snapshot"] != snapshot
        or row["signal_setup_key"] != plan.setup_key
        or snapshot.get("status") != "ACCEPTED"
        or not isinstance(selection, dict)
        or selection.get("selected") is not True
        or not isinstance(universe, dict)
        or selection.get("bucket") != universe.get("bucket")
        or not isinstance(candidate, dict)
        or candidate.get("signal_session") != str(row["signal_session"])
        or not isinstance(bar_hashes, list)
        or not 61 <= len(bar_hashes) <= MAX_PORTFOLIO_POLICY_EVIDENCE_BARS
        or any(not isinstance(value, str) for value in bar_hashes)
    ):
        raise PersistenceConflict("Portfolio-policy evaluation evidence is invalid.")
    bucket = selection.get("bucket")
    if not isinstance(bucket, str):
        raise PersistenceConflict("Portfolio-policy bucket evidence is invalid.")
    expected_hashes = tuple(cast(str, value) for value in bar_hashes)
    # SQL and the signal snapshot are both oldest-first. Reversing here
    # rejects valid lineage and violates PortfolioPolicyEvidence chronology.
    rows = tuple(
        session.execute(
            text(PORTFOLIO_POLICY_BARS_SQL),
            {
                "instrument_id": row["instrument_id"],
                "signal_session": row["signal_session"],
                "bar_hashes": list(expected_hashes),
            },
        )
        .mappings()
        .all()
    )
    actual_hashes = tuple(str(item["raw_content_hash"]) for item in rows)
    if len(rows) != len(expected_hashes) or actual_hashes != expected_hashes:
        raise PersistenceConflict("Portfolio-policy daily-bar lineage is incomplete.")
    try:
        return PortfolioPolicyEvidence(
            symbol=plan.symbol,
            bucket=bucket,
            sessions=tuple(str(item["session_date"]) for item in rows),
            closes=tuple(Decimal(item["close"]) for item in rows),
            bar_content_hashes=actual_hashes,
        )
    except (ArithmeticError, TypeError, ValueError) as error:
        raise PersistenceConflict("Portfolio-policy daily-bar evidence is invalid.") from error


@dataclass(frozen=True, slots=True)
class UnsentEntryReservation:
    """Verified local reservation with no possible journaled broker submission."""

    plan_decision_hash: str
    client_order_id: str
    evidence_hash: str


def observed_pristine_entry_placeholder(exit: PaperExit, plan: PaperTradePlan) -> bool:
    """PS-107: a pre-entry exit placeholder that only recorded zero-exposure observations.

    Exit supervision observes every placeholder each cycle. Observing zero
    exposure advances only observation bookkeeping: the observation time, the
    zero broker position, and the evidence format version (with its trade
    evidence time). Any other difference from a new placeholder is real state.
    """
    return exit.last_broker_position_quantity in (None, 0) and replace(
        exit,
        last_observed_at=None,
        last_broker_position_quantity=None,
        observation_evidence_version=0,
        last_full_trade_observed_at=None,
    ) == new_paper_exit(plan)


def verified_unsent_entry_reservation(
    session: Session, *, portfolio_id: uuid.UUID, decision_hash: str,
    observed_through: datetime,
) -> UnsentEntryReservation | None:
    rows = session.execute(text(KNOWN_OPEN_ORDERS_SQL), {
        "portfolio_id": portfolio_id, "observed_after": datetime(1970, 1, 1, tzinfo=UTC),
        "observed_through": observed_through, "row_limit": 501,
    }).mappings().all()
    matches = [row for row in rows if row["plan_decision_hash"] == decision_hash
               and row["purpose"] == "ENTRY"]
    if len(rows) > 500 or len(matches) != 1:
        return None
    return _unsent_entry_reservation(session, matches[0])


def _unsent_entry_reservation(
    session: Session, row: RowMapping,
) -> UnsentEntryReservation | None:
    if (
        row["purpose"] != "ENTRY" or row["latest_intent_state"] != "SUBMITTING"
        or row["attempt_number"] != 1 or row["latest_attempt_event"] is not None
        or row["attempt_event_count"] != 0 or row["broker_order_id"] is not None
    ):
        return None
    # Absence of broker evidence is expected only after all local lineage has
    # been validated. It is never a generic exemption for incomplete orders.
    expected_absences = {
        "RECENT_ORDER_ATTEMPT_HISTORY_INCOMPLETE", "RECENT_ORDER_BROKER_OUTCOME_UNVERIFIED",
        "RECENT_ORDER_BROKER_OBSERVATION_CORRUPT", "RECENT_ORDER_REQUEST_SEMANTIC_MISMATCH",
        "RECENT_ORDER_ATTEMPT_OUTCOME_IDENTITY_MISMATCH", "OPEN_ORDER_BROKER_STATUS_NOT_OPEN",
    }
    if set(_known_open_order_codes(row)) - expected_absences:
        return None
    intended_terms = {
        "quantity": row["plan_quantity"], "side": "BUY", "order_type": "limit",
        "time_in_force": "day", "limit_price": row["plan_maximum_entry"], "stop_price": None,
    }
    if not _recent_order_request_semantics_match(row, intended_terms, row["client_order_id"]):
        return None
    intent_id = row["order_intent_id"]
    key = f"paper-entry:{row['plan_decision_hash']}"
    if intent_id != stable_id(f"intent:{key}"):
        return None
    lineage = session.execute(text("""
        SELECT d.id, d.trade_plan_id, d.attempt_id, d.outbox_action_id, d.command_kind,
               d.idempotency_key, d.command_hash, d.command_snapshot,
               o.state AS outbox_state, o.payload, o.action_type, o.leased_until,
               o.idempotency_key AS outbox_key, o.attempt AS outbox_attempt,
               (SELECT count(*) FROM paper_order_attempts a
                WHERE a.order_intent_id=:intent_id) AS attempts,
               (SELECT count(*) FROM paper_order_attempt_events e
                JOIN paper_order_attempts a ON a.id=e.attempt_id
                WHERE a.order_intent_id=:intent_id) AS attempt_events,
               (SELECT count(*) FROM paper_order_observations b
                WHERE b.order_intent_id=:intent_id) AS observations,
               (SELECT count(*) FROM paper_fill_observations f
                WHERE f.order_intent_id=:intent_id) AS fills
        FROM paper_dispatches d JOIN outbox_actions o ON o.id=d.outbox_action_id
        WHERE d.order_intent_id=:intent_id
    """), {"intent_id": intent_id}).mappings().all()
    if len(lineage) != 1:
        return None
    dispatch = lineage[0]
    if (
        dispatch["attempts"] != 1 or dispatch["attempt_events"] != 0
        or dispatch["observations"] != 0 or dispatch["fills"] != 0
        or dispatch["trade_plan_id"] != row["trade_plan_id"]
        or dispatch["leased_until"] is not None
        or dispatch["id"] != stable_id(f"dispatch:{key}")
        or dispatch["attempt_id"] != row["attempt_id"]
        or dispatch["attempt_id"] != stable_id(f"attempt:{key}:1")
        or dispatch["outbox_action_id"] != stable_id(f"outbox:{key}")
        or dispatch["idempotency_key"] != key or dispatch["outbox_key"] != f"paper-dispatch:{key}"
        or dispatch["command_kind"] != "SUBMIT_ENTRY" or dispatch["action_type"] != "SUBMIT_ENTRY"
        or dispatch["outbox_state"] != "PENDING" or dispatch["outbox_attempt"] != 0
        or dispatch["command_snapshot"] != row["attempt_request_snapshot"]
        or dispatch["payload"] != row["attempt_request_snapshot"]
        or dispatch["command_hash"] != row["attempt_request_hash"]
    ):
        return None
    events = session.execute(text("""
        SELECT state, event_version, event_hash, reason_code, event_data
        FROM order_intent_events WHERE order_intent_id=:intent_id ORDER BY event_version
    """), {"intent_id": intent_id}).mappings().all()
    if tuple(event["state"] for event in events) != (
        "PROPOSED", "RISK_ACCEPTED", "OUTBOXED", "SUBMITTING"
    ):
        return None
    for version, event in enumerate(events, 1):
        event_row = dict(row)
        event_row.update({
            "latest_intent_state": event["state"], "latest_intent_hash": event["event_hash"],
            "latest_intent_reason": event["reason_code"], "latest_intent_data": event["event_data"],
        })
        if event["event_version"] != version or not _intent_event_hash_matches(
            cast(RowMapping, event_row)
        ):
            return None
    work_rows = session.execute(text(
        f"SELECT * FROM ({RECOVERABLE_PAPER_WORK_SQL}) work "
        "WHERE order_intent_id=:intent_id"
    ), {"intent_id": intent_id, "limit": 100}).mappings().all()
    if len(work_rows) != 1:
        return None
    work = dict(work_rows[0])
    try:
        work["checkpoint_id"] = uuid.UUID(str(work["checkpoint_id"]))
        plan = _claimable_plan(cast(RowMapping, work)).paper_trade_plan
        execution = _hydrate_paper_execution(
            work["execution_snapshot"], str(work["execution_hash"]), plan
        )
    except (PersistenceConflict, ValueError, TypeError, KeyError):
        return None
    pristine = new_paper_execution(plan)
    pending = replace(
        pristine, state=PaperExecutionState.SUBMISSION_PENDING, submission_requested=True,
    )
    if execution != pending:
        return None
    execution_events = session.execute(text("""
        SELECT state, event_version, execution_snapshot, execution_hash
        FROM paper_execution_events WHERE order_intent_id=:intent_id ORDER BY event_version
    """), {"intent_id": intent_id}).mappings().all()
    if tuple(event["state"] for event in execution_events) != ("PUBLISHED", "SUBMISSION_PENDING"):
        return None
    for version, event in enumerate(execution_events, 1):
        try:
            state = _hydrate_paper_execution(
                event["execution_snapshot"], str(event["execution_hash"]), plan
            )
        except (PersistenceConflict, ValueError, TypeError, KeyError):
            return None
        if event["event_version"] != version or state != (pristine if version == 1 else pending):
            return None
    # A pre-entry placeholder may record zero exposure, but must never hide an
    # exit command, quarantine, fill, or unexplained state change.
    from swing_trading_assistant.persistence.paper_exit import (
        _hydrate_exit,
        _verify_exit_event_chain,
    )

    exit_events = session.execute(text("""
        SELECT exit_snapshot, exit_hash, command_hashes, action_hashes, discrepancy_codes
        FROM paper_exit_events WHERE trade_plan_id=:plan_id ORDER BY event_version
    """), {"plan_id": row["trade_plan_id"]}).mappings().all()
    exit_dispatches: int = session.execute(text(
        "SELECT count(*) FROM paper_exit_commands WHERE trade_plan_id=:plan_id"
    ), {"plan_id": row["trade_plan_id"]}).scalar_one()
    if exit_dispatches:
        return None
    try:
        if exit_events:
            _verify_exit_event_chain(session, row["trade_plan_id"], plan)
        for event in exit_events:
            exit = _hydrate_exit(event["exit_snapshot"], str(event["exit_hash"]), plan)
            if (event["command_hashes"] or event["action_hashes"] or event["discrepancy_codes"]
                    or not observed_pristine_entry_placeholder(exit, plan)):
                return None
    except (PersistenceConflict, ValueError, TypeError, KeyError):
        return None
    return UnsentEntryReservation(
        plan.decision_hash, execution.client_order_id,
        canonical_hash({
            "kind": "VERIFIED_UNSENT_ENTRY_RESERVATION", "intent_hash": row["intent_request_hash"],
            "intent_events": tuple(dict(event) for event in events),
            "dispatch": dict(dispatch), "execution_hash": work["execution_hash"],
            "exit_events": tuple(dict(event) for event in exit_events),
        }),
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
        reservation = _unsent_entry_reservation(session, row)
        if reservation is not None:
            evidence_commitments.append((reservation.client_order_id, reservation.evidence_hash))
            continue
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
        quarantine_evidence: dict[str, object] | None = None
        if row["latest_intent_state"] == "QUARANTINED":
            # PS-103: known only with its exact PS-101 terminal broker fact;
            # otherwise excluded (fail closed), exactly as before PS-103.
            if not _verified_quarantined_entry_terminal(row):
                continue
            quarantine_evidence = {
                "fact_id": row["quarantine_fact_id"],
                "fact_key": row["quarantine_fact_key"],
                "fact_data": row["quarantine_fact_data"],
            }
        replace_not_applied = _verified_replace_not_applied(row)
        if quarantine_evidence is None and (
            _verified_exit_without_broker_order(row)
            or _verified_entry_stop_without_broker_order(row)
            or _verified_entry_without_broker_order(row)
            or (replace_not_applied and row["broker_order_id"] is None)
        ):
            # Commit the absence proof without inventing a broker identity.
            evidence_commitments.append((str(row["client_order_id"]),
                                         _known_terminal_order_evidence_hash(row)))
            continue
        row_codes = (
            ()
            if replace_not_applied or quarantine_evidence is not None
            else _known_terminal_order_codes(row)
        )
        codes.extend(row_codes)
        if not row_codes:
            # Alpaca's `after` filters submission time, not the time an old
            # GTC order filled or was observed. Verify its complete lineage
            # before using the hash-bound timestamp to exclude an older order.
            submitted_raw = row["raw_snapshot"].get("submitted_at")
            try:
                if not isinstance(submitted_raw, str):
                    raise ValueError("Missing broker submission timestamp.")
                submitted_at = datetime.fromisoformat(submitted_raw.replace("Z", "+00:00"))
                _aware(submitted_at, "submitted_at")
                if submitted_at > observed_through:
                    raise ValueError("Future broker submission timestamp.")
            except (TypeError, ValueError):
                codes.append("RECENT_ORDER_SUBMISSION_TIME_INVALID")
                continue
            verified_client_id = str(row["client_order_id"])
            evidence_hash = _known_terminal_order_evidence_hash(row)
            if quarantine_evidence is not None:
                # Bind the PS-101 fact too; other rows keep their exact hash.
                evidence_hash = canonical_hash(
                    {"order": evidence_hash, "quarantine_terminal_fact": quarantine_evidence}
                )
            evidence_commitments.append((verified_client_id, evidence_hash))
            if submitted_at <= observed_after:
                continue
            verified_ids.append(verified_client_id)
            verified_identities.append(_known_terminal_order_identity(row))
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
    } and not (terminal and _verified_compensated_broker_outcome(row)):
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
            "EXIT_REPLACE_STOP_SELL": "gtc",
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
                "known_open_orders_snapshot_hash",
                "portfolio_commitment_snapshot_hash",
            }
            for field in (
                "known_open_orders_snapshot_hash", "portfolio_commitment_snapshot_hash"
            ):
                value = intent.get(field)
                if (
                    not isinstance(value, str)
                    or len(value) != 64
                    or any(character not in "0123456789abcdef" for character in value)
                ):
                    return False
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
            "EXIT_REPLACE_STOP_SELL": "REPLACE_STOP_SELL",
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
            and _exit_replaced_identity_valid(purpose, attempt.get("cancel_identity"), raw)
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
                or purpose in {"EXIT_SUBMIT_STOP_SELL", "EXIT_REPLACE_STOP_SELL"}
                and str(request.get("order_type")).lower() == "stop"
                and str(request.get("time_in_force")).lower() == "gtc"
                and request.get("limit_price") is None
                and _optional_decimal(request.get("stop_price")) is not None
            )
        )
    except (ArithmeticError, TypeError, ValueError):
        return False


def _exit_replaced_identity_valid(purpose: str, identity: object, raw: Mapping[str, Any]) -> bool:
    """A submit names no replaced order; a replace names one other sell stop."""
    if purpose != "EXIT_REPLACE_STOP_SELL":
        return identity is None
    return bool(
        isinstance(identity, dict)
        and set(identity)
        == {
            "broker_order_id", "client_order_id", "symbol", "quantity", "filled_quantity",
            "side", "order_type", "time_in_force", "stop_price",
        }
        and isinstance(identity["broker_order_id"], str)
        and identity["broker_order_id"] != raw.get("broker_order_id")
        and isinstance(identity["client_order_id"], str)
        and identity["client_order_id"] != raw.get("client_order_id")
        and identity["symbol"] == raw.get("symbol")
        and str(identity["side"]).lower() == "sell"
        and identity["order_type"] == "stop"
        and identity["time_in_force"] == "gtc"
        and identity["filled_quantity"] == 0
        and _optional_decimal(identity["stop_price"]) is not None
    )


def _compensation_source_verified(row: RowMapping) -> bool:
    data = row["latest_attempt_data"]
    return bool(
        isinstance(data, dict)
        and row["latest_attempt_event"] == "ABANDONED"
        and data.get("boundary") == "COMPENSATION_AFTER_DEFINITIVE_REJECTION"
        and data.get("source_event_type") in {"REJECTED", "EXIT_TERMINAL_PARTIAL"}
        and type(data.get("source_event_sequence")) is int
        and type(row["latest_attempt_sequence"]) is int
        and data["source_event_sequence"] > 0
        and data["source_event_sequence"] == int(row["latest_attempt_sequence"])-1
        and data.get("source_event_hash") == canonical_hash({
            "attempt_id": row["attempt_id"], "event_type": data["source_event_type"],
            "data": data.get("source_event_data"),
        })
        and isinstance(data.get("source_event_data"), dict)
        and data.get("order") == data["source_event_data"].get("order")
        and data.get("broker") == data["source_event_data"].get("broker") == "ALPACA_PAPER"
    )


def _verified_compensated_broker_outcome(row: RowMapping) -> bool:
    data = row["latest_attempt_data"]
    if str(row["purpose"]) not in EXIT_ORDER_PURPOSES or not isinstance(data, dict):
        return False
    direct = row["latest_attempt_event"] == "EXIT_TERMINAL_PARTIAL"
    if not direct and not _compensation_source_verified(row):
        return False
    order = data.get("order")
    raw = row["raw_snapshot"]
    if not isinstance(order, dict) or not isinstance(raw, dict):
        return False
    try:
        filled = Decimal(str(order["filled_quantity"]))
        quantity = Decimal(str(order["quantity"]))
        actual = Decimal(str(raw["filled_quantity"]))
        partial = direct or data.get("source_event_type") == "EXIT_TERMINAL_PARTIAL"
        return bool(
            filled.is_finite() and quantity.is_finite() and actual.is_finite()
            and 0 <= filled < quantity and filled == actual
            and (not partial or (row["purpose"] == "EXIT_SUBMIT_MARKET_SELL" and filled > 0))
            and str(order.get("status", "")).lower() in {"rejected", "canceled", "expired"}
            and str(order.get("status", "")).lower() == str(raw.get("status", "")).lower()
        )
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return False


def _verified_exit_without_broker_order(row: RowMapping) -> bool:
    data = row["latest_attempt_data"]
    if (
        row["purpose"] not in EXIT_ORDER_PURPOSES
        or row["latest_intent_state"] != "REJECTED"
        or row["latest_attempt_event"] != "ABANDONED"
        or row["broker_order_id"] is not None or row["raw_snapshot"] is not None
        or not isinstance(data, dict)
    ):
        return False
    never_sent = (row["latest_attempt_sequence"] == row["attempt_event_count"] == 1
                  and data.get("boundary") == "ABANDONED_BEFORE_BROKER_HTTP"
                  and data.get("reason") == "EXIT_ACTION_EVIDENCE_EXPIRED")
    rejected = (_compensation_source_verified(row)
                and data.get("source_event_type") == "REJECTED" and data.get("order") is None)
    if not never_sent and not rejected:
        return False
    expected_absences = {
        "RECENT_ORDER_BROKER_OUTCOME_UNVERIFIED", "RECENT_ORDER_BROKER_OBSERVATION_CORRUPT",
        "RECENT_ORDER_REQUEST_SEMANTIC_MISMATCH", "RECENT_ORDER_ATTEMPT_OUTCOME_IDENTITY_MISMATCH",
        "RECENT_ORDER_BROKER_STATUS_NOT_TERMINAL",
    }
    if set(_known_terminal_order_codes(row)) - expected_absences:
        return False
    attempt = row["attempt_request_snapshot"]
    request = attempt.get("request") if isinstance(attempt, dict) else None
    return bool(isinstance(request, dict) and _recent_order_request_semantics_match(
        row, request, row["client_order_id"],
    ))


# PS-107: why a never-SENT entry reservation was abandoned (workflow vocabulary).
ENTRY_UNSENT_ABANDON_REASONS = frozenset({
    "PLAN_EXPIRED",
    "UNSENT_RESERVATION_STALE",
    "DISPATCH_OBSERVATION_STALE",
    "DISPATCH_REVALIDATION_CANCELED",
})


def _verified_entry_without_broker_order(row: RowMapping) -> bool:
    """PS-107: an ENTRY reservation abandoned before any broker HTTP.

    Exactly one shape: purpose ``ENTRY``, intent ``REJECTED`` by
    ``ENTRY_UNSENT_ABANDONED`` whose data equals the attempt's single event,
    ``ABANDONED`` with boundary ``ABANDONED_BEFORE_BROKER_HTTP``, a supported
    reason and a client-order-id lookup that returned not-found for this
    order; no broker order id and no broker observation; and an attempt
    request that is the plan's bounded DAY limit BUY. Only the absence codes
    are tolerated; every lineage and hash check still applies. The caller
    commits the evidence hash only, never a broker identity.
    """
    data = row["latest_attempt_data"]
    if (
        row["purpose"] != "ENTRY"
        or row["latest_intent_state"] != "REJECTED"
        or row["latest_intent_reason"] != "ENTRY_UNSENT_ABANDONED"
        or row["latest_attempt_event"] != "ABANDONED"
        or row["latest_attempt_sequence"] != 1
        or row["attempt_event_count"] != 1
        or row["broker_order_id"] is not None
        or row["raw_snapshot"] is not None
        or not isinstance(data, dict)
        or row["latest_intent_data"] != data
    ):
        return False
    lookup = data.get("broker_lookup")
    if (
        set(data) != {"dispatch_id", "reason", "boundary", "broker_lookup"}
        or data.get("boundary") != "ABANDONED_BEFORE_BROKER_HTTP"
        or data.get("reason") not in ENTRY_UNSENT_ABANDON_REASONS
        or not isinstance(lookup, dict)
        or lookup != {"client_order_id": row["client_order_id"], "result": "NOT_FOUND"}
    ):
        return False
    expected_absences = {
        "RECENT_ORDER_BROKER_OUTCOME_UNVERIFIED", "RECENT_ORDER_BROKER_OBSERVATION_CORRUPT",
        "RECENT_ORDER_REQUEST_SEMANTIC_MISMATCH", "RECENT_ORDER_ATTEMPT_OUTCOME_IDENTITY_MISMATCH",
        "RECENT_ORDER_BROKER_STATUS_NOT_TERMINAL",
    }
    if set(_known_terminal_order_codes(row)) - expected_absences:
        return False
    # The order the attempt asked for, checked against the plan's entry rules.
    intended = {
        "quantity": row["plan_quantity"], "side": "BUY", "order_type": "limit",
        "time_in_force": "day", "limit_price": row["plan_maximum_entry"], "stop_price": None,
    }
    return _recent_order_request_semantics_match(row, intended, row["client_order_id"])


def _verified_entry_stop_without_broker_order(row: RowMapping) -> bool:
    """PS-102: an entry-side protective stop the broker refused at submission.

    Scope is exactly one shape: purpose ``ENSURE_PROTECTIVE_STOP``, intent
    ``REJECTED`` by the PS-102 fact that names this attempt, the attempt's two
    events ``SENT`` then ``REJECTED`` (no broker order id), no broker
    observation, and an attempt request that is a GTC sell stop at the plan's
    initial stop. A legacy row closed by reconciliation must also carry its
    client-order-id lookup that returned not-found. Only the absence codes are
    tolerated; every lineage and hash check still applies. The caller commits
    the evidence hash only, never a broker identity.
    """
    data = row["latest_intent_data"]
    attempt_data = row["latest_attempt_data"]
    if (
        row["purpose"] != "ENSURE_PROTECTIVE_STOP"
        or row["latest_intent_state"] != "REJECTED"
        or row["latest_intent_reason"] not in PS102_REJECTED_STOP_REASONS
        or row["latest_attempt_event"] != "REJECTED"
        or row["latest_attempt_sequence"] != 2
        or row["attempt_event_count"] != 2
        or row["broker_order_id"] is not None
        or row["raw_snapshot"] is not None
        or not isinstance(data, dict)
        or not isinstance(attempt_data, dict)
        or data.get("safety_rule") != "PS-102"
        or data.get("attempt_id") != str(row["attempt_id"])
        or attempt_data.get("outcome") != "REJECTED"
        or "broker_order_id" in attempt_data
    ):
        return False
    if row["latest_intent_reason"] == PS102_REJECTED_STOP_RECONCILED_REASON:
        lookup = data.get("lookup")
        if not (
            isinstance(lookup, dict)
            and lookup.get("result") == "NOT_FOUND"
            and lookup.get("client_order_id") == row["client_order_id"]
        ):
            return False
    expected_absences = {
        "RECENT_ORDER_BROKER_OUTCOME_UNVERIFIED", "RECENT_ORDER_BROKER_OBSERVATION_CORRUPT",
        "RECENT_ORDER_REQUEST_SEMANTIC_MISMATCH", "RECENT_ORDER_ATTEMPT_OUTCOME_IDENTITY_MISMATCH",
        "RECENT_ORDER_BROKER_STATUS_NOT_TERMINAL",
    }
    if set(_known_terminal_order_codes(row)) - expected_absences:
        return False
    attempt = row["attempt_request_snapshot"]
    if not isinstance(attempt, dict):
        return False
    # The order the attempt asked for, checked against the plan's stop rules.
    requested = {
        "quantity": attempt.get("quantity"),
        "side": "sell",
        "order_type": "stop",
        "time_in_force": "gtc",
        "limit_price": None,
        "stop_price": attempt.get("protective_stop_price"),
    }
    return _recent_order_request_semantics_match(row, requested, row["client_order_id"])


def _verified_quarantined_entry_terminal(row: RowMapping) -> bool:
    """PS-103: a QUARANTINED entry order whose terminal broker state is journaled.

    The intent stays QUARANTINED; this only lets reconciliation know the order.
    Required, all fail-closed: purpose ``ENTRY``; exactly one PS-101
    ``BROKER_TERMINAL_OBSERVED_WHILE_QUARANTINED`` fact for the intent, naming
    this broker order, the latest observation's terminal status and its target
    state under the PS-101 idempotency key; and every known-terminal check on
    the latest observation (lineage, hashes, request semantics, outcome
    identity, terminal broker status) except the intent-state one. The
    semantic identity is then built from that journaled observation, so any
    difference from what the broker reports still mismatches at the checkpoint.
    """
    if row["purpose"] != "ENTRY" or row["latest_intent_state"] != "QUARANTINED":
        return False
    fact = row.get("quarantine_fact_data")
    broker_order_id = row["broker_order_id"]
    broker_status = row["broker_status"]
    if (
        row.get("quarantine_fact_count") != 1
        or row.get("quarantine_fact_entity_type") != "order_intent"
        or not isinstance(fact, dict)
        or not isinstance(broker_order_id, str)
        or not broker_order_id
        or not isinstance(broker_status, str)
    ):
        return False
    try:
        status_class = classify_order_status(broker_status)
    except ValueError:
        return False
    normalized = broker_status.strip().lower()
    if status_class is AlpacaOrderStatusClass.FILLED:
        target = "FILLED"
    elif status_class in {
        AlpacaOrderStatusClass.TERMINAL_UNFILLED,
        AlpacaOrderStatusClass.REPLACED,
    }:
        target = (
            "REJECTED"
            if normalized == "rejected"
            else "EXPIRED"
            if normalized == "expired"
            else "CANCELED"
        )
    else:
        return False
    fact_status = fact.get("broker_status")
    expected_key = (
        f"broker-terminal-quarantined:{row['order_intent_id']}:{target}:{broker_order_id}"
    )
    if (
        set(fact)
        != {
            "broker", "broker_order_id", "broker_status", "intent_state",
            "unrecorded_target_state",
        }
        or fact.get("broker") != "ALPACA_PAPER"
        or fact.get("broker_order_id") != broker_order_id
        or not isinstance(fact_status, str)
        or fact_status.strip().lower() != normalized
        or fact.get("intent_state") != "QUARANTINED"
        or fact.get("unrecorded_target_state") != target
        or row.get("quarantine_fact_key") != expected_key
    ):
        return False
    return set(_known_terminal_order_codes(row)) == {"RECENT_ORDER_INTENT_NOT_TERMINAL"}


def _verified_replace_not_applied(row: RowMapping) -> bool:
    """A stop replace that never took effect, resolved by reading both orders.

    The attempt ends ``EXIT_REPLACE_NOT_APPLIED`` holding the prior order fact
    (not a replacement), and the replace intent is ``REJECTED``. Either no
    replacement order exists (absence proof only), or Alpaca created it and
    refused it unfilled (its observation is the terminal identity). Every
    other lineage, hash and semantic check still applies.
    """
    data = row["latest_attempt_data"]
    attempt = row["attempt_request_snapshot"]
    if (
        row["purpose"] != "EXIT_REPLACE_STOP_SELL"
        or row["latest_intent_state"] != "REJECTED"
        or row["latest_attempt_event"] != "EXIT_REPLACE_NOT_APPLIED"
        or not isinstance(data, dict)
        or data.get("broker") != "ALPACA_PAPER"
        or not isinstance(data.get("order"), dict)
        or not isinstance(attempt, dict)
        or not isinstance(attempt.get("cancel_identity"), dict)
        or not isinstance(attempt.get("request"), dict)
    ):
        return False
    prior, identity = data["order"], attempt["cancel_identity"]
    if (
        prior.get("broker_order_id") != identity.get("broker_order_id")
        or prior.get("client_order_id") != identity.get("client_order_id")
    ):
        return False
    tolerated = {
        "RECENT_ORDER_BROKER_OUTCOME_UNVERIFIED",
        "RECENT_ORDER_ATTEMPT_OUTCOME_IDENTITY_MISMATCH",
    }
    codes = set(_known_terminal_order_codes(row))
    if row["broker_order_id"] is None:
        tolerated |= {
            "RECENT_ORDER_BROKER_OBSERVATION_CORRUPT",
            "RECENT_ORDER_REQUEST_SEMANTIC_MISMATCH",
            "RECENT_ORDER_BROKER_STATUS_NOT_TERMINAL",
        }
        return row["raw_snapshot"] is None and not codes - tolerated and (
            _recent_order_request_semantics_match(
                row, attempt["request"], row["client_order_id"]
            )
        )
    raw = row["raw_snapshot"]
    try:
        return bool(
            not codes - tolerated
            and isinstance(raw, dict)
            and str(raw.get("status", "")).lower() in {"rejected", "canceled", "expired"}
            and Decimal(str(raw["filled_quantity"])) == 0
        )
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return False


def _attempt_outcome_identity_matches(
    row: RowMapping, raw: object, client_order_id: object
) -> bool:
    data = row["latest_attempt_data"]
    if not isinstance(data, dict) or not isinstance(raw, dict):
        return False
    nested = data.get("order")
    purpose_is_exit = str(row["purpose"]) in EXIT_ORDER_PURPOSES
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


def _advisory_lock(session: Session, scope: str) -> None:
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(CAST(:scope AS text), 0))"),
        {"scope": scope},
    )


def _expire_unsubmitted_entry_plans(
    session: Session, *, expired_at: datetime
) -> tuple[uuid.UUID, ...]:
    """Atomically retire entry windows that ended before any submission intent."""
    rows = (
        session.execute(
            text(EXPIRE_UNSUBMITTED_ENTRY_PLANS_SQL),
            {"expired_at": expired_at},
        )
        .mappings()
        .all()
    )
    expired_ids: list[uuid.UUID] = []
    for row in rows:
        plan_id = cast(uuid.UUID, row["id"])
        plan_expires_at = cast(datetime, row["expires_at"])
        _append_audit(
            session,
            entity_type="trade_plan",
            entity_id=plan_id,
            action="PAPER_TRADE_PLAN_EXPIRED_UNSUBMITTED",
            idempotency_key=f"paper-plan-natural-expiry:{plan_id}",
            data={
                "decision_hash": row["decision_hash"],
                "expired_at": plan_expires_at,
                "reason_codes": ("ENTRY_WINDOW_EXPIRED",),
                "submission_attempted": False,
            },
            occurred_at=expired_at,
        )
        expired_ids.append(plan_id)
    return tuple(expired_ids)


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
