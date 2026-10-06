"""Deterministic daily-bar replay for bounded trend-pullback Challengers."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Any

from swing_trading_assistant.portfolio_policy import (
    CURRENT_SIZING_POLICY,
    MAX_ACTIVE_OR_PENDING_POSITIONS,
    MAX_PAIRWISE_CORRELATION,
    MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION,
    MAX_PORTFOLIO_PLANNED_RISK_FRACTION,
    MAX_POSITIONS_PER_BUCKET,
    MAX_TECHNOLOGY_ETFS,
    YELLOW_REGIME_SIZING_MULTIPLIER,
    return_correlation,
)
from swing_trading_assistant.strategy.champion_v1 import (
    DailyBar,
    SignalCandidate,
    TrendPullbackParameters,
    effective_regime,
    evaluate,
    priority_sort_key,
    priority_values,
)
from swing_trading_assistant.strategy.champion_v1.pricing import (
    round_down_cent,
    round_up_cent,
)
from swing_trading_assistant.strategy.exit_policy import (
    CHAMPION_ACTIVATABLE_EXIT_POLICIES,
    DEAD_MONEY_CHECK_DAY,
    DEAD_MONEY_SMA_SESSIONS,
    TRAILING_POLICIES,
    chandelier_atr_multiple,
    chandelier_stop,
    dead_money_exit_due,
    dead_money_rule_enabled,
    extension_conditions_met,
    max_holding_sessions,
)

EVALUATOR_VERSION = "trend-pullback-daily-replay-v5"
MINIMUM_HISTORY_SESSIONS = 252
STRATEGY_LOOKBACK_SESSIONS = 210
ENTRY_WINDOW_SESSIONS = 2
HOLDING_WINDOW_SESSIONS = 10
REPLAY_FORWARD_SESSIONS = ENTRY_WINDOW_SESSIONS + HOLDING_WINDOW_SESSIONS - 1
ROUND_TRIP_SIDE_SLIPPAGE = Decimal("0.0010")
FIRST_TARGET_R_MULTIPLE = Decimal("1.50")
RUNNER_TRAILING_ATR_MULTIPLE = Decimal("2.00")
MINIMUM_TOTAL_TRADES = 30
MINIMUM_WALK_FORWARD_TRADES = 8
MINIMUM_HOLDOUT_TRADES = 8
MINIMUM_OPPORTUNITIES_PER_SESSION = Decimal("0.10")
MINIMUM_ACTIVITY_RETENTION = Decimal("0.80")
RESEARCH_STARTING_CAPITAL = Decimal("100000")
# Replay sizes like new production plans (versioned Paper sizing policy).
PLAN_RISK_BUDGET_FRACTION = CURRENT_SIZING_POLICY.per_trade_risk_fraction
PLAN_NOTIONAL_CAP_FRACTION = CURRENT_SIZING_POLICY.single_plan_notional_fraction
MINIMUM_FOLD_TRADES = 2
MINIMUM_FOLD_SIGNAL_SESSIONS = 2
MINIMUM_FOLD_EXIT_SESSIONS = 2
MINIMUM_PERIOD_SIGNAL_SESSIONS = 4
MINIMUM_PERIOD_EXIT_SESSIONS = 4
PORTFOLIO_REPLAY_CAPABILITY_REASONS = (
    "REPLAY_BUCKET_CLASSIFICATION_UNAVAILABLE",
    "REPLAY_CORRELATION_EVIDENCE_UNAVAILABLE",
    "REPLAY_ETF_CLASSIFICATION_UNAVAILABLE",
)
# Kept while the trial orchestrator adopts the narrower portfolio-specific name.
MISSING_REPLAY_CAPABILITIES = PORTFOLIO_REPLAY_CAPABILITY_REASONS


@dataclass(frozen=True, slots=True)
class ReplayTrade:
    symbol: str
    signal_session: date
    regime: str
    entry_session: date
    exit_session: date
    entry_price: Decimal
    initial_stop: Decimal
    gross_return: Decimal
    realized_r: Decimal
    exit_reason: str
    quantity: int = 1
    planned_risk: Decimal = Decimal("0")
    maximum_notional: Decimal = Decimal("0")
    realized_pnl: Decimal = Decimal("0")
    mark_to_market_pnl: tuple[tuple[date, Decimal], ...] = ()
    exit_policy: str = "fixed-10-v1"
    fixed_baseline_realized_r: Decimal | None = None
    fixed_baseline_exit_session: date | None = None
    # W-01a (corrected wealth path only): fraction of ``quantity`` still held after
    # each held session's close, entry through exit (0 at the exit session). It is
    # an observation of the lifecycle above and never changes a price, a P&L or a
    # selection; excluded from equality so every existing contract is unchanged.
    held_fraction_path: tuple[tuple[date, Decimal], ...] = field(default=(), compare=False)


@dataclass(frozen=True, slots=True)
class ReplayMetrics:
    signal_sessions: int
    trades: int
    opportunities_per_session: Decimal
    winning_trades: int
    losing_trades: int
    average_return: Decimal | None
    average_r: Decimal | None
    profit_factor: Decimal | None
    maximum_drawdown: Decimal
    regimes: tuple[str, ...]
    trade_signal_sessions: int = 0
    trade_exit_sessions: int = 0
    starting_cash: Decimal = RESEARCH_STARTING_CAPITAL
    ending_equity: Decimal = RESEARCH_STARTING_CAPITAL
    realized_pnl: Decimal = Decimal("0")


@dataclass(frozen=True, slots=True)
class _ReplayOpportunity:
    symbol: str
    signal_index: int
    signal_session: date
    regime: str
    bucket: str
    candidate: SignalCandidate
    priority: tuple[Decimal, int, Decimal, Decimal, str]
    trade: ReplayTrade | None


@dataclass(frozen=True, slots=True)
class _ActiveReplayPlan:
    symbol: str
    bucket: str
    release_session: date
    planned_risk: Decimal
    maximum_notional: Decimal
    realized_pnl: Decimal


@dataclass(frozen=True, slots=True)
class StrategyReplay:
    development: ReplayMetrics
    walk_forward: ReplayMetrics
    walk_forward_folds: tuple[ReplayMetrics, ReplayMetrics]
    holdout: ReplayMetrics
    all_periods: ReplayMetrics


@dataclass(frozen=True, slots=True)
class ChallengerTrial:
    evaluator_version: str
    data_cutoff: date
    source_set_hash: str
    base_parameter_hash: str
    challenger_parameter_hash: str
    status: str
    promotable: bool
    reason_codes: tuple[str, ...]
    base: StrategyReplay
    challenger: StrategyReplay
    symbol_bucket_hash: str | None
    portfolio_constraints_complete: bool
    exit_policy_evidence: dict[str, Any] = field(default_factory=dict)

    def metrics_value(self) -> dict[str, Any]:
        return {
            "evaluator_version": self.evaluator_version,
            "data_cutoff": self.data_cutoff.isoformat(),
            "exit_policy_evidence": _json_safe(self.exit_policy_evidence),
            "cost_model": {
                "side_slippage_fraction": str(ROUND_TRIP_SIDE_SLIPPAGE),
                "same_bar_ambiguity": "ADVERSE_PATH_FIRST",
                "maximum_entry_breach": "PERMANENT_CANCEL_BEFORE_ENTRY",
                "entry_window_sessions": ENTRY_WINDOW_SESSIONS,
                "holding_window_sessions": HOLDING_WINDOW_SESSIONS,
                "first_target_r_multiple": str(FIRST_TARGET_R_MULTIPLE),
                "runner_trailing_atr_multiple": str(RUNNER_TRAILING_ATR_MULTIPLE),
                "runner_trailing_reference": "HIGHEST_COMPLETE_CLOSE_FIXED_ATR",
                "time_exit_ambiguity": "LOWER_PNL_PATH_ON_HOLDING_DAY_10",
                "time_exit_price_proxy": "SESSION_CLOSE",
                "entry_activation_proxy": "SESSION_OPEN_OR_DAILY_RANGE_AFTER_09_45_UNKNOWN",
                "event_exit": "PRODUCTION_ONLY_IMMUTABLE_GATE_NOT_REPLAYED",
            },
            "portfolio_replay": {
                "starting_capital": str(RESEARCH_STARTING_CAPITAL),
                "sizing": "WHOLE_SHARES_CHAMPION_PLAN_FORMULA",
                "sizing_policy_version": CURRENT_SIZING_POLICY.version,
                "candidate_order": "CHAMPION_DETERMINISTIC_PRIORITY",
                "active_or_pending_positions": MAX_ACTIVE_OR_PENDING_POSITIONS,
                "portfolio_planned_risk_fraction": str(
                    MAX_PORTFOLIO_PLANNED_RISK_FRACTION
                ),
                "portfolio_gross_notional_fraction": str(
                    MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION
                ),
                "cash_accounting": "REALIZED_ON_ACTUAL_EXIT_SESSION",
                "drawdown_accounting": "DAILY_MARK_TO_MARKET_EQUITY",
                "overlapping_positions": True,
                "available_capabilities": {
                    "whole_share_sizing": True,
                    "slot_limit": True,
                    "aggregate_planned_risk": True,
                    "gross_notional": True,
                    "cross_session_overlap": True,
                    "bucket_classification": self.portfolio_constraints_complete,
                    "technology_etf_classification": self.portfolio_constraints_complete,
                    "pairwise_correlation": self.portfolio_constraints_complete,
                    "event_calendar": False,
                    "intraday_activation_quotes": False,
                },
                "limits": {
                    "positions_per_bucket": MAX_POSITIONS_PER_BUCKET,
                    "technology_etfs": MAX_TECHNOLOGY_ETFS,
                    "maximum_pairwise_correlation": str(MAX_PAIRWISE_CORRELATION),
                },
                "symbol_bucket_evidence_hash": self.symbol_bucket_hash,
                "required_trial_input_extensions": (
                    []
                    if self.portfolio_constraints_complete
                    else ["symbol_buckets_exactly_covering_candidate_symbols"]
                ),
                "model_risks": [
                    "CURRENT_RELEASE_MEMBERSHIP_APPLIED_RETROSPECTIVELY",
                    "EVENT_EXIT_IS_IMMUTABLE_PRODUCTION_GATE_OUTSIDE_CHALLENGER_FAMILY",
                    "09_45_ACTIVATION_USES_CONSERVATIVE_DAILY_OHLC_PROXY",
                ],
            },
            "evidence_gates": {
                "minimum_total_trades": MINIMUM_TOTAL_TRADES,
                "minimum_walk_forward_trades": MINIMUM_WALK_FORWARD_TRADES,
                "minimum_holdout_trades": MINIMUM_HOLDOUT_TRADES,
                "minimum_period_signal_sessions": MINIMUM_PERIOD_SIGNAL_SESSIONS,
                "minimum_period_exit_sessions": MINIMUM_PERIOD_EXIT_SESSIONS,
                "minimum_fold_trades": MINIMUM_FOLD_TRADES,
                "minimum_fold_signal_sessions": MINIMUM_FOLD_SIGNAL_SESSIONS,
                "minimum_fold_exit_sessions": MINIMUM_FOLD_EXIT_SESSIONS,
            },
            "base_parameter_hash": self.base_parameter_hash,
            "challenger_parameter_hash": self.challenger_parameter_hash,
            "base": _json_safe(asdict(self.base)),
            "challenger": _json_safe(asdict(self.challenger)),
            "decision": {
                "status": self.status,
                "promotable": self.promotable,
                "reason_codes": list(self.reason_codes),
            },
        }

    @property
    def trial_hash(self) -> str:
        return _hash_json(
            {
                "source_set_hash": self.source_set_hash,
                "metrics": self.metrics_value(),
            }
        )


def evaluate_challenger(
    *,
    bars_by_symbol: Mapping[str, Sequence[DailyBar]],
    symbol_buckets: Mapping[str, str] | None = None,
    base_parameters: TrendPullbackParameters,
    challenger_parameters: TrendPullbackParameters,
    source_set_hash: str,
    base_parameter_hash: str | None = None,
) -> ChallengerTrial:
    """Replay both identities on identical chronological evidence and gate promotion."""
    _validate_hash(source_set_hash, "source_set_hash")
    if base_parameter_hash is not None:
        _validate_hash(base_parameter_hash, "base_parameter_hash")
    normalized = _validated_aligned_bars(bars_by_symbol)
    # SPY is a regime-only sensor.  QQQ and XLK are both regime sensors and
    # reviewed Paper-universe members, so complete immutable bucket evidence
    # deliberately makes them tradable replay candidates as well.
    candidate_symbols = (
        set(normalized) - {"SPY", "QQQ", "XLK"}
        if symbol_buckets is None
        else set(normalized) - {"SPY"}
    )
    normalized_buckets = _validated_symbol_buckets(
        symbol_buckets,
        candidate_symbols=candidate_symbols,
    )
    portfolio_constraints_complete = normalized_buckets is not None
    effective_buckets = normalized_buckets or {
        symbol: "unavailable"
        for symbol in candidate_symbols
    }
    symbol_bucket_hash = (
        None
        if normalized_buckets is None
        else _hash_json(
            {
                "schema_version": "replay-symbol-buckets-v1",
                "symbol_buckets": sorted(normalized_buckets.items()),
            }
        )
    )
    sessions = tuple(bar.session for bar in normalized["SPY"])
    forward_sessions = ENTRY_WINDOW_SESSIONS + max(
        max_holding_sessions(base_parameters.exit_policy),
        max_holding_sessions(challenger_parameters.exit_policy),
    ) - 1
    signal_indexes = tuple(
        range(
            STRATEGY_LOOKBACK_SESSIONS - 1,
            len(sessions) - forward_sessions,
        )
    )
    if len(signal_indexes) < 12:
        raise ValueError("Replay requires at least twelve out-of-warmup signal sessions.")
    development_indexes, walk_indexes, holdout_indexes = _partition(signal_indexes)
    base_trades = _replay(
        normalized,
        effective_buckets,
        base_parameters,
        signal_indexes,
        portfolio_constraints_complete=portfolio_constraints_complete,
    )
    challenger_trades = _replay(
        normalized,
        effective_buckets,
        challenger_parameters,
        signal_indexes,
        portfolio_constraints_complete=portfolio_constraints_complete,
    )
    base = _strategy_replay(
        base_trades,
        sessions=sessions,
        development_indexes=development_indexes,
        walk_indexes=walk_indexes,
        holdout_indexes=holdout_indexes,
    )
    challenger = _strategy_replay(
        challenger_trades,
        sessions=sessions,
        development_indexes=development_indexes,
        walk_indexes=walk_indexes,
        holdout_indexes=holdout_indexes,
    )
    incomplete: list[str] = (
        []
        if portfolio_constraints_complete
        else list(PORTFOLIO_REPLAY_CAPABILITY_REASONS)
    )
    if "conditional-hold-v1" in {
        base_parameters.exit_policy, challenger_parameters.exit_policy
    }:
        incomplete.append("CONDITIONAL_EXIT_RESEARCH_ONLY_INTRADAY_EVENT_VALIDATION_REQUIRED")
    if any(
        policy not in CHAMPION_ACTIVATABLE_EXIT_POLICIES
        for policy in (base_parameters.exit_policy, challenger_parameters.exit_policy)
    ):
        # Design-only (v1) or not yet Champion-qualified (v2, W-04): replay
        # evidence is recorded, but the trial is neither promotable nor
        # Shadow-nominable through this loop. The reason code is kept unchanged
        # so stored trial evidence reproduces; v2 reaches Shadow only through a
        # registered generation program (W-05) and the Champion only through N-03.
        incomplete.append("EXIT_POLICY_DESIGN_ONLY_EXECUTION_NOT_IMPLEMENTED")
    rejected: list[str] = []
    if challenger.all_periods.trades < MINIMUM_TOTAL_TRADES:
        incomplete.append("INSUFFICIENT_TOTAL_REPLAY_TRADES")
    if challenger.walk_forward.trades < MINIMUM_WALK_FORWARD_TRADES:
        incomplete.append("INSUFFICIENT_WALK_FORWARD_TRADES")
    if challenger.walk_forward.trade_signal_sessions < MINIMUM_PERIOD_SIGNAL_SESSIONS:
        incomplete.append("INSUFFICIENT_WALK_FORWARD_SIGNAL_SESSIONS")
    if challenger.walk_forward.trade_exit_sessions < MINIMUM_PERIOD_EXIT_SESSIONS:
        incomplete.append("INSUFFICIENT_WALK_FORWARD_EXIT_SESSIONS")
    if challenger.holdout.trades < MINIMUM_HOLDOUT_TRADES:
        incomplete.append("INSUFFICIENT_HOLDOUT_TRADES")
    if challenger.holdout.trade_signal_sessions < MINIMUM_PERIOD_SIGNAL_SESSIONS:
        incomplete.append("INSUFFICIENT_HOLDOUT_SIGNAL_SESSIONS")
    if challenger.holdout.trade_exit_sessions < MINIMUM_PERIOD_EXIT_SESSIONS:
        incomplete.append("INSUFFICIENT_HOLDOUT_EXIT_SESSIONS")
    if challenger.all_periods.opportunities_per_session < MINIMUM_OPPORTUNITIES_PER_SESSION:
        incomplete.append("INSUFFICIENT_OPPORTUNITY_RATE")
    if len(challenger.all_periods.regimes) < 2:
        incomplete.append("INSUFFICIENT_REGIME_COVERAGE")
    _compare_period(
        challenger.walk_forward,
        base.walk_forward,
        prefix="WALK_FORWARD",
        reasons=rejected,
    )
    _compare_period(
        challenger.holdout,
        base.holdout,
        prefix="HOLDOUT",
        reasons=rejected,
    )
    for index, fold in enumerate(challenger.walk_forward_folds, start=1):
        if fold.trades < MINIMUM_FOLD_TRADES:
            incomplete.append(f"INSUFFICIENT_WALK_FORWARD_FOLD_{index}_TRADES")
        if fold.trade_signal_sessions < MINIMUM_FOLD_SIGNAL_SESSIONS:
            incomplete.append(
                f"INSUFFICIENT_WALK_FORWARD_FOLD_{index}_SIGNAL_SESSIONS"
            )
        if fold.trade_exit_sessions < MINIMUM_FOLD_EXIT_SESSIONS:
            incomplete.append(f"INSUFFICIENT_WALK_FORWARD_FOLD_{index}_EXIT_SESSIONS")
        if fold.average_r is None or fold.average_r <= 0:
            rejected.append(f"WALK_FORWARD_FOLD_{index}_NOT_POSITIVE")
    if challenger.all_periods.maximum_drawdown > base.all_periods.maximum_drawdown:
        rejected.append("MAXIMUM_DRAWDOWN_DEGRADED")
    if (
        base.all_periods.opportunities_per_session > 0
        and challenger.all_periods.opportunities_per_session
        < base.all_periods.opportunities_per_session * MINIMUM_ACTIVITY_RETENTION
    ):
        rejected.append("OPPORTUNITY_RATE_DEGRADED")

    if incomplete:
        status = "INCOMPLETE"
        reasons = tuple(sorted(set(incomplete)))
    elif rejected:
        status = "REJECTED"
        reasons = tuple(sorted(set(rejected)))
    else:
        status = "QUALIFIED"
        reasons = ()
    return ChallengerTrial(
        evaluator_version=EVALUATOR_VERSION,
        data_cutoff=sessions[-1],
        source_set_hash=source_set_hash,
        base_parameter_hash=base_parameter_hash or base_parameters.parameter_hash,
        challenger_parameter_hash=challenger_parameters.parameter_hash,
        status=status,
        promotable=status == "QUALIFIED",
        reason_codes=reasons,
        base=base,
        challenger=challenger,
        symbol_bucket_hash=symbol_bucket_hash,
        portfolio_constraints_complete=portfolio_constraints_complete,
        exit_policy_evidence={
            "base_policy": base_parameters.exit_policy,
            "challenger_policy": challenger_parameters.exit_policy,
            "common_forward_sessions": forward_sessions,
            "extension_evidence": "PREVIOUS_SIX_COMPLETE_SESSION_CLOSES_ONLY",
            "conditional_time_exit_ambiguity": "LOWER_PNL_PATH_ON_EACH_REQUIRED_TIME_EXIT",
            "paired_comparator": "FIXED_10_SAME_ENTRY_STOP_QUANTITY_ON_SELECTED_CHALLENGER_TRADES",
            "paired_portfolio_claim": False,
            "pairs": [
                {
                    "symbol": trade.symbol,
                    "signal_session": trade.signal_session,
                    "entry_session": trade.entry_session,
                    "entry_price": trade.entry_price,
                    "initial_stop": trade.initial_stop,
                    "quantity": trade.quantity,
                    "conditional_exit_session": trade.exit_session,
                    "fixed_exit_session": trade.fixed_baseline_exit_session,
                    "conditional_realized_r": trade.realized_r,
                    "fixed_realized_r": trade.fixed_baseline_realized_r,
                    "delta_r": trade.realized_r - trade.fixed_baseline_realized_r,
                }
                for trade in challenger_trades
                if trade.fixed_baseline_realized_r is not None
            ],
        },
    )


def _validated_aligned_bars(
    bars_by_symbol: Mapping[str, Sequence[DailyBar]],
) -> dict[str, tuple[DailyBar, ...]]:
    required_sensors = {"SPY", "QQQ", "XLK"}
    if not required_sensors.issubset(bars_by_symbol):
        raise ValueError("Replay requires SPY, QQQ, and XLK sensor histories.")
    if len(set(bars_by_symbol) - required_sensors) < 1:
        raise ValueError("Replay requires at least one candidate symbol.")
    normalized = {
        symbol.strip().upper(): tuple(values) for symbol, values in bars_by_symbol.items()
    }
    if len(normalized) != len(bars_by_symbol):
        raise ValueError("Replay symbols must be unique after normalization.")
    reference_sessions = tuple(bar.session for bar in normalized["SPY"])
    if len(reference_sessions) < MINIMUM_HISTORY_SESSIONS:
        raise ValueError("Replay requires at least 252 complete sessions.")
    if any(
        reference_sessions[index - 1] >= reference_sessions[index]
        for index in range(1, len(reference_sessions))
    ):
        raise ValueError("Replay sessions must be strictly ordered.")
    for symbol, bars in normalized.items():
        if tuple(bar.session for bar in bars) != reference_sessions:
            raise ValueError(f"Replay history for {symbol} is not session-aligned.")
        if any(
            bar.open <= 0
            or bar.high < max(bar.open, bar.close, bar.low)
            or bar.low > min(bar.open, bar.close, bar.high)
            or bar.close <= 0
            or bar.volume < 0
            for bar in bars
        ):
            raise ValueError(f"Replay history for {symbol} contains invalid bars.")
    return normalized


def _validated_symbol_buckets(
    symbol_buckets: Mapping[str, str] | None,
    *,
    candidate_symbols: set[str],
) -> dict[str, str] | None:
    if symbol_buckets is None:
        return None
    normalized: dict[str, str] = {}
    for symbol, bucket in symbol_buckets.items():
        if (
            not isinstance(symbol, str)
            or symbol != symbol.strip().upper()
            or not isinstance(bucket, str)
            or not bucket
            or bucket != bucket.strip().lower()
        ):
            return None
        normalized[symbol] = bucket
    if len(normalized) != len(symbol_buckets) or set(normalized) != candidate_symbols:
        return None
    return normalized


def _partition(
    indexes: tuple[int, ...],
) -> tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...]]:
    development_end = max(1, len(indexes) // 2)
    remaining = len(indexes) - development_end
    walk_count = max(1, remaining // 2)
    walk_end = development_end + walk_count
    development = indexes[:development_end]
    walk = indexes[development_end:walk_end]
    holdout = indexes[walk_end:]
    if not development or len(walk) < 2 or len(holdout) < 2:
        raise ValueError("Replay partitions are too small.")
    return development, walk, holdout


def _replay(
    bars_by_symbol: Mapping[str, tuple[DailyBar, ...]],
    symbol_buckets: Mapping[str, str],
    parameters: TrendPullbackParameters,
    signal_indexes: tuple[int, ...],
    *,
    portfolio_constraints_complete: bool,
) -> tuple[ReplayTrade, ...]:
    opportunities_by_session: dict[date, list[_ReplayOpportunity]] = defaultdict(list)
    spy = bars_by_symbol["SPY"]
    qqq = bars_by_symbol["QQQ"]
    xlk = bars_by_symbol["XLK"]
    for signal_index in signal_indexes:
        history_start = signal_index - STRATEGY_LOOKBACK_SESSIONS + 1
        regime = effective_regime(
            list(spy[history_start : signal_index + 1]),
            list(qqq[history_start : signal_index + 1]),
            list(xlk[history_start : signal_index + 1]),
        )
        if regime is None:
            continue
        for symbol in sorted(symbol_buckets):
            bars = bars_by_symbol[symbol]
            result = evaluate(
                list(bars[history_start : signal_index + 1]),
                regime,
                parameters=parameters,
            )
            if result.candidate is None:
                continue
            trade = _simulate_trade(
                symbol=symbol,
                bars=bars,
                signal_index=signal_index,
                regime=regime.value,
                entry_trigger=result.candidate.entry_trigger,
                maximum_entry=result.candidate.maximum_entry,
                initial_stop=result.candidate.initial_stop,
                atr14=result.candidate.atr14,
                exit_policy=parameters.exit_policy,
            )
            values = priority_values(
                symbol=symbol,
                bars=list(bars[history_start : signal_index + 1]),
                qqq_bars=list(qqq[history_start : signal_index + 1]),
                candidate=result.candidate,
            )
            opportunities_by_session[bars[signal_index].session].append(
                _ReplayOpportunity(
                    symbol=symbol,
                    signal_index=signal_index,
                    signal_session=bars[signal_index].session,
                    regime=regime.value,
                    bucket=symbol_buckets[symbol],
                    candidate=result.candidate,
                    priority=values,
                    trade=trade,
                )
            )

    return _select_portfolio_trades(
        opportunities_by_session,
        bars_by_symbol,
        portfolio_constraints_complete=portfolio_constraints_complete,
    )


def _select_portfolio_trades(
    opportunities_by_session: Mapping[date, Sequence[_ReplayOpportunity]],
    bars_by_symbol: Mapping[str, tuple[DailyBar, ...]],
    *,
    portfolio_constraints_complete: bool = False,
) -> tuple[ReplayTrade, ...]:
    """Apply the replayable subset of the production portfolio policy."""
    trades: list[ReplayTrade] = []
    active: list[_ActiveReplayPlan] = []
    realized_equity = RESEARCH_STARTING_CAPITAL
    for signal_session in sorted(opportunities_by_session):
        released = tuple(plan for plan in active if plan.release_session <= signal_session)
        realized_equity += sum((plan.realized_pnl for plan in released), Decimal(0))
        active = [plan for plan in active if plan.release_session > signal_session]
        ranked = sorted(
            opportunities_by_session[signal_session],
            key=lambda opportunity: priority_sort_key(opportunity.priority),
        )
        for opportunity in ranked:
            if opportunity.regime not in {"GREEN", "YELLOW"}:
                continue
            if any(plan.symbol == opportunity.symbol for plan in active):
                continue
            active_risk = sum((plan.planned_risk for plan in active), Decimal(0))
            active_notional = sum(
                (plan.maximum_notional for plan in active), Decimal(0)
            )
            settled_unreserved_cash = max(
                Decimal(0), realized_equity - active_notional
            )
            multiplier = (
                Decimal("1.00")
                if opportunity.regime == "GREEN"
                else YELLOW_REGIME_SIZING_MULTIPLIER
            )
            candidate = opportunity.candidate
            slippage = max(
                Decimal("0.01"),
                candidate.maximum_entry * ROUND_TRIP_SIDE_SLIPPAGE,
            )
            sizing_risk_per_share = (
                candidate.maximum_entry - candidate.initial_stop + slippage
            )
            risk_budget = (
                realized_equity * PLAN_RISK_BUDGET_FRACTION * multiplier
            )
            notional_cap = (
                realized_equity * PLAN_NOTIONAL_CAP_FRACTION * multiplier
            )
            theoretical = min(
                risk_budget / sizing_risk_per_share,
                notional_cap / candidate.maximum_entry,
                settled_unreserved_cash / candidate.maximum_entry,
            )
            quantity = int(theoretical.to_integral_value(rounding=ROUND_FLOOR))
            if quantity < 2:
                continue
            planned_risk = Decimal(quantity) * (
                candidate.maximum_entry - candidate.initial_stop
            )
            maximum_notional = Decimal(quantity) * candidate.maximum_entry
            if len(active) >= MAX_ACTIVE_OR_PENDING_POSITIONS:
                continue
            if (
                active_risk + planned_risk
                > realized_equity * MAX_PORTFOLIO_PLANNED_RISK_FRACTION
            ):
                continue
            if (
                active_notional + maximum_notional
                > realized_equity * MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION
            ):
                continue
            if active_notional + maximum_notional > realized_equity:
                continue
            if portfolio_constraints_complete:
                if (
                    sum(plan.bucket == opportunity.bucket for plan in active)
                    >= MAX_POSITIONS_PER_BUCKET
                ):
                    continue
                if (
                    opportunity.bucket == "technology_etf"
                    and sum(plan.bucket == "technology_etf" for plan in active)
                    >= MAX_TECHNOLOGY_ETFS
                ):
                    continue
                candidate_closes = tuple(
                    bar.close
                    for bar in bars_by_symbol[opportunity.symbol][
                        : opportunity.signal_index + 1
                    ]
                )
                correlated = False
                for plan in active:
                    existing_closes = tuple(
                        bar.close
                        for bar in bars_by_symbol[plan.symbol][
                            : opportunity.signal_index + 1
                        ]
                    )
                    correlation = return_correlation(
                        candidate_closes,
                        existing_closes,
                    )
                    if correlation is None or correlation > MAX_PAIRWISE_CORRELATION:
                        correlated = True
                        break
                if correlated:
                    continue

            unit_pnl = (
                Decimal(0)
                if opportunity.trade is None
                else opportunity.trade.realized_pnl
            )
            sized_pnl = unit_pnl * Decimal(quantity)
            release_session = (
                bars_by_symbol[opportunity.symbol][
                    opportunity.signal_index + ENTRY_WINDOW_SESSIONS
                ].session
                if opportunity.trade is None
                else opportunity.trade.exit_session
            )
            active.append(
                _ActiveReplayPlan(
                    symbol=opportunity.symbol,
                    bucket=opportunity.bucket,
                    release_session=release_session,
                    planned_risk=planned_risk,
                    maximum_notional=maximum_notional,
                    realized_pnl=sized_pnl,
                )
            )
            if opportunity.trade is not None:
                trades.append(
                    replace(
                        opportunity.trade,
                        quantity=quantity,
                        planned_risk=planned_risk,
                        maximum_notional=maximum_notional,
                        realized_pnl=sized_pnl,
                        mark_to_market_pnl=tuple(
                            (session, pnl * Decimal(quantity))
                            for session, pnl in opportunity.trade.mark_to_market_pnl
                        ),
                    )
                )
    return tuple(trades)


def _simulate_trade(
    *,
    symbol: str,
    bars: tuple[DailyBar, ...],
    signal_index: int,
    regime: str,
    entry_trigger: Decimal,
    maximum_entry: Decimal,
    initial_stop: Decimal,
    atr14: Decimal,
    exit_policy: str = "fixed-10-v1",
    stop_path: list[tuple[date, Decimal]] | None = None,
) -> ReplayTrade | None:
    """Replay the production lifecycle from complete daily bars.

    ``stop_path`` (optional, trailing policies only) receives the stop in force
    for each held session; it is an observation hook for the W-04 parity test
    and never changes the result.

    Daily OHLC evidence cannot establish intraday ordering or observe the 09:45
    activation boundary. The session open/range is only a deterministic proxy,
    so this evaluator remains incomplete without intraday activation evidence.
    Within that proxy it applies irreversible cancellation before an ambiguous
    entry, stops before targets, and the lower-PnL target/time path on day ten.
    A close can raise the runner stop only for the following session because it
    is not complete evidence until the current session has ended.
    """
    holding_limit = max_holding_sessions(exit_policy)
    entry_index: int | None = None
    entry_price: Decimal | None = None
    for index in range(signal_index + 1, signal_index + ENTRY_WINDOW_SESSIONS + 1):
        bar = bars[index]
        if bar.open > maximum_entry or (
            bar.open < entry_trigger and bar.high > maximum_entry
        ):
            # Production permanently cancels a plan as soon as the observed
            # last/ask exceeds maximum entry. The open is chronologically known,
            # but a later daily high has no quote/path ordering; when the open
            # has not triggered the plan, conservative cancellation wins.
            return None
        raw_entry = bar.open if bar.open >= entry_trigger else entry_trigger
        if bar.open < entry_trigger and bar.high < entry_trigger:
            continue
        slipped_entry = raw_entry * (Decimal(1) + ROUND_TRIP_SIDE_SLIPPAGE)
        if slipped_entry > maximum_entry:
            continue
        entry_index = index
        entry_price = _price(slipped_entry)
        break
    if entry_index is None or entry_price is None:
        return None
    initial_risk = entry_price - initial_stop
    if initial_risk <= 0:
        return None
    first_target = round_up_cent(
        entry_price + FIRST_TARGET_R_MULTIPLE * initial_risk
    )
    active_stop = initial_stop
    target_hit = False
    target_session: date | None = None  # observation only (held_fraction_path)
    highest_complete_close: Decimal | None = None
    realized_pnl = Decimal(0)
    remaining = Decimal(1)
    mark_to_market_pnl: list[tuple[date, Decimal]] = []
    exit_index = entry_index + holding_limit - 1
    if exit_index >= len(bars):
        raise ValueError("Replay requires the full policy forward horizon.")
    exit_reason = "TIME_EXIT"
    trailing = exit_policy in TRAILING_POLICIES
    dead_money_rule = trailing and dead_money_rule_enabled(exit_policy)
    trail_multiple = chandelier_atr_multiple(exit_policy) if trailing else None
    for index in range(entry_index, exit_index + 1):
        bar = bars[index]
        holding_day = index - entry_index + 1
        if (
            dead_money_rule
            and holding_day == DEAD_MONEY_CHECK_DAY + 1
            and index >= DEAD_MONEY_SMA_SESSIONS
            and dead_money_exit_due(
                tuple(previous.close for previous in bars[index - DEAD_MONEY_SMA_SESSIONS:index]),
                entry_price,
                initial_risk,
            )
        ):
            # Day-7 close is complete evidence only after the session; the
            # exit happens at the first day-8 observation (open proxy).
            dead_exit = _price(bar.open * (Decimal(1) - ROUND_TRIP_SIDE_SLIPPAGE))
            realized_pnl += remaining * (dead_exit - entry_price)
            remaining = Decimal(0)
            exit_index = index
            exit_reason = "DEAD_MONEY_EXIT"
            mark_to_market_pnl.append((bar.session, realized_pnl))
            break
        if trailing and stop_path is not None:
            stop_path.append((bar.session, active_stop))
        if bar.low <= active_stop:
            raw_exit = min(bar.open, active_stop)
            exit_price = _price(raw_exit * (Decimal(1) - ROUND_TRIP_SIDE_SLIPPAGE))
            realized_pnl += remaining * (exit_price - entry_price)
            remaining = Decimal(0)
            exit_index = index
            exit_reason = (
                "TRAILING_STOP" if trailing and active_stop > initial_stop
                else "RUNNER_STOP" if target_hit else "INITIAL_STOP"
            )
            mark_to_market_pnl.append((bar.session, realized_pnl))
            break
        if trailing:
            if holding_day >= holding_limit:
                time_exit = _price(bar.close * (Decimal(1) - ROUND_TRIP_SIDE_SLIPPAGE))
                realized_pnl += remaining * (time_exit - entry_price)
                remaining = Decimal(0)
                exit_index = index
                exit_reason = "TIME_EXIT"
                mark_to_market_pnl.append((bar.session, realized_pnl))
                break
            highest_complete_close = (
                bar.close if highest_complete_close is None
                else max(highest_complete_close, bar.close)
            )
            # A complete close can raise the stop only for the following session.
            active_stop = round_down_cent(chandelier_stop(
                initial_stop=initial_stop, previous_stop=active_stop,
                highest_close=highest_complete_close, entry=entry_price,
                initial_risk=initial_risk, atr14=atr14, atr_multiple=trail_multiple,
            ))
            mark_exit = _price(bar.close * (Decimal(1) - ROUND_TRIP_SIDE_SLIPPAGE))
            mark_to_market_pnl.append(
                (bar.session, realized_pnl + remaining * (mark_exit - entry_price))
            )
            continue
        required_time_exit = holding_day >= HOLDING_WINDOW_SESSIONS and (
            exit_policy == "fixed-10-v1"
            or holding_day >= holding_limit
            or not extension_conditions_met(
                tuple(previous.close for previous in bars[max(0, index - 6):index]),
                entry_price,
                initial_risk,
            )
        )
        if required_time_exit:
            time_exit = _price(
                bar.close * (Decimal(1) - ROUND_TRIP_SIDE_SLIPPAGE)
            )
            full_time_pnl = remaining * (time_exit - entry_price)
            if not target_hit and bar.high >= first_target:
                # The daily bar cannot show whether the 1.5R target occurred
                # before the production 15:45 ET time exit. Retain the lower
                # PnL of the two possible lifecycle-consistent paths.
                target_exit = _price(
                    first_target * (Decimal(1) - ROUND_TRIP_SIDE_SLIPPAGE)
                )
                target_then_time_pnl = Decimal("0.5") * (
                    target_exit - entry_price
                ) + Decimal("0.5") * (time_exit - entry_price)
                realized_pnl += min(full_time_pnl, target_then_time_pnl)
            else:
                realized_pnl += full_time_pnl
            remaining = Decimal(0)
            exit_index = index
            exit_reason = "TIME_EXIT"
            mark_to_market_pnl.append((bar.session, realized_pnl))
            break
        if not target_hit and bar.high >= first_target:
            target_exit = _price(first_target * (Decimal(1) - ROUND_TRIP_SIDE_SLIPPAGE))
            realized_pnl += Decimal("0.5") * (target_exit - entry_price)
            remaining = Decimal("0.5")
            target_hit = True
            target_session = bar.session
            active_stop = round_down_cent(entry_price)
            if bar.low <= active_stop:
                runner_exit = _price(active_stop * (Decimal(1) - ROUND_TRIP_SIDE_SLIPPAGE))
                realized_pnl += remaining * (runner_exit - entry_price)
                remaining = Decimal(0)
                exit_index = index
                exit_reason = "TARGET_THEN_BREAKEVEN"
                mark_to_market_pnl.append((bar.session, realized_pnl))
                break
        highest_complete_close = (
            bar.close
            if highest_complete_close is None
            else max(highest_complete_close, bar.close)
        )
        if target_hit:
            active_stop = max(
                active_stop,
                round_down_cent(entry_price),
                round_down_cent(
                    highest_complete_close - RUNNER_TRAILING_ATR_MULTIPLE * atr14
                ),
            )
        mark_exit = _price(
            bar.close * (Decimal(1) - ROUND_TRIP_SIDE_SLIPPAGE)
        )
        mark_to_market_pnl.append(
            (
                bar.session,
                realized_pnl + remaining * (mark_exit - entry_price),
            )
        )
    if remaining:
        time_exit = _price(bars[exit_index].close * (Decimal(1) - ROUND_TRIP_SIDE_SLIPPAGE))
        realized_pnl += remaining * (time_exit - entry_price)
        terminal = (bars[exit_index].session, realized_pnl)
        if mark_to_market_pnl and mark_to_market_pnl[-1][0] == terminal[0]:
            mark_to_market_pnl[-1] = terminal
        else:
            mark_to_market_pnl.append(terminal)
    baseline = (
        _simulate_trade(
            symbol=symbol, bars=bars, signal_index=signal_index, regime=regime,
            entry_trigger=entry_trigger, maximum_entry=maximum_entry,
            initial_stop=initial_stop, atr14=atr14, exit_policy="fixed-10-v1",
        )
        if exit_policy != "fixed-10-v1" else None
    )
    return ReplayTrade(
        symbol=symbol,
        signal_session=bars[signal_index].session,
        regime=regime,
        entry_session=bars[entry_index].session,
        exit_session=bars[exit_index].session,
        entry_price=entry_price,
        initial_stop=initial_stop,
        gross_return=realized_pnl / entry_price,
        realized_r=realized_pnl / initial_risk,
        exit_reason=exit_reason,
        realized_pnl=realized_pnl,
        mark_to_market_pnl=tuple(mark_to_market_pnl),
        exit_policy=exit_policy,
        fixed_baseline_realized_r=None if baseline is None else baseline.realized_r,
        fixed_baseline_exit_session=None if baseline is None else baseline.exit_session,
        held_fraction_path=tuple(
            (
                bars[index].session,
                Decimal(0) if index == exit_index
                else Decimal("0.5") if target_session is not None
                and bars[index].session >= target_session
                else Decimal(1),
            )
            for index in range(entry_index, exit_index + 1)
        ),
    )


def _strategy_replay(
    trades: tuple[ReplayTrade, ...],
    *,
    sessions: tuple[date, ...],
    development_indexes: tuple[int, ...],
    walk_indexes: tuple[int, ...],
    holdout_indexes: tuple[int, ...],
) -> StrategyReplay:
    development_dates = {sessions[index] for index in development_indexes}
    walk_dates = {sessions[index] for index in walk_indexes}
    holdout_dates = {sessions[index] for index in holdout_indexes}
    fold_boundary = len(walk_indexes) // 2
    first_fold = {sessions[index] for index in walk_indexes[:fold_boundary]}
    second_fold = {sessions[index] for index in walk_indexes[fold_boundary:]}
    return StrategyReplay(
        development=_metrics(
            tuple(trade for trade in trades if trade.signal_session in development_dates),
            len(development_dates),
        ),
        walk_forward=_metrics(
            tuple(trade for trade in trades if trade.signal_session in walk_dates),
            len(walk_dates),
        ),
        walk_forward_folds=(
            _metrics(
                tuple(trade for trade in trades if trade.signal_session in first_fold),
                len(first_fold),
            ),
            _metrics(
                tuple(trade for trade in trades if trade.signal_session in second_fold),
                len(second_fold),
            ),
        ),
        holdout=_metrics(
            tuple(trade for trade in trades if trade.signal_session in holdout_dates),
            len(holdout_dates),
        ),
        all_periods=_metrics(trades, len(development_dates | walk_dates | holdout_dates)),
    )


def _metrics(trades: tuple[ReplayTrade, ...], signal_sessions: int) -> ReplayMetrics:
    if not trades:
        return ReplayMetrics(
            signal_sessions=signal_sessions,
            trades=0,
            opportunities_per_session=Decimal(0),
            winning_trades=0,
            losing_trades=0,
            average_return=None,
            average_r=None,
            profit_factor=None,
            maximum_drawdown=Decimal(0),
            regimes=(),
        )
    returns = tuple(trade.gross_return for trade in trades)
    pnls = tuple(trade.realized_pnl for trade in trades)
    positive = sum((value for value in pnls if value > 0), Decimal(0))
    negative = -sum((value for value in pnls if value < 0), Decimal(0))
    paths = tuple(
        trade.mark_to_market_pnl
        or ((trade.exit_session, trade.realized_pnl),)
        for trade in trades
    )
    observation_sessions = sorted(
        {session for path in paths for session, _ in path}
    )
    equity = peak = RESEARCH_STARTING_CAPITAL
    maximum_drawdown = Decimal(0)
    for session in observation_sessions:
        aggregate_pnl = Decimal(0)
        for path in paths:
            observed = [pnl for observed_session, pnl in path if observed_session <= session]
            if observed:
                aggregate_pnl += observed[-1]
        equity = RESEARCH_STARTING_CAPITAL + aggregate_pnl
        peak = max(peak, equity)
        maximum_drawdown = max(maximum_drawdown, (peak - equity) / peak)
    return ReplayMetrics(
        signal_sessions=signal_sessions,
        trades=len(trades),
        opportunities_per_session=Decimal(len(trades)) / Decimal(signal_sessions),
        winning_trades=sum(value > 0 for value in pnls),
        losing_trades=sum(value < 0 for value in pnls),
        average_return=sum(returns, Decimal(0)) / Decimal(len(returns)),
        average_r=sum((trade.realized_r for trade in trades), Decimal(0)) / Decimal(len(trades)),
        profit_factor=None if negative == 0 else positive / negative,
        maximum_drawdown=maximum_drawdown,
        regimes=tuple(sorted({trade.regime for trade in trades})),
        trade_signal_sessions=len({trade.signal_session for trade in trades}),
        trade_exit_sessions=len({trade.exit_session for trade in trades}),
        ending_equity=RESEARCH_STARTING_CAPITAL + sum(pnls, Decimal(0)),
        realized_pnl=sum(pnls, Decimal(0)),
    )


def _compare_period(
    challenger: ReplayMetrics,
    base: ReplayMetrics,
    *,
    prefix: str,
    reasons: list[str],
) -> None:
    if challenger.average_r is None or challenger.average_r <= 0:
        reasons.append(f"{prefix}_AVERAGE_R_NOT_POSITIVE")
    profit_factor_passes = (
        challenger.profit_factor is not None
        and challenger.profit_factor >= Decimal("1.05")
    ) or (
        challenger.profit_factor is None
        and challenger.winning_trades > 0
        and challenger.losing_trades == 0
    )
    if not profit_factor_passes:
        reasons.append(f"{prefix}_PROFIT_FACTOR_BELOW_MINIMUM")
    if (
        challenger.average_r is not None
        and base.average_r is not None
        and challenger.average_r < base.average_r
    ):
        reasons.append(f"{prefix}_AVERAGE_R_DEGRADED")
    if challenger.maximum_drawdown > base.maximum_drawdown:
        reasons.append(f"{prefix}_DRAWDOWN_DEGRADED")


def _price(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    return value


def _hash_json(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _validate_hash(value: str, name: str) -> None:
    if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
        raise ValueError(f"{name} must be a lowercase SHA-256 digest.")
