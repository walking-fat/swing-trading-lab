"""Reporting-only proof types; never accepted as execution or admission inputs."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID
from zoneinfo import ZoneInfo

from swing_trading_assistant import execution_diagnostics as diagnostics
from swing_trading_assistant.brokers import (
    PaperOrderSemanticIdentity,
    PaperOrderSide,
)
from swing_trading_assistant.execution import (
    EntryFillFact,
    EntryIntentStatus,
    PaperExit,
    PaperExitPhase,
)
from swing_trading_assistant.execution.paper_exit import (
    _entry_metrics,
    _observation_codes,
    _time_exit_due,
    last_full_trade_observation,
)
from swing_trading_assistant.persistence.paper_execution import canonical_hash
from swing_trading_assistant.strategy.exit_policy import (
    TRAILING_V2_POLICY,
    time_exit_cutoff_days,
    time_exit_due,
)
from swing_trading_assistant.workflows.paper_exit_application import PaperExitBrokerSnapshot

if TYPE_CHECKING:
    from swing_trading_assistant.worker import PaperExitMarketEvidenceFacts, PaperExitRecoveryWork


@dataclass(frozen=True, slots=True)
class ProtectionReportingContext:
    """Read-only durable evidence; never an entry preflight or an admission grant."""

    checkpoint_id: UUID
    checkpoint_hash: str
    broker_observed_at: datetime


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
    deadline_sources: tuple[str, ...] = ()


def _deadline_sources(
    deadline: datetime, events_until: datetime, session_close: datetime,
    observed: datetime, holding_day: int, policy: str = "fixed-10-v1",
) -> tuple[str, ...]:
    candidates = [("BOUND_EVENT_CONTEXT", events_until),
                  ("BOUND_SESSION_CLOSE", session_close),
                  ("BOUND_BROKER_AGE", observed + timedelta(minutes=2))]
    if holding_day in time_exit_cutoff_days(policy):
        source = "BOUND_DAY_TEN_CUTOFF" if policy == "fixed-10-v1" else "BOUND_SESSION_CLOSE"
        candidates.append((source, _hold_cutoff(policy, observed, session_close)))
    return tuple(source for source, value in candidates if value == deadline)


def _hold_cutoff(policy: str, observed: datetime, session_close: datetime) -> datetime:
    cutoff = observed.astimezone(ZoneInfo("America/New_York")).replace(
        hour=15, minute=45, second=0, microsecond=0,
    )
    # Conditional-hold and v2 (day 60) end 15 minutes before an early close.
    if policy in {"conditional-hold-v1", TRAILING_V2_POLICY}:
        return min(cutoff, session_close - timedelta(minutes=15))
    return cutoff


@dataclass(frozen=True, slots=True)
class BrokerProtectionFacts:
    """Non-executable broker observation: no price or ExitObservation is fabricated."""

    setup_key: str
    plan_decision_hash: str
    entry_client_order_id: str
    broker_snapshot: PaperExitBrokerSnapshot
    entry_fills: tuple[EntryFillFact, ...]
    first_reduction_filled_quantity: int
    confirmed_protective_quantity: int
    confirmed_stop: Decimal | None
    entry_intent_status: EntryIntentStatus
    collection_started_at: datetime
    broker_clock_at: datetime
    collection_seconds: float
    events_valid_until: datetime
    session_close_at: datetime
    holding_day: int
    emergency_exit_required: bool
    mandatory_event_exit_due: bool
    protective_triggered_or_filled: bool
    completed_closes: tuple[Decimal, ...] = ()
    completed_closes_at: datetime | None = None
    completed_closes_expected_at: datetime | None = None


def broker_protection_observation(
    work: PaperExitRecoveryWork, facts: BrokerProtectionFacts, *, now: datetime,
) -> ProtectionObservation | None:
    """Observe exact broker orders independently of source quote/trade freshness."""
    snapshot, current, plan = facts.broker_snapshot, work.exit, work.plan
    observed = snapshot.observed_at
    last_full = last_full_trade_observation(current)
    times = (now, observed, facts.collection_started_at, facts.broker_clock_at,
             facts.events_valid_until, facts.session_close_at, current.last_observed_at, last_full)
    if any(t is None or t.tzinfo is None or t.utcoffset() is None for t in times):
        diagnostics.reporting_rejection("PROOF_TIME_INVALID", plan.symbol)
        return None
    assert current.last_observed_at is not None
    assert last_full is not None
    elapsed = (observed - facts.collection_started_at).total_seconds()
    if (
        not 0 <= elapsed <= 5 or not math.isfinite(facts.collection_seconds)
        or not 0 <= facts.collection_seconds <= 5
        or abs(elapsed - facts.collection_seconds) > 0.1
        or not timedelta(0) <= observed - facts.broker_clock_at <= timedelta(seconds=5)
        or not timedelta(0) <= now - observed < timedelta(minutes=2)
        or not current.last_observed_at <= observed
        or now >= min(facts.events_valid_until, facts.session_close_at)
        or type(facts.holding_day) is not int or facts.holding_day < 1
        or time_exit_due(
            policy=plan.exit_lifecycle.exit_policy, holding_day=facts.holding_day,
            observed_at=now, entry=current.actual_entry, initial_risk=current.initial_risk,
            closes=facts.completed_closes, complete_at=facts.completed_closes_at,
            expected_complete_at=facts.completed_closes_expected_at,
            session_close_at=facts.session_close_at,
        )
    ):
        diagnostics.reporting_rejection("PROOF_TIME_INVALID", plan.symbol)
        return None
    if (facts.emergency_exit_required or facts.mandatory_event_exit_due
            or facts.protective_triggered_or_filled):
        diagnostics.reporting_rejection("PROOF_OBLIGATION_PRESENT", plan.symbol)
        return None
    quantity = current.frozen_entry_quantity - current.first_reduction_filled_quantity
    stop = current.previous_confirmed_stop or plan.initial_stop
    if (
        (facts.setup_key, facts.plan_decision_hash, facts.entry_client_order_id)
        != (plan.setup_key, plan.decision_hash, current.entry_client_order_id)
        or snapshot.symbol != plan.symbol or not snapshot.complete
        or not snapshot.regular_session_open
        or current.phase not in {PaperExitPhase.INITIAL_PROTECTION, PaperExitPhase.RUNNER}
        or current.pending_command_id is not None or current.pending_runner_stop is not None
        or current.discrepancy_codes or work.transition.commands
        or work.transition.discrepancy_codes or work.dispatches
        or not current.frozen_entry_fills or facts.entry_fills != current.frozen_entry_fills
        or facts.entry_intent_status is not EntryIntentStatus.FILLED
        or facts.first_reduction_filled_quantity != current.first_reduction_filled_quantity
        or quantity <= 0 or snapshot.position_quantity != quantity
        or snapshot.available_long_quantity != 0
        or snapshot.aggregate_open_sell_quantity != quantity
        or facts.confirmed_protective_quantity != quantity or facts.confirmed_stop != stop
        or (current.actual_entry, current.initial_risk, current.first_target)
        != _entry_metrics(plan, facts.entry_fills)
    ):
        diagnostics.reporting_rejection("PROOF_STATE_INVALID", plan.symbol)
        return None
    from swing_trading_assistant.paper_exit_observation import _valid_entry_order
    from swing_trading_assistant.workflows.paper_exit_application import (
        _initial_protection_recovery_codes,
    )

    entry = snapshot.entry_order
    if (entry is None or not _valid_entry_order(plan, entry) or entry.status != "filled"
            or entry not in snapshot.recent_orders
            or current.phase is PaperExitPhase.INITIAL_PROTECTION
            and _initial_protection_recovery_codes(plan, work.transition, snapshot)):
        diagnostics.reporting_rejection("PROOF_ENTRY_INVALID", plan.symbol)
        return None
    actual_fills = tuple(sorted(
        ((f.activity_id, f.quantity, f.price, f.transaction_at) for f in snapshot.recent_fills
         if f.broker_order_id == entry.broker_order_id and f.symbol == plan.symbol
         and f.side is PaperOrderSide.BUY), key=lambda f: (f[3], f[0]),
    ))
    if actual_fills != tuple((f.fill_id, Decimal(f.quantity), f.price, f.filled_at)
                             for f in current.frozen_entry_fills):
        diagnostics.reporting_rejection("PROOF_FILLS_INVALID", plan.symbol)
        return None
    orders = tuple(sorted(
        (PaperOrderSemanticIdentity.from_order(order) for order in snapshot.protective_orders),
        key=lambda order: order.client_order_id,
    ))
    if (not orders or len({o.client_order_id for o in orders}) != len(orders)
            or len({o.broker_order_id for o in orders}) != len(orders)
            or any(o.symbol != plan.symbol or o.side is not PaperOrderSide.SELL
                   or o.order_type != "stop" or o.time_in_force != "gtc" or o.status != "new"
                   or o.filled_quantity != 0 or o.stop_price != stop or o.limit_price is not None
                   or o.quantity <= 0 or o.quantity != o.quantity.to_integral_value()
                   for o in orders)
            or sum((o.quantity for o in orders), Decimal(0)) != quantity
            or any(o not in snapshot.recent_orders for o in snapshot.protective_orders)):
        diagnostics.reporting_rejection("PROOF_ORDERS_INVALID", plan.symbol)
        return None
    deadline = min(observed + timedelta(minutes=2),
                   facts.events_valid_until, facts.session_close_at)
    if facts.holding_day in time_exit_cutoff_days(plan.exit_lifecycle.exit_policy):
        cutoff = _hold_cutoff(plan.exit_lifecycle.exit_policy, observed, facts.session_close_at)
        if observed < cutoff:
            deadline = min(deadline, cutoff)
    action = ("TARGET_EVALUATION" if current.phase is PaperExitPhase.INITIAL_PROTECTION
              else "RUNNER_STOP_EVALUATION")
    return ProtectionObservation(
        HoldingCapabilityReport(
            plan.symbol, current.phase.value, observed.isoformat(),
            canonical_hash({"symbol": plan.symbol, "quantity": quantity,
                            "orders": tuple(o.as_snapshot() for o in orders)}),
            last_full.isoformat(), last_full.isoformat(),
            (action, "TRADE_THRESHOLD_HISTORY"),
        ), plan.decision_hash, current, quantity, orders, deadline,
        _deadline_sources(deadline, facts.events_valid_until, facts.session_close_at,
                          observed, facts.holding_day, plan.exit_lifecycle.exit_policy),
    )


def protection_observation(
    work: PaperExitRecoveryWork, facts: PaperExitMarketEvidenceFacts, *, limited: bool,
    expected_exit: PaperExit | None = None,
) -> ProtectionObservation | None:
    """Verify protection at collection, without asserting unseen trade history."""
    o, snapshot, current = facts.observation, facts.broker_snapshot, work.exit
    if work.plan.exit_lifecycle.exit_policy in {"conditional-hold-v1", TRAILING_V2_POLICY}:
        # Legacy observations may omit the optional close. The enclosing facts
        # still carry the verified session; never silently use a later cutoff.
        closes = [o.session_close_at]
        if o.action_evidence is not None:
            closes.append(o.action_evidence.session_close_at)
        if facts.broker_protection is not None:
            closes.append(facts.broker_protection.session_close_at)
        if (facts.session_close_at.tzinfo is None
                or facts.session_close_at.utcoffset() is None
                or any(value is not None and value != facts.session_close_at for value in closes)):
            diagnostics.reporting_rejection("PROOF_TIME_INVALID", work.plan.symbol)
            return None
        o = replace(o, session_close_at=facts.session_close_at)
    if facts.broker_protection is not None:
        proof = broker_protection_observation(work, facts.broker_protection, now=o.observed_at)
        if proof is None:
            return None
        if limited:
            # Bind the post-apply lifecycle without renewing market-evidence clocks.
            return replace(proof, expected_exit=expected_exit or current)
        if _observation_codes(current, work.plan, o):
            diagnostics.reporting_rejection("PROOF_OBSERVATION_INVALID", work.plan.symbol)
            return None
        return replace(proof, expected_exit=expected_exit or current, report=replace(
            proof.report, last_full_observed_at=o.observed_at.isoformat(),
            missing_observation_since=None, unavailable_actions=(),
        ))
    allowed = {"MARKET_SNAPSHOT_STALE", "LAST_TRADE_STALE"} if limited else set()
    if set(_observation_codes(current, work.plan, o)) != allowed:
        diagnostics.reporting_rejection("PROOF_OBSERVATION_INVALID", work.plan.symbol)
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
        or o.mandatory_event_exit_due or _time_exit_due(o, work.plan, current)
    ):
        diagnostics.reporting_rejection("PROOF_STATE_INVALID", work.plan.symbol)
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
        diagnostics.reporting_rejection("PROOF_ENTRY_INVALID", work.plan.symbol)
        return None
    times = (facts.quote_at, facts.facts_started_at, facts.events_valid_until,
             facts.session_close_at, o.observed_at)
    if any(t.tzinfo is None or t.utcoffset() is None for t in times):
        diagnostics.reporting_rejection("PROOF_TIME_INVALID", work.plan.symbol)
        return None
    if (
        not timedelta(0) <= o.observed_at - facts.quote_at <= timedelta(seconds=5)
        or not timedelta(0) <= o.observed_at - facts.facts_started_at <= timedelta(seconds=5)
        or not o.observed_at < min(facts.events_valid_until, facts.session_close_at)
        or not all(p.is_finite() and p > 0 for p in (facts.bid, facts.ask))
        or not stop < facts.bid < facts.ask
        or o.last_trade is None or o.last_trade <= stop
        or (facts.ask - facts.bid) / ((facts.ask + facts.bid) / 2) > Decimal("0.0025")
    ):
        diagnostics.reporting_rejection("PROOF_PRICE_INVALID", work.plan.symbol)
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
        diagnostics.reporting_rejection("PROOF_ORDERS_INVALID", work.plan.symbol)
        return None
    action = ("TARGET_EVALUATION" if current.phase is PaperExitPhase.INITIAL_PROTECTION
              else "RUNNER_STOP_EVALUATION")
    last_full = last_full_trade_observation(current) if limited else o.observed_at
    if last_full is None:
        diagnostics.reporting_rejection("PROOF_FULL_UNAVAILABLE", work.plan.symbol)
        return None
    deadline = min(facts.events_valid_until, facts.session_close_at)
    if o.holding_day in time_exit_cutoff_days(work.plan.exit_lifecycle.exit_policy):
        cutoff = _hold_cutoff(
            work.plan.exit_lifecycle.exit_policy, o.observed_at, facts.session_close_at,
        )
        if o.observed_at < cutoff:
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
            missing_observation_since=last_full.isoformat() if limited else None,
            unavailable_actions=(action, "TRADE_THRESHOLD_HISTORY") if limited else (),
        ),
        plan_decision_hash=work.plan.decision_hash,
        expected_exit=expected_exit or current, quantity=quantity, orders=orders,
        monitoring_deadline=deadline,
        deadline_sources=_deadline_sources(deadline, facts.events_valid_until,
                                          facts.session_close_at, o.observed_at, o.holding_day,
                                          work.plan.exit_lifecycle.exit_policy),
    )
