"""Research-only cancellation-floor comparison; never a promotion-qualified trial."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

from swing_trading_assistant.planning import PaperTradePlan
from swing_trading_assistant.planning.champion import PortfolioSnapshot, size_paper_plan_values
from swing_trading_assistant.portfolio_policy import PortfolioPolicyEvidence, PortfolioSelectionSeed
from swing_trading_assistant.strategy.shadow_challenger import (
    ShadowCohort,
    ShadowCycleObservation,
    ShadowLifecycle,
    ShadowPlanState,
    apply_shadow_observation,
)

STUDY_SCHEMA = "cancellation-floor-research-v1"
INITIAL_CASH = Decimal("100000")
# W-45: a window with fewer enrolled pairs than this is reported "too thin".
# Fixed in each new manifest before its window starts, never derived from
# results. No design document stated a value; 30 is the coordinator-flagged
# proposal (about two pairs per session over 15 sessions).
MINIMUM_PAIRS_PER_WINDOW = 30
# Exclusion reason when the fixed-cash research reference admits < 2 shares.
REFERENCE_UNDER_TWO_SHARES = "STUDY_REFERENCE_UNDER_TWO_SHARES"


class StudyReferenceExcluded(ValueError):
    """A plan the research reference cannot size; counted by reason, never dropped."""

    def __init__(self, reason: str) -> None:
        super().__init__("Research reference does not admit two whole shares.")
        self.reason = reason


def study_window_id(strategy_id: str, strategy_version: str, window_start: date) -> UUID:
    """W-45 identity: strategy id, version AND first session of the window.

    A version can therefore hold more than one 15-session window (each reported
    on its own, never pooled). The pre-W-45 manifest kept its original
    ``cancellation-floor-v1:<id>:<version>`` identity and is not re-derived.
    """
    return uuid5(
        NAMESPACE_URL,
        f"cancellation-floor-v1:{strategy_id}:{strategy_version}:window:"
        f"{window_start.isoformat()}",
    )


def study_reference_plan(production: PaperTradePlan) -> PaperTradePlan:
    """Resize once for both branches; preserve source prices, windows and exit rules.

    Sizing is the pinned research policy (``RESEARCH_SIZING_POLICY``, 15-v2) on
    the fixed 100,000 equity, not the Champion policy in force.
    """
    risk_per_share, risk_budget, notional_cap, quantity = size_paper_plan_values(
        maximum_entry=production.maximum_entry,
        initial_stop=production.initial_stop,
        regime=production.effective_regime,
        portfolio=PortfolioSnapshot(equity=INITIAL_CASH, settled_unreserved_cash=INITIAL_CASH),
    )
    if quantity < 2:
        raise StudyReferenceExcluded(REFERENCE_UNDER_TWO_SHARES)
    reference = replace(
        production,
        portfolio_equity=INITIAL_CASH,
        settled_unreserved_cash=INITIAL_CASH,
        sizing_risk_per_share=risk_per_share,
        risk_budget=risk_budget,
        notional_cap=notional_cap,
        quantity=quantity,
        planned_risk=Decimal(quantity) * (production.maximum_entry - production.initial_stop),
        maximum_notional=Decimal(quantity) * production.maximum_entry,
    )
    return replace(
        reference,
        decision_hash=_hash(
            {
                "schema": STUDY_SCHEMA,
                "source_decision_hash": production.decision_hash,
                "reference": asdict(reference),
            }
        ),
    )


def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _digest(value: str) -> bool:
    return len(value) == 64 and all(character in "0123456789abcdef" for character in value)


@dataclass(frozen=True, slots=True)
class CancellationStudyManifest:
    id: UUID
    frozen_at: datetime
    strategy_id: str
    strategy_version: str
    expected_sessions: tuple[date, ...]
    market_calendar_hash: str
    planning_policy_hash: str
    # None only on the pre-W-45 manifest (its hash and identity are unchanged).
    minimum_pairs: int | None = None

    def __post_init__(self) -> None:
        if (
            self.id.int == 0
            or (
                self.minimum_pairs is not None
                and (type(self.minimum_pairs) is not int or self.minimum_pairs <= 0)
            )
            or self.frozen_at.tzinfo is None
            or self.frozen_at.utcoffset() is None
            or not self.strategy_id
            or not self.strategy_version
            or len(self.expected_sessions) != 15
            or tuple(sorted(set(self.expected_sessions))) != self.expected_sessions
            or self.expected_sessions[0]
            < self.frozen_at.astimezone(ZoneInfo("America/New_York")).date()
            or not _digest(self.market_calendar_hash)
            or not _digest(self.planning_policy_hash)
        ):
            raise ValueError("Study requires a frozen identity and exactly 15 calendar sessions.")

    @property
    def window_start(self) -> date:
        return self.expected_sessions[0]

    @property
    def program_hash(self) -> str:
        identity: dict[str, object] = {
            "schema": STUDY_SCHEMA,
            "id": self.id,
            "frozen_at": self.frozen_at,
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "expected_sessions": self.expected_sessions,
            "market_calendar_hash": self.market_calendar_hash,
            "planning_policy_hash": self.planning_policy_hash,
            "initial_cash": INITIAL_CASH,
            "paper_authority": False,
            "live_authority": False,
        }
        if self.minimum_pairs is not None:
            identity["minimum_pairs"] = self.minimum_pairs
        return _hash(identity)


@dataclass(frozen=True, slots=True)
class CancellationStudyPlan:
    id: UUID
    program: CancellationStudyManifest
    cohort: ShadowCohort
    signal_session: date
    paper_plan: PaperTradePlan
    source_evaluation_id: UUID
    source_evaluation_hash: str
    portfolio_policy_evidence: PortfolioPolicyEvidence
    selection_rank: int

    def __post_init__(self) -> None:
        if (
            self.id.int == 0
            or self.source_evaluation_id.int == 0
            or not _digest(self.source_evaluation_hash)
            or not isinstance(self.cohort, ShadowCohort)
            or self.signal_session not in self.program.expected_sessions
            or self.paper_plan.valid_from <= self.program.frozen_at
            or self.paper_plan.strategy_id != self.program.strategy_id
            or self.paper_plan.strategy_version != self.program.strategy_version
            or self.paper_plan.portfolio_equity != INITIAL_CASH
            or self.paper_plan.state != "PUBLISHED_NO_SUBMISSION"
            or self.paper_plan.symbol != self.portfolio_policy_evidence.symbol
            or self.selection_rank <= 0
            or self.paper_plan.initial_stop > self.paper_plan.pullback_low
        ):
            raise ValueError("Study enrollment must be prospective, unfilled and identity bound.")

    @property
    def parameter_hash(self) -> str:
        return _hash(
            {
                "program": self.program.program_hash,
                "cohort": self.cohort,
                "prefill_floor": "initial_stop"
                if self.cohort is ShadowCohort.CHALLENGER
                else "pullback_low",
            }
        )

    @property
    def paper_authority(self) -> bool:
        return False

    @property
    def live_authority(self) -> bool:
        return False


def apply_cancellation_study_observation(
    *,
    plan: CancellationStudyPlan,
    lifecycle: ShadowLifecycle,
    observation: ShadowCycleObservation,
    holding_session: int,
    highest_complete_close: Decimal | None = None,
    highest_complete_close_at: datetime | None = None,
    event_snapshot_current: bool = False,
    mandatory_event_exit_due: bool = False,
) -> ShadowLifecycle:
    """Production state is deliberately absent: a canceled real plan cannot stop research."""
    return apply_shadow_observation(
        plan=plan,
        lifecycle=lifecycle,
        observation=observation,
        holding_session=holding_session,
        highest_complete_close=highest_complete_close,
        highest_complete_close_at=highest_complete_close_at,
        event_snapshot_current=event_snapshot_current,
        mandatory_event_exit_due=mandatory_event_exit_due,
        research_entry_plan=(
            replace(plan.paper_plan, pullback_low=plan.paper_plan.initial_stop)
            if plan.cohort is ShadowCohort.CHALLENGER
            else None
        ),
    )


def study_portfolio_seed(
    plans_and_lifecycles: tuple[tuple[CancellationStudyPlan, ShadowLifecycle], ...],
) -> PortfolioSelectionSeed:
    """Independent fixed-equity sizing reference; unknown outcomes retain commitments.

    Reuses the production capacity policy. This is not marked NAV: open positions
    debit cash at the conservative Shadow entry proxy and realized cash is credited
    only through the existing Shadow exit lifecycle.
    """
    identities = {(plan.program.program_hash, plan.cohort) for plan, _ in plans_and_lifecycles}
    if len(identities) > 1 or len({plan.id for plan, _ in plans_and_lifecycles}) != len(
        plans_and_lifecycles
    ):
        raise ValueError("Study ledger cannot mix branches/programs or duplicate plans.")
    cash = INITIAL_CASH
    risk = Decimal("0")
    notional = Decimal("0")
    evidence: list[PortfolioPolicyEvidence] = []
    for plan, lifecycle in plans_and_lifecycles:
        cash += lifecycle.realized_pnl
        if lifecycle.state in {ShadowPlanState.CANCELED, ShadowPlanState.CLOSED}:
            continue
        if lifecycle.entry_price is None:
            committed = plan.paper_plan.maximum_notional
            committed_risk = plan.paper_plan.planned_risk
        else:
            committed = lifecycle.entry_price * lifecycle.remaining_quantity
            committed_risk = (
                max(Decimal("0"), lifecycle.entry_price - plan.paper_plan.initial_stop)
                * lifecycle.remaining_quantity
            )
        cash -= committed
        notional += committed
        risk += committed_risk
        evidence.append(plan.portfolio_policy_evidence)
    return PortfolioSelectionSeed(
        active_plan_count=len(evidence),
        committed_risk=risk,
        committed_notional=notional,
        equity=INITIAL_CASH,
        available_cash=cash,
        available_buying_power=cash,
        policy_evidence=tuple(evidence),
    )
