"""Immutable, non-executable Champion V1 Paper Trade Plans."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, time
from decimal import ROUND_FLOOR, Decimal
from zoneinfo import ZoneInfo

from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.portfolio_policy import (
    CHAMPION_PORTFOLIO_POLICY_VERSION,
    RESEARCH_SIZING_POLICY,
    PaperSizingPolicy,
)
from swing_trading_assistant.strategy.champion_v1 import Regime, SignalCandidate
from swing_trading_assistant.strategy.exit_policy import plan_exit_contract
from swing_trading_assistant.strategy.release import BASELINE_RELEASE, StrategyRelease

CHAMPION_PORTFOLIO = "CHAMPION_PAPER"
NEW_YORK = ZoneInfo("America/New_York")


@dataclass(frozen=True, slots=True)
class PortfolioSnapshot:
    equity: Decimal
    settled_unreserved_cash: Decimal


@dataclass(frozen=True, slots=True)
class ExitLifecycle:
    initial_protection: str
    initial_stop: str
    pullback_low: str
    first_target_r_multiple: str
    first_reduction_fraction: str
    runner_floor: str
    runner_trailing_atr_multiple: str
    fixed_atr14: str
    time_exit_holding_day: int
    after_hours_disabled: bool
    exit_policy: str = "fixed-10-v1"


@dataclass(frozen=True, slots=True)
class PaperTradePlan:
    strategy_id: str
    strategy_version: str
    portfolio: str
    symbol: str
    side: str
    effective_regime: Regime
    portfolio_equity: Decimal
    settled_unreserved_cash: Decimal
    risk_budget: Decimal
    notional_cap: Decimal
    sizing_risk_per_share: Decimal
    quantity: int
    entry_order_type: str
    entry_trigger: Decimal
    maximum_entry: Decimal
    initial_stop: Decimal
    pullback_low: Decimal
    planned_risk: Decimal
    maximum_notional: Decimal
    valid_from: datetime
    expires_at: datetime
    exit_lifecycle: ExitLifecycle
    setup_key: str
    decision_hash: str
    portfolio_policy_version: str = CHAMPION_PORTFOLIO_POLICY_VERSION
    state: str = "PUBLISHED_NO_SUBMISSION"


def exit_lifecycle_for(
    exit_policy: str,
    *,
    initial_stop: Decimal,
    pullback_low: Decimal,
    fixed_atr14: Decimal,
) -> ExitLifecycle:
    """The immutable per-plan exit contract (T6 pattern, W-04 for v2).

    Legacy policies keep the exact fields every existing plan recorded, so their
    decision hashes are unchanged. A trailing-dead-money-v2 plan binds its own
    contract: no first target or reduction, a raise-only 4 x ATR14 trail (ATR
    fixed at signal) after the first completed close >= entry + 1 R, and the
    hard time exit on holding day 60.
    """
    contract = plan_exit_contract(exit_policy)
    return ExitLifecycle(
        initial_protection="GTC_STOP_MARKET_AFTER_EACH_CONFIRMED_FILL",
        initial_stop=str(initial_stop),
        pullback_low=str(pullback_low),
        first_target_r_multiple=str(contract["first_target_r_multiple"]),
        first_reduction_fraction=str(contract["first_reduction_fraction"]),
        runner_floor=str(contract["runner_floor"]),
        runner_trailing_atr_multiple=str(contract["runner_trailing_atr_multiple"]),
        fixed_atr14=str(fixed_atr14),
        time_exit_holding_day=int(contract["time_exit_holding_day"]),
        after_hours_disabled=True,
        exit_policy=exit_policy,
    )


def size_paper_plan_values(
    *,
    maximum_entry: Decimal,
    initial_stop: Decimal,
    regime: Regime,
    portfolio: PortfolioSnapshot,
    policy: PaperSizingPolicy = RESEARCH_SIZING_POLICY,
) -> tuple[Decimal, Decimal, Decimal, int]:
    """Shared fixed policy arithmetic for executable plans and research references.

    The default is the pinned research policy; the Champion workflow always
    passes ``champion_sizing_policy(signal_session)`` explicitly.
    """
    if regime not in {Regime.GREEN, Regime.YELLOW}:
        raise ValueError("Sizing requires an entry-eligible regime.")
    if portfolio.equity <= 0 or portfolio.settled_unreserved_cash < 0:
        raise ValueError("Portfolio equity must be positive and settled cash non-negative.")
    # The policy in force carries its YELLOW multiplier (0.50 up to 20-v3 and
    # on every pinned research path; 1.00 for 40-v4 and 40-v5).
    multiplier = policy.regime_multiplier(regime.value)
    slippage = max(Decimal("0.01"), maximum_entry * Decimal("0.0010"))
    sizing_risk_per_share = maximum_entry - initial_stop + slippage
    risk_budget = portfolio.equity * policy.per_trade_risk_fraction * multiplier
    notional_cap = portfolio.equity * policy.single_plan_notional_fraction * multiplier
    theoretical = min(
        risk_budget / sizing_risk_per_share,
        notional_cap / maximum_entry,
        portfolio.settled_unreserved_cash / maximum_entry,
    )
    quantity = int(theoretical.to_integral_value(rounding=ROUND_FLOOR))
    return sizing_risk_per_share, risk_budget, notional_cap, quantity


def build_paper_trade_plan(
    *,
    symbol: str,
    candidate: SignalCandidate,
    regime: Regime,
    portfolio: PortfolioSnapshot,
    activation_sessions: tuple[MarketSession, MarketSession],
    release: StrategyRelease = BASELINE_RELEASE,
    policy: PaperSizingPolicy = RESEARCH_SIZING_POLICY,
) -> PaperTradePlan | None:
    """Size and publish a plan artifact; this function cannot submit an order.

    The plan records `policy.version`; it keeps that sizing contract for life.
    """
    if regime not in {Regime.GREEN, Regime.YELLOW}:
        return None
    sizing_risk_per_share, risk_budget, notional_cap, quantity = size_paper_plan_values(
        maximum_entry=candidate.maximum_entry,
        initial_stop=candidate.initial_stop,
        regime=regime,
        portfolio=portfolio,
        policy=policy,
    )
    if quantity < 2:
        return None

    valid_from = datetime.combine(
        activation_sessions[0].session_date, time(9, 45), NEW_YORK
    ).astimezone(UTC)
    scheduled_expiration = datetime.combine(
        activation_sessions[1].session_date, time(15, 45), NEW_YORK
    ).astimezone(UTC)
    expires_at = min(scheduled_expiration, activation_sessions[1].close_at)
    if valid_from >= activation_sessions[0].close_at or valid_from >= expires_at:
        raise ValueError("Activation sessions do not contain the required entry window.")
    setup_key = ":".join(
        (
            release.strategy_id,
            release.version,
            symbol,
            candidate.pivot_session.isoformat(),
            candidate.signal_session.isoformat(),
        )
    )
    exit_lifecycle = exit_lifecycle_for(
        release.parameters.exit_policy,
        initial_stop=candidate.initial_stop,
        pullback_low=candidate.pullback_low,
        fixed_atr14=candidate.atr14,
    )
    canonical = {
        "strategy_id": release.strategy_id,
        "strategy_version": release.version,
        "portfolio_policy_version": policy.version,
        "portfolio": CHAMPION_PORTFOLIO,
        "symbol": symbol,
        "side": "BUY_LONG",
        "effective_regime": regime.value,
        "portfolio_equity": str(portfolio.equity),
        "settled_unreserved_cash": str(portfolio.settled_unreserved_cash),
        "risk_budget": str(risk_budget),
        "notional_cap": str(notional_cap),
        "sizing_risk_per_share": str(sizing_risk_per_share),
        "quantity": quantity,
        "entry_order_type": "BOUNDED_MARKETABLE_LIMIT",
        "entry_trigger": str(candidate.entry_trigger),
        "maximum_entry": str(candidate.maximum_entry),
        "initial_stop": str(candidate.initial_stop),
        "valid_from": valid_from.isoformat(),
        "expires_at": expires_at.isoformat(),
        "exit_lifecycle": lifecycle_snapshot(exit_lifecycle),
        "setup_key": setup_key,
    }
    decision_hash = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    planned_risk = Decimal(quantity) * (candidate.maximum_entry - candidate.initial_stop)
    return PaperTradePlan(
        strategy_id=release.strategy_id,
        strategy_version=release.version,
        portfolio_policy_version=policy.version,
        portfolio=CHAMPION_PORTFOLIO,
        symbol=symbol,
        side="BUY_LONG",
        effective_regime=regime,
        portfolio_equity=portfolio.equity,
        settled_unreserved_cash=portfolio.settled_unreserved_cash,
        risk_budget=risk_budget,
        notional_cap=notional_cap,
        sizing_risk_per_share=sizing_risk_per_share,
        quantity=quantity,
        entry_order_type="BOUNDED_MARKETABLE_LIMIT",
        entry_trigger=candidate.entry_trigger,
        maximum_entry=candidate.maximum_entry,
        initial_stop=candidate.initial_stop,
        pullback_low=candidate.pullback_low,
        planned_risk=planned_risk,
        maximum_notional=Decimal(quantity) * candidate.maximum_entry,
        valid_from=valid_from,
        expires_at=expires_at,
        exit_lifecycle=exit_lifecycle,
        setup_key=setup_key,
        decision_hash=decision_hash,
    )


def plan_snapshot(plan: PaperTradePlan) -> dict[str, object]:
    """Return a stable JSON-safe representation for persistence and audits."""
    values = asdict(plan)
    values["exit_lifecycle"] = lifecycle_snapshot(plan.exit_lifecycle)
    for key, value in tuple(values.items()):
        if isinstance(value, Decimal):
            values[key] = str(value)
        elif isinstance(value, datetime):
            values[key] = value.isoformat()
        elif isinstance(value, Regime):
            values[key] = value.value
    return values


def lifecycle_snapshot(lifecycle: ExitLifecycle) -> dict[str, object]:
    """Preserve the exact legacy plan identity and encode opt-in research only."""
    result = asdict(lifecycle)
    if lifecycle.exit_policy == "fixed-10-v1":
        result.pop("exit_policy")
    return result
