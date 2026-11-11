from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.brokers import AlpacaPaperAccount
from swing_trading_assistant.config import Settings
from swing_trading_assistant.execution import (
    ApprovalStatus,
    CommandKind,
    ExecutionApproval,
    ExecutionCommand,
    PaperExecution,
    PaperExecutionGates,
    PaperExecutionState,
    PaperExitPhase,
    PaperExitTransition,
    new_paper_execution,
    new_paper_exit,
)
from swing_trading_assistant.execution_starvation import (
    PlanActivationObservation,
    PlanExecutionEvidenceCollector,
    PlanExecutionObservationBucket,
)
from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.paper_worker_runtime import (
    POSTGRES_SUPERVISOR_SAFETY,
    PaperBootstrapInputs,
    PaperRuntimeUnavailable,
    PostgresCandidateDatabaseContextSource,
    PostgresPaperExitRecoveryAdapter,
    PostgresPaperPreflightAdapter,
    PostgresPaperReconciliationInputSource,
    PostgresPaperRecoveryAdapter,
    PostgresPaperRuntimeFactory,
    PostgresPendingPlanInputSource,
    PostgresShadowObservationAdapter,
    PostgresTriggeredClaimAdapter,
    ProviderPaperCandidateContextSource,
    VerifiedCandidateDatabaseContext,
    VerifiedCandidateProviderContext,
    VerifiedPaperCandidateContextSource,
    _candidate_context_from_rows,
)
from swing_trading_assistant.persistence import (
    BrokerCheckpointResult,
    ClaimableEntryPlan,
    ClaimedEntryIntent,
    KnownOpenOrders,
    KnownTerminalRecentOrders,
    OutstandingDispatch,
    PendingEntryPlan,
    PortfolioCommitment,
    PreEntryBrokerCheckpointDraft,
    RecoverablePaperExit,
    RecoverablePaperWork,
)
from swing_trading_assistant.persistence.champion import CODE_HASH, PARAMETER_HASH
from swing_trading_assistant.persistence.paper_execution import canonical_hash
from swing_trading_assistant.planning import (
    PaperTradePlan,
    PortfolioSnapshot,
    build_paper_trade_plan,
)
from swing_trading_assistant.planning.champion import plan_snapshot
from swing_trading_assistant.portfolio_policy import (
    CHAMPION_PORTFOLIO_POLICY_VERSION,
    CORRELATION_LOOKBACK_RETURNS,
    MAX_ACTIVE_OR_PENDING_POSITIONS,
    MAX_PAIRWISE_CORRELATION,
    MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION,
    MAX_PORTFOLIO_PLANNED_RISK_FRACTION,
    MAX_POSITIONS_PER_BUCKET,
    MAX_TECHNOLOGY_ETFS,
)
from swing_trading_assistant.providers import (
    MassiveError,
    MassiveTickerProfile,
    MassiveTickerType,
)
from swing_trading_assistant.providers.alpaca_market_data import AlpacaActivationSnapshot
from swing_trading_assistant.strategy.champion_v1 import (
    DEFAULT_PARAMETERS,
    Regime,
    SignalCandidate,
)
from swing_trading_assistant.worker import _preflight_reason_codes
from swing_trading_assistant.workflows import PaperBootstrapWorkflow

NOW = datetime(2025, 3, 10, 14, 0, tzinfo=UTC)
PORTFOLIO_ID = UUID("11111111-1111-4111-8111-111111111111")
PLAN_ID = UUID("22222222-2222-4222-8222-222222222222")
CHECKPOINT_ID = UUID("33333333-3333-4333-8333-333333333333")
INTENT_ID = UUID("44444444-4444-4444-8444-444444444444")
DISPATCH_ID = UUID("55555555-5555-4555-8555-555555555555")
ATTEMPT_ID = UUID("66666666-6666-4666-8666-666666666666")
KNOWN_ORDERS_HASH = "a" * 64
KNOWN_OPEN_ORDERS_HASH = "b" * 64
PORTFOLIO_COMMITMENT_HASH = "c" * 64
RECENT_SEMANTIC_HASH = canonical_hash(
    {"broker": "ALPACA_PAPER", "broker_observed_at": NOW, "orders": ()}
)


def _plan(policy_version: str | None = None) -> PaperTradePlan:
    from swing_trading_assistant.portfolio_policy import CURRENT_SIZING_POLICY, sizing_policy

    policy = CURRENT_SIZING_POLICY if policy_version is None else sizing_policy(policy_version)
    candidate = SignalCandidate(
        pivot_session=date(2025, 3, 6),
        signal_session=date(2025, 3, 7),
        pivot_high=Decimal("100"),
        pullback_low=Decimal("95"),
        pullback_depth=Decimal("0.05"),
        atr14=Decimal("2"),
        confirmation_count=3,
        confirmation_predicates=(True, True, True),
        entry_trigger=Decimal("99.01"),
        maximum_entry=Decimal("100.00"),
        initial_stop=Decimal("94.50"),
    )
    sessions = (
        MarketSession(
            date(2025, 3, 10),
            datetime(2025, 3, 10, 13, 30, tzinfo=UTC),
            datetime(2025, 3, 10, 20, 0, tzinfo=UTC),
        ),
        MarketSession(
            date(2025, 3, 11),
            datetime(2025, 3, 11, 13, 30, tzinfo=UTC),
            datetime(2025, 3, 11, 20, 0, tzinfo=UTC),
        ),
    )
    plan = build_paper_trade_plan(
        symbol="TEST",
        candidate=candidate,
        regime=Regime.GREEN,
        portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
        activation_sessions=sessions,
        policy=policy,
    )
    assert plan is not None
    return plan


def _account() -> AlpacaPaperAccount:
    return AlpacaPaperAccount(
        status="ACTIVE",
        currency="USD",
        trading_blocked=False,
        account_blocked=False,
        trade_suspended_by_user=False,
        cash=Decimal("20000"),
        equity=Decimal("20000"),
        non_marginable_buying_power=Decimal("20000"),
    )


def _pending(plan: PaperTradePlan) -> PendingEntryPlan:
    return PendingEntryPlan(PLAN_ID, plan.decision_hash, NOW - timedelta(days=1), plan)


def _claimable(plan: PaperTradePlan) -> ClaimableEntryPlan:
    return ClaimableEntryPlan(
        trade_plan_id=PLAN_ID,
        decision_hash=plan.decision_hash,
        quantity=plan.quantity,
        entry_trigger=plan.entry_trigger,
        maximum_entry=plan.maximum_entry,
        initial_stop=plan.initial_stop,
        valid_from=plan.valid_from,
        expires_at=plan.expires_at,
        published_at=NOW - timedelta(days=1),
        paper_trade_plan=plan,
        checkpoint_id=CHECKPOINT_ID,
    )


class FakeRepository:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.pending: tuple[PendingEntryPlan, ...] = ()
        self.recoverable: tuple[RecoverablePaperWork, ...] = ()
        self.recoverable_exits: tuple[RecoverablePaperExit, ...] = ()
        self.known_orders = KnownTerminalRecentOrders((), True, KNOWN_ORDERS_HASH, ())
        self.known_open_orders = KnownOpenOrders((), True, KNOWN_OPEN_ORDERS_HASH, (), ())
        self.commitment = PortfolioCommitment(
            PORTFOLIO_ID,
            {},
            0,
            (),
            (),
            (),
            Decimal("0"),
            Decimal("0"),
            True,
            PORTFOLIO_COMMITMENT_HASH,
        )
        self.checkpoint = BrokerCheckpointResult(
            CHECKPOINT_ID,
            "CLEAR",
            (),
            True,
            KNOWN_ORDERS_HASH,
            RECENT_SEMANTIC_HASH,
            KNOWN_OPEN_ORDERS_HASH,
            PORTFOLIO_COMMITMENT_HASH,
        )
        self.checkpoint_draft: PreEntryBrokerCheckpointDraft | None = None
        self.claim_plan: PaperTradePlan | None = None
        self.claim_values: dict[str, object] | None = None
        self.cancellation_values: dict[str, object] | None = None

    def list_pending_entry_plans(
        self, *, now: datetime, limit: int = 25
    ) -> tuple[PendingEntryPlan, ...]:
        self.events.append("list-pending")
        return self.pending

    def list_recoverable_paper_work(self, *, limit: int = 100) -> tuple[RecoverablePaperWork, ...]:
        self.events.append("list-recovery")
        return self.recoverable

    def list_recoverable_exits(self, *, limit: int = 100) -> tuple[RecoverablePaperExit, ...]:
        self.events.append("list-exit-recovery")
        return self.recoverable_exits

    def get_exit(self, decision_hash: str) -> RecoverablePaperExit | None:
        self.events.append("get-exit-recovery")
        return next((item for item in self.recoverable_exits
                     if item.plan.decision_hash == decision_hash), None)

    def list_known_terminal_recent_orders(
        self,
        *,
        portfolio_id: UUID,
        observed_after: datetime,
        observed_through: datetime,
        limit: int = 500,
    ) -> KnownTerminalRecentOrders:
        self.events.append("list-known-orders")
        return self.known_orders

    def list_known_open_orders(
        self,
        *,
        portfolio_id: UUID,
        observed_through: datetime,
        limit: int = 500,
    ) -> KnownOpenOrders:
        self.events.append("list-known-open-orders")
        return self.known_open_orders

    def portfolio_commitment(self, *, portfolio_id: UUID) -> PortfolioCommitment:
        self.events.append("portfolio-commitment")
        return self.commitment

    def record_pre_entry_checkpoint(
        self,
        draft: PreEntryBrokerCheckpointDraft,
        *,
        freshness_seconds: int = 60,
    ) -> BrokerCheckpointResult:
        self.events.append("checkpoint")
        self.checkpoint_draft = draft
        return self.checkpoint

    def claim_triggered_entry_intent(
        self,
        *,
        decision_hash: str,
        checkpoint_id: UUID,
        known_terminal_recent_orders_snapshot_hash: str,
        recent_order_semantic_snapshot_hash: str,
        known_open_orders_snapshot_hash: str,
        portfolio_commitment_snapshot_hash: str,
        activation_evidence_hash: str,
        initial_execution: PaperExecution,
        activated_at: datetime,
        submission_enabled: bool,
        reconciliation_max_age_seconds: int = 60,
    ) -> ClaimedEntryIntent | None:
        self.events.append("claim-triggered")
        self.claim_values = {
            "decision_hash": decision_hash,
            "checkpoint_id": checkpoint_id,
            "known_terminal_recent_orders_snapshot_hash": (
                known_terminal_recent_orders_snapshot_hash
            ),
            "recent_order_semantic_snapshot_hash": recent_order_semantic_snapshot_hash,
            "known_open_orders_snapshot_hash": known_open_orders_snapshot_hash,
            "portfolio_commitment_snapshot_hash": portfolio_commitment_snapshot_hash,
            "activation_evidence_hash": activation_evidence_hash,
            "initial_execution": initial_execution,
            "activated_at": activated_at,
            "submission_enabled": submission_enabled,
        }
        if self.claim_plan is None:
            return None
        return ClaimedEntryIntent(
            _claimable(self.claim_plan),
            INTENT_ID,
            f"paper-entry:{decision_hash}",
            initial_execution.client_order_id,
            True,
        )

    def cancel_pending_entry_plan(
        self,
        *,
        decision_hash: str,
        reason_codes: tuple[str, ...],
        activation_evidence: dict[str, object],
        activation_evidence_hash: str,
        canceled_at: datetime,
    ) -> bool:
        self.events.append("cancel-pending")
        self.cancellation_values = {
            "decision_hash": decision_hash,
            "reason_codes": reason_codes,
            "activation_evidence": activation_evidence,
            "activation_evidence_hash": activation_evidence_hash,
            "canceled_at": canceled_at,
        }
        return True


class FakeBootstrapBroker:
    def __init__(self) -> None:
        self.events: list[str] = []

    def account(self) -> AlpacaPaperAccount:
        self.events.append("account")
        return _account()

    def list_positions(self) -> tuple[Any, ...]:
        self.events.append("positions")
        return ()

    def list_orders(self, **values: object) -> tuple[Any, ...]:
        self.events.append("orders")
        return ()


class FixedInputs:
    def __init__(self, value: PaperBootstrapInputs | None) -> None:
        self.value = value

    def inputs_for_cycle(self, *, now: datetime) -> PaperBootstrapInputs | None:
        return self.value


class FixedRefreshPolicy:
    def __init__(self, due: bool) -> None:
        self.due = due
        self.calls = 0

    def refresh_due(self, *, now: datetime) -> bool:
        assert now == NOW
        self.calls += 1
        return self.due


class CandidateContext:
    def __init__(self, value: PaperBootstrapInputs | None) -> None:
        self.value = value
        self.seen: PaperTradePlan | None = None

    def inputs_for_candidate(
        self, *, plan: PaperTradePlan, now: datetime
    ) -> PaperBootstrapInputs | None:
        self.seen = plan
        return self.value


class PerPlanCandidateContext:
    def inputs_for_candidate(self, *, plan: PaperTradePlan, now: datetime) -> PaperBootstrapInputs:
        assert now == NOW
        return _inputs(plan)


class FixedDatabaseContext:
    def __init__(self, value: VerifiedCandidateDatabaseContext | None) -> None:
        self.value = value

    def candidate_context(
        self, *, decision_hash: str, symbol: str, evaluated_at: datetime
    ) -> VerifiedCandidateDatabaseContext | None:
        return self.value


class FixedProviderContext:
    def __init__(self, value: VerifiedCandidateProviderContext | None) -> None:
        self.value = value

    def context_for_candidate(
        self, *, plan: PaperTradePlan, now: datetime
    ) -> VerifiedCandidateProviderContext | None:
        return self.value


class FixedCommitment:
    def __init__(self, value: PortfolioCommitment) -> None:
        self.value = value

    def portfolio_commitment(self, *, portfolio_id: UUID) -> PortfolioCommitment:
        assert portfolio_id == self.value.portfolio_id
        return self.value


class ClosableProvider:
    def __init__(self, name: str, events: list[str]) -> None:
        self.name = name
        self.events = events

    def close(self) -> None:
        self.events.append(f"close-{self.name}")


class MissingExitObservations:
    def facts_for_exit(self, **values: object) -> None:
        return None


class FixedQuoteSource:
    def __init__(
        self,
        last_trade: Decimal = Decimal("99.50"),
        *,
        quote_at: datetime = NOW,
        trade_at: datetime = NOW,
    ) -> None:
        self.last_trade = last_trade
        self.quote_at = quote_at
        self.trade_at = trade_at
        self.calls = 0

    def activation_snapshot(self, symbol: str) -> AlpacaActivationSnapshot:
        self.calls += 1
        return AlpacaActivationSnapshot(
            symbol=symbol,
            feed="iex",
            bid=Decimal("99.45"),
            ask=Decimal("99.55"),
            last_trade=self.last_trade,
            quote_at=self.quote_at,
            trade_at=self.trade_at,
            quote_conditions=("R",),
            trade_conditions=("@",),
        )


class PerSymbolQuoteSource:
    def __init__(
        self,
        prices: dict[str, Decimal],
        *,
        observed_at: datetime = NOW,
    ) -> None:
        self.prices = prices
        self.observed_at = observed_at
        self.symbols: list[str] = []

    def activation_snapshot(self, symbol: str) -> AlpacaActivationSnapshot:
        self.symbols.append(symbol)
        price = self.prices[symbol]
        return AlpacaActivationSnapshot(
            symbol=symbol,
            feed="iex",
            bid=price - Decimal("0.05"),
            ask=price + Decimal("0.05"),
            last_trade=price,
            quote_at=self.observed_at,
            trade_at=self.observed_at,
            quote_conditions=("R",),
            trade_conditions=("@",),
        )


class BatchQuoteSource(PerSymbolQuoteSource):
    def __init__(
        self,
        prices: dict[str, Decimal],
        *,
        observed_at: datetime = NOW,
        omit: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__(prices, observed_at=observed_at)
        self.omit = omit
        self.batch_calls: list[tuple[str, ...]] = []

    def activation_snapshots(self, symbols: tuple[str, ...]) -> dict[str, AlpacaActivationSnapshot]:
        self.batch_calls.append(symbols)
        if len(set(symbols)) != len(symbols):
            # Mirrors AlpacaMarketDataClient.activation_snapshots.
            raise ValueError("Batch activation symbols must be 1-24 unique equities.")
        return {
            symbol: self.activation_snapshot(symbol)
            for symbol in symbols
            if symbol not in self.omit
        }


def _inputs(plan: PaperTradePlan, **changes: object) -> PaperBootstrapInputs:
    values: dict[str, object] = {
        "portfolio_id": PORTFOLIO_ID,
        "candidate_plan": plan,
        "instrument_ids": {},
        "expected_positions": {},
        "portfolio_commitment_snapshot_hash": PORTFOLIO_COMMITMENT_HASH,
        "market_session_open": True,
        "data_eligible": True,
        "event_eligible": True,
        "research_eligible": True,
        "exposure_eligible": True,
        "kill_switch_engaged": False,
    }
    values.update(changes)
    return PaperBootstrapInputs(**values)  # type: ignore[arg-type]


def _gates() -> PaperExecutionGates:
    return PaperExecutionGates(
        provider_connectivity_enabled=True,
        paper_order_submission_enabled=True,
        data_eligible=True,
        event_eligible=True,
        research_eligible=True,
        cash_eligible=True,
        exposure_eligible=True,
        broker_policy_eligible=True,
        reconciliation_clean=True,
    )


def _candidate_database_rows(policy_version: str | None = None) -> dict[str, object]:
    plan = _plan(policy_version)
    instrument_id = UUID("99999999-9999-4999-8999-999999999999")
    trade_plan_id = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    signal_id = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
    raw_payload_id = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
    bar_hashes = tuple(
        hashlib.sha256(f"candidate-bar:{index}".encode()).hexdigest() for index in range(252)
    )
    candidate = {
        "pivot_session": "2025-03-06",
        "signal_session": "2025-03-07",
    }
    features = {"regime_history": []}
    evaluation_snapshot = {
        "schema_version": "1.0",
        "strategy_id": plan.strategy_id,
        "strategy_version": plan.strategy_version,
        "parameter_hash": PARAMETER_HASH,
        "code_hash": CODE_HASH,
        "status": "ACCEPTED",
        "effective_regime": plan.effective_regime.value,
        "research_gate": "NOT_REQUIRED_RESEARCH_DISABLED",
        "bar_content_hashes": list(bar_hashes),
        "features": features,
        "candidate": candidate,
        "rejection_reasons": [],
        "portfolio_selection": {
            "policy_version": CHAMPION_PORTFOLIO_POLICY_VERSION,
            "bucket": "broad_market_etf",
            "selected": True,
            "selection_rank": 1,
            "reason_codes": [],
            "pairwise_correlations": {},
            "limits": {
                "active_or_pending_positions": MAX_ACTIVE_OR_PENDING_POSITIONS,
                "portfolio_planned_risk_fraction": str(MAX_PORTFOLIO_PLANNED_RISK_FRACTION),
                "portfolio_gross_notional_fraction": str(MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION),
                "positions_per_bucket": MAX_POSITIONS_PER_BUCKET,
                "technology_etfs": MAX_TECHNOLOGY_ETFS,
                "correlation_lookback_returns": CORRELATION_LOOKBACK_RETURNS,
                "maximum_pairwise_correlation": str(MAX_PAIRWISE_CORRELATION),
            },
        },
    }
    evaluation_hash = canonical_hash(evaluation_snapshot)
    input_hash = canonical_hash(
        {
            "bar_content_hashes": list(bar_hashes),
            "effective_regime": plan.effective_regime.value,
            "strategy_id": plan.strategy_id,
            "strategy_version": plan.strategy_version,
        }
    )
    evaluated = NOW - timedelta(minutes=10)
    published = NOW - timedelta(minutes=5)
    first_session = date(2025, 3, 7) - timedelta(days=len(bar_hashes) - 1)
    bars_ascending: list[dict[str, object]] = []
    for index, bar_hash in enumerate(bar_hashes):
        session_date = (
            date(2025, 3, 7)
            if index == len(bar_hashes) - 1
            else first_session + timedelta(days=index)
        )
        close_at = datetime.combine(session_date, datetime.min.time(), tzinfo=UTC) + timedelta(
            hours=20
        )
        bars_ascending.append(
            {
                "session_date": session_date,
                "raw_content_hash": bar_hash,
                "provider": "massive",
                "adjustment_basis": "split-adjusted-dividend-unadjusted",
                "provider_timestamp": close_at,
                "ingested_at": close_at + timedelta(minutes=21),
                "quality_status": "VALID",
                "is_complete": True,
                "raw_payload_id": raw_payload_id,
                "open_at": close_at - timedelta(hours=6, minutes=30),
                "close_at": close_at,
                "calendar_source": "alpaca",
                "calendar_version": "alpaca-v2",
            }
        )
    row: dict[str, object] = {
        "trade_plan_id": trade_plan_id,
        "plan_state": plan.state,
        "plan_decision_hash": plan.decision_hash,
        "plan_snapshot": plan_snapshot(plan),
        "entry_trigger": plan.entry_trigger,
        "maximum_entry": plan.maximum_entry,
        "initial_stop": plan.initial_stop,
        "quantity": plan.quantity,
        "valid_from": plan.valid_from,
        "expires_at": plan.expires_at,
        "published_at": published,
        "planned_risk": plan.planned_risk,
        "maximum_notional": plan.maximum_notional,
        "research_packet_id": None,
        "signal_id": signal_id,
        "signal_setup_key": plan.setup_key,
        "signal_decision_hash": evaluation_hash,
        "signal_snapshot": evaluation_snapshot,
        "signal_session": date(2025, 3, 7),
        "pivot_session": date(2025, 3, 6),
        "evaluation_decision_hash": evaluation_hash,
        "evaluation_input_hash": input_hash,
        "evaluation_status": "ACCEPTED",
        "selected_pivot_session": date(2025, 3, 6),
        "evaluation_snapshot": evaluation_snapshot,
        "evaluation_created_at": evaluated,
        "feature_input_hash": input_hash,
        "feature_snapshot": features,
        "feature_created_at": evaluated,
        "strategy_id": plan.strategy_id,
        "strategy_version": plan.strategy_version,
        "strategy_version_id": UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd"),
        "parameter_hash": PARAMETER_HASH,
        "code_hash": CODE_HASH,
        "strategy_status": "ACTIVE",
        "parameter_schema_version": "trend-pullback-parameters-v1",
        "parameter_family": "trend_pullback_v1",
        "stored_parameter_hash": PARAMETER_HASH,
        "strategy_parameters": DEFAULT_PARAMETERS.as_json_value(),
        "authority_action": "BASELINE",
        "authority_strategy_version_id": UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd"),
        "paper_authority": True,
        "live_authority": False,
        "authority_occurred_at": published,
        "current_authority_action": "BASELINE",
        "current_paper_authority": True,
        "current_live_authority": False,
        "instrument_id": instrument_id,
        "symbol": plan.symbol,
        "asset_type": "EQUITY_OR_ETF",
        "currency": "USD",
        "is_active": True,
        "portfolio_id": PORTFOLIO_ID,
        "portfolio_key": "CHAMPION_PAPER",
        "environment": "PAPER",
        "broker": "ALPACA_PAPER",
        "execution_mode": "JOURNAL_FIRST",
        "policy_version": CHAMPION_PORTFOLIO_POLICY_VERSION,
    }
    return {
        "plan": row,
        "instruments": (
            {
                "id": instrument_id,
                "symbol": plan.symbol,
                "asset_type": "EQUITY_OR_ETF",
                "currency": "USD",
                "is_active": True,
            },
        ),
        "bars": tuple(reversed(bars_ascending)),
        "lifecycle": {
            "active_plan_count": 0,
            "active_same_symbol_count": 0,
            "active_planned_risk": Decimal("0"),
            "active_maximum_notional": Decimal("0"),
            "candidate_intent_count": 0,
        },
        "breakers": (),
    }


class CandidateResult:
    def __init__(self, rows: tuple[dict[str, object], ...] = ()) -> None:
        self.rows = rows

    def mappings(self) -> CandidateResult:
        return self

    def all(self) -> tuple[dict[str, object], ...]:
        return self.rows


class CandidateSession:
    def __init__(self, results: list[CandidateResult]) -> None:
        self.results = results

    def __enter__(self) -> CandidateSession:
        return self

    def __exit__(self, *values: object) -> None:
        return None

    def execute(
        self, statement: object, parameters: dict[str, object] | None = None
    ) -> CandidateResult:
        return self.results.pop(0)


class CandidateFactory:
    def __init__(self, session: CandidateSession) -> None:
        self.session = session

    def begin(self) -> CandidateSession:
        return self.session


def _context_from_candidate_rows(
    rows: dict[str, object], *, evaluated_at: datetime = NOW,
    policy_version: str | None = None,
) -> VerifiedCandidateDatabaseContext | None:
    plan = _plan(policy_version)
    return _candidate_context_from_rows(
        decision_hash=plan.decision_hash,
        symbol=plan.symbol,
        evaluated_at=evaluated_at,
        plan=rows["plan"],  # type: ignore[arg-type]
        instruments=rows["instruments"],  # type: ignore[arg-type]
        bars=rows["bars"],  # type: ignore[arg-type]
        lifecycle=rows["lifecycle"],  # type: ignore[arg-type]
        breakers=rows["breakers"],  # type: ignore[arg-type]
    )


def test_recovery_adapter_classifies_every_outstanding_dispatch() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    lookup = OutstandingDispatch(
        DISPATCH_ID,
        INTENT_ID,
        "ENTRY",
        ExecutionCommand(
            CommandKind.SUBMIT_ENTRY,
            f"paper-entry:{plan.decision_hash}",
            plan.quantity,
            maximum_limit_price=plan.maximum_entry,
            order_type="LIMIT",
            time_in_force="DAY",
        ),
        ATTEMPT_ID,
        1,
        "UNKNOWN",
        "PENDING",
        False,
        True,
    )
    pending = OutstandingDispatch(
        UUID("77777777-7777-4777-8777-777777777777"),
        INTENT_ID,
        "ENTRY",
        ExecutionCommand(
            CommandKind.SUBMIT_ENTRY,
            f"paper-entry:{plan.decision_hash}",
            plan.quantity,
            maximum_limit_price=plan.maximum_entry,
            order_type="LIMIT",
            time_in_force="DAY",
        ),
        UUID("88888888-8888-4888-8888-888888888888"),
        2,
        None,
        "PENDING",
        True,
        False,
    )
    repository = FakeRepository()
    repository.recoverable = (
        RecoverablePaperWork(
            INTENT_ID,
            PLAN_ID,
            plan,
            execution,
            "OUTBOXED",
            (lookup, pending),
        ),
    )

    batch = PostgresPaperRecoveryAdapter(repository).recoverable_work(now=NOW)

    assert len(batch.work_items) == 1
    assert batch.outstanding_dispatch_count == 2
    assert batch.requires_lookup_count == 1
    assert batch.pending_dispatch_count == 1
    assert batch.blocked_dispatch_count == 0
    assert len(batch.work_items[0].recovery_dispatches) == 2
    assert batch.work_items[0].recovery_dispatches[0].requires_lookup is True


def test_recovery_adapter_maps_every_sent_attempt_outcome_to_lookup_only() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    command = ExecutionCommand(
        CommandKind.SUBMIT_ENTRY,
        f"paper-entry:{plan.decision_hash}",
        plan.quantity,
        maximum_limit_price=plan.maximum_entry,
        order_type="LIMIT",
        time_in_force="DAY",
    )

    for latest_event in ("SENT", "UNKNOWN", "ERROR"):
        repository = FakeRepository()
        repository.recoverable = (
            RecoverablePaperWork(
                INTENT_ID,
                PLAN_ID,
                plan,
                execution,
                "OUTBOXED",
                (
                    OutstandingDispatch(
                        DISPATCH_ID,
                        INTENT_ID,
                        "ENTRY",
                        command,
                        ATTEMPT_ID,
                        1,
                        latest_event,
                        "PENDING",
                        False,
                        True,
                    ),
                ),
            ),
        )

        batch = PostgresPaperRecoveryAdapter(repository).recoverable_work(now=NOW)

        recovered = batch.work_items[0].recovery_dispatches[0]
        assert recovered.requires_lookup is True
        assert recovered.should_dispatch is False


def test_recovery_adapter_maps_sent_protection_to_lookup_only() -> None:
    plan = _plan()
    execution = replace(
        new_paper_execution(plan),
        state=PaperExecutionState.CANCEL_PENDING,
        submission_requested=True,
        broker_order_id="entry-order",
        filled_quantity=1,
        cancel_requested=True,
        risk_increase_frozen=True,
    )
    protection = OutstandingDispatch(
        DISPATCH_ID,
        INTENT_ID,
        "ENSURE_PROTECTIVE_STOP",
        ExecutionCommand(
            CommandKind.ENSURE_PROTECTIVE_STOP,
            f"protect:{execution.client_order_id}:1",
            1,
            broker_order_id="entry-order",
            order_type="STOP_MARKET",
            time_in_force="GTC",
            protective_stop_price=plan.initial_stop,
        ),
        ATTEMPT_ID,
        1,
        "SENT",
        "PENDING",
        False,
        True,
    )
    repository = FakeRepository()
    repository.recoverable = (
        RecoverablePaperWork(
            INTENT_ID,
            PLAN_ID,
            plan,
            execution,
            "OUTBOXED",
            (protection,),
        ),
    )

    batch = PostgresPaperRecoveryAdapter(repository).recoverable_work(now=NOW)

    assert batch.outstanding_dispatch_count == 1
    assert batch.requires_lookup_count == 1
    assert batch.blocked_dispatch_count == 0
    recovered = batch.work_items[0].recovery_dispatches[0]
    assert recovered.command.kind is CommandKind.ENSURE_PROTECTIVE_STOP
    assert recovered.requires_lookup is True
    assert recovered.should_dispatch is False


def test_postgres_exit_recovery_adapter_preserves_verified_full_chain() -> None:
    plan = _plan()
    exit = new_paper_exit(plan)
    repository = FakeRepository()
    repository.recoverable_exits = (
        RecoverablePaperExit(
            trade_plan_id=PLAN_ID,
            plan=plan,
            previous_exit=exit,
            exit=exit,
            transition=PaperExitTransition(exit),
            exit_event_version=1,
            dispatches=(),
        ),
    )

    batch = PostgresPaperExitRecoveryAdapter(
        repository,
        limit=25,
    ).recoverable_exit_work(now=NOW)

    assert repository.events == ["list-exit-recovery"]
    assert len(batch.work_items) == 1
    work = batch.work_items[0]
    assert work.plan == plan
    assert work.previous_exit == exit
    assert work.transition == PaperExitTransition(exit)
    assert work.dispatches == ()
    assert work.exit_event_version == 1
    assert work.exit.phase is PaperExitPhase.AWAITING_ENTRY_TERMINAL
    adapter = PostgresPaperExitRecoveryAdapter(repository)
    assert adapter.current_exit_work(decision_hash=plan.decision_hash, now=NOW) == work
    assert repository.events[-1] == "get-exit-recovery"
    terminal = replace(exit, phase=PaperExitPhase.CLOSED)
    repository.recoverable_exits = (replace(
        repository.recoverable_exits[0], exit=terminal,
        transition=PaperExitTransition(terminal),
    ),)
    terminal_work = adapter.current_exit_work(decision_hash=plan.decision_hash, now=NOW)
    assert terminal_work is not None and terminal_work.exit.phase is PaperExitPhase.CLOSED
    assert terminal_work != work
    repository.recoverable_exits = ()
    assert adapter.current_exit_work(decision_hash=plan.decision_hash, now=NOW) is None


def test_postgres_exit_recovery_adapter_rejects_snapshot_transition_drift() -> None:
    plan = _plan()
    exit = new_paper_exit(plan)
    repository = FakeRepository()
    repository.recoverable_exits = (
        RecoverablePaperExit(
            trade_plan_id=PLAN_ID,
            plan=plan,
            previous_exit=exit,
            exit=exit,
            transition=PaperExitTransition(replace(exit, phase=PaperExitPhase.QUARANTINED)),
            exit_event_version=1,
            dispatches=(),
        ),
    )

    with pytest.raises(ValueError, match="conflicts"):
        PostgresPaperExitRecoveryAdapter(repository).recoverable_exit_work(now=NOW)


def test_recovery_adapter_maps_cancel_and_reconcile_lifecycle_purposes() -> None:
    plan = _plan()
    execution = replace(
        new_paper_execution(plan),
        state=PaperExecutionState.CANCEL_PENDING,
        submission_requested=True,
        broker_order_id="entry-order",
        filled_quantity=1,
        cancel_requested=True,
        risk_increase_frozen=True,
    )
    cancel = OutstandingDispatch(
        DISPATCH_ID,
        INTENT_ID,
        CommandKind.CANCEL_ENTRY_REMAINDER.value,
        ExecutionCommand(
            CommandKind.CANCEL_ENTRY_REMAINDER,
            f"cancel:{execution.client_order_id}:kill-switch",
            execution.remaining_quantity,
            broker_order_id="entry-order",
        ),
        ATTEMPT_ID,
        1,
        "ERROR",
        "PENDING",
        False,
        True,
    )
    reconcile = OutstandingDispatch(
        UUID("77777777-7777-4777-8777-777777777777"),
        INTENT_ID,
        CommandKind.RECONCILE.value,
        ExecutionCommand(
            CommandKind.RECONCILE,
            f"reconcile:{execution.client_order_id}",
            execution.remaining_quantity,
            lookup_client_order_id=execution.client_order_id,
        ),
        UUID("88888888-8888-4888-8888-888888888888"),
        1,
        None,
        "PENDING",
        True,
        False,
    )
    repository = FakeRepository()
    repository.recoverable = (
        RecoverablePaperWork(
            INTENT_ID,
            PLAN_ID,
            plan,
            execution,
            "OUTBOXED",
            (cancel, reconcile),
        ),
    )

    batch = PostgresPaperRecoveryAdapter(repository).recoverable_work(now=NOW)

    assert batch.blocked_dispatch_count == 0
    assert batch.requires_lookup_count == 1
    assert batch.pending_dispatch_count == 1
    recovered = batch.work_items[0].recovery_dispatches
    assert tuple(item.command.kind for item in recovered) == (
        CommandKind.CANCEL_ENTRY_REMAINDER,
        CommandKind.RECONCILE,
    )
    assert recovered[0].requires_lookup is True
    assert recovered[1].should_dispatch is True


def test_pending_plan_source_selects_before_bootstrap_checkpoint() -> None:
    plan = _plan()
    repository = FakeRepository()
    repository.pending = (_pending(plan),)
    context = CandidateContext(_inputs(plan))

    result = PostgresPendingPlanInputSource(
        repository=repository, context=context
    ).inputs_for_cycle(now=NOW)

    assert result is not None
    assert result.candidate_plan == plan
    assert context.seen == plan
    assert repository.events == ["list-pending"]


def test_pending_plan_source_prioritizes_later_triggered_plan() -> None:
    waiting = _plan()
    triggered = replace(waiting, symbol="NEXT")
    repository = FakeRepository()
    repository.pending = (_pending(waiting), _pending(triggered))
    quotes = PerSymbolQuoteSource({"TEST": Decimal("98.00"), "NEXT": Decimal("99.50")})

    result = PostgresPendingPlanInputSource(
        repository=repository,
        context=PerPlanCandidateContext(),
        quote_source=quotes,
        clock=lambda: NOW,
    ).inputs_for_cycle(now=NOW)

    assert result is not None
    assert result.candidate_plan == triggered
    assert quotes.symbols == ["TEST", "NEXT"]


def test_pending_plan_source_batches_all_symbols_without_head_of_line_blocking() -> None:
    waiting = _plan()
    triggered = replace(waiting, symbol="NEXT")
    repository = FakeRepository()
    repository.pending = (_pending(waiting), _pending(triggered))
    quotes = BatchQuoteSource({"TEST": Decimal("98.00"), "NEXT": Decimal("99.50")})

    result = PostgresPendingPlanInputSource(
        repository=repository,
        context=PerPlanCandidateContext(),
        quote_source=quotes,
        clock=lambda: NOW,
    ).inputs_for_cycle(now=NOW)

    assert result is not None
    assert result.candidate_plan == triggered
    assert quotes.batch_calls == [("TEST", "NEXT")]


def test_partial_batch_evidence_fails_closed_without_head_of_line_blocking() -> None:
    waiting = _plan()
    triggered = replace(waiting, symbol="NEXT")
    repository = FakeRepository()
    repository.pending = (_pending(waiting), _pending(triggered))
    quotes = BatchQuoteSource(
        {"TEST": Decimal("98.00"), "NEXT": Decimal("99.50")},
        omit=frozenset({"TEST"}),
    )

    result = PostgresPendingPlanInputSource(
        repository=repository,
        context=PerPlanCandidateContext(),
        quote_source=quotes,
        clock=lambda: NOW,
    ).inputs_for_cycle(now=NOW)

    assert result is not None
    assert result.candidate_plan == triggered
    assert quotes.batch_calls == [("TEST", "NEXT")]
    assert quotes.symbols == ["NEXT", "TEST", "NEXT"]


def test_pending_plans_sharing_a_symbol_use_one_batch_snapshot_for_each_plan() -> None:
    class Recorder:
        def __init__(self) -> None:
            self.items: list[PlanActivationObservation] = []

        def begin_cycle(self, *, started_at: datetime) -> None:
            del started_at

        def observe(self, observation: PlanActivationObservation) -> None:
            self.items.append(observation)

    class Context:
        def inputs_for_candidate(
            self, *, plan: PaperTradePlan, now: datetime
        ) -> PaperBootstrapInputs:
            return _inputs(
                plan, market_session_open_at=NOW - timedelta(minutes=30),
                market_session_close_at=NOW + timedelta(hours=6),
            )

    plan = _plan()
    first = _pending(plan)
    second = replace(first, trade_plan_id=UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd"))
    repository = FakeRepository()
    repository.pending = (first, second)
    quotes = BatchQuoteSource({plan.symbol: Decimal("99.50")})
    recorder = Recorder()

    result = PostgresPendingPlanInputSource(
        repository=repository,
        context=Context(),
        quote_source=quotes,
        evidence=recorder,  # type: ignore[arg-type]
        clock=lambda: NOW,
    ).inputs_for_cycle(now=NOW)

    assert result is not None
    assert result.candidate_plan == plan
    assert quotes.batch_calls == [(plan.symbol,)]
    # No single-symbol fallback: the batch read was the only quote read.
    assert quotes.symbols == [plan.symbol]
    assert [item.trade_plan_id for item in recorder.items] == [
        first.trade_plan_id,
        second.trade_plan_id,
    ]
    for item in recorder.items:
        assert "BATCH_ACTIVATION_QUOTE_UNAVAILABLE" not in item.reason_codes
        assert item.last_trade == Decimal("99.50")


def test_execution_diagnostic_failure_is_observable_without_blocking_worker() -> None:
    class BrokenAssessor:
        def assess_and_persist(self, *, as_of: datetime) -> int:
            del as_of
            raise RuntimeError("diagnostic unavailable")

    failures: list[tuple[str, datetime]] = []

    def record_failure(*, failure_code: str, observed_at: datetime) -> None:
        failures.append((failure_code, observed_at))

    source = PostgresPendingPlanInputSource(
        repository=FakeRepository(),
        context=PerPlanCandidateContext(),
        starvation_assessor=BrokenAssessor(),  # type: ignore[arg-type]
        diagnostic_failure_recorder=record_failure,
    )
    result = source.inputs_for_cycle(now=NOW)

    assert result is None
    assert failures == [("EXECUTION_EVIDENCE_RUNTIMEERROR", NOW)]
    assert source.diagnostic_reason_codes() == ("EXECUTION_EVIDENCE_RUNTIMEERROR",)


def test_evidence_failure_remains_visible_if_its_audit_sink_also_fails() -> None:
    class BrokenCollector:
        def begin_cycle(self, *, started_at: datetime) -> None:
            raise ValueError("private diagnostic details")

    def unavailable_sink(**values: object) -> None:
        raise RuntimeError("private database details")

    source = PostgresPendingPlanInputSource(
        repository=FakeRepository(), context=PerPlanCandidateContext(),
        evidence=BrokenCollector(),  # type: ignore[arg-type]
        diagnostic_failure_recorder=unavailable_sink,
    )
    assert source.inputs_for_cycle(now=NOW) is None
    assert source.diagnostic_reason_codes() == ("EXECUTION_EVIDENCE_VALUEERROR",)


def test_successful_bucket_retry_clears_current_cycle_diagnostic_health() -> None:
    class RetryCollector:
        calls = 0

        def begin_cycle(self, *, started_at: datetime) -> None:
            self.calls += 1
            if self.calls == 1:
                raise ValueError("retry needed")

    source = PostgresPendingPlanInputSource(
        repository=FakeRepository(), context=PerPlanCandidateContext(),
        evidence=RetryCollector(),  # type: ignore[arg-type]
    )
    assert source.inputs_for_cycle(now=NOW) is None
    assert source.diagnostic_reason_codes() == ("EXECUTION_EVIDENCE_VALUEERROR",)
    assert source.inputs_for_cycle(now=NOW + timedelta(seconds=30)) is None
    assert source.diagnostic_reason_codes() == ()


def test_pending_to_authoritative_claim_crosses_bucket_without_poisoning_evidence() -> None:
    class Context:
        def inputs_for_candidate(
            self, *, plan: PaperTradePlan, now: datetime
        ) -> PaperBootstrapInputs:
            return _inputs(
                plan, market_session_open_at=NOW - timedelta(minutes=30),
                market_session_close_at=NOW + timedelta(hours=6),
            )

    class Sink:
        def __init__(self) -> None:
            self.items: list[PlanExecutionObservationBucket] = []

        def append_bucket(self, bucket: PlanExecutionObservationBucket) -> None:
            self.items.append(bucket)

    plan = _plan()
    repository = FakeRepository()
    repository.pending = (_pending(plan),)
    sink = Sink()
    evidence = PlanExecutionEvidenceCollector(sink)
    at = NOW + timedelta(minutes=4, seconds=59)
    quotes = BatchQuoteSource({plan.symbol: Decimal("98")}, observed_at=at)
    pending = PostgresPendingPlanInputSource(
        repository=repository, context=Context(), quote_source=quotes,
        evidence=evidence, clock=lambda: at,
    )
    assert pending.inputs_for_cycle(now=at) is not None
    received = NOW + timedelta(minutes=5, seconds=1)
    claims = PostgresTriggeredClaimAdapter(
        repository=repository,
        quote_source=PerSymbolQuoteSource({plan.symbol: Decimal("98")}, observed_at=received),
        evidence=evidence, clock=lambda: received,
    )
    assert claims.claim_next(
        now=at, submission_enabled=True, account=_account(), checkpoint_id=CHECKPOINT_ID,
        known_terminal_recent_orders_snapshot_hash=KNOWN_ORDERS_HASH,
        recent_order_semantic_snapshot_hash=RECENT_SEMANTIC_HASH,
        known_open_orders_snapshot_hash=KNOWN_OPEN_ORDERS_HASH,
        portfolio_commitment_snapshot_hash=PORTFOLIO_COMMITMENT_HASH,
        candidate_plan=plan, gates=_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), regular_session_open=True,
    ) is None
    at = NOW + timedelta(minutes=5, seconds=30)
    quotes.observed_at = at
    assert pending.inputs_for_cycle(now=at) is not None
    evidence.begin_cycle(started_at=NOW + timedelta(minutes=10))
    assert len(sink.items) == 1
    assert sink.items[0].observation_count == 2
    assert sink.items[0].first_cycle_received_at == received
    assert sink.items[0].expected_window_started_at == NOW + timedelta(minutes=5)
    assert sink.items[0].expected_window_ended_at == NOW + timedelta(minutes=10)
    assert pending.diagnostic_reason_codes() == ()
    assert "claim-triggered" not in repository.events
    assert "cancel-pending" not in repository.events


def test_authoritative_closed_session_writes_no_activation_bucket() -> None:
    class ClosedContext:
        def inputs_for_candidate(
            self, *, plan: PaperTradePlan, now: datetime
        ) -> PaperBootstrapInputs:
            assert now == NOW
            return _inputs(plan, market_session_open=False)

    class Sink:
        def __init__(self) -> None:
            self.items: list[PlanExecutionObservationBucket] = []

        def append_bucket(self, bucket: PlanExecutionObservationBucket) -> None:
            self.items.append(bucket)

    plan = _plan()
    repository = FakeRepository()
    repository.pending = (_pending(plan),)
    sink = Sink()
    evidence = PlanExecutionEvidenceCollector(sink)

    result = PostgresPendingPlanInputSource(
        repository=repository,
        context=ClosedContext(),
        evidence=evidence,
    ).inputs_for_cycle(now=NOW)
    evidence.begin_cycle(started_at=NOW + timedelta(minutes=5))

    assert result is not None
    assert sink.items == []


def test_pending_plan_hol_scan_uses_receive_time_after_quote_read() -> None:
    waiting = _plan()
    triggered = replace(waiting, symbol="NEXT")
    repository = FakeRepository()
    repository.pending = (_pending(waiting), _pending(triggered))
    quote_at = NOW + timedelta(seconds=1.9)
    received_at = NOW + timedelta(seconds=2)
    quotes = PerSymbolQuoteSource(
        {"TEST": Decimal("98.00"), "NEXT": Decimal("99.50")},
        observed_at=quote_at,
    )

    result = PostgresPendingPlanInputSource(
        repository=repository,
        context=PerPlanCandidateContext(),
        quote_source=quotes,
        clock=lambda: received_at,
    ).inputs_for_cycle(now=NOW)

    assert result is not None
    assert result.candidate_plan == triggered
    assert quotes.symbols == ["TEST", "NEXT"]


@pytest.mark.parametrize(
    "received_at",
    (
        NOW - timedelta(milliseconds=1),
        NOW + timedelta(seconds=60, milliseconds=1),
        NOW.replace(tzinfo=None),
    ),
)
def test_pending_plan_hol_scan_rejects_invalid_receive_clock(
    received_at: datetime,
) -> None:
    waiting = _plan()
    triggered = replace(waiting, symbol="NEXT")
    repository = FakeRepository()
    repository.pending = (_pending(waiting), _pending(triggered))
    quotes = PerSymbolQuoteSource({"TEST": Decimal("98.00"), "NEXT": Decimal("99.50")})

    result = PostgresPendingPlanInputSource(
        repository=repository,
        context=PerPlanCandidateContext(),
        quote_source=quotes,
        clock=lambda: received_at,
    ).inputs_for_cycle(now=NOW)

    assert result is not None
    assert result.candidate_plan == waiting


def test_pending_plan_source_distinguishes_absence_from_unverified_context() -> None:
    repository = FakeRepository()
    context = CandidateContext(None)
    source = PostgresPendingPlanInputSource(repository=repository, context=context)

    assert source.inputs_for_cycle(now=NOW) is None

    repository.pending = (_pending(_plan()),)
    with pytest.raises(PaperRuntimeUnavailable, match="verified execution context"):
        source.inputs_for_cycle(now=NOW)


@pytest.mark.parametrize("incomplete", ("commitment", "open_orders", "terminal_orders"))
def test_blocked_pending_context_still_refreshes_broker_without_authorizing_entry(
    incomplete: str,
) -> None:
    repository = FakeRepository()
    repository.pending = (_pending(_plan()),)
    if incomplete == "open_orders":
        repository.known_open_orders = replace(
            repository.known_open_orders, complete=False, discrepancy_codes=("JOURNAL_INCOMPLETE",)
        )
    if incomplete == "terminal_orders":
        repository.known_orders = replace(
            repository.known_orders, complete=False, discrepancy_codes=("JOURNAL_INCOMPLETE",)
        )
    broker = FakeBootstrapBroker()
    source = PostgresPendingPlanInputSource(
        repository=repository,
        context=CandidateContext(None),
        # Even an accidentally candidate-bearing fallback must stay observation-only.
        idle=FixedInputs(replace(
            _inputs(_plan()),
            portfolio_commitment_complete=incomplete != "commitment",
        )),
    )
    result = PostgresPaperPreflightAdapter(
        repository=repository,
        bootstrap=PaperBootstrapWorkflow(broker),
        inputs=source,
    ).run_preflight(now=NOW)

    assert result.candidate_plan is None
    assert not result.safe_for_new_entry
    assert "PLAN_CONTEXT_UNAVAILABLE" in result.reason_codes
    assert "NO_PENDING_PLAN" not in result.reason_codes
    assert not result.reconciliation_clear
    assert not result.bootstrap_clear
    assert result.reconciliation_complete
    assert result.broker_observed_at == NOW
    assert broker.events == ["account", "positions", "orders", "orders"]
    assert repository.checkpoint_draft is not None
    assert repository.checkpoint_draft.required_notional == Decimal("0")
    assert repository.checkpoint_draft.known_open_orders_are_complete is (
        incomplete != "open_orders"
    )
    assert repository.checkpoint_draft.known_terminal_recent_orders_are_complete is (
        incomplete != "terminal_orders"
    )
    assert repository.claim_values is None


def test_ineligible_pending_plan_is_throttled_but_entry_eligible_plan_is_not() -> None:
    plan = _plan()
    repository = FakeRepository()
    repository.pending = (_pending(plan),)
    refresh_policy = FixedRefreshPolicy(False)
    throttled = PostgresPendingPlanInputSource(
        repository=repository,
        context=CandidateContext(_inputs(plan, market_session_open=False)),
        refresh_policy=refresh_policy,
    ).inputs_for_cycle(now=NOW)

    assert throttled is not None
    assert throttled.checkpoint_refresh_due is False
    assert refresh_policy.calls == 1

    eligible_policy = FixedRefreshPolicy(False)
    eligible = PostgresPendingPlanInputSource(
        repository=repository,
        context=CandidateContext(_inputs(plan)),
        refresh_policy=eligible_policy,
    ).inputs_for_cycle(now=NOW)

    assert eligible is not None
    assert eligible.checkpoint_refresh_due is True
    assert eligible_policy.calls == 0


@pytest.mark.parametrize(
    "changes,expected",
    (
        ({"exposure_eligible": False}, ("EXPOSURE_INELIGIBLE",)),
        ({"data_eligible": False}, ("DATA_INELIGIBLE",)),
        ({"event_eligible": False, "research_eligible": False},
         ("EVENT_INELIGIBLE", "RESEARCH_INELIGIBLE")),
        ({"market_session_open": False, "exposure_eligible": False},
         ("MARKET_SESSION_CLOSED",)),
    ),
)
def test_throttled_gate_blocked_candidate_names_its_gate_not_reconciliation(
    changes: dict[str, object], expected: tuple[str, ...],
) -> None:
    # Live 2026-10-02: every pending plan was policy-blocked (exposure), so the
    # broker refresh was throttled on alternate cycles and the worker reported
    # RECONCILIATION_NOT_CLEAR/BOOTSTRAP_NOT_CLEAR inferred from unset fields
    # while the latest checkpoint was CLEAR.
    plan = _plan()
    repository = FakeRepository()
    repository.pending = (_pending(plan),)
    broker = FakeBootstrapBroker()
    source = PostgresPendingPlanInputSource(
        repository=repository,
        context=CandidateContext(_inputs(plan, **changes)),
        refresh_policy=FixedRefreshPolicy(False),
    )

    result = PostgresPaperPreflightAdapter(
        repository=repository,
        bootstrap=PaperBootstrapWorkflow(broker),
        inputs=source,
    ).run_preflight(now=NOW)

    assert result.candidate_plan == plan
    assert result.reason_codes == expected
    assert _preflight_reason_codes(result, NOW) == expected
    # Still fail closed: no broker facts, no checkpoint, no entry authority.
    assert result.safe_for_new_entry is False
    assert not result.reconciliation_clear and not result.bootstrap_clear
    assert result.checkpoint_id is None
    assert broker.events == []
    assert repository.checkpoint_draft is None


def test_preflight_reports_no_pending_plan_without_reading_broker() -> None:
    repository = FakeRepository()
    broker = FakeBootstrapBroker()
    adapter = PostgresPaperPreflightAdapter(
        repository=repository,
        bootstrap=PaperBootstrapWorkflow(broker),
        inputs=FixedInputs(None),
    )

    result = adapter.run_preflight(now=NOW)

    assert result.safe_for_new_entry is False
    assert result.reason_codes == ("NO_PENDING_PLAN",)
    assert result.kill_switch_engaged is False
    assert broker.events == []
    assert repository.events == []


def test_closed_market_persists_read_only_checkpoint_without_opening_entry_gate() -> None:
    plan = _plan()
    repository = FakeRepository()
    broker = FakeBootstrapBroker()
    adapter = PostgresPaperPreflightAdapter(
        repository=repository,
        bootstrap=PaperBootstrapWorkflow(broker),
        inputs=FixedInputs(
            _inputs(
                plan,
                market_session_open=False,
                data_eligible=False,
                event_eligible=False,
                research_eligible=False,
                exposure_eligible=False,
            )
        ),
    )

    result = adapter.run_preflight(now=NOW)

    assert result.safe_for_new_entry is False
    assert result.reason_codes == ("MARKET_SESSION_CLOSED",)
    assert result.reconciliation_complete is True
    assert result.reconciliation_clear is True
    assert result.bootstrap_clear is True
    assert result.checkpoint_id == CHECKPOINT_ID
    assert broker.events == ["account", "positions", "orders", "orders"]
    assert repository.events == [
        "list-known-orders",
        "list-known-open-orders",
        "checkpoint",
    ]

    blocked = PostgresPaperPreflightAdapter(
        repository=repository,
        bootstrap=PaperBootstrapWorkflow(broker),
        inputs=FixedInputs(_inputs(plan, market_session_open=False, kill_switch_engaged=True)),
    ).run_preflight(now=NOW)
    assert blocked.reason_codes == ("MARKET_SESSION_CLOSED", "KILL_SWITCH_ENGAGED")


@pytest.mark.parametrize("commitment_complete", (True, False))
def test_idle_reconciliation_source_loads_observations_even_if_commitment_incomplete(
    commitment_complete: bool,
) -> None:
    repository = FakeRepository()
    instrument_id = UUID("99999999-9999-4999-8999-999999999999")
    repository.commitment = replace(
        repository.commitment,
        positions={instrument_id: Decimal("2")},
        complete=commitment_complete,
        discrepancy_codes=() if commitment_complete else ("EXIT_QUARANTINED",),
    )
    session = CandidateSession(
        [
            CandidateResult(),
            CandidateResult(
                (
                    {
                        "status": "CLEAR",
                        "broker": "ALPACA_PAPER",
                        "broker_observed_at": NOW - timedelta(seconds=30),
                        "position_snapshot_complete": True,
                        "position_snapshot_broker": "ALPACA_PAPER",
                        "position_snapshot_observed_at": NOW - timedelta(seconds=30),
                    },
                )
            ),
            CandidateResult(),
            CandidateResult(
                (
                    {
                        "id": PORTFOLIO_ID,
                        "portfolio_key": "CHAMPION_PAPER",
                        "environment": "PAPER",
                        "broker": "ALPACA_PAPER",
                        "execution_mode": "JOURNAL_FIRST",
                        "policy_version": CHAMPION_PORTFOLIO_POLICY_VERSION,
                    },
                )
            ),
            CandidateResult(
                (
                    {
                        "id": instrument_id,
                        "symbol": "TEST",
                        "asset_type": "EQUITY_OR_ETF",
                        "currency": "USD",
                        "is_active": True,
                    },
                )
            ),
        ]
    )

    result = PostgresPaperReconciliationInputSource(
        factory=CandidateFactory(session),  # type: ignore[arg-type]
        commitments=repository,
    ).inputs_for_cycle(now=NOW)

    assert result is not None
    assert result.checkpoint_complete is True
    assert result.complete is False
    assert result.portfolio_commitment_complete is commitment_complete
    assert result.checkpoint_refresh_due is False
    assert result.candidate_plan is None
    assert result.instrument_ids == {"TEST": instrument_id}
    assert result.expected_positions == {instrument_id: Decimal("2")}
    assert repository.events == ["portfolio-commitment"]


@pytest.mark.parametrize("age,due_expected", ((59, False), (60, True), (120, True)))
def test_idle_reconciliation_refreshes_before_ui_becomes_stale(
    age: int, due_expected: bool,
) -> None:
    observed_at = NOW - timedelta(seconds=age)
    session = CandidateSession(
        [
            CandidateResult(),
            CandidateResult(
                (
                    {
                        "status": "CLEAR",
                        "broker": "ALPACA_PAPER",
                        "broker_observed_at": observed_at,
                        "position_snapshot_complete": True,
                        "position_snapshot_broker": "ALPACA_PAPER",
                        "position_snapshot_observed_at": observed_at,
                    },
                )
            ),
        ]
    )

    due = PostgresPaperReconciliationInputSource(
        factory=CandidateFactory(session),  # type: ignore[arg-type]
        commitments=FakeRepository(),
    ).refresh_due(now=NOW)

    assert due is due_expected


def test_throttled_idle_checkpoint_skips_all_broker_reads_and_append() -> None:
    repository = FakeRepository()
    broker = FakeBootstrapBroker()
    inputs = PaperBootstrapInputs(
        portfolio_id=PORTFOLIO_ID,
        instrument_ids={},
        expected_positions={},
        portfolio_commitment_snapshot_hash=PORTFOLIO_COMMITMENT_HASH,
        kill_switch_engaged=False,
        checkpoint_refresh_due=False,
    )

    result = PostgresPaperPreflightAdapter(
        repository=repository,
        bootstrap=PaperBootstrapWorkflow(broker),
        inputs=FixedInputs(inputs),
    ).run_preflight(now=NOW)

    assert result.safe_for_new_entry is False
    assert result.reason_codes == ("NO_PENDING_PLAN",)
    assert broker.events == []
    assert repository.events == []


def test_no_pending_plan_can_produce_fresh_complete_clear_checkpoint() -> None:
    repository = FakeRepository()
    broker = FakeBootstrapBroker()
    idle_inputs = PaperBootstrapInputs(
        portfolio_id=PORTFOLIO_ID,
        instrument_ids={},
        expected_positions={},
        portfolio_commitment_snapshot_hash=PORTFOLIO_COMMITMENT_HASH,
        kill_switch_engaged=False,
    )
    source = PostgresPendingPlanInputSource(
        repository=repository,
        context=CandidateContext(None),
        idle=FixedInputs(idle_inputs),
    )

    result = PostgresPaperPreflightAdapter(
        repository=repository,
        bootstrap=PaperBootstrapWorkflow(broker),
        inputs=source,
    ).run_preflight(now=NOW)

    assert result.safe_for_new_entry is False
    assert result.reason_codes == ("NO_PENDING_PLAN",)
    assert result.candidate_plan is None
    assert result.reconciliation_complete is True
    assert result.reconciliation_clear is True
    assert result.bootstrap_clear is True
    assert result.broker_observed_at == NOW
    assert result.checkpoint_id == CHECKPOINT_ID
    assert broker.events == ["account", "positions", "orders", "orders"]
    assert repository.events == [
        "list-pending",
        "list-known-orders",
        "list-known-open-orders",
        "checkpoint",
    ]
    assert repository.checkpoint_draft is not None
    assert repository.checkpoint_draft.required_notional == Decimal("0")
    assert repository.checkpoint_draft.idempotency_key.startswith("paper-read-only-reconciliation:")


def test_postgres_candidate_source_verifies_full_database_context() -> None:
    rows = _candidate_database_rows()
    session = CandidateSession(
        [
            CandidateResult(),
            CandidateResult((rows["plan"],)),  # type: ignore[arg-type]
            CandidateResult(rows["instruments"]),  # type: ignore[arg-type]
            CandidateResult(rows["bars"]),  # type: ignore[arg-type]
            CandidateResult((rows["lifecycle"],)),  # type: ignore[arg-type]
            CandidateResult(rows["breakers"]),  # type: ignore[arg-type]
        ]
    )

    result = PostgresCandidateDatabaseContextSource(
        CandidateFactory(session)  # type: ignore[arg-type]
    ).candidate_context(
        decision_hash=_plan().decision_hash,
        symbol="TEST",
        evaluated_at=NOW,
    )

    assert result is not None
    assert result.portfolio_id == PORTFOLIO_ID
    assert result.instrument_mapping_complete is True
    assert result.instrument_ids == {"TEST": UUID("99999999-9999-4999-8999-999999999999")}
    assert result.expected_positions == {}
    assert result.expected_positions_complete is True
    assert result.data_lineage_complete is True
    assert result.data_lineage_fresh is True
    assert result.research_policy_complete is True
    assert result.research_eligible is True
    assert result.exposure_snapshot_complete is True
    assert result.exposure_eligible is True
    assert result.aggregate_breaker_state_complete is True
    assert result.kill_switch_engaged is False
    assert session.results == []


@pytest.mark.parametrize("rank", [None, 0, -1, True, "1", 16])
def test_candidate_context_rejects_invalid_or_missing_selection_rank(rank: object) -> None:
    rows = _candidate_database_rows()
    plan = dict(rows["plan"])  # type: ignore[arg-type]
    evaluation = dict(plan["evaluation_snapshot"])  # type: ignore[arg-type]
    selection = dict(evaluation["portfolio_selection"])  # type: ignore[arg-type]
    if rank is None:
        selection.pop("selection_rank")
    else:
        selection["selection_rank"] = rank
    evaluation["portfolio_selection"] = selection
    evaluation_hash = canonical_hash(evaluation)
    plan.update(evaluation_snapshot=evaluation, signal_snapshot=evaluation,
                evaluation_decision_hash=evaluation_hash, signal_decision_hash=evaluation_hash)
    rows["plan"] = plan
    assert _context_from_candidate_rows(rows) is None


def _rows_with_exit_policy(policy: str) -> dict[str, object]:
    """Candidate rows whose parameter set (and every hash bound to it) names policy."""
    rows = _candidate_database_rows()
    plan = dict(rows["plan"])  # type: ignore[arg-type]
    parameters = replace(DEFAULT_PARAMETERS, exit_policy=policy)
    evaluation = dict(plan["evaluation_snapshot"])  # type: ignore[arg-type]
    evaluation["parameter_hash"] = parameters.parameter_hash
    evaluation_hash = canonical_hash(evaluation)
    plan.update(
        strategy_parameters=parameters.as_json_value(),
        parameter_hash=parameters.parameter_hash,
        stored_parameter_hash=parameters.parameter_hash,
        evaluation_snapshot=evaluation,
        signal_snapshot=evaluation,
        evaluation_decision_hash=evaluation_hash,
        signal_decision_hash=evaluation_hash,
    )
    rows["plan"] = plan
    return rows


def test_candidate_context_requires_a_champion_activatable_exit_policy() -> None:
    """W-04 follow-up: executable is not enough; v2 is not Champion-activatable."""
    assert _context_from_candidate_rows(_rows_with_exit_policy("conditional-hold-v1")) is not None
    assert _context_from_candidate_rows(_rows_with_exit_policy("trailing-dead-money-v2")) is None


def test_candidate_context_accepts_exact_append_only_bar_revision() -> None:
    rows = _candidate_database_rows()
    bars = list(rows["bars"])  # type: ignore[arg-type]
    exact_revision = dict(bars[0])
    canonical = dict(bars[0])
    canonical["raw_content_hash"] = "f" * 64
    assert canonical["raw_content_hash"] != exact_revision["raw_content_hash"]
    bars[0] = canonical
    bars.insert(1, exact_revision)
    rows["bars"] = tuple(bars)

    result = _context_from_candidate_rows(rows)

    assert result is not None
    assert result.data_lineage_complete is True


@pytest.mark.parametrize("corruption", ("missing", "mismatch", "corrupt", "selection"))
def test_candidate_context_rejects_missing_mismatched_or_corrupt_facts(
    corruption: str,
) -> None:
    rows = _candidate_database_rows()
    if corruption == "missing":
        rows["instruments"] = ()
    elif corruption == "mismatch":
        plan = dict(rows["plan"])  # type: ignore[arg-type]
        plan["policy_version"] = "different-policy"
        rows["plan"] = plan
    elif corruption == "corrupt":
        bars = list(rows["bars"])  # type: ignore[arg-type]
        broken = dict(bars[0])
        broken["raw_content_hash"] = "f" * 64
        bars[0] = broken
        rows["bars"] = tuple(bars)
    else:
        plan = dict(rows["plan"])  # type: ignore[arg-type]
        evaluation = dict(plan["evaluation_snapshot"])  # type: ignore[arg-type]
        selection = dict(evaluation["portfolio_selection"])  # type: ignore[arg-type]
        selection["unexpected"] = True
        evaluation["portfolio_selection"] = selection
        evaluation_hash = canonical_hash(evaluation)
        plan["evaluation_snapshot"] = evaluation
        plan["signal_snapshot"] = evaluation
        plan["evaluation_decision_hash"] = evaluation_hash
        plan["signal_decision_hash"] = evaluation_hash
        rows["plan"] = plan

    assert _context_from_candidate_rows(rows) is None


def test_candidate_context_marks_expired_lineage_stale() -> None:
    rows = _candidate_database_rows()

    result = _context_from_candidate_rows(
        rows,
        evaluated_at=_plan().expires_at,
    )

    assert result is not None
    assert result.data_lineage_complete is True
    assert result.data_lineage_fresh is False


def test_candidate_context_gates_same_symbol_active_lifecycle() -> None:
    rows = _candidate_database_rows()
    lifecycle = dict(rows["lifecycle"])  # type: ignore[arg-type]
    lifecycle["active_plan_count"] = 1
    lifecycle["active_same_symbol_count"] = 1
    rows["lifecycle"] = lifecycle

    result = _context_from_candidate_rows(rows)

    # A held symbol is a complete exposure snapshot with a closed entry gate.
    assert result is not None
    assert result.exposure_snapshot_complete is True
    assert result.exposure_eligible is False
    assert result.same_symbol_active_plan is True


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("active_same_symbol_count", "corrupt"),
        ("active_plan_count", -1),
        ("active_planned_risk", Decimal("NaN")),
        ("active_maximum_notional", None),
    ),
)
def test_candidate_context_marks_unparseable_lifecycle_incomplete(
    field: str, value: object,
) -> None:
    rows = _candidate_database_rows()
    lifecycle = dict(rows["lifecycle"])  # type: ignore[arg-type]
    lifecycle[field] = value
    rows["lifecycle"] = lifecycle

    result = _context_from_candidate_rows(rows)

    assert result is not None
    assert result.exposure_snapshot_complete is False
    assert result.exposure_eligible is False
    assert result.same_symbol_active_plan is False


def _held_or_incomplete_context(
    plan: PaperTradePlan, *, held: bool
) -> VerifiedPaperCandidateContextSource:
    database = VerifiedCandidateDatabaseContext(
        portfolio_id=PORTFOLIO_ID,
        decision_hash=plan.decision_hash,
        symbol=plan.symbol,
        evaluated_at=NOW,
        instrument_ids={},
        instrument_mapping_complete=True,
        expected_positions={},
        expected_positions_complete=True,
        data_lineage_complete=True,
        data_lineage_fresh=True,
        research_policy_complete=True,
        research_eligible=True,
        exposure_snapshot_complete=held,
        exposure_eligible=False,
        aggregate_breaker_state_complete=True,
        kill_switch_engaged=False,
        same_symbol_active_plan=held,
    )
    return VerifiedPaperCandidateContextSource(
        database=FixedDatabaseContext(database),
        provider=FixedProviderContext(  # type: ignore[arg-type]
            VerifiedCandidateProviderContext(
                symbol=plan.symbol,
                observed_at=NOW,
                complete=True,
                market_session_open=True,
                event_eligible=True,
                market_session_open_at=NOW - timedelta(hours=1),
                market_session_close_at=NOW + timedelta(hours=1),
            )
        ),
        commitments=FixedCommitment(
            PortfolioCommitment(
                PORTFOLIO_ID, {}, 0, (), (), (), Decimal("0"), Decimal("0"), True,
                PORTFOLIO_COMMITMENT_HASH,
            )
        ),
    )


@pytest.mark.parametrize("held", (True, False))
def test_same_symbol_held_pending_plan_is_not_a_context_failure(held: bool) -> None:
    plan = _plan()
    repository = FakeRepository()
    repository.pending = (_pending(plan),)
    broker = FakeBootstrapBroker()
    source = PostgresPendingPlanInputSource(
        repository=repository,
        context=_held_or_incomplete_context(plan, held=held),
        idle=FixedInputs(replace(_inputs(plan), candidate_plan=None)),
    )

    result = PostgresPaperPreflightAdapter(
        repository=repository,
        bootstrap=PaperBootstrapWorkflow(broker),
        inputs=source,
    ).run_preflight(now=NOW)

    # Either way the plan is never an entry candidate and is never claimed.
    assert result.candidate_plan is None
    assert not result.safe_for_new_entry
    assert repository.claim_values is None
    if held:
        # Only held-symbol plans pending: same outcome as no pending plan.
        assert result.reason_codes == ("NO_PENDING_PLAN",)
    else:
        # Genuinely incomplete exposure data stays a visible context failure.
        assert "PLAN_CONTEXT_UNAVAILABLE" in result.reason_codes
        assert "NO_PENDING_PLAN" not in result.reason_codes


def test_w19_held_symbol_block_records_the_specific_reason_code() -> None:
    class Recorder:
        def __init__(self) -> None:
            self.items: list[PlanActivationObservation] = []

        def begin_cycle(self, *, started_at: datetime) -> None:
            del started_at

        def observe(self, observation: PlanActivationObservation) -> None:
            self.items.append(observation)

    class Held:
        def inputs_for_candidate(
            self, *, plan: PaperTradePlan, now: datetime
        ) -> PaperBootstrapInputs:
            return _inputs(
                plan, exposure_eligible=False, same_symbol_active_plan=True,
                market_session_open_at=NOW - timedelta(minutes=30),
                market_session_close_at=NOW + timedelta(hours=6),
            )

    plan = _plan()
    repository = FakeRepository()
    repository.pending = (_pending(plan),)
    recorder = Recorder()
    result = PostgresPendingPlanInputSource(
        repository=repository,
        context=Held(),
        evidence=recorder,  # type: ignore[arg-type]
        clock=lambda: NOW,
        idle=FixedInputs(replace(_inputs(plan), candidate_plan=None)),
    ).inputs_for_cycle(now=NOW)

    # Unchanged behaviour: pending, gate-blocked, never a candidate or a claim.
    assert result is not None and result.candidate_plan is None
    assert repository.claim_values is None
    # The generic code stays first; the specific one names the held symbol.
    assert [(item.outcome, item.reason_codes) for item in recorder.items] == [
        ("BLOCKED", ("PLAN_CONTEXT_GATES_BLOCKED", "SAME_SYMBOL_ACTIVE_PLAN")),
    ]


def test_held_plan_does_not_mask_another_plans_missing_context() -> None:
    held_plan = _plan()
    other = replace(held_plan, symbol="NEXT", decision_hash="b" * 64)

    class Mixed:
        def inputs_for_candidate(
            self, *, plan: PaperTradePlan, now: datetime
        ) -> PaperBootstrapInputs | None:
            if plan == held_plan:
                return _inputs(plan, exposure_eligible=False, same_symbol_active_plan=True)
            return None

    repository = FakeRepository()
    repository.pending = (_pending(held_plan), _pending(other))
    result = PostgresPendingPlanInputSource(
        repository=repository,
        context=Mixed(),
        idle=FixedInputs(replace(_inputs(held_plan), candidate_plan=None)),
    ).inputs_for_cycle(now=NOW)

    assert result is not None
    assert result.candidate_plan is None
    assert result.entry_context_unavailable is True


def test_ps_080_non_executable_instrument_plan_is_gate_blocked_not_a_context_failure() -> None:
    """A plan on a non-EQUITY_OR_ETF instrument row that is not an excluded symbol.

    (QQQ itself, the 2026-10-02 case, is now retired by PS-084.)
    """
    sensor_plan = replace(_plan(), symbol="SNSR", decision_hash="d" * 64)
    other = replace(_plan(), symbol="NEXT", decision_hash="b" * 64)
    asked: list[str] = []

    class Context:
        def inputs_for_candidate(
            self, *, plan: PaperTradePlan, now: datetime
        ) -> PaperBootstrapInputs | None:
            asked.append(plan.symbol)
            return None if plan == sensor_plan else _inputs(plan)

    repository = FakeRepository()
    repository.pending = (
        replace(_pending(sensor_plan), instrument_asset_type="MARKET_SENSOR"),
        replace(_pending(other), instrument_asset_type="EQUITY_OR_ETF"),
    )
    result = PostgresPendingPlanInputSource(
        repository=repository, context=Context(),
    ).inputs_for_cycle(now=NOW)

    assert asked == ["NEXT"]  # The sensor plan is never verified or triggered.
    assert result is not None
    assert result.candidate_plan == other
    assert result.entry_context_unavailable is False

    # Alone, it is the same as no pending plan (no PLAN_CONTEXT_UNAVAILABLE).
    repository.pending = (replace(_pending(sensor_plan), instrument_asset_type="MARKET_SENSOR"),)
    idle = replace(_inputs(sensor_plan), candidate_plan=None)
    alone = PostgresPendingPlanInputSource(
        repository=repository, context=Context(), idle=FixedInputs(idle),
    ).inputs_for_cycle(now=NOW)
    assert alone == idle
    assert asked == ["NEXT"]
    assert repository.cancellation_values is None  # Skipped, never retired.


def test_ps_084_excluded_benchmark_plan_is_retired_through_the_audited_cancel_path() -> None:
    """The QQQ plan published 2026-10-01 is retired, never verified or claimed."""
    from swing_trading_assistant.persistence.paper_execution import canonical_hash

    qqq_plan = replace(_plan(), symbol="QQQ", decision_hash="d" * 64)
    other = replace(_plan(), symbol="NEXT", decision_hash="b" * 64)
    asked: list[str] = []

    class Context:
        def inputs_for_candidate(
            self, *, plan: PaperTradePlan, now: datetime
        ) -> PaperBootstrapInputs | None:
            asked.append(plan.symbol)
            return _inputs(plan)

    repository = FakeRepository()
    repository.pending = (
        replace(_pending(qqq_plan), instrument_asset_type="MARKET_SENSOR"),
        replace(_pending(other), instrument_asset_type="EQUITY_OR_ETF"),
    )
    result = PostgresPendingPlanInputSource(
        repository=repository, context=Context(),
    ).inputs_for_cycle(now=NOW)

    assert asked == ["NEXT"]
    assert result is not None
    assert result.candidate_plan == other
    assert repository.claim_values is None
    values = repository.cancellation_values
    assert values is not None
    assert values["decision_hash"] == "d" * 64
    assert values["reason_codes"] == ("BENCHMARK_OR_SENSOR_SYMBOL_EXCLUDED",)
    assert values["canceled_at"] == NOW
    evidence = values["activation_evidence"]
    assert isinstance(evidence, dict)
    assert evidence["source"] == "CHAMPION_CANDIDATE_EXCLUSION"
    assert evidence["policy_version"] == "benchmark-sensor-exclusion-v1"
    assert evidence["symbol"] == "QQQ"
    assert evidence["instrument_asset_type"] == "MARKET_SENSOR"
    assert evidence["excluded_symbols"] == ["AGG", "BIL", "IEF", "QQQ", "SPY", "XLK"]
    assert values["activation_evidence_hash"] == canonical_hash(evidence)

    # Even an EQUITY_OR_ETF row for an excluded symbol is retired, not traded.
    repository = FakeRepository()
    repository.pending = (replace(_pending(replace(qqq_plan, symbol="IEF")),
                                  instrument_asset_type="EQUITY_OR_ETF"),)
    idle = replace(_inputs(other), candidate_plan=None)
    alone = PostgresPendingPlanInputSource(
        repository=repository, context=Context(), idle=FixedInputs(idle),
    ).inputs_for_cycle(now=NOW)
    assert alone == idle
    assert asked == ["NEXT"]
    assert repository.cancellation_values is not None
    assert repository.cancellation_values["reason_codes"] == (
        "BENCHMARK_OR_SENSOR_SYMBOL_EXCLUDED",
    )


def test_held_plan_is_skipped_in_favor_of_an_eligible_plan() -> None:
    held_plan = _plan()
    other = replace(held_plan, symbol="NEXT", decision_hash="b" * 64)

    class Mixed:
        def inputs_for_candidate(
            self, *, plan: PaperTradePlan, now: datetime
        ) -> PaperBootstrapInputs:
            if plan == held_plan:
                return _inputs(plan, exposure_eligible=False, same_symbol_active_plan=True)
            return _inputs(plan)

    repository = FakeRepository()
    repository.pending = (_pending(held_plan), _pending(other))
    result = PostgresPendingPlanInputSource(
        repository=repository, context=Mixed(),
    ).inputs_for_cycle(now=NOW)

    assert result is not None
    assert result.candidate_plan == other


def test_ps_054_candidate_context_allows_bounded_positions_from_prior_sessions() -> None:
    rows = _candidate_database_rows()
    lifecycle = dict(rows["lifecycle"])  # type: ignore[arg-type]
    lifecycle.update(
        {
            "active_plan_count": 1,
            "active_same_symbol_count": 0,
            "active_planned_risk": Decimal("25"),
            "active_maximum_notional": Decimal("500"),
        }
    )
    rows["lifecycle"] = lifecycle

    result = _context_from_candidate_rows(rows)

    assert result is not None
    assert result.exposure_snapshot_complete is True
    assert result.exposure_eligible is True


def test_candidate_context_aggregates_verified_open_breaker() -> None:
    rows = _candidate_database_rows()
    breaker = {
        "scope_type": "SYSTEM",
        "scope_key": "PAPER_EXECUTION",
        "breaker_type": "PROVIDER_FAILURE",
        "event_version": 1,
        "state": "OPEN",
        "reason_code": "PROVIDER_UNAVAILABLE",
        "evidence": {"source": "alpaca"},
        "occurred_at": NOW - timedelta(seconds=1),
    }
    breaker["event_hash"] = canonical_hash(
        {
            key: breaker[key]
            for key in (
                "scope_type",
                "scope_key",
                "breaker_type",
                "state",
                "reason_code",
                "evidence",
            )
        }
    )
    rows["breakers"] = (breaker,)

    result = _context_from_candidate_rows(rows)

    assert result is not None
    assert result.aggregate_breaker_state_complete is True
    assert result.kill_switch_engaged is True


def test_verified_candidate_context_preserves_sourced_negative_gates() -> None:
    plan = _plan()
    database = VerifiedCandidateDatabaseContext(
        portfolio_id=PORTFOLIO_ID,
        decision_hash=plan.decision_hash,
        symbol=plan.symbol,
        evaluated_at=NOW,
        instrument_ids={},
        instrument_mapping_complete=True,
        expected_positions={},
        expected_positions_complete=True,
        data_lineage_complete=True,
        data_lineage_fresh=False,
        research_policy_complete=True,
        research_eligible=False,
        exposure_snapshot_complete=True,
        exposure_eligible=False,
        aggregate_breaker_state_complete=True,
        kill_switch_engaged=True,
    )
    provider = VerifiedCandidateProviderContext(
        symbol=plan.symbol,
        observed_at=NOW,
        complete=True,
        market_session_open=False,
        event_eligible=False,
    )

    result = VerifiedPaperCandidateContextSource(
        database=FixedDatabaseContext(database),
        provider=FixedProviderContext(provider),  # type: ignore[arg-type]
        commitments=FixedCommitment(
            PortfolioCommitment(
                PORTFOLIO_ID,
                {},
                0,
                (),
                (),
                (),
                Decimal("0"),
                Decimal("0"),
                True,
                PORTFOLIO_COMMITMENT_HASH,
            )
        ),
    ).inputs_for_candidate(plan=plan, now=NOW)

    assert result is not None
    assert result.market_session_open is False
    assert result.data_eligible is False
    assert result.event_eligible is False
    assert result.research_eligible is False
    assert result.exposure_eligible is False
    assert result.kill_switch_engaged is True


class _CandidateCalendar:
    def calendar(self, start: date, end: date) -> list[dict[str, Any]]:
        del start, end
        return [
            {"date": value.isoformat(), "open": "09:30", "close": "16:00"}
            for value in (
                date(2025, 3, 10),
                date(2025, 3, 11),
                date(2025, 3, 12),
                date(2025, 3, 13),
                date(2025, 3, 14),
            )
        ]


class _CandidateEvents:
    def __init__(self, ticker_type: MassiveTickerType) -> None:
        self.ticker_type = ticker_type
        self.earnings_calls = 0

    def ticker_profile(self, symbol: str, *, as_of: date) -> MassiveTickerProfile:
        del as_of
        return MassiveTickerProfile(
            symbol=symbol,
            ticker_type=self.ticker_type,
            active=True,
            market="stocks",
            locale="us",
            currency="USD",
        )

    def earnings_events(self, symbol: str, *, start: date, end: date) -> tuple[Any, ...]:
        del symbol, start, end
        self.earnings_calls += 1
        if self.ticker_type is MassiveTickerType.ETF:
            raise MassiveError("ETF endpoint must not be called")
        return ()


def test_ps_039_etf_candidate_skips_corporate_earnings_endpoint() -> None:
    events = _CandidateEvents(MassiveTickerType.ETF)

    result = ProviderPaperCandidateContextSource(
        calendar=_CandidateCalendar(),
        profiles=events,
        earnings=events,
    ).context_for_candidate(plan=_plan(), now=NOW)

    assert result is not None
    assert result.event_eligible is True
    assert events.earnings_calls == 0


def test_ps_039_common_stock_candidate_still_requires_earnings_endpoint() -> None:
    events = _CandidateEvents(MassiveTickerType.COMMON_STOCK)

    result = ProviderPaperCandidateContextSource(
        calendar=_CandidateCalendar(),
        profiles=events,
        earnings=events,
    ).context_for_candidate(plan=_plan(), now=NOW)

    assert result is not None
    assert result.event_eligible is True
    assert events.earnings_calls == 1


def test_verified_candidate_context_fails_closed_on_incomplete_db_fact() -> None:
    plan = _plan()
    database = VerifiedCandidateDatabaseContext(
        portfolio_id=PORTFOLIO_ID,
        decision_hash=plan.decision_hash,
        symbol=plan.symbol,
        evaluated_at=NOW,
        instrument_ids={},
        instrument_mapping_complete=False,
        expected_positions={},
        expected_positions_complete=True,
        data_lineage_complete=True,
        data_lineage_fresh=True,
        research_policy_complete=True,
        research_eligible=True,
        exposure_snapshot_complete=True,
        exposure_eligible=True,
        aggregate_breaker_state_complete=True,
        kill_switch_engaged=False,
    )
    provider = VerifiedCandidateProviderContext(
        symbol=plan.symbol,
        observed_at=NOW,
        complete=True,
        market_session_open=True,
        event_eligible=True,
        market_session_open_at=NOW - timedelta(hours=1),
        market_session_close_at=NOW + timedelta(hours=5),
    )

    result = VerifiedPaperCandidateContextSource(
        database=FixedDatabaseContext(database),
        provider=FixedProviderContext(provider),  # type: ignore[arg-type]
        commitments=FixedCommitment(
            PortfolioCommitment(
                PORTFOLIO_ID,
                {},
                0,
                (),
                (),
                (),
                Decimal("0"),
                Decimal("0"),
                True,
                PORTFOLIO_COMMITMENT_HASH,
            )
        ),
    ).inputs_for_candidate(plan=plan, now=NOW)

    assert result is None


def test_default_paper_composition_fails_before_constructing_clients() -> None:
    settings = Settings(
        app_env="paper",
        provider_connectivity_enabled=True,
        paper_order_submission_enabled=True,
        massive_api_key="configured",
        alpha_vantage_api_key="configured",
        alpaca_paper_api_key="configured",
        alpaca_paper_api_secret="configured",
    )

    with pytest.raises(PaperRuntimeUnavailable, match="candidate database"):
        PostgresPaperRuntimeFactory(candidate_database_builder=None).create_paper(
            settings,
            order_submission_enabled=True,
        )

    with pytest.raises(PaperRuntimeUnavailable, match="exit observation"):
        PostgresPaperRuntimeFactory(exit_observation_builder=None).create_paper(
            settings,
            order_submission_enabled=True,
        )


def test_injected_paper_composition_arms_exactly_and_closes_all_clients() -> None:
    settings = Settings(
        app_env="paper",
        provider_connectivity_enabled=True,
        paper_order_submission_enabled=True,
        massive_api_key="configured",
        alpha_vantage_api_key="configured",
        alpaca_paper_api_key="configured",
        alpaca_paper_api_secret="configured",
    )
    events: list[str] = []

    def session_builder(value: Settings) -> sessionmaker[Session]:
        assert value is settings
        events.append("session")
        return sessionmaker()

    def alpaca_builder(
        key_id: str,
        secret: str,
        base_url: str,
        *,
        order_submission_enabled: bool,
    ) -> ClosableProvider:
        assert (key_id, secret) == ("configured", "configured")
        assert base_url == "https://paper-api.alpaca.markets"
        assert order_submission_enabled is True
        events.append("alpaca-armed")
        return ClosableProvider("alpaca", events)

    def market_data_builder(
        key_id: str,
        secret: str,
        base_url: str,
        *,
        feed: str,
    ) -> ClosableProvider:
        assert (key_id, secret, feed) == ("configured", "configured", "iex")
        assert base_url == "https://data.alpaca.markets"
        events.append("market-data")
        return ClosableProvider("market-data", events)

    def massive_builder(api_key: str, base_url: str) -> ClosableProvider:
        assert api_key == "configured"
        assert base_url == "https://api.massive.com"
        events.append("massive")
        return ClosableProvider("massive", events)

    def alpha_builder(api_key: str, base_url: str) -> ClosableProvider:
        assert api_key == "configured"
        assert base_url == "https://www.alphavantage.co"
        events.append("alpha-vantage")
        return ClosableProvider("alpha-vantage", events)

    def candidate_builder(
        factory: sessionmaker[Session],
    ) -> FixedDatabaseContext:
        events.append("candidate-context")
        return FixedDatabaseContext(None)

    def exit_builder(
        factory: sessionmaker[Session],
        broker: object,
        market_data: object,
        provider: object,
        earnings: object,
    ) -> MissingExitObservations:
        events.append("exit-observations")
        return MissingExitObservations()

    runtime_factory = PostgresPaperRuntimeFactory(
        candidate_database_builder=candidate_builder,
        exit_observation_builder=exit_builder,  # type: ignore[arg-type]
        session_factory_builder=session_builder,
        alpaca_builder=alpaca_builder,  # type: ignore[arg-type]
        market_data_builder=market_data_builder,  # type: ignore[arg-type]
        massive_builder=massive_builder,  # type: ignore[arg-type]
        alpha_vantage_builder=alpha_builder,  # type: ignore[arg-type]
    )
    runtime = runtime_factory.create_paper(settings, order_submission_enabled=True)

    assert runtime.safety == POSTGRES_SUPERVISOR_SAFETY
    assert runtime.diagnostic_reason_codes is not None
    assert runtime.diagnostic_reason_codes() == ()
    assert isinstance(runtime.shadow_observer, PostgresShadowObservationAdapter)
    assert events == [
        "session",
        "candidate-context",
        "alpaca-armed",
        "market-data",
        "massive",
        "alpha-vantage",
        "exit-observations",
    ]
    runtime.close()
    assert events[-4:] == [
        "close-alpha-vantage",
        "close-massive",
        "close-market-data",
        "close-alpaca",
    ]

    # The worker process rebuilds and closes a runtime every polling cycle.
    # Evidence aggregation must remain owned by the long-lived factory.
    evidence = runtime_factory._execution_evidence
    second = runtime_factory.create_paper(settings, order_submission_enabled=True)
    assert evidence is not None
    assert second.preflight._evidence is evidence  # type: ignore[attr-defined]
    assert second.claims._evidence is evidence  # type: ignore[attr-defined]
    second.close()


def test_missing_or_closed_event_gate_keeps_entry_closed_but_refreshes_checkpoint() -> None:
    plan = _plan()
    for event_eligible in (None, False):
        repository = FakeRepository()
        broker = FakeBootstrapBroker()
        adapter = PostgresPaperPreflightAdapter(
            repository=repository,
            bootstrap=PaperBootstrapWorkflow(broker),
            inputs=FixedInputs(_inputs(plan, event_eligible=event_eligible)),
        )

        result = adapter.run_preflight(now=NOW)

        assert result.safe_for_new_entry is False
        assert result.reconciliation_complete is True
        assert result.reconciliation_clear is True
        assert broker.events == ["account", "positions", "orders", "orders"]
        assert repository.events == [
            "list-known-orders",
            "list-known-open-orders",
            "checkpoint",
        ]


def test_bootstrap_persists_exact_plan_notional_and_correlated_complete_reads() -> None:
    plan = _plan()
    repository = FakeRepository()
    broker = FakeBootstrapBroker()
    adapter = PostgresPaperPreflightAdapter(
        repository=repository,
        bootstrap=PaperBootstrapWorkflow(broker),
        inputs=FixedInputs(_inputs(plan)),
    )

    result = adapter.run_preflight(now=NOW)

    assert broker.events == ["account", "positions", "orders", "orders"]
    assert repository.events == [
        "list-known-orders",
        "list-known-open-orders",
        "checkpoint",
    ]
    assert result.safe_for_new_entry is True
    assert result.candidate_plan == plan
    assert result.checkpoint_id == CHECKPOINT_ID
    draft = repository.checkpoint_draft
    assert draft is not None
    assert draft.required_notional == plan.maximum_notional
    assert draft.account_is_complete is True
    assert draft.positions_are_complete is True
    assert draft.open_orders_are_complete is True
    assert draft.recent_orders_are_complete is True
    assert draft.positions == ()
    assert draft.open_order_client_ids == ()
    assert draft.recent_order_client_ids == ()
    assert draft.known_terminal_recent_order_client_ids == ()
    assert draft.known_terminal_recent_orders_are_complete is True
    assert draft.known_terminal_recent_orders_snapshot_hash == KNOWN_ORDERS_HASH
    assert draft.known_terminal_recent_orders_observed_after == NOW - timedelta(days=7)
    assert draft.known_terminal_recent_orders_observed_through == NOW
    assert draft.known_open_order_semantic_identities == ()
    assert draft.known_open_orders_are_complete is True
    assert draft.known_open_orders_snapshot_hash == KNOWN_OPEN_ORDERS_HASH
    assert draft.portfolio_commitment_snapshot_hash == PORTFOLIO_COMMITMENT_HASH
    assert result.known_terminal_recent_orders_snapshot_hash == KNOWN_ORDERS_HASH
    assert result.recent_order_semantic_snapshot_hash == RECENT_SEMANTIC_HASH
    assert result.known_open_orders_snapshot_hash == KNOWN_OPEN_ORDERS_HASH
    assert result.portfolio_commitment_snapshot_hash == PORTFOLIO_COMMITMENT_HASH


def test_triggered_claim_uses_exact_checkpoint_and_bound_activation_evidence() -> None:
    plan = _plan()
    repository = FakeRepository()
    repository.claim_plan = plan
    quotes = FixedQuoteSource()
    adapter = PostgresTriggeredClaimAdapter(
        repository=repository,
        quote_source=quotes,
        clock=lambda: NOW,
    )

    work = adapter.claim_next(
        now=NOW,
        submission_enabled=True,
        account=_account(),
        checkpoint_id=CHECKPOINT_ID,
        known_terminal_recent_orders_snapshot_hash=KNOWN_ORDERS_HASH,
        recent_order_semantic_snapshot_hash=RECENT_SEMANTIC_HASH,
        known_open_orders_snapshot_hash=KNOWN_OPEN_ORDERS_HASH,
        portfolio_commitment_snapshot_hash=PORTFOLIO_COMMITMENT_HASH,
        candidate_plan=plan,
        gates=_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        regular_session_open=True,
    )

    assert work is not None
    assert work.plan == plan
    assert work.activation_observation is not None
    assert work.activation_observation.last_trade == Decimal("99.50")
    assert quotes.calls == 1
    assert repository.events == ["claim-triggered"]
    values = repository.claim_values
    assert values is not None
    assert values["checkpoint_id"] == CHECKPOINT_ID
    assert values["decision_hash"] == plan.decision_hash
    assert values["known_terminal_recent_orders_snapshot_hash"] == KNOWN_ORDERS_HASH
    assert values["recent_order_semantic_snapshot_hash"] == RECENT_SEMANTIC_HASH
    assert values["known_open_orders_snapshot_hash"] == KNOWN_OPEN_ORDERS_HASH
    assert values["portfolio_commitment_snapshot_hash"] == PORTFOLIO_COMMITMENT_HASH
    assert len(str(values["activation_evidence_hash"])) == 64


def test_triggered_claim_uses_receive_time_after_quote_read() -> None:
    plan = _plan()
    repository = FakeRepository()
    repository.claim_plan = plan
    quote_at = NOW + timedelta(seconds=1.9)
    received_at = NOW + timedelta(seconds=2)
    adapter = PostgresTriggeredClaimAdapter(
        repository=repository,
        quote_source=FixedQuoteSource(quote_at=quote_at, trade_at=quote_at),
        clock=lambda: received_at,
    )

    work = adapter.claim_next(
        now=NOW,
        submission_enabled=True,
        account=_account(),
        checkpoint_id=CHECKPOINT_ID,
        known_terminal_recent_orders_snapshot_hash=KNOWN_ORDERS_HASH,
        recent_order_semantic_snapshot_hash=RECENT_SEMANTIC_HASH,
        known_open_orders_snapshot_hash=KNOWN_OPEN_ORDERS_HASH,
        portfolio_commitment_snapshot_hash=PORTFOLIO_COMMITMENT_HASH,
        candidate_plan=plan,
        gates=_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        regular_session_open=True,
    )

    assert work is not None
    assert work.activation_observation is not None
    assert work.activation_observation.observed_at == received_at
    assert repository.claim_values is not None
    assert repository.claim_values["activated_at"] == received_at


@pytest.mark.parametrize(
    "provider_offset",
    (timedelta(milliseconds=100), timedelta(seconds=-6)),
)
def test_triggered_claim_rejects_future_or_stale_quote_at_receive_time(
    provider_offset: timedelta,
) -> None:
    plan = _plan()
    repository = FakeRepository()
    received_at = NOW + timedelta(seconds=2)
    provider_at = received_at + provider_offset
    adapter = PostgresTriggeredClaimAdapter(
        repository=repository,
        quote_source=FixedQuoteSource(quote_at=provider_at, trade_at=provider_at),
        clock=lambda: received_at,
    )

    work = adapter.claim_next(
        now=NOW,
        submission_enabled=True,
        account=_account(),
        checkpoint_id=CHECKPOINT_ID,
        known_terminal_recent_orders_snapshot_hash=KNOWN_ORDERS_HASH,
        recent_order_semantic_snapshot_hash=RECENT_SEMANTIC_HASH,
        known_open_orders_snapshot_hash=KNOWN_OPEN_ORDERS_HASH,
        portfolio_commitment_snapshot_hash=PORTFOLIO_COMMITMENT_HASH,
        candidate_plan=plan,
        gates=_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        regular_session_open=True,
    )

    assert work is None
    assert repository.events == []


def test_untriggered_quote_never_creates_an_active_claim() -> None:
    plan = _plan()
    repository = FakeRepository()
    repository.claim_plan = plan
    adapter = PostgresTriggeredClaimAdapter(
        repository=repository,
        quote_source=FixedQuoteSource(last_trade=Decimal("98.00")),
        clock=lambda: NOW,
    )

    work = adapter.claim_next(
        now=NOW,
        submission_enabled=True,
        account=_account(),
        checkpoint_id=CHECKPOINT_ID,
        known_terminal_recent_orders_snapshot_hash=KNOWN_ORDERS_HASH,
        recent_order_semantic_snapshot_hash=RECENT_SEMANTIC_HASH,
        known_open_orders_snapshot_hash=KNOWN_OPEN_ORDERS_HASH,
        portfolio_commitment_snapshot_hash=PORTFOLIO_COMMITMENT_HASH,
        candidate_plan=plan,
        gates=_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        regular_session_open=True,
    )

    assert work is None
    assert repository.events == []


def test_ps_042_permanent_quote_rejection_is_durably_canceled_with_bound_evidence() -> None:
    plan = _plan()
    repository = FakeRepository()
    adapter = PostgresTriggeredClaimAdapter(
        repository=repository,
        quote_source=FixedQuoteSource(last_trade=Decimal("101.00")),
        clock=lambda: NOW,
    )

    work = adapter.claim_next(
        now=NOW,
        submission_enabled=True,
        account=_account(),
        checkpoint_id=CHECKPOINT_ID,
        known_terminal_recent_orders_snapshot_hash=KNOWN_ORDERS_HASH,
        recent_order_semantic_snapshot_hash=RECENT_SEMANTIC_HASH,
        known_open_orders_snapshot_hash=KNOWN_OPEN_ORDERS_HASH,
        portfolio_commitment_snapshot_hash=PORTFOLIO_COMMITMENT_HASH,
        candidate_plan=plan,
        gates=_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        regular_session_open=True,
    )

    assert work is None
    assert repository.events == ["cancel-pending"]
    values = repository.cancellation_values
    assert values is not None
    assert values["decision_hash"] == plan.decision_hash
    assert values["reason_codes"] == ("MAXIMUM_ENTRY_EXCEEDED",)
    evidence = values["activation_evidence"]
    assert isinstance(evidence, dict)
    assert evidence["last_trade"] == "101.00"
    assert canonical_hash(evidence) == values["activation_evidence_hash"]


def test_adapter_capabilities_do_not_arm_the_default_runtime() -> None:
    assert POSTGRES_SUPERVISOR_SAFETY.safe_for_recovery is True
    assert POSTGRES_SUPERVISOR_SAFETY.safe_for_new_claim is True


@pytest.mark.parametrize(
    ("plan_version", "selection_version", "accepted"),
    [
        ("champion-paper-research-12-v1", "champion-paper-research-12-v1", True),
        ("champion-paper-research-15-v2", "champion-paper-research-15-v2", True),
        ("champion-paper-research-12-v1", "champion-paper-research-15-v2", False),
        ("champion-paper-research-15-v2", "champion-paper-research-12-v1", False),
    ],
)
def test_candidate_keeps_the_sizing_contract_recorded_at_planning(
    plan_version: str, selection_version: str, accepted: bool
) -> None:
    from swing_trading_assistant.portfolio_policy import sizing_policy

    rows = _candidate_database_rows(plan_version)
    plan = dict(rows["plan"])  # type: ignore[arg-type]
    evaluation = dict(plan["evaluation_snapshot"])  # type: ignore[arg-type]
    selection = dict(evaluation["portfolio_selection"])  # type: ignore[arg-type]
    selection["policy_version"] = selection_version
    selection["limits"] = sizing_policy(selection_version).limits_snapshot()
    evaluation["portfolio_selection"] = selection
    evaluation_hash = canonical_hash(evaluation)
    plan.update(evaluation_snapshot=evaluation, signal_snapshot=evaluation,
                evaluation_decision_hash=evaluation_hash, signal_decision_hash=evaluation_hash)
    rows["plan"] = plan
    if plan_version.endswith("12-v1"):
        # Legacy plans keep their frozen 0.25%/10% sizing.
        assert Decimal(plan["plan_snapshot"]["risk_budget"]) == 50  # type: ignore[index]
    context = _context_from_candidate_rows(rows, policy_version=plan_version)
    assert (context is not None) is accepted
