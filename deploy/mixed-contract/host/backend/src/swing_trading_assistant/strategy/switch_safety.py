"""Read-only lifecycle evidence for flat-only Paper strategy switches.

An ENTRY fill remains an immutable order fact after its trade closes. Completion
is derived from the exit journal, never written back over order/audit history.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from swing_trading_assistant.persistence.paper_execution import (
    OUTSTANDING_DISPATCHES_SQL,
    PersistenceConflict,
)
from swing_trading_assistant.persistence.paper_exit import (
    EXIT_PLAN_SQL,
    OUTSTANDING_EXIT_DISPATCHES_SQL,
    _hydrate_exit,
    _hydrate_verified_plan,
    _latest_exit_event,
    _verify_exit_event_chain,
)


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
