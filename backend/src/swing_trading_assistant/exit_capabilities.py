"""Reporting-only proof types; never accepted as execution or admission inputs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from swing_trading_assistant.brokers import (
    PaperOrderSemanticIdentity,
    PaperOrderSide,
)
from swing_trading_assistant.execution import EntryIntentStatus, PaperExit, PaperExitPhase
from swing_trading_assistant.execution.paper_exit import (
    _entry_metrics,
    _observation_codes,
    _time_exit_due,
)
from swing_trading_assistant.persistence.paper_execution import canonical_hash

if TYPE_CHECKING:
    from swing_trading_assistant.worker import PaperExitMarketEvidenceFacts, PaperExitRecoveryWork


@dataclass(frozen=True, slots=True)
class HoldingCapabilityReport:
    symbol: str
    phase: str
    protection_verified_at: str
    protection_identity_hash: str
    last_full_observed_at: str
    missing_observation_since: str | None
    unavailable_actions: tuple[str, ...]
    coverage: str = "VERIFIED_AT_OBSERVATION"


@dataclass(frozen=True, slots=True)
class ExitCapabilityAssessment:
    classification_as_of: str
    reporting_valid_until: str
    exposure_symbols: tuple[str, ...]
    holdings: tuple[HoldingCapabilityReport, ...]
    schema_version: int = 1
    classification: str = "PROTECTED_DATA_LIMITED"
    reconciliation_status: str = "CLEAR"
    new_entry_authorized: bool = False


@dataclass(frozen=True, slots=True)
class ProtectionObservation:
    """Internal exact identities, not serialized into the public worker report."""

    report: HoldingCapabilityReport
    plan_decision_hash: str
    expected_exit: PaperExit
    quantity: int
    orders: tuple[PaperOrderSemanticIdentity, ...]
    monitoring_deadline: datetime


def protection_observation(
    work: PaperExitRecoveryWork, facts: PaperExitMarketEvidenceFacts, *, limited: bool,
    expected_exit: PaperExit | None = None,
) -> ProtectionObservation | None:
    """Verify protection at collection, without asserting unseen trade history."""
    o, snapshot, current = facts.observation, facts.broker_snapshot, work.exit
    allowed = {"MARKET_SNAPSHOT_STALE", "LAST_TRADE_STALE"} if limited else set()
    if set(_observation_codes(current, work.plan, o)) != allowed:
        return None
    quantity = current.frozen_entry_quantity - current.first_reduction_filled_quantity
    stop = current.previous_confirmed_stop or work.plan.initial_stop
    actual, risk, target = _entry_metrics(work.plan, o.entry_fills)
    if (
        current.phase not in {PaperExitPhase.INITIAL_PROTECTION, PaperExitPhase.RUNNER}
        or current.pending_command_id is not None or current.discrepancy_codes
        or current.pending_runner_stop is not None
        or work.transition.commands or work.transition.discrepancy_codes or work.dispatches
        or not current.frozen_entry_fills or current.frozen_entry_fills != o.entry_fills
        or current.last_observed_at is None or quantity <= 0
        or (current.actual_entry, current.initial_risk, current.first_target)
        != (actual, risk, target)
        or current.first_reduction_filled_quantity != o.first_reduction_filled_quantity
        or o.entry_intent_status is not EntryIntentStatus.FILLED
        or o.broker_position_quantity != quantity or snapshot.position_quantity != quantity
        or o.confirmed_protective_quantity != quantity or o.confirmed_stop != stop
        or snapshot.aggregate_open_sell_quantity != quantity
        or snapshot.available_long_quantity != 0
        or not snapshot.complete or not o.regular_session_open
        or o.protective_triggered_or_filled or o.emergency_exit_required
        or o.mandatory_event_exit_due or _time_exit_due(o)
    ):
        return None
    from swing_trading_assistant.paper_exit_observation import (
        _valid_entry_order,
        _validated_order_fills,
    )
    from swing_trading_assistant.workflows.paper_exit_application import (
        _initial_protection_recovery_codes,
    )

    entry = snapshot.entry_order
    if (
        entry is None or not _valid_entry_order(work.plan, entry) or entry.status != "filled"
        or entry not in snapshot.recent_orders
        or _validated_order_fills(
            entry, [fill for fill in snapshot.recent_fills
                    if fill.broker_order_id == entry.broker_order_id],
            expected_side=PaperOrderSide.BUY,
        ) is None
        or current.phase is PaperExitPhase.INITIAL_PROTECTION
        and _initial_protection_recovery_codes(work.plan, work.transition, snapshot)
    ):
        return None
    times = (facts.quote_at, facts.facts_started_at, facts.events_valid_until,
             facts.session_close_at, o.observed_at)
    if any(t.tzinfo is None or t.utcoffset() is None for t in times):
        return None
    if (
        not timedelta(0) <= o.observed_at - facts.quote_at <= timedelta(seconds=5)
        or not timedelta(0) <= o.observed_at - facts.facts_started_at <= timedelta(seconds=5)
        or not o.observed_at < min(facts.events_valid_until, facts.session_close_at)
        or not all(p.is_finite() and p > 0 for p in (facts.bid, facts.ask))
        or not stop < facts.bid < facts.ask
        or o.last_trade <= stop
        or (facts.ask - facts.bid) / ((facts.ask + facts.bid) / 2) > Decimal("0.0025")
    ):
        return None
    orders = tuple(sorted(
        (PaperOrderSemanticIdentity.from_order(order) for order in snapshot.protective_orders),
        key=lambda order: order.client_order_id,
    ))
    if (
        not orders or len({order.client_order_id for order in orders}) != len(orders)
        or len({order.broker_order_id for order in orders}) != len(orders)
        or any(order.symbol != work.plan.symbol or order.side is not PaperOrderSide.SELL
               or order.order_type != "stop" or order.time_in_force != "gtc"
               or order.status != "new" or order.filled_quantity != 0
               or order.stop_price != stop or order.limit_price is not None
               or order.quantity <= 0 or order.quantity != order.quantity.to_integral_value()
               for order in orders)
        or sum((order.quantity for order in orders), Decimal(0)) != quantity
        or any(order not in snapshot.recent_orders for order in snapshot.protective_orders)
    ):
        return None
    action = ("TARGET_EVALUATION" if current.phase is PaperExitPhase.INITIAL_PROTECTION
              else "RUNNER_STOP_EVALUATION")
    last_full = current.last_observed_at if limited else o.observed_at
    deadline = min(facts.events_valid_until, facts.session_close_at)
    if o.holding_day == 10:
        cutoff = o.observed_at.astimezone(ZoneInfo("America/New_York")).replace(
            hour=15, minute=45, second=0, microsecond=0,
        )
        deadline = min(deadline, cutoff)
    return ProtectionObservation(
        report=HoldingCapabilityReport(
            symbol=work.plan.symbol, phase=current.phase.value,
            protection_verified_at=o.observed_at.isoformat(),
            protection_identity_hash=canonical_hash({
                "symbol": work.plan.symbol, "quantity": quantity,
                "orders": tuple(order.as_snapshot() for order in orders),
            }),
            last_full_observed_at=last_full.isoformat(),
            missing_observation_since=current.last_observed_at.isoformat() if limited else None,
            unavailable_actions=(action, "TRADE_THRESHOLD_HISTORY") if limited else (),
        ),
        plan_decision_hash=work.plan.decision_hash,
        expected_exit=expected_exit or current, quantity=quantity, orders=orders,
        monitoring_deadline=deadline,
    )
