"""Fail-closed exception only for the explicit Paper exit-policy-only transition."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from swing_trading_assistant.persistence.paper_execution import (
    PersistenceConflict,
    _checkpoint_open_order_semantics,
    _known_open_orders_from_session,
    _known_terminal_recent_orders_from_session,
    _portfolio_commitment_from_session,
)
from swing_trading_assistant.persistence.paper_exit import (
    EXIT_PLAN_SQL,
    _hydrate_exit,
    _hydrate_verified_plan,
    _latest_exit_event,
    _verify_exit_event_chain,
)
from swing_trading_assistant.strategy import promotion
from swing_trading_assistant.strategy.switch_safety import unresolved_entries

_ALLOWED = frozenset(
    {
        "PAPER_STRATEGY_SWITCH_DEFERRED_OPEN_POSITIONS",
        "PAPER_STRATEGY_SWITCH_DEFERRED_NONTERMINAL_ENTRY",
    }
)


def safety_reasons(session: Session, *, now: datetime) -> tuple[str, ...]:
    """Caller holds activation then portfolio-entry locks through activation commit.

    All new exit transitions/checkpoints and entry claims share the portfolio lock.
    Outstanding dispatches veto the exception, including already terminal plans.
    """
    reasons = promotion._switch_safety_reasons(session, now=now)
    if not reasons or any(reason not in _ALLOWED for reason in reasons):
        return reasons
    try:
        protected = _protected_contracts(session, now=now)
        if protected is None:
            return (*reasons, "MIXED_CONTRACT_PROTECTION_NOT_VERIFIED")
        checkpoint, hashes = protected
        if unresolved_entries(session, checkpoint=checkpoint, protected_plan_hashes=hashes):
            return (*reasons, "MIXED_CONTRACT_UNSAFE_ENTRY_OR_DISPATCH")
    except (ArithmeticError, KeyError, TypeError, ValueError, PersistenceConflict):
        return (*reasons, "MIXED_CONTRACT_EVIDENCE_INVALID")
    return ()


def _protected_contracts(
    session: Session,
    *,
    now: datetime,
) -> tuple[Mapping[Any, Any], frozenset[str]] | None:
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
            plan.strategy_version != promotion.RESEARCH_VERSION
            or plan.exit_lifecycle.exit_policy != "fixed-10-v1"
            or row["state"] != "ACTIVE"
            or exit.phase.value not in {"INITIAL_PROTECTION", "RUNNER"}
            or exit.frozen_entry_quantity != plan.quantity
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
