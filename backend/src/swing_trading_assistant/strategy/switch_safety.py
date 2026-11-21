"""Read-only lifecycle evidence for Paper strategy switches.

Switches no longer require a flat book: open positions are allowed when each is
a verified, protected immutable plan contract (see `protected_open_contracts`).

A position may come from a partial entry fill: the exit journal froze
``0 < frozen_entry_quantity <= plan.quantity``. A full fill needs nothing more.
A partial fill is accepted only with positive evidence that the entry order is
finished at the broker (latest intent event CANCELED/EXPIRED and matching
terminal CURRENT broker observations, see `_entry_terminally_partial`); an
entry that may still fill (PARTIALLY_FILLED, CANCEL_PENDING, ...) is never
protected, and its stops must cover the filled, not the planned, quantity.

An ENTRY fill remains an immutable order fact after its trade closes. Completion
is derived from the exit journal, never written back over order/audit history.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from swing_trading_assistant.persistence.paper_execution import (
    OUTSTANDING_DISPATCHES_SQL,
    PersistenceConflict,
    _checkpoint_open_order_semantics,
    _known_open_orders_from_session,
    _known_terminal_recent_orders_from_session,
    _portfolio_commitment_from_session,
)
from swing_trading_assistant.persistence.paper_exit import (
    EXIT_PLAN_SQL,
    OUTSTANDING_EXIT_DISPATCHES_SQL,
    _hydrate_exit,
    _hydrate_verified_plan,
    _latest_exit_event,
    _verify_exit_event_chain,
)
from swing_trading_assistant.strategy.exit_policy import CHAMPION_ACTIVATABLE_EXIT_POLICIES


def complete_switch_checkpoint(checkpoint: Mapping[Any, Any]) -> bool:
    """Require the complete order/position evidence bound to this observation."""
    observed = checkpoint["broker_observed_at"]
    return (
        checkpoint["snapshot_broker"] == "ALPACA_PAPER"
        and checkpoint["snapshot_observed_at"] == observed
        and all(checkpoint[name] is True for name in (
            "open_orders_complete", "recent_orders_complete",
            "known_terminal_recent_orders_complete", "known_open_orders_complete",
        ))
        and all(checkpoint[name] is not None for name in (
            "known_terminal_recent_orders_snapshot_hash", "recent_order_semantic_snapshot_hash",
            "known_open_orders_snapshot_hash", "portfolio_commitment_snapshot_hash",
        ))
        and checkpoint["known_terminal_recent_orders_observed_through"] == observed
        and checkpoint["known_terminal_recent_orders_observed_after"] is not None
        and checkpoint["known_terminal_recent_orders_observed_after"] < observed
        and checkpoint["discrepancy_codes"] == []
    )


def unresolved_entries(
    session: Session, *, checkpoint: Mapping[Any, Any] | None,
    protected_plan_hashes: frozenset[str] = frozenset(),
) -> bool:
    # Reuse the journals' outstanding-dispatch definitions across all Paper
    # plans, including terminal intents/plans; neither label clears queued work.
    for query, key in ((OUTSTANDING_DISPATCHES_SQL, "dispatch"),
                       (OUTSTANDING_EXIT_DISPATCHES_SQL, "command")):
        query = query.replace(
            f"WHERE {key}.trade_plan_id = :trade_plan_id",
            f"WHERE {key}.trade_plan_id IN (SELECT id FROM trade_plans "
            "WHERE portfolio = 'CHAMPION_PAPER')",
        )
        if session.execute(text(query)).first() is not None:
            return True
    rows = session.execute(text("""
        SELECT plan.decision_hash, plan.state AS plan_state,
               intent.client_order_id, COALESCE(latest.state, intent.state) AS state
        FROM order_intents intent
        JOIN trade_plans plan ON plan.id = intent.trade_plan_id
        LEFT JOIN LATERAL (
          SELECT event.state FROM order_intent_events event
          WHERE event.order_intent_id = intent.id
          ORDER BY event.event_version DESC LIMIT 1
        ) latest ON true
        WHERE plan.portfolio = 'CHAMPION_PAPER' AND intent.purpose = 'ENTRY'
          AND COALESCE(latest.state, intent.state) NOT IN
              ('CLOSED', 'REJECTED', 'EXPIRED', 'CANCELED', 'QUARANTINED')
    """)).mappings().all()
    # Broker-open orders always veto a flat switch, even if local intent state
    # claims terminality. Unknown/queued/partial local entries also always veto.
    if checkpoint is None or (
        not protected_plan_hashes and checkpoint["open_order_client_ids"] != []
    ):
        return True
    for row in rows:
        if (row["plan_state"] == "ACTIVE" and row["state"] in {"FILLED", "PROTECTED"}
                and row["decision_hash"] in protected_plan_hashes):
            continue
        if row["state"] not in {"FILLED", "PROTECTED"} or row["plan_state"] != "CLOSED":
            return True
        try:
            plan_row = session.execute(text(EXIT_PLAN_SQL), {
                "decision_hash": row["decision_hash"],
            }).mappings().one_or_none()
            if plan_row is None:
                return True
            plan = _hydrate_verified_plan(plan_row)
            latest = _latest_exit_event(session, plan_row["id"])
            if latest is None or latest["phase"] != "CLOSED":
                return True
            exit = _hydrate_exit(latest["exit_snapshot"], str(latest["exit_hash"]), plan)
            if (
                exit.phase.value != "CLOSED"
                or exit.entry_client_order_id != row["client_order_id"]
                or exit.frozen_entry_quantity != plan.quantity
                or exit.last_broker_position_quantity != 0
                or exit.last_observed_at is None
                or exit.last_observed_at > checkpoint["broker_observed_at"]
                or exit.pending_command_id is not None
                or exit.discrepancy_codes
                or latest["discrepancy_codes"]
            ):
                return True
            _verify_exit_event_chain(session, plan_row["id"], plan)
            if session.execute(text(OUTSTANDING_EXIT_DISPATCHES_SQL), {
                "trade_plan_id": plan_row["id"],
            }).first() is not None:
                return True
        except (PersistenceConflict, KeyError, TypeError, ValueError):
            return True
    # Active journal work is unsafe even if a stale local order appears terminal.
    return bool(session.execute(text("""
        SELECT EXISTS (
          SELECT 1 FROM trade_plans plan
          WHERE plan.portfolio = 'CHAMPION_PAPER' AND plan.state = 'ACTIVE'
            AND NOT (plan.decision_hash = ANY(CAST(:protected AS text[])))
        )
    """), {"protected": sorted(protected_plan_hashes)}).scalar_one())


# Latest order_intent_events states proving a partially filled ENTRY order is
# finished at the broker with no cancel pending. Reachable partial-fill endings:
# PARTIALLY_FILLED/CANCEL_PENDING -> CANCELED (remainder canceled), and
# ACKNOWLEDGED -> CANCELED/EXPIRED when the first observation of the DAY order is
# already terminal with 0 < filled < requested. PARTIALLY_FILLED/CANCEL_PENDING
# -> EXPIRED is not a permitted intent transition. FILLED means a full fill and
# PROTECTED/CLOSED are never written for a partial entry, so neither is accepted.
TERMINAL_PARTIAL_ENTRY_STATES = frozenset({"CANCELED", "EXPIRED"})

_TERMINAL_PARTIAL_ENTRY_SQL = """
SELECT latest.state AS intent_state, observation.status, observation.side,
       observation.observation_quality, observation.requested_quantity,
       observation.cumulative_filled_quantity
FROM order_intents intent
LEFT JOIN LATERAL (
  SELECT event.state FROM order_intent_events event
  WHERE event.order_intent_id = intent.id
  ORDER BY event.event_version DESC LIMIT 1
) latest ON true
LEFT JOIN paper_order_observations observation
  ON observation.order_intent_id = intent.id
 AND observation.broker = 'ALPACA_PAPER'
 AND observation.observed_at = (
   SELECT max(candidate.observed_at) FROM paper_order_observations candidate
   WHERE candidate.order_intent_id = intent.id AND candidate.broker = 'ALPACA_PAPER'
 )
WHERE intent.trade_plan_id = :plan_id AND intent.purpose = 'ENTRY'
  AND intent.client_order_id = :client_order_id
"""


def _entry_terminally_partial(
    session: Session,
    *,
    plan_id: Any,
    client_order_id: str,
    frozen_quantity: int,
    plan_quantity: int,
) -> bool:
    """Positive journal evidence that a partially filled entry can fill no more.

    Requires exactly one ENTRY intent of the plan with the exit journal's entry
    client order id, whose latest intent event (never ``order_intents.state``)
    is CANCELED or EXPIRED, and whose latest broker observations (every row at
    the newest ``observed_at``) are CURRENT BUY rows with the same terminal
    status, ``requested_quantity == plan.quantity`` and
    ``cumulative_filled_quantity == frozen_entry_quantity``. Anything missing
    or different fails closed.
    """
    try:
        rows = session.execute(text(_TERMINAL_PARTIAL_ENTRY_SQL), {
            "plan_id": plan_id, "client_order_id": client_order_id,
        }).mappings().all()
        if not rows:
            return False
        state = rows[0]["intent_state"]
        return state in TERMINAL_PARTIAL_ENTRY_STATES and all(
            row["intent_state"] == state
            and row["status"] is not None
            and str(row["status"]).upper() == state
            and str(row["side"]).upper() == "BUY"
            and row["observation_quality"] == "CURRENT"
            and Decimal(str(row["requested_quantity"])) == Decimal(plan_quantity)
            and Decimal(str(row["cumulative_filled_quantity"])) == Decimal(frozen_quantity)
            for row in rows
        )
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return False


def protected_open_contracts(
    session: Session,
    *,
    now: datetime,
) -> tuple[Mapping[Any, Any], frozenset[str]] | None:
    """Verify every open position is a protected, intact immutable plan contract.

    Generic over strategy version and exit policy: each open plan keeps the
    contract it was published under. Returns the (fresh) checkpoint and the
    protected plan hashes, or None when any position is not verifiably safe.

    Frozen entry quantity must satisfy ``0 < frozen <= plan.quantity``; when it
    is below the plan quantity the entry must be proven terminal by
    `_entry_terminally_partial` (fails closed on missing or mismatched rows).
    """
    checkpoint = (
        session.execute(
            text("""
        SELECT c.* FROM paper_broker_checkpoints c
        JOIN portfolios p ON p.id=c.portfolio_id
        WHERE p.portfolio_key='CHAMPION_PAPER'
        ORDER BY c.broker_observed_at DESC,c.id DESC LIMIT 1
    """)
        )
        .mappings()
        .one()
    )
    if not now - timedelta(seconds=120) <= checkpoint["broker_observed_at"] <= now:
        return None
    portfolio_id = checkpoint["portfolio_id"]
    commitment = _portfolio_commitment_from_session(session, portfolio_id=portfolio_id)
    positions = {str(k): Decimal(str(v)) for k, v in commitment.positions.items()}
    if (
        not commitment.complete
        or not positions
        or commitment.snapshot_hash != checkpoint["portfolio_commitment_snapshot_hash"]
        or positions != {k: Decimal(v) for k, v in checkpoint["actual_positions"].items()}
        or checkpoint["actual_positions"] != checkpoint["expected_positions"]
    ):
        return None
    known = _known_open_orders_from_session(
        session,
        portfolio_id=portfolio_id,
        observed_through=checkpoint["broker_observed_at"],
        limit=500,
    )
    current_open = _known_open_orders_from_session(
        session,
        portfolio_id=portfolio_id,
        observed_through=now,
        limit=500,
    )
    semantics = _checkpoint_open_order_semantics(
        {**checkpoint, "checkpoint_broker": "ALPACA_PAPER"}
    )
    recent = _known_terminal_recent_orders_from_session(
        session,
        portfolio_id=portfolio_id,
        observed_after=checkpoint["known_terminal_recent_orders_observed_after"],
        observed_through=checkpoint["known_terminal_recent_orders_observed_through"],
        limit=500,
    )
    if (
        not known.complete
        or not recent.complete
        or not current_open.complete
        or current_open.identities != known.identities
        or recent.snapshot_hash != checkpoint["known_terminal_recent_orders_snapshot_hash"]
        or known.snapshot_hash != checkpoint["known_open_orders_snapshot_hash"]
        or known.identities != semantics
        or sorted(o.client_order_id for o in known.identities)
        != sorted(checkpoint["open_order_client_ids"])
    ):
        return None
    expected_symbols = set()
    for decision_hash in commitment.decision_hashes:
        row = (
            session.execute(text(EXIT_PLAN_SQL), {"decision_hash": decision_hash}).mappings().one()
        )
        plan = _hydrate_verified_plan(row)
        latest = _latest_exit_event(session, row["id"])
        if latest is None:
            return None
        exit = _hydrate_exit(latest["exit_snapshot"], str(latest["exit_hash"]), plan)
        _verify_exit_event_chain(session, row["id"], plan)
        quantity = exit.frozen_entry_quantity - exit.first_reduction_filled_quantity
        stops = [o for o in known.identities if o.symbol == plan.symbol]
        if (
            plan.exit_lifecycle.exit_policy not in CHAMPION_ACTIVATABLE_EXIT_POLICIES
            or row["state"] != "ACTIVE"
            or exit.phase.value not in {"INITIAL_PROTECTION", "RUNNER"}
            or not 0 < exit.frozen_entry_quantity <= plan.quantity
            or (
                exit.frozen_entry_quantity < plan.quantity
                and not _entry_terminally_partial(
                    session,
                    plan_id=row["id"],
                    client_order_id=exit.entry_client_order_id,
                    frozen_quantity=exit.frozen_entry_quantity,
                    plan_quantity=plan.quantity,
                )
            )
            or quantity <= 0
            or exit.last_broker_position_quantity != quantity
            or exit.pending_command_id is not None
            or exit.pending_runner_stop is not None
            or exit.pending_full_exit_kind is not None
            or exit.restore_context is not None
            or exit.discrepancy_codes
            or latest["discrepancy_codes"]
            or exit.last_observed_at is None
            or exit.last_observed_at > checkpoint["broker_observed_at"]
            or not stops
            or sum(o.quantity for o in stops) != quantity
            or any(
                o.side.value != "sell"
                or o.order_type != "stop"
                or o.time_in_force != "gtc"
                or o.status not in {"new", "accepted"}
                or o.filled_quantity != 0
                or o.quantity <= 0
                or o.stop_price != exit.previous_confirmed_stop
                for o in stops
            )
        ):
            return None
        expected_symbols.add(plan.symbol)
    if {o.symbol for o in known.identities} != expected_symbols:
        return None
    return checkpoint, frozenset(commitment.decision_hashes)
