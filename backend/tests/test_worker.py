from __future__ import annotations

import json
import runpy
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

import swing_trading_assistant.worker as worker_module
from scripts.cloud_healthcheck import _runtime_report_healthy
from swing_trading_assistant.brokers import (
    AlpacaPaperAccount,
    PaperOrderRequest,
    PaperOrderSide,
    PaperOrderType,
    PaperTimeInForce,
    client_order_id_for,
)
from swing_trading_assistant.config import Settings
from swing_trading_assistant.execution import (
    ActivationObservation,
    CommandKind,
    EligibilityOutcome,
    EligibilityReview,
    EntryFillFact,
    EntryIntentStatus,
    ExecutionCommand,
    ExitObservation,
    PaperExecution,
    PaperExecutionState,
    PaperExit,
    PaperExitCommand,
    PaperExitCommandKind,
    PaperExitPhase,
    PaperExitTransition,
    ReconciliationReport,
    build_review_report,
    new_paper_execution,
    new_paper_exit,
)
from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.planning import (
    PaperTradePlan,
    PortfolioSnapshot,
    build_paper_trade_plan,
)
from swing_trading_assistant.strategy.champion_v1 import Regime, SignalCandidate
from swing_trading_assistant.worker import (
    PaperCyclePreflight,
    PaperExecutionWork,
    PaperExitClosedSessionFacts,
    PaperExitCycleFacts,
    PaperExitRecoveryBatch,
    PaperExitRecoveryWork,
    PaperRecoveryBatch,
    PaperRuntimeSafety,
    PaperWorkerRuntime,
    PlanOnlyCycleResult,
    WorkerCycleStatus,
    WorkerMode,
    run_worker_cycle,
    run_worker_loop,
)
from swing_trading_assistant.workflows import (
    ExitApplicationStatus,
    ExitBrokerAction,
    ExitBrokerActionKind,
    JournaledDispatch,
    JournaledExitDispatch,
    PaperExecutionWorkflowResult,
    PaperExitApplicationResult,
    PaperExitBrokerSnapshot,
)

NOW = datetime(2025, 3, 10, 14, 0, tzinfo=UTC)
CHECKPOINT_ID = UUID("33333333-3333-4333-8333-333333333333")
MAX_EXIT_FACT_TEST_AGE = timedelta(seconds=6)


def _settings(*, provider: bool = False, paper: bool = False) -> Settings:
    return Settings(
        app_env="paper" if paper else "development",
        massive_api_key="test-massive" if provider else None,
        alpha_vantage_api_key="test-alpha" if provider else None,
        alpaca_paper_api_key="test-alpaca" if provider else None,
        alpaca_paper_api_secret="test-secret" if provider else None,
        provider_connectivity_enabled=provider,
        paper_order_submission_enabled=paper,
    )


def _plan() -> PaperTradePlan:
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
    )
    assert plan is not None
    return plan


def _account(*, capacity: Decimal = Decimal("20000")) -> AlpacaPaperAccount:
    return AlpacaPaperAccount(
        status="ACTIVE",
        currency="USD",
        trading_blocked=False,
        account_blocked=False,
        trade_suspended_by_user=False,
        cash=capacity,
        equity=Decimal("20000"),
        non_marginable_buying_power=capacity,
    )


def _preflight(**changes: object) -> PaperCyclePreflight:
    values: dict[str, object] = {
        "account": _account(),
        "candidate_plan": _plan(),
        "account_complete": True,
        "account_eligible": True,
        "market_session_open": True,
        "reconciliation_complete": True,
        "reconciliation_clear": True,
        "bootstrap_clear": True,
        "broker_observed_at": NOW,
        "checkpoint_id": CHECKPOINT_ID,
        "known_terminal_recent_orders_snapshot_hash": "a" * 64,
        "recent_order_semantic_snapshot_hash": "b" * 64,
        "known_open_orders_snapshot_hash": "c" * 64,
        "portfolio_commitment_snapshot_hash": "d" * 64,
        "data_eligible": True,
        "event_eligible": True,
        "research_eligible": True,
        "cash_eligible": True,
        "exposure_eligible": True,
        "broker_policy_eligible": True,
        "kill_switch_engaged": False,
    }
    values.update(changes)
    return PaperCyclePreflight(**values)  # type: ignore[arg-type]


SAFE_RUNTIME = PaperRuntimeSafety(
    recovery_hydrates_latest_execution=True,
    recovery_hydrates_outstanding_dispatches=True,
    ambiguous_submissions_lookup_first=True,
    exit_recovery_hydrates_latest_state=True,
    exit_recovery_hydrates_full_action_chain=True,
    exit_observation_source_is_typed=True,
    entry_exit_initialized_before_mutation=True,
    atomic_bootstrap_checkpoint=True,
    trigger_evaluated_before_claim=True,
    portfolio_claim_is_atomic=True,
)


def _workflow_result(
    execution: PaperExecution,
    *,
    clean: bool = True,
    broker_calls: int = 0,
    entry_submission_attempted: bool = False,
) -> PaperExecutionWorkflowResult:
    eligibility = EligibilityReview(EligibilityOutcome.WAIT, (), ())
    reconciliation = ReconciliationReport(
        clean=clean,
        discrepancy_codes=() if clean else ("REVIEW_REQUIRED",),
        local_filled_quantity=execution.filled_quantity,
        broker_filled_quantity=execution.filled_quantity,
        broker_position_quantity=execution.filled_quantity,
        protected_quantity=execution.protected_quantity,
    )
    return PaperExecutionWorkflowResult(
        execution=execution,
        eligibility=eligibility,
        reconciliation=reconciliation,
        review=build_review_report(execution, eligibility, reconciliation),
        broker_calls=broker_calls,
        entry_submission_attempted=entry_submission_attempted,
    )


def _stable_exit_work(plan: PaperTradePlan) -> PaperExitRecoveryWork:
    fill = EntryFillFact(
        fill_id="entry-fill-1",
        quantity=plan.quantity,
        price=plan.maximum_entry,
        filled_at=NOW - timedelta(minutes=5),
    )
    risk = plan.maximum_entry - plan.initial_stop
    exit = PaperExit(
        setup_key=plan.setup_key,
        plan_decision_hash=plan.decision_hash,
        symbol=plan.symbol,
        entry_client_order_id=client_order_id_for(f"paper-entry:{plan.decision_hash}"),
        phase=PaperExitPhase.INITIAL_PROTECTION,
        frozen_entry_fills=(fill,),
        frozen_entry_quantity=plan.quantity,
        frozen_entry_notional=plan.maximum_entry * plan.quantity,
        actual_entry=plan.maximum_entry,
        initial_risk=risk,
        first_target=plan.maximum_entry + Decimal("1.5") * risk,
        previous_confirmed_stop=plan.initial_stop,
        last_broker_position_quantity=plan.quantity,
        last_observed_at=NOW - timedelta(seconds=1),
    )
    return PaperExitRecoveryWork(
        plan=plan,
        previous_exit=exit,
        transition=PaperExitTransition(exit),
        exit_event_version=2,
    )


def _exit_facts(work: PaperExitRecoveryWork, *, observed_at: datetime = NOW) -> PaperExitCycleFacts:
    plan = work.plan
    exit = work.exit
    return PaperExitCycleFacts(
        observation=ExitObservation(
            setup_key=plan.setup_key,
            plan_decision_hash=plan.decision_hash,
            symbol=plan.symbol,
            observed_at=observed_at,
            broker_observed_at=observed_at,
            broker_snapshot_complete=True,
            event_snapshot_current=True,
            market_snapshot_current=True,
            regular_session_open=True,
            entry_client_order_id=exit.entry_client_order_id,
            entry_intent_status=EntryIntentStatus.FILLED,
            entry_fills=exit.frozen_entry_fills,
            broker_position_quantity=plan.quantity,
            broker_available_long_quantity=0,
            aggregate_open_sell_quantity=plan.quantity,
            confirmed_protective_quantity=plan.quantity,
            confirmed_stop=plan.initial_stop,
            protective_triggered_or_filled=False,
            emergency_exit_required=False,
            mandatory_event_exit_due=False,
            holding_day=1,
            last_trade=plan.maximum_entry,
            last_trade_at=observed_at,
            highest_complete_close=plan.maximum_entry,
            highest_complete_close_at=NOW - timedelta(days=1),
        ),
        broker_snapshot=PaperExitBrokerSnapshot(
            observed_at=observed_at,
            complete=True,
            regular_session_open=True,
            symbol=plan.symbol,
            position_quantity=plan.quantity,
            available_long_quantity=0,
            aggregate_open_sell_quantity=plan.quantity,
            entry_order=None,
            protective_orders=(),
        ),
    )


def _pending_exit_work(plan: PaperTradePlan) -> PaperExitRecoveryWork:
    stable = _stable_exit_work(plan).exit
    quantity = max(1, plan.quantity // 2)
    key = f"paper-exit:{plan.decision_hash}:FIRST_REDUCTION:{quantity}:{quantity}:none"
    command_id = client_order_id_for(key)
    command = PaperExitCommand(
        command_id=command_id,
        idempotency_key=key,
        kind=PaperExitCommandKind.FIRST_REDUCTION,
        symbol=plan.symbol,
        quantity=quantity,
        reduce_only=True,
        required_protective_release_quantity=quantity,
        maximum_aggregate_sell_quantity=plan.quantity,
    )
    pending = replace(
        stable,
        phase=PaperExitPhase.FIRST_REDUCTION_PENDING,
        first_reduction_quantity=quantity,
        pending_command_id=command_id,
    )
    request = PaperOrderRequest(
        symbol=plan.symbol,
        quantity=quantity,
        side=PaperOrderSide.SELL,
        order_type=PaperOrderType.MARKET,
        time_in_force=PaperTimeInForce.DAY,
        idempotency_key=key,
    )
    dispatch = JournaledExitDispatch(
        dispatch_id="99999999-9999-4999-8999-999999999999",
        action=ExitBrokerAction(
            action_id=command_id,
            kind=ExitBrokerActionKind.SUBMIT_MARKET_SELL,
            command_id=command_id,
            request=request,
        ),
        should_dispatch=False,
        intent_persisted=True,
        outbox_persisted=True,
        attempt_persisted=True,
        requires_lookup=True,
    )
    return PaperExitRecoveryWork(
        plan=plan,
        previous_exit=stable,
        transition=PaperExitTransition(pending, (command,)),
        dispatches=(dispatch,),
        exit_event_version=3,
    )


def _awaiting_exit_work(plan: PaperTradePlan) -> PaperExitRecoveryWork:
    exit = PaperExit(
        setup_key=plan.setup_key,
        plan_decision_hash=plan.decision_hash,
        symbol=plan.symbol,
        entry_client_order_id=client_order_id_for(f"paper-entry:{plan.decision_hash}"),
    )
    return PaperExitRecoveryWork(
        plan=plan,
        previous_exit=exit,
        transition=PaperExitTransition(exit),
    )


def _partial_fill_exit_facts(work: PaperExitRecoveryWork) -> PaperExitCycleFacts:
    plan = work.plan
    fill = EntryFillFact(
        fill_id="partial-entry-fill",
        quantity=1,
        price=plan.maximum_entry,
        filled_at=NOW - timedelta(seconds=1),
    )
    return PaperExitCycleFacts(
        observation=ExitObservation(
            setup_key=plan.setup_key,
            plan_decision_hash=plan.decision_hash,
            symbol=plan.symbol,
            observed_at=NOW,
            broker_observed_at=NOW,
            broker_snapshot_complete=True,
            event_snapshot_current=True,
            market_snapshot_current=True,
            regular_session_open=True,
            entry_client_order_id=work.exit.entry_client_order_id,
            entry_intent_status=EntryIntentStatus.WORKING,
            entry_fills=(fill,),
            broker_position_quantity=1,
            broker_available_long_quantity=0,
            aggregate_open_sell_quantity=1,
            confirmed_protective_quantity=1,
            confirmed_stop=plan.initial_stop,
            protective_triggered_or_filled=False,
            emergency_exit_required=False,
            mandatory_event_exit_due=False,
            holding_day=1,
            last_trade=plan.maximum_entry,
            last_trade_at=NOW,
            highest_complete_close=None,
            highest_complete_close_at=None,
        ),
        broker_snapshot=PaperExitBrokerSnapshot(
            observed_at=NOW,
            complete=True,
            regular_session_open=True,
            symbol=plan.symbol,
            position_quantity=1,
            available_long_quantity=0,
            aggregate_open_sell_quantity=1,
            entry_order=None,
            protective_orders=(),
        ),
    )


class FakePlanOnly:
    def __init__(self, events: list[str], result: PlanOnlyCycleResult) -> None:
        self.events = events
        self.result = result

    def run_cycle(self, *, now: datetime) -> PlanOnlyCycleResult:
        self.events.append("plan-only")
        return self.result


class FakePreflight:
    def __init__(self, events: list[str], result: PaperCyclePreflight) -> None:
        self.events = events
        self.result = result

    def run_preflight(self, *, now: datetime) -> PaperCyclePreflight:
        self.events.append("preflight")
        return self.result


class FakeRecovery:
    def __init__(self, events: list[str], batch: PaperRecoveryBatch | None = None) -> None:
        self.events = events
        self.batch = batch or PaperRecoveryBatch()

    def recoverable_work(self, *, now: datetime) -> PaperRecoveryBatch:
        self.events.append("recovery")
        return self.batch


class FakeExitRecovery:
    def __init__(self, events: list[str], batch: PaperExitRecoveryBatch | None = None) -> None:
        self.events = events
        self.batch = batch or PaperExitRecoveryBatch()

    def recoverable_exit_work(self, *, now: datetime) -> PaperExitRecoveryBatch:
        self.events.append("exit-recovery")
        return self.batch


class FakeExitObservations:
    def closed_emergency_clear(self, *, plan: PaperTradePlan, now: datetime) -> bool:
        return True

    def __init__(
        self,
        events: list[str],
        facts: PaperExitCycleFacts | PaperExitClosedSessionFacts | None = None,
    ) -> None:
        self.events = events
        self.facts = facts

    def facts_for_exit(
        self, *, plan: PaperTradePlan, exit: PaperExit, now: datetime
    ) -> PaperExitCycleFacts | PaperExitClosedSessionFacts | None:
        self.events.append("exit-observe")
        return self.facts


class FakeExitApplication:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.observation_codes: tuple[str, ...] = ()
        self.applied_at: datetime | None = None
        self.recovered_at: datetime | None = None

    def record_broker_observations(self, **values: object) -> tuple[str, ...]:
        self.events.append("exit-journal-observations")
        return self.observation_codes

    def apply(self, **values: object) -> PaperExitApplicationResult:
        self.events.append("exit-apply")
        applied_at = values["now"]
        assert isinstance(applied_at, datetime)
        self.applied_at = applied_at
        transition = values["transition"]
        assert isinstance(transition, PaperExitTransition)
        return PaperExitApplicationResult(
            transition.exit,
            ExitApplicationStatus.APPLIED,
            (),
            0,
        )

    def recover(self, **values: object) -> PaperExitApplicationResult:
        self.events.append("exit-recover")
        recovered_at = values["now"]
        assert isinstance(recovered_at, datetime)
        self.recovered_at = recovered_at
        transition = values["transition"]
        assert isinstance(transition, PaperExitTransition)
        return PaperExitApplicationResult(
            transition.exit,
            ExitApplicationStatus.APPLIED,
            (),
            1,
        )


class FakeExitInitializer:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.plans: list[PaperTradePlan] = []

    def initialize_exit(
        self, *, plan: PaperTradePlan, exit: PaperExit, recorded_at: datetime
    ) -> object:
        self.events.append("exit-init")
        self.plans.append(plan)
        assert exit.phase is PaperExitPhase.AWAITING_ENTRY_TERMINAL
        return object()


class FakeClaims:
    def __init__(self, events: list[str], claimed: PaperExecutionWork | None = None) -> None:
        self.events = events
        self.claimed = claimed
        self.account: AlpacaPaperAccount | None = None
        self.checkpoint_id: UUID | None = None
        self.known_orders_hash: str | None = None
        self.known_open_orders_hash: str | None = None
        self.portfolio_commitment_hash: str | None = None
        self.candidate_plan: PaperTradePlan | None = None
        self.submission_enabled: bool | None = None

    def claim_next(
        self,
        *,
        now: datetime,
        submission_enabled: bool,
        account: AlpacaPaperAccount,
        checkpoint_id: UUID,
        known_terminal_recent_orders_snapshot_hash: str,
        recent_order_semantic_snapshot_hash: str,
        known_open_orders_snapshot_hash: str,
        portfolio_commitment_snapshot_hash: str,
        candidate_plan: PaperTradePlan,
        gates: object,
        approval: object,
        regular_session_open: bool,
        regular_session_close_at: datetime | None = None,
    ) -> PaperExecutionWork | None:
        self.events.append("claim")
        self.account = account
        self.checkpoint_id = checkpoint_id
        self.known_orders_hash = known_terminal_recent_orders_snapshot_hash
        self.known_open_orders_hash = known_open_orders_snapshot_hash
        self.portfolio_commitment_hash = portfolio_commitment_snapshot_hash
        self.candidate_plan = candidate_plan
        self.submission_enabled = submission_enabled
        return self.claimed


class FakeExecutionWorkflow:
    def __init__(
        self,
        events: list[str],
        *,
        activate_result: PaperExecutionWorkflowResult | None = None,
        reconcile_result: PaperExecutionWorkflowResult | None = None,
    ) -> None:
        self.events = events
        self.activate_result = activate_result
        self.reconcile_result = reconcile_result
        self.activated_at: datetime | None = None

    def activate(self, **values: object) -> PaperExecutionWorkflowResult:
        self.events.append("activate")
        activated_at = values["now"]
        assert isinstance(activated_at, datetime)
        self.activated_at = activated_at
        assert self.activate_result is not None
        return self.activate_result

    def reconcile(self, **values: object) -> PaperExecutionWorkflowResult:
        self.events.append("reconcile")
        assert self.reconcile_result is not None
        return self.reconcile_result

    def recover_entry_dispatches(self, **values: object) -> PaperExecutionWorkflowResult:
        self.events.append("recover-dispatch")
        assert self.reconcile_result is not None
        return self.reconcile_result


class FakeFactory:
    def __init__(
        self,
        *,
        plan_only: FakePlanOnly | None = None,
        paper: PaperWorkerRuntime | None = None,
    ) -> None:
        self.plan_only = plan_only
        self.paper = paper
        self.create_plan_only_calls = 0
        self.create_paper_calls = 0
        self.paper_armed: bool | None = None

    def create_plan_only(self, settings: Settings) -> FakePlanOnly:
        self.create_plan_only_calls += 1
        assert self.plan_only is not None
        return self.plan_only

    def create_paper(
        self, settings: Settings, *, order_submission_enabled: bool
    ) -> PaperWorkerRuntime:
        self.create_paper_calls += 1
        self.paper_armed = order_submission_enabled
        assert self.paper is not None
        return self.paper


class FakeShadowObserver:
    def __init__(self, events: list[str], *, fail: bool = False) -> None:
        self.events = events
        self.fail = fail
        self.failure_records = 0

    def observe(self, *, preflight: PaperCyclePreflight, now: datetime) -> None:
        assert preflight.checkpoint_id == CHECKPOINT_ID
        assert now == NOW
        self.events.append("shadow-observe")
        if self.fail:
            raise RuntimeError("shadow unavailable")

    def record_failure(self, *, observed_at: datetime) -> None:
        assert observed_at == NOW
        self.failure_records += 1


def _runtime(
    events: list[str],
    *,
    preflight: PaperCyclePreflight | None = None,
    recovery: tuple[PaperExecutionWork, ...] = (),
    recovery_batch: PaperRecoveryBatch | None = None,
    claimed: PaperExecutionWork | None = None,
    activate_result: PaperExecutionWorkflowResult | None = None,
    reconcile_result: PaperExecutionWorkflowResult | None = None,
    exit_batch: PaperExitRecoveryBatch | None = None,
    exit_facts: PaperExitCycleFacts | PaperExitClosedSessionFacts | None = None,
    safety: PaperRuntimeSafety = SAFE_RUNTIME,
    shadow_observer: FakeShadowObserver | None = None,
) -> tuple[PaperWorkerRuntime, FakeClaims]:
    claims = FakeClaims(events, claimed)
    return (
        PaperWorkerRuntime(
            preflight=FakePreflight(events, preflight or _preflight()),
            recovery=FakeRecovery(
                events,
                recovery_batch or PaperRecoveryBatch(work_items=recovery),
            ),
            claims=claims,
            execution_workflow=FakeExecutionWorkflow(
                events,
                activate_result=activate_result,
                reconcile_result=reconcile_result,
            ),
            exit_recovery=FakeExitRecovery(events, exit_batch),
            exit_observations=FakeExitObservations(events, exit_facts),
            exit_application_workflow=FakeExitApplication(events),
            exit_initializer=FakeExitInitializer(events),
            shadow_observer=shadow_observer,
            safety=safety,
        ),
        claims,
    )


def test_diagnostic_failure_reaches_idle_heartbeat_without_disabling_exit_work() -> None:
    events: list[str] = []
    runtime, _ = _runtime(events, preflight=_preflight(candidate_plan=None))
    runtime = replace(
        runtime, diagnostic_reason_codes=lambda: ("EXECUTION_EVIDENCE_VALUEERROR",),
    )
    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime), now=NOW,
    )
    assert "EXECUTION_EVIDENCE_VALUEERROR" in report.reason_codes
    assert report.submission_attempted is False
    assert "preflight" in events
    heartbeat = json.loads(json.dumps(asdict(report)))
    assert not _runtime_report_healthy("worker", heartbeat)
    healthy = {**heartbeat, "reason_codes": ["NO_PENDING_PLAN"]}
    assert _runtime_report_healthy("worker", healthy)


def test_shadow_observation_runs_after_preflight_without_execution_authority() -> None:
    events: list[str] = []
    observer = FakeShadowObserver(events)
    runtime, _ = _runtime(events, shadow_observer=observer)

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )

    assert report.status == WorkerCycleStatus.IDLE
    assert "shadow-observe" in events


def test_shadow_observation_failure_is_recorded_but_does_not_block_paper() -> None:
    events: list[str] = []
    observer = FakeShadowObserver(events, fail=True)
    runtime, _ = _runtime(events, shadow_observer=observer)

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )

    assert report.status == WorkerCycleStatus.IDLE
    assert observer.failure_records == 1


def test_all_flags_false_constructs_no_runtime_and_makes_no_external_calls() -> None:
    factory = FakeFactory()

    report = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)

    assert report.mode == WorkerMode.DISABLED
    assert report.status == WorkerCycleStatus.IDLE
    assert report.submission_attempted is False
    assert factory.create_plan_only_calls == 0
    assert factory.create_paper_calls == 0


def test_recovered_work_rejects_mismatched_broker_identity() -> None:
    plan = _plan()

    with pytest.raises(ValueError, match="does not match"):
        PaperExecutionWork(
            plan,
            replace(new_paper_execution(plan), client_order_id="different-client-id"),
        )


def test_provider_only_runs_plan_workflow_but_never_arms_paper() -> None:
    events: list[str] = []
    factory = FakeFactory(
        plan_only=FakePlanOnly(events, PlanOnlyCycleResult(evaluated=3, published=1))
    )

    report = run_worker_cycle(settings=_settings(provider=True), factory=factory, now=NOW)

    assert report.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert report.plan_only_evaluated == 3
    assert report.plan_only_published == 1
    assert report.submission_attempted is False
    assert events == ["plan-only"]
    assert factory.create_paper_calls == 0


def test_paper_runtime_is_armed_only_from_validated_paper_flag() -> None:
    events: list[str] = []
    runtime, _ = _runtime(events, safety=PaperRuntimeSafety())
    factory = FakeFactory(paper=runtime)

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True), factory=factory, now=NOW
    )

    assert factory.paper_armed is True
    assert events == []
    assert report.status == WorkerCycleStatus.BLOCKED
    assert report.reason_codes == ("DURABLE_RECOVERY_NOT_INTEGRATED",)


def test_new_claim_stays_disabled_without_trigger_before_claim_capability() -> None:
    events: list[str] = []
    recovery_only = replace(SAFE_RUNTIME, trigger_evaluated_before_claim=False)
    runtime, _ = _runtime(events, safety=recovery_only)

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )

    assert events == ["recovery", "exit-recovery", "preflight", "recovery"]
    assert report.status == WorkerCycleStatus.BLOCKED
    assert report.reason_codes == ("SAFE_NEW_CLAIM_NOT_INTEGRATED",)


def test_bootstrap_and_freshness_block_before_recovery_or_claim() -> None:
    for preflight in (
        _preflight(bootstrap_clear=False),
        _preflight(broker_observed_at=NOW - timedelta(seconds=61)),
        _preflight(checkpoint_id=None),
    ):
        events: list[str] = []
        runtime, _ = _runtime(events, preflight=preflight)

        report = run_worker_cycle(
            settings=_settings(provider=True, paper=True),
            factory=FakeFactory(paper=runtime),
            now=NOW,
        )

        assert report.status == WorkerCycleStatus.BLOCKED
        assert events == ["recovery", "exit-recovery", "preflight", "recovery"]


def test_ps_013_existing_intents_are_recovered_and_prevent_a_new_claim() -> None:
    events: list[str] = []
    plan = _plan()
    execution = replace(
        new_paper_execution(plan),
        state=PaperExecutionState.SUBMITTED,
        submission_requested=True,
        broker_order_id="11111111-1111-4111-8111-111111111111",
    )
    work = PaperExecutionWork(plan, execution)
    runtime, _ = _runtime(
        events,
        recovery=(work,),
        reconcile_result=_workflow_result(execution),
    )

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )

    assert events == [
        "recovery",
        "exit-recovery",
        "exit-recovery",
        "preflight",
        "recovery",
        "exit-init",
        "reconcile",
    ]
    assert report.status == WorkerCycleStatus.RECOVERY_COMPLETE
    assert report.recovered_intents == 1
    assert report.claimed_new_intent is False


def test_ps_033_exit_supervision_precedes_entry_preflight_failure() -> None:
    class FailingEntryPreflight:
        def run_preflight(self, *, now: datetime) -> PaperCyclePreflight:
            events.append("preflight-failed")
            raise RuntimeError("candidate database details must remain redacted")

    events: list[str] = []
    plan = _plan()
    exit_work = _stable_exit_work(plan)
    runtime, _ = _runtime(
        events,
        exit_batch=PaperExitRecoveryBatch((exit_work,)),
        exit_facts=_exit_facts(
            exit_work,
            observed_at=NOW + timedelta(seconds=2),
        ),
    )
    runtime = replace(runtime, preflight=FailingEntryPreflight())

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )

    assert events == [
        "recovery",
        "exit-recovery",
        "exit-observe",
        "exit-journal-observations",
        "exit-apply",
        "preflight-failed",
    ]
    assert report.mode == WorkerMode.PAPER
    assert report.status == WorkerCycleStatus.FAILED_CLOSED
    assert report.reason_codes == ("ENTRY_PREFLIGHT_FAILED",)
    assert report.recovered_exits == 1
    assert report.exit_states == (PaperExitPhase.INITIAL_PROTECTION.value,)
    assert report.claimed_new_intent is False
    assert report.submission_attempted is False
    assert "candidate database" not in repr(report)


def test_ps_079_preflight_refusal_after_exit_broker_calls_is_a_benign_deferral() -> None:
    """2026-10-02 13:31:19Z/13:34:02Z: exit orders sent this cycle, preflight refused."""

    class FailingEntryPreflight:
        def run_preflight(self, *, now: datetime) -> PaperCyclePreflight:
            events.append("preflight-failed")
            raise ValueError("Known open-order semantic identities are incomplete.")

    class DispatchingExitApplication(FakeExitApplication):
        def apply(self, **values: object) -> PaperExitApplicationResult:
            result = super().apply(**values)
            return replace(result, broker_calls=2)

    events: list[str] = []
    plan = _plan()
    exit_work = _stable_exit_work(plan)
    runtime, _ = _runtime(
        events,
        exit_batch=PaperExitRecoveryBatch((exit_work,)),
        exit_facts=_exit_facts(exit_work, observed_at=NOW + timedelta(seconds=2)),
    )
    runtime = replace(
        runtime,
        preflight=FailingEntryPreflight(),
        exit_application_workflow=DispatchingExitApplication(events),
    )

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )

    assert events[-2:] == ["exit-apply", "preflight-failed"]
    assert report.status == WorkerCycleStatus.BLOCKED
    assert report.reason_codes[0] == "ENTRY_PREFLIGHT_DEFERRED_EXIT_ACTIONS"
    assert "ENTRY_PREFLIGHT_FAILED" not in report.reason_codes
    assert report.claimed_new_intent is False
    assert report.submission_attempted is False
    # PS-091 reads entry work before exit supervision; no entry recovery runs.
    assert events.count("recovery") == 1 and events[0] == "recovery"
    assert "reconcile" not in events and "recover-dispatch" not in events
    assert "claim" not in " ".join(events)
    assert "Known open-order" not in repr(report)
    exit_application = runtime.exit_application_workflow
    assert isinstance(exit_application, FakeExitApplication)
    assert exit_application.applied_at == NOW + timedelta(seconds=2)


def test_initial_protection_handoff_reconciles_even_with_blocked_entry_preflight() -> None:
    for legacy_quarantine in (False, True):
        events: list[str] = []
        plan = _plan()
        initial = new_paper_exit(plan)
        if legacy_quarantine:
            initial = replace(
                initial,
                phase=PaperExitPhase.QUARANTINED,
                discrepancy_codes=("UNPROTECTED_POSITION", "EXIT_TRANSITION_NOT_ACTIONABLE"),
            )
        work = PaperExitRecoveryWork(
            plan=plan, previous_exit=initial,
            transition=PaperExitTransition(initial), exit_event_version=2,
        )
        protected_facts = _exit_facts(_stable_exit_work(plan))
        facts = replace(
            protected_facts,
            observation=replace(
                protected_facts.observation,
                confirmed_protective_quantity=0, confirmed_stop=None,
                aggregate_open_sell_quantity=0, broker_available_long_quantity=plan.quantity,
            ),
            broker_snapshot=replace(
                protected_facts.broker_snapshot,
                aggregate_open_sell_quantity=0, available_long_quantity=plan.quantity,
            ),
        )
        execution = replace(
            new_paper_execution(plan), state=PaperExecutionState.SUBMITTED,
            submission_requested=True, broker_order_id="11111111-1111-4111-8111-111111111111",
        )
        runtime, _ = _runtime(
            events, exit_batch=PaperExitRecoveryBatch((work,)), exit_facts=facts,
            preflight=_preflight(
                candidate_plan=None, reconciliation_clear=False, bootstrap_clear=False,
                data_eligible=False, cash_eligible=False, exposure_eligible=False,
                research_eligible=False, event_eligible=False,
            ),
            recovery=(PaperExecutionWork(plan, execution),),
            reconcile_result=_workflow_result(execution),
        )
        report = run_worker_cycle(
            settings=_settings(provider=True, paper=True),
            factory=FakeFactory(paper=runtime), now=NOW,
        )
        if legacy_quarantine:
            # The legacy quarantine is not the pristine owner: no early pass.
            assert events == [
                "recovery", "exit-recovery",
                "exit-recovery", "exit-observe", "exit-journal-observations",
                "preflight", "recovery", "exit-init", "reconcile",
            ]
        else:
            # PS-091: the entry is reconciled (and would be protected) before
            # exit supervision; the later pass reuses that result.
            assert events == [
                "recovery", "exit-recovery", "reconcile",
                "exit-recovery", "exit-observe", "exit-journal-observations",
                "preflight", "recovery", "exit-init",
            ]
        assert report.recovered_intents == 1
        assert not report.claimed_new_intent
        assert not report.submission_attempted
        assert report.status == WorkerCycleStatus.BLOCKED
        assert "INITIAL_PROTECTION_PENDING" in report.reason_codes or legacy_quarantine


def test_blocked_preflight_still_runs_real_protection_workflow_idempotently() -> None:
    from test_paper_execution_workflow import (
        FakeBroker as EntryBroker,
    )
    from test_paper_execution_workflow import (
        FakeJournal as EntryJournal,
    )
    from test_paper_execution_workflow import FakeQuoteSource, _alpaca_order

    from swing_trading_assistant.workflows.paper_execution import PaperExecutionWorkflow

    class CapturingWorkflow(PaperExecutionWorkflow):
        def reconcile(self, **values):
            result = super().reconcile(**values)
            self.latest = result.execution
            return result

    events: list[str] = []
    plan = _plan()
    initial = new_paper_exit(plan)
    exit_work = PaperExitRecoveryWork(
        plan=plan, previous_exit=initial,
        transition=PaperExitTransition(initial), exit_event_version=1,
    )
    facts = _exit_facts(_stable_exit_work(plan))
    facts = replace(facts, observation=replace(
        facts.observation, confirmed_protective_quantity=0, confirmed_stop=None,
        aggregate_open_sell_quantity=0, broker_available_long_quantity=plan.quantity,
    ), broker_snapshot=replace(
        facts.broker_snapshot, aggregate_open_sell_quantity=0,
        available_long_quantity=plan.quantity,
    ))
    submitted = replace(
        new_paper_execution(plan), state=PaperExecutionState.SUBMITTED,
        submission_requested=True, broker_order_id="11111111-1111-4111-8111-111111111111",
    )
    broker = EntryBroker(events)
    broker.lookup_order = _alpaca_order(submitted, status="filled", filled=str(plan.quantity))
    workflow = CapturingWorkflow(
        journal=EntryJournal(events), broker=broker, quote_source=FakeQuoteSource(events),
    )
    for execution in (submitted, None):
        if execution is None:
            execution = workflow.latest
        runtime, _ = _runtime(
            events, exit_batch=PaperExitRecoveryBatch((exit_work,)), exit_facts=facts,
            preflight=_preflight(
                candidate_plan=None, reconciliation_clear=False, bootstrap_clear=False,
                data_eligible=False, cash_eligible=False, exposure_eligible=False,
                research_eligible=False, event_eligible=False,
            ),
            recovery=(PaperExecutionWork(plan, execution),),
        )
        report = run_worker_cycle(
            settings=_settings(provider=True, paper=True),
            factory=FakeFactory(paper=replace(runtime, execution_workflow=workflow)), now=NOW,
        )
        assert not report.claimed_new_intent and not report.submission_attempted
        assert workflow.latest.protected_quantity == plan.quantity
    assert len(broker.submissions) == 1
    assert broker.submissions[0].side is PaperOrderSide.SELL
    assert broker.submissions[0].quantity == plan.quantity
    assert broker.submissions[0].stop_price == plan.initial_stop
    assert events.index("journal:transition:FILLED") < events.index("broker:submit:sell")
    assert not any(event == "broker:submit:buy" or event.startswith("quote:") for event in events)


@pytest.mark.parametrize("failure", [
    None, "missing_stop", "wrong_stop", "position_mismatch", "emergency",
    "pending", "quarantine", "journal_failure", "stale_clock", "next_open",
])
def test_closed_session_supervision_is_broker_only_and_never_dispatches(
    failure: str | None,
) -> None:
    events: list[str] = []
    work = _stable_exit_work(_plan())
    open_facts = _exit_facts(work)
    facts = PaperExitClosedSessionFacts(
        setup_key=work.plan.setup_key,
        plan_decision_hash=work.plan.decision_hash,
        entry_client_order_id=work.exit.entry_client_order_id,
        broker_snapshot=replace(open_facts.broker_snapshot, regular_session_open=False),
        clock_observed_at=NOW,
        next_open=NOW + timedelta(hours=20),
        entry_fills=work.exit.frozen_entry_fills,
        confirmed_protective_quantity=work.plan.quantity,
        confirmed_stop=work.plan.initial_stop,
        emergency_exit_required=False,
        collection_started_at=NOW,
        collection_started_monotonic=worker_module.time.monotonic(),
        collection_completed_monotonic=worker_module.time.monotonic(),
    )
    if failure == "missing_stop":
        facts = replace(facts, confirmed_stop=None, confirmed_protective_quantity=0)
    elif failure == "wrong_stop":
        facts = replace(facts, confirmed_stop=work.plan.initial_stop - 1)
    elif failure == "position_mismatch":
        facts = replace(facts, broker_snapshot=replace(facts.broker_snapshot, position_quantity=1))
    elif failure == "emergency":
        facts = replace(facts, emergency_exit_required=True)
    elif failure in {"pending", "quarantine"}:
        exit = replace(work.exit, phase=(
            PaperExitPhase.FULL_EXIT_PENDING if failure == "pending" else PaperExitPhase.QUARANTINED
        ))
        work = replace(work, previous_exit=exit, transition=PaperExitTransition(exit))
    elif failure == "stale_clock":
        facts = replace(facts, clock_observed_at=NOW - timedelta(seconds=6))
    elif failure == "next_open":
        facts = replace(facts, next_open=NOW)
    runtime, _ = _runtime(events, exit_batch=PaperExitRecoveryBatch((work,)), exit_facts=facts)
    application = runtime.exit_application_workflow
    assert isinstance(application, FakeExitApplication)
    if failure == "journal_failure":
        application.observation_codes = ("ORDER_OWNERSHIP_MISMATCH",)
    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime), now=NOW, clock=lambda: NOW,
    )
    assert not report.submission_attempted
    assert "exit-apply" not in events and "exit-recover" not in events
    if failure is None:
        assert "exit-journal-observations" in events
        assert report.status == WorkerCycleStatus.IDLE
    else:
        assert report.status == WorkerCycleStatus.BLOCKED


def test_module_entrypoint_uses_canonical_closed_fact_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    work = _stable_exit_work(_plan())
    facts = PaperExitClosedSessionFacts(
        setup_key=work.plan.setup_key,
        plan_decision_hash=work.plan.decision_hash,
        entry_client_order_id=work.exit.entry_client_order_id,
        broker_snapshot=replace(_exit_facts(work).broker_snapshot, regular_session_open=False),
        clock_observed_at=NOW,
        next_open=NOW + timedelta(hours=20),
        entry_fills=work.exit.frozen_entry_fills,
        confirmed_protective_quantity=work.plan.quantity,
        confirmed_stop=work.plan.initial_stop,
        emergency_exit_required=False,
        collection_started_at=NOW,
        collection_started_monotonic=worker_module.time.monotonic(),
        collection_completed_monotonic=worker_module.time.monotonic(),
    )
    runtime, _ = _runtime(events, exit_batch=PaperExitRecoveryBatch((work,)), exit_facts=facts)
    emitted: list[str] = []

    recorders: list[object] = []

    def one_cycle(
        *, settings: Settings, factory: FakeFactory, quote_skip_recorder: object = None,
    ) -> None:
        # W-17: the entrypoint wires the durable skip recorder (flag default on); the
        # harness keeps the cycle hermetic and does not pass it on to the database.
        recorders.append(quote_skip_recorder)
        run_worker_loop(
            settings=settings, factory=factory, clock=lambda: NOW,
            emit=emitted.append, max_cycles=1,
        )

    def forbid_unbounded_loop(_: float) -> None:
        raise AssertionError("The module entrypoint bypassed the canonical one-cycle harness.")

    monkeypatch.setattr(worker_module, "run_worker_loop", one_cycle)
    monkeypatch.setattr(worker_module.time, "sleep", forbid_unbounded_loop)
    monkeypatch.setattr(Settings, "from_env", lambda: _settings(provider=True, paper=True))
    monkeypatch.setattr(
        "swing_trading_assistant.plan_only_runtime.DefaultWorkerRuntimeFactory",
        lambda: FakeFactory(paper=runtime),
    )
    # Executes the same __main__ branch as `python -m ...worker`; no network,
    # sleeps, or open-ended worker loop are permitted by the harness.
    with pytest.warns(RuntimeWarning, match="found in sys.modules"):
        runpy.run_module("swing_trading_assistant.worker", run_name="__main__", alter_sys=True)
    reports = [json.loads(line) for line in emitted if "event_type" not in json.loads(line)]
    assert len(reports) == 1
    report = reports[0]
    assert report["status"] == "IDLE"
    assert report["exit_application_statuses"] == ["APPLIED"]
    assert not report["submission_attempted"]
    assert "exit-journal-observations" in events
    assert "exit-apply" not in events and "exit-recover" not in events
    assert [type(item).__name__ for item in recorders] == ["PostgresQuoteSkipRecorder"]


@pytest.mark.parametrize("failure", [
    None, "legacy", "slow", "expired", "open", "future", "backward",
    "wall_jump", "nonfinite", "clock_expired", "pending_mutation", "emergency_mutation",
    "journal_delay",
])
@pytest.mark.parametrize("emit_fails", [False, True])
def test_closed_proof_uses_per_holding_lifetime_and_current_local_state(
    monkeypatch: pytest.MonkeyPatch, failure: str | None, emit_fails: bool,
) -> None:
    # Sept 15 reproducer: prior holdings took 4.638231s; this collection 364.818ms.
    events: list[str] = []
    work = _stable_exit_work(_plan())
    start = NOW + timedelta(seconds=4.638231)
    completed = NOW + timedelta(seconds=5.003049)
    mono_start = 100.0
    mono_completed = 100.364818
    current = [completed, mono_completed]
    facts = PaperExitClosedSessionFacts(
        setup_key=work.plan.setup_key, plan_decision_hash=work.plan.decision_hash,
        entry_client_order_id=work.exit.entry_client_order_id,
        broker_snapshot=replace(_exit_facts(work).broker_snapshot,
                                observed_at=completed, regular_session_open=False),
        clock_observed_at=completed, next_open=completed + timedelta(hours=20),
        entry_fills=work.exit.frozen_entry_fills,
        confirmed_protective_quantity=work.plan.quantity,
        confirmed_stop=work.plan.initial_stop, emergency_exit_required=False,
        collection_started_at=start, collection_started_monotonic=mono_start,
        collection_completed_monotonic=mono_completed,
    )
    if failure == "legacy":
        facts = replace(facts, collection_started_at=None)
    elif failure == "slow":
        facts = replace(facts, collection_started_at=start - timedelta(seconds=5),
                        collection_started_monotonic=95.0)
    elif failure == "expired":
        current[:] = [start + timedelta(seconds=5), 105.0]
    elif failure == "open":
        facts = replace(facts, next_open=completed)
    elif failure == "future":
        facts = replace(facts, collection_completed_monotonic=101.0)
    elif failure == "backward":
        current[:] = [start - timedelta(seconds=1), mono_completed]
    elif failure == "wall_jump":
        current[:] = [completed + timedelta(seconds=1), mono_completed]
    elif failure == "nonfinite":
        facts = replace(facts, collection_started_monotonic=float("nan"))
    elif failure == "clock_expired":
        facts = replace(facts, clock_observed_at=completed - timedelta(seconds=5))
    runtime, _ = _runtime(events, exit_batch=PaperExitRecoveryBatch((work,)), exit_facts=facts)
    if failure == "pending_mutation":
        recovery = runtime.exit_recovery
        original = recovery.recoverable_exit_work
        count = [0]

        def changed_work(*, now: datetime) -> PaperExitRecoveryBatch:
            count[0] += 1
            batch = original(now=now)
            if count[0] == 1:
                return batch
            changed = replace(work.exit, discrepancy_codes=("CHANGED",))
            return PaperExitRecoveryBatch((replace(
                work, transition=PaperExitTransition(changed)),))

        monkeypatch.setattr(recovery, "recoverable_exit_work", changed_work)
    elif failure == "emergency_mutation":
        monkeypatch.setattr(runtime.exit_observations, "closed_emergency_clear", lambda **_: False)
    elif failure == "journal_delay":
        def delayed_journal(**_: object) -> tuple[str, ...]:
            current[:] = [start + timedelta(seconds=5), 105.0]
            return ()

        monkeypatch.setattr(runtime.exit_application_workflow,
                            "record_broker_observations", delayed_journal)
    monkeypatch.setattr(worker_module.time, "monotonic", lambda: current[1])
    lines = []

    def emit(line: str) -> None:
        lines.append(line)
        if emit_fails:
            raise OSError("logging destination unavailable")

    with worker_module.diagnostics.cycle(emit):
        report = run_worker_cycle(
            settings=_settings(provider=True, paper=True), factory=FakeFactory(paper=runtime),
            now=NOW, clock=lambda: current[0],
        )
    assert not report.submission_attempted
    assert "exit-apply" not in events and "exit-recover" not in events
    expected_status = WorkerCycleStatus.IDLE if failure is None else WorkerCycleStatus.BLOCKED
    assert report.status == expected_status

    assert events.count("exit-observe") == (2 if failure == "expired" else 1)
    expected_reason = {
        "legacy": "CLOSED_TIMING_MISSING",
        "slow": "CLOSED_COLLECTION_WALL_EXPIRED",
        "expired": "CLOSED_CONSUME_MONOTONIC_EXPIRED",
        "open": "CLOSED_NEXT_OPEN_REACHED",
        "future": "CLOSED_MONOTONIC_ORDER_INVALID",
        "backward": "CLOSED_WALL_ORDER_INVALID",
        "wall_jump": "CLOSED_CONSUME_CLOCK_SKEW",
        "nonfinite": "CLOSED_MONOTONIC_INVALID",
        "clock_expired": "CLOSED_BROKER_CLOCK_AGE_INVALID",
        "pending_mutation": "CLOSED_LOCAL_STATE_CHANGED",
        "emergency_mutation": "CLOSED_EMERGENCY_RECHECK_FAILED",
        "journal_delay": "CLOSED_CONSUME_MONOTONIC_EXPIRED",
    }.get(failure)
    records = [json.loads(line) for line in lines]
    failures = [r for r in records if r.get("reason", "").startswith("CLOSED_")]
    if expected_reason is None:
        assert failures == []
    else:
        assert len(failures) == (2 if failure == "expired" else 1)
        diagnostic = failures[0]
        assert diagnostic["reason"] == expected_reason
        assert diagnostic["symbol"] == work.plan.symbol
        assert diagnostic["stage"] == (
            "closed_post_journal" if failure == "journal_delay" else "closed_pre_journal"
        )
        if failure == "journal_delay":
            assert diagnostic["consume_age_ms"] == 5000
            assert diagnostic["collection_ms"] == pytest.approx(364.818)
            assert diagnostic["after_collection_ms"] == pytest.approx(4635.182)
        from scripts.cloud_healthcheck import sanitize_execution_diagnostic

        assert sanitize_execution_diagnostic(diagnostic) is not None


def test_exit_supervision_accepts_facts_received_after_cycle_start() -> None:
    events: list[str] = []
    plan = _plan()
    exit_work = _stable_exit_work(plan)
    received_at = NOW + timedelta(seconds=2)
    runtime, _ = _runtime(
        events,
        exit_batch=PaperExitRecoveryBatch((exit_work,)),
        exit_facts=_exit_facts(exit_work, observed_at=received_at),
    )

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )

    exit_application = runtime.exit_application_workflow
    assert isinstance(exit_application, FakeExitApplication)
    assert exit_application.applied_at == received_at
    assert report.recovered_exits == 1
    assert "EXIT_FACTS_INCOMPLETE_OR_STALE" not in report.reason_codes


def test_ps_015_stable_exit_is_observed_before_a_new_entry_claim() -> None:
    events: list[str] = []
    exit_plan = _plan()
    plan = replace(
        exit_plan,
        setup_key="champion:new-entry-after-stable-exit",
        decision_hash="d" * 64,
    )
    exit_work = _stable_exit_work(exit_plan)
    execution = new_paper_execution(plan)
    submitted = replace(
        execution,
        state=PaperExecutionState.SUBMITTED,
        submission_requested=True,
        broker_order_id="11111111-1111-4111-8111-111111111111",
    )
    activation = ActivationObservation(
        source="ALPACA_MARKET_DATA",
        symbol=plan.symbol,
        feed="iex",
        observed_at=NOW,
        last_trade=Decimal("99.50"),
        bid=Decimal("99.45"),
        ask=Decimal("99.55"),
        last_trade_at=NOW,
        quote_at=NOW,
        regular_session_open=True,
        quote_conditions=("R",),
        trade_conditions=("@",),
    )
    runtime, _ = _runtime(
        events,
        preflight=_preflight(candidate_plan=plan),
        exit_batch=PaperExitRecoveryBatch((exit_work,)),
        exit_facts=_exit_facts(exit_work),
        claimed=PaperExecutionWork(
            plan,
            execution,
            activation_observation=activation,
        ),
        activate_result=_workflow_result(
            submitted,
            broker_calls=1,
            entry_submission_attempted=True,
        ),
    )

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )

    assert events == [
        "recovery",
        "exit-recovery",
        "exit-observe",
        "exit-journal-observations",
        "exit-apply",
        "preflight",
        "recovery",
        "claim",
        "exit-init",
        "activate",
    ]
    assert report.status == WorkerCycleStatus.PAPER_CYCLE_COMPLETE
    assert report.recovered_exits == 1
    assert report.exit_states == (PaperExitPhase.INITIAL_PROTECTION.value,)


def test_exit_owner_prevents_legacy_entry_reconciliation_of_exit_orders() -> None:
    events: list[str] = []
    plan = _plan()
    exit_work = _stable_exit_work(plan)
    legacy_execution = replace(
        new_paper_execution(plan),
        state=PaperExecutionState.SUBMITTED,
        submission_requested=True,
        broker_order_id="11111111-1111-4111-8111-111111111111",
    )
    runtime, _ = _runtime(
        events,
        exit_batch=PaperExitRecoveryBatch((exit_work,)),
        exit_facts=_exit_facts(exit_work),
        recovery=(PaperExecutionWork(plan, legacy_execution),),
    )

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )

    assert events == [
        "recovery",
        "exit-recovery",
        "exit-recovery",
        "exit-observe",
        "exit-journal-observations",
        "exit-apply",
        "preflight",
        "recovery",
        "exit-init",
        "claim",
    ]
    assert "reconcile" not in events
    assert "recover-dispatch" not in events
    assert report.status == WorkerCycleStatus.IDLE
    assert report.reason_codes == ("NO_TRIGGERED_PLAN",)


def test_initialized_awaiting_exit_keeps_partial_fill_under_entry_owner() -> None:
    events: list[str] = []
    plan = _plan()
    exit_work = _awaiting_exit_work(plan)
    partially_filled = replace(
        new_paper_execution(plan),
        state=PaperExecutionState.PARTIALLY_FILLED,
        submission_requested=True,
        broker_order_id="11111111-1111-4111-8111-111111111111",
        filled_quantity=1,
    )
    protected = replace(partially_filled, protected_quantity=1)
    runtime, _ = _runtime(
        events,
        exit_batch=PaperExitRecoveryBatch((exit_work,)),
        exit_facts=_partial_fill_exit_facts(exit_work),
        recovery=(PaperExecutionWork(plan, partially_filled),),
        reconcile_result=_workflow_result(protected),
    )

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )

    assert events == [
        "recovery",
        "exit-recovery",
        "reconcile",
        "exit-recovery",
        "exit-observe",
        "exit-journal-observations",
        "exit-apply",
        "preflight",
        "recovery",
        "exit-init",
    ]
    assert report.status == WorkerCycleStatus.BLOCKED
    assert report.claimed_new_intent is False


def test_ps_015_pending_exit_chain_recovers_and_blocks_new_entry() -> None:
    events: list[str] = []
    plan = _plan()
    exit_work = _pending_exit_work(plan)
    legacy_execution = replace(
        new_paper_execution(plan),
        state=PaperExecutionState.FILLED,
        submission_requested=True,
        broker_order_id="11111111-1111-4111-8111-111111111111",
        filled_quantity=plan.quantity,
        protected_quantity=plan.quantity,
    )
    runtime, _ = _runtime(
        events,
        exit_batch=PaperExitRecoveryBatch((exit_work,)),
        exit_facts=_exit_facts(exit_work),
        recovery=(PaperExecutionWork(plan, legacy_execution),),
    )

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )

    assert events == [
        "recovery",
        "exit-recovery",
        "exit-observe",
        "exit-journal-observations",
        "exit-recover",
        "preflight",
        "recovery",
        "exit-init",
    ]
    assert "reconcile" not in events
    assert "recover-dispatch" not in events
    assert report.status == WorkerCycleStatus.BLOCKED
    assert report.reason_codes == ("EXISTING_EXIT_ACTION_CHAIN_ADVANCED",)
    assert report.claimed_new_intent is False
    assert report.exit_broker_calls == 1


def test_ps_015_stale_exit_facts_fail_closed_before_application_or_claim() -> None:
    events: list[str] = []
    plan = _plan()
    exit_work = _stable_exit_work(plan)
    runtime, _ = _runtime(
        events,
        exit_batch=PaperExitRecoveryBatch((exit_work,)),
        exit_facts=_exit_facts(
            exit_work,
            observed_at=NOW - MAX_EXIT_FACT_TEST_AGE,
        ),
    )

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )

    assert events == [
        "recovery",
        "exit-recovery",
        "exit-observe",
        "preflight",
        "recovery",
    ]
    assert report.status == WorkerCycleStatus.BLOCKED
    assert report.reason_codes == ("EXIT_FACTS_INCOMPLETE_OR_STALE",)
    assert report.claimed_new_intent is False


def test_outstanding_dispatch_blocks_before_workflow_or_new_claim() -> None:
    events: list[str] = []
    plan = _plan()
    work = PaperExecutionWork(plan, new_paper_execution(plan))
    runtime, _ = _runtime(
        events,
        recovery_batch=PaperRecoveryBatch(
            work_items=(work,),
            outstanding_dispatch_count=1,
            blocked_dispatch_count=1,
        ),
    )

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )

    assert events == ["recovery", "exit-recovery", "preflight", "recovery", "exit-init"]
    assert report.status == WorkerCycleStatus.BLOCKED
    assert report.reason_codes == ("UNSUPPORTED_OUTSTANDING_DISPATCH_BLOCKED",)
    assert report.claimed_new_intent is False


def test_worker_routes_recoverable_entry_dispatch_to_lookup_workflow() -> None:
    events: list[str] = []
    plan = _plan()
    pending = replace(
        new_paper_execution(plan),
        state=PaperExecutionState.SUBMISSION_PENDING,
        submission_requested=True,
    )
    submitted = replace(
        pending,
        state=PaperExecutionState.SUBMITTED,
        broker_order_id="11111111-1111-4111-8111-111111111111",
    )
    dispatch = JournaledDispatch(
        "persisted-entry",
        ExecutionCommand(
            CommandKind.SUBMIT_ENTRY,
            f"paper-entry:{plan.decision_hash}",
            plan.quantity,
            maximum_limit_price=plan.maximum_entry,
            order_type="LIMIT",
            time_in_force="DAY",
        ),
        False,
        True,
        True,
        True,
        requires_lookup=True,
    )
    work = PaperExecutionWork(
        plan,
        pending,
        recovery_dispatches=(dispatch,),
    )
    runtime, _ = _runtime(
        events,
        recovery_batch=PaperRecoveryBatch(
            work_items=(work,),
            outstanding_dispatch_count=1,
            requires_lookup_count=1,
        ),
        reconcile_result=_workflow_result(submitted),
    )

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )

    assert events == [
        "recovery",
        "exit-recovery",
        "preflight",
        "recovery",
        "exit-init",
        "recover-dispatch",
    ]
    assert report.status == WorkerCycleStatus.RECOVERY_COMPLETE
    assert report.claimed_new_intent is False


def test_uncertain_recovery_blocks_and_is_never_activated_as_new() -> None:
    events: list[str] = []
    plan = _plan()
    uncertain = replace(
        new_paper_execution(plan),
        state=PaperExecutionState.SUBMISSION_UNCERTAIN,
        submission_requested=True,
    )
    work = PaperExecutionWork(plan, uncertain)
    runtime, _ = _runtime(
        events,
        recovery=(work,),
        reconcile_result=_workflow_result(uncertain, clean=False, broker_calls=1),
    )

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )

    assert events == [
        "recovery",
        "exit-recovery",
        "preflight",
        "recovery",
        "exit-init",
        "reconcile",
    ]
    assert report.status == WorkerCycleStatus.BLOCKED
    assert report.reason_codes == ("EXISTING_INTENT_REQUIRES_ATTENTION",)
    assert report.submission_attempted is False


def test_clear_cycle_claims_after_preflight_and_recovery_then_activates_once() -> None:
    events: list[str] = []
    plan = _plan()
    work = PaperExecutionWork(plan, new_paper_execution(plan))
    submitted = replace(
        work.execution,
        state=PaperExecutionState.SUBMITTED,
        submission_requested=True,
        broker_order_id="11111111-1111-4111-8111-111111111111",
    )
    observation = ActivationObservation(
        source="ALPACA_MARKET_DATA",
        symbol=plan.symbol,
        feed="iex",
        observed_at=NOW + timedelta(seconds=2),
        last_trade=Decimal("99.50"),
        bid=Decimal("99.45"),
        ask=Decimal("99.55"),
        last_trade_at=NOW + timedelta(seconds=1.9),
        quote_at=NOW + timedelta(seconds=1.9),
        regular_session_open=True,
        quote_conditions=("R",),
        trade_conditions=("@",),
    )
    triggered_work = PaperExecutionWork(plan, work.execution, activation_observation=observation)
    runtime, claims = _runtime(
        events,
        claimed=triggered_work,
        activate_result=_workflow_result(
            submitted, broker_calls=1, entry_submission_attempted=True
        ),
    )
    factory = FakeFactory(paper=runtime)

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True), factory=factory, now=NOW
    )

    assert events == [
        "recovery",
        "exit-recovery",
        "preflight",
        "recovery",
        "claim",
        "exit-init",
        "activate",
    ]
    assert claims.account == _account()
    assert claims.checkpoint_id == CHECKPOINT_ID
    assert claims.candidate_plan == plan
    assert claims.submission_enabled is True
    assert report.status == WorkerCycleStatus.PAPER_CYCLE_COMPLETE
    assert report.submission_attempted is True
    workflow = runtime.execution_workflow
    assert isinstance(workflow, FakeExecutionWorkflow)
    assert workflow.activated_at == NOW + timedelta(seconds=2)


def test_ps_022_claim_is_not_activated_when_exit_initialization_fails() -> None:
    class FailingExitInitializer:
        def initialize_exit(self, **values: object) -> object:
            events.append("exit-init-failed")
            raise RuntimeError("database details must stay redacted")

    events: list[str] = []
    plan = _plan()
    execution = new_paper_execution(plan)
    activation = ActivationObservation(
        source="ALPACA_MARKET_DATA",
        symbol=plan.symbol,
        feed="iex",
        observed_at=NOW,
        last_trade=Decimal("99.50"),
        bid=Decimal("99.45"),
        ask=Decimal("99.55"),
        last_trade_at=NOW,
        quote_at=NOW,
        regular_session_open=True,
        quote_conditions=("R",),
        trade_conditions=("@",),
    )
    runtime, _ = _runtime(
        events,
        claimed=PaperExecutionWork(
            plan,
            execution,
            activation_observation=activation,
        ),
    )
    runtime = replace(runtime, exit_initializer=FailingExitInitializer())

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )

    assert events == [
        "recovery",
        "exit-recovery",
        "preflight",
        "recovery",
        "claim",
        "exit-init-failed",
    ]
    assert report.status == WorkerCycleStatus.FAILED_CLOSED
    assert report.submission_attempted is False
    assert report.reason_codes == ("WORKER_CYCLE_FAILED",)


def test_ps_022_legacy_recovered_entry_is_initialized_before_reconcile() -> None:
    events: list[str] = []
    plan = _plan()
    execution = replace(
        new_paper_execution(plan),
        state=PaperExecutionState.SUBMITTED,
        submission_requested=True,
        broker_order_id="11111111-1111-4111-8111-111111111111",
    )
    runtime, _ = _runtime(
        events,
        recovery=(PaperExecutionWork(plan, execution),),
        reconcile_result=_workflow_result(execution),
    )

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )

    assert events.index("exit-init") < events.index("reconcile")
    assert report.status == WorkerCycleStatus.RECOVERY_COMPLETE


def test_worker_rechecks_account_capacity_before_activation() -> None:
    events: list[str] = []
    plan = _plan()
    work = PaperExecutionWork(plan, new_paper_execution(plan))
    account = _account(capacity=Decimal("1"))
    runtime, _ = _runtime(events, preflight=_preflight(account=account), claimed=work)

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )

    assert events == [
        "recovery",
        "exit-recovery",
        "preflight",
        "recovery",
        "claim",
        "exit-init",
    ]
    assert report.status == WorkerCycleStatus.FAILED_CLOSED
    assert report.reason_codes == ("CLAIM_SOURCE_ACCOUNT_POLICY_VIOLATION",)
    assert report.submission_attempted is False


def test_loop_emits_only_sanitized_failure_codes() -> None:
    class SecretFailureFactory(FakeFactory):
        def create_plan_only(self, settings: Settings) -> FakePlanOnly:
            raise RuntimeError("credential=do-not-emit")

    emitted: list[str] = []
    run_worker_loop(
        settings=_settings(provider=True),
        factory=SecretFailureFactory(),
        clock=lambda: NOW,
        emit=emitted.append,
        max_cycles=1,
    )

    assert "do-not-emit" not in "".join(emitted)
    reports = [json.loads(line) for line in emitted if "event_type" not in json.loads(line)]
    assert reports[0]["reason_codes"] == ["WORKER_CYCLE_FAILED"]


def test_loop_closes_long_lived_factory_only_after_final_cycle() -> None:
    class ClosableFactory(FakeFactory):
        def __init__(self) -> None:
            super().__init__()
            self.closed = 0

        def close(self) -> None:
            self.closed += 1

    factory = ClosableFactory()
    emitted: list[str] = []

    run_worker_loop(
        settings=_settings(),
        factory=factory,
        clock=lambda: NOW,
        sleep=lambda _: None,
        emit=emitted.append,
        max_cycles=2,
    )

    assert len([line for line in emitted if "event_type" not in json.loads(line)]) == 2
    assert factory.closed == 1


def test_naive_cycle_timestamp_fails_closed_without_constructing_runtime() -> None:
    factory = FakeFactory()

    report = run_worker_cycle(
        settings=_settings(), factory=factory, now=datetime(2025, 3, 10, 14, 0)
    )

    assert report.status == WorkerCycleStatus.FAILED_CLOSED
    assert factory.create_plan_only_calls == 0
    assert factory.create_paper_calls == 0


@pytest.mark.parametrize("own_observed", [False, True])
@pytest.mark.parametrize("lookup_only", [False, True])
@pytest.mark.parametrize("condition", ["stable", "unavailable", "stale", "pending", "advanced",
                                       "own_quarantine", "own_dispatch"])
def test_unsent_recovery_waits_for_other_exit_protection(condition, lookup_only, own_observed):
    from swing_trading_assistant.workflows.paper_execution import _recovery_submission_allowed

    events = []
    plan = _plan()
    pristine = new_paper_exit(plan)
    if own_observed:
        # W-40: as live exit supervision leaves the placeholder (2026-12-09 CTAS).
        pristine = replace(pristine, last_broker_position_quantity=0,
                           last_observed_at=NOW - timedelta(seconds=30),
                           observation_evidence_version=1)
    own = PaperExitRecoveryWork(plan, pristine, PaperExitTransition(pristine))
    if condition == "own_quarantine":
        quarantined = replace(pristine, phase=PaperExitPhase.QUARANTINED,
                              discrepancy_codes=("UNVERIFIED",))
        own = PaperExitRecoveryWork(plan, pristine, PaperExitTransition(quarantined))
    elif condition == "own_dispatch":
        own = _pending_exit_work(plan)
    other_plan = replace(plan, decision_hash="b" * 64, symbol="XOM", setup_key="other-position")
    other = (_pending_exit_work(other_plan) if condition == "advanced"
             else _stable_exit_work(other_plan))
    facts = _exit_facts(other)
    if condition == "pending":
        facts = replace(facts, observation=replace(facts.observation,
                                                  confirmed_protective_quantity=0))
    elif condition == "stale":
        facts = _exit_facts(other, observed_at=NOW - timedelta(minutes=2))

    class Observations:
        def facts_for_exit(self, *, plan, **kwargs):
            if plan == own.plan or condition == "unavailable":
                return None
            return facts

    pending = replace(new_paper_execution(plan), state=PaperExecutionState.SUBMISSION_PENDING,
                      submission_requested=True)
    dispatch = JournaledDispatch(
        "persisted-entry", ExecutionCommand(
            CommandKind.SUBMIT_ENTRY, f"paper-entry:{plan.decision_hash}", plan.quantity,
            maximum_limit_price=plan.maximum_entry, order_type="LIMIT", time_in_force="DAY",
        ), not lookup_only, True, True, True, requires_lookup=lookup_only,
    )
    work = PaperExecutionWork(plan, pending, recovery_dispatches=(dispatch,))
    runtime, _ = _runtime(
        events, preflight=_preflight(candidate_plan=None),
        recovery_batch=PaperRecoveryBatch(
            work_items=(work,), outstanding_dispatch_count=1,
            pending_dispatch_count=int(not lookup_only), requires_lookup_count=int(lookup_only),
        ), exit_batch=PaperExitRecoveryBatch((own, other)),
    )

    class RecoveryPreflight:
        def run_recovery_preflight(self, *, plan, now):
            return _preflight(candidate_plan=plan)

    class Execution:
        calls = []

        def recover_entry_dispatches(self, **values):
            self.calls.append(values)
            allowed = not lookup_only and _recovery_submission_allowed(values["gates"])
            return _workflow_result(pending, entry_submission_attempted=allowed)

    execution = Execution()
    runtime = replace(runtime, entry_recovery_preflight=RecoveryPreflight(),
                      exit_observations=Observations(), execution_workflow=execution)
    report = run_worker_cycle(settings=_settings(provider=True, paper=True),
                              factory=FakeFactory(paper=runtime), now=NOW)
    # Exposure-bearing own exits take ownership and cannot enter submission recovery.
    if condition == "own_dispatch":
        assert not execution.calls
    else:
        assert len(execution.calls) == 1
        assert report.submission_attempted == (condition == "stable" and not lookup_only)
        if condition != "stable" and not lookup_only:
            assert "OTHER_EXIT_REQUIRES_ATTENTION" in report.reason_codes


def _observed_placeholder_work(plan: PaperTradePlan) -> PaperExitRecoveryWork:
    """W-40: a pre-entry placeholder as live exit supervision leaves it."""
    observed = replace(new_paper_exit(plan), last_broker_position_quantity=0,
                       last_observed_at=NOW - timedelta(seconds=30),
                       observation_evidence_version=1)
    return PaperExitRecoveryWork(plan, observed, PaperExitTransition(observed))


def _zero_exposure_facts(work: PaperExitRecoveryWork) -> PaperExitCycleFacts:
    """Complete, current facts for a never-sent entry: no fill, no position, no orders."""
    facts = _exit_facts(work)
    return replace(
        facts,
        observation=replace(
            facts.observation, entry_intent_status=EntryIntentStatus.WORKING, entry_fills=(),
            broker_position_quantity=0, broker_available_long_quantity=0,
            aggregate_open_sell_quantity=0, confirmed_protective_quantity=0,
            confirmed_stop=None, holding_day=0,
        ),
        broker_snapshot=replace(facts.broker_snapshot, position_quantity=0,
                                available_long_quantity=0, aggregate_open_sell_quantity=0),
    )


def _unsent_entry_work(plan: PaperTradePlan) -> PaperExecutionWork:
    pending = replace(new_paper_execution(plan), state=PaperExecutionState.SUBMISSION_PENDING,
                      submission_requested=True)
    dispatch = JournaledDispatch(
        f"persisted-entry-{plan.decision_hash[:8]}", ExecutionCommand(
            CommandKind.SUBMIT_ENTRY, f"paper-entry:{plan.decision_hash}", plan.quantity,
            maximum_limit_price=plan.maximum_entry, order_type="LIMIT", time_in_force="DAY",
        ), True, True, True, True,
    )
    return PaperExecutionWork(plan, pending, recovery_dispatches=(dispatch,))


def _run_unsent_recovery_cycle(monkeypatch, *, exits, facts_by_plan, entries):
    """One PAPER cycle; returns (report, exit supervision result, recovery calls)."""
    from swing_trading_assistant.workflows.paper_execution import _recovery_submission_allowed

    events: list[str] = []
    runtime, _ = _runtime(
        events, preflight=_preflight(candidate_plan=None),
        recovery_batch=PaperRecoveryBatch(
            work_items=tuple(entries), outstanding_dispatch_count=len(entries),
            pending_dispatch_count=len(entries), requires_lookup_count=0,
        ), exit_batch=PaperExitRecoveryBatch(tuple(exits)),
    )

    class Observations:
        def facts_for_exit(self, *, plan, **kwargs):
            return facts_by_plan.get(plan.decision_hash)

    class RecoveryPreflight:
        def run_recovery_preflight(self, *, plan, now):
            return _preflight(candidate_plan=plan)

    class Execution:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def recover_entry_dispatches(self, **values):
            self.calls.append(values)
            allowed = _recovery_submission_allowed(values["gates"])
            return _workflow_result(values["execution"], entry_submission_attempted=allowed)

    supervised = []
    original = worker_module._run_exit_supervision

    def spy(**values):
        result = original(**values)
        supervised.append(result)
        return result

    monkeypatch.setattr(worker_module, "_run_exit_supervision", spy)
    execution = Execution()
    runtime = replace(runtime, entry_recovery_preflight=RecoveryPreflight(),
                      exit_observations=Observations(), execution_workflow=execution)
    report = run_worker_cycle(settings=_settings(provider=True, paper=True),
                              factory=FakeFactory(paper=runtime), now=NOW)
    assert len(supervised) == 1
    return report, supervised[0], execution.calls


@pytest.mark.parametrize("other_condition", ["stable", "advanced"])
def test_w41_observed_placeholder_with_exit_facts_is_clean_after_apply(
    monkeypatch, other_condition,
):
    """W-40 post-apply branch: the plan's own observed placeholder has facts."""
    plan = _plan()
    own = _observed_placeholder_work(plan)
    other_plan = replace(plan, decision_hash="b" * 64, symbol="XOM", setup_key="other-position")
    other = (_stable_exit_work(other_plan) if other_condition == "stable"
             else _pending_exit_work(other_plan))
    report, supervised, calls = _run_unsent_recovery_cycle(
        monkeypatch, exits=(own, other),
        facts_by_plan={plan.decision_hash: _zero_exposure_facts(own),
                       other_plan.decision_hash: _exit_facts(other)},
        entries=(_unsent_entry_work(plan),),
    )

    assert supervised.clean_entry_placeholder_hashes == (plan.decision_hash,)
    assert len(calls) == 1
    assert calls[0]["gates"].exposure_eligible is (other_condition == "stable")
    if other_condition == "stable":
        # Only the plan's own clean placeholder is unstable (it awaits its
        # entry), so recovery may submit: the W-40 clean-placeholder rule.
        assert supervised.stable is False
        assert supervised.unstable_plan_decision_hashes == (plan.decision_hash,)
        assert supervised.application_statuses == ("APPLIED", "APPLIED")
        assert report.submission_attempted is True
        assert "OTHER_EXIT_REQUIRES_ATTENTION" not in report.reason_codes
    else:
        assert report.submission_attempted is False
        assert "OTHER_EXIT_REQUIRES_ATTENTION" in report.reason_codes


def test_w41_two_concurrent_unsent_plans_block_each_other(monkeypatch):
    """Each unsent plan's placeholder is another plan's unstable exit."""
    plan = _plan()
    second = replace(plan, decision_hash="b" * 64, symbol="XOM", setup_key="second-entry")
    first_exit, second_exit = _observed_placeholder_work(plan), _observed_placeholder_work(second)
    report, supervised, calls = _run_unsent_recovery_cycle(
        monkeypatch, exits=(first_exit, second_exit),
        facts_by_plan={plan.decision_hash: _zero_exposure_facts(first_exit),
                       second.decision_hash: _zero_exposure_facts(second_exit)},
        entries=(_unsent_entry_work(plan), _unsent_entry_work(second)),
    )

    assert set(supervised.clean_entry_placeholder_hashes) == {
        plan.decision_hash, second.decision_hash,
    }
    assert supervised.stable is False
    assert set(supervised.unstable_plan_decision_hashes) == {
        plan.decision_hash, second.decision_hash,
    }
    assert len(calls) == 2
    assert all(call["gates"].exposure_eligible is False for call in calls)
    assert report.submission_attempted is False
    assert "OTHER_EXIT_REQUIRES_ATTENTION" in report.reason_codes


@pytest.mark.parametrize("failure", ["exception", "incomplete"])
def test_ps_107_recovery_context_sub_cause_is_visible_without_message(failure):
    """The cause of ENTRY_RECOVERY_CONTEXT_UNAVAILABLE was swallowed silently."""
    events = []
    plan = _plan()
    pristine = new_paper_exit(plan)
    own = PaperExitRecoveryWork(plan, pristine, PaperExitTransition(pristine))
    pending = replace(new_paper_execution(plan), state=PaperExecutionState.SUBMISSION_PENDING,
                      submission_requested=True)
    dispatch = JournaledDispatch(
        "persisted-entry", ExecutionCommand(
            CommandKind.SUBMIT_ENTRY, f"paper-entry:{plan.decision_hash}", plan.quantity,
            maximum_limit_price=plan.maximum_entry, order_type="LIMIT", time_in_force="DAY",
        ), True, True, True, True,
    )
    runtime, _ = _runtime(
        events, preflight=_preflight(candidate_plan=None),
        recovery_batch=PaperRecoveryBatch(
            work_items=(PaperExecutionWork(plan, pending, recovery_dispatches=(dispatch,)),),
            outstanding_dispatch_count=1, pending_dispatch_count=1,
        ), exit_batch=PaperExitRecoveryBatch((own,)),
    )

    class RecoveryPreflight:
        def run_recovery_preflight(self, *, plan, now):
            if failure == "exception":
                raise RuntimeError("private-provider-detail")
            return PaperCyclePreflight(reason_codes=(
                "ENTRY_RECOVERY_CONTEXT_UNAVAILABLE", "ENTRY_RECOVERY_INPUTS_INCOMPLETE",
            ))

    class Observations:
        def facts_for_exit(self, **kwargs):
            return None

    class Execution:
        def recover_entry_dispatches(self, **values):
            return _workflow_result(pending)

    runtime = replace(runtime, entry_recovery_preflight=RecoveryPreflight(),
                      exit_observations=Observations(), execution_workflow=Execution())
    lines: list[str] = []
    with worker_module.diagnostics.cycle(lines.append):
        report = run_worker_cycle(settings=_settings(provider=True, paper=True),
                                  factory=FakeFactory(paper=runtime), now=NOW)
    detail = (
        "ENTRY_RECOVERY_CONTEXT_EXCEPTION" if failure == "exception"
        else "ENTRY_RECOVERY_INPUTS_INCOMPLETE"
    )
    assert {"ENTRY_RECOVERY_CONTEXT_UNAVAILABLE", detail} <= set(report.reason_codes)
    exceptions = [
        record for line in lines
        if (record := json.loads(line)).get("event_type") == "worker_cycle_exception"
    ]
    assert len(exceptions) == (1 if failure == "exception" else 0)
    if exceptions:
        assert "RuntimeError" in exceptions[0]["exception_type"]
    assert "private-provider-detail" not in "".join(lines)


@pytest.mark.parametrize("failure,reason", [
    ("plan", "CLOSED_PLAN_MISMATCH"),
    ("entry", "CLOSED_ENTRY_MISMATCH"),
    ("symbol", "CLOSED_SYMBOL_MISMATCH"),
    ("incomplete", "CLOSED_SNAPSHOT_INCOMPLETE"),
    ("session", "CLOSED_SESSION_REOPENED"),
    ("observation", "CLOSED_OBSERVATION_NOT_NEW"),
])
def test_closed_identity_failure_logs_predicate_without_identifiers(monkeypatch, failure, reason):
    work = _stable_exit_work(_plan())
    facts = PaperExitClosedSessionFacts(
        setup_key=work.plan.setup_key, plan_decision_hash=work.plan.decision_hash,
        entry_client_order_id=work.exit.entry_client_order_id,
        broker_snapshot=replace(_exit_facts(work).broker_snapshot, regular_session_open=False),
        clock_observed_at=NOW, next_open=NOW + timedelta(hours=20),
        entry_fills=work.exit.frozen_entry_fills,
        confirmed_protective_quantity=work.plan.quantity,
        confirmed_stop=work.plan.initial_stop, emergency_exit_required=False,
        collection_started_at=NOW, collection_started_monotonic=100,
        collection_completed_monotonic=100,
    )
    if failure == "plan":
        facts = replace(facts, plan_decision_hash="private-plan-identity")
    elif failure == "entry":
        facts = replace(facts, entry_client_order_id="private-order-identity")
    elif failure == "symbol":
        facts = replace(facts, broker_snapshot=replace(facts.broker_snapshot, symbol="OTHER"))
    elif failure == "incomplete":
        facts = replace(facts, broker_snapshot=replace(facts.broker_snapshot, complete=False))
    elif failure == "session":
        facts = replace(facts, broker_snapshot=replace(facts.broker_snapshot,
                                                     regular_session_open=True))
    else:
        work = replace(work, transition=PaperExitTransition(
            replace(work.exit, last_observed_at=NOW)))
    monkeypatch.setattr(worker_module.time, "monotonic", lambda: 100)
    lines = []
    with worker_module.diagnostics.cycle(lines.append):
        result = worker_module._closed_exit_assessment_codes(work, facts, NOW)
    assert result == ("CLOSED_SESSION_FACTS_INVALID",)
    failures = [r for line in lines if (r := json.loads(line)).get("reason") == reason]
    assert len(failures) == 1 and failures[0]["stage"] == "closed_pre_journal"
    assert "private-" not in "".join(lines)


@pytest.mark.parametrize("outcome", [
    "fresh", "expired_again", "unavailable", "reopened", "protection_changed",
    "local_changed", "emergency", "journal_delay",
])
def test_closed_proof_recollects_once_after_consumption_expiry(monkeypatch, outcome):
    events = []
    work = _stable_exit_work(_plan())
    current = [NOW + timedelta(seconds=4.6), 104.6]
    initial = PaperExitClosedSessionFacts(
        setup_key=work.plan.setup_key, plan_decision_hash=work.plan.decision_hash,
        entry_client_order_id=work.exit.entry_client_order_id,
        broker_snapshot=replace(_exit_facts(work).broker_snapshot,
                                observed_at=current[0], regular_session_open=False),
        clock_observed_at=current[0], next_open=NOW + timedelta(hours=20),
        entry_fills=work.exit.frozen_entry_fills,
        confirmed_protective_quantity=work.plan.quantity,
        confirmed_stop=work.plan.initial_stop, emergency_exit_required=False,
        collection_started_at=NOW, collection_started_monotonic=100,
        collection_completed_monotonic=104.6,
    )
    runtime, _ = _runtime(events, exit_batch=PaperExitRecoveryBatch((work,)))
    collected = []
    journaled = []

    def collect(**kwargs):
        collected.append(kwargs)
        if len(collected) == 1:
            return initial
        assert len(collected) == 2, "Refresh must be bounded to one attempt"
        if outcome == "unavailable":
            return None
        if outcome == "reopened":
            return _exit_facts(work)
        if outcome == "expired_again":
            return initial
        current[:] = [NOW + timedelta(seconds=7), 107.0]
        return replace(
            initial, collection_started_at=NOW + timedelta(seconds=6.2),
            collection_started_monotonic=106.2, collection_completed_monotonic=107,
            clock_observed_at=current[0],
            broker_snapshot=replace(initial.broker_snapshot, observed_at=current[0]),
            confirmed_protective_quantity=(0 if outcome == "protection_changed"
                                           else work.plan.quantity),
        )

    def current_work(**kwargs):
        if len(collected) == 1:
            # Incident: collection was valid, then local checks consumed 1.6 seconds.
            current[:] = [NOW + timedelta(seconds=6.2), 106.2]
        if len(collected) == 2 and outcome == "local_changed":
            return None
        return work

    def emergency_clear(**kwargs):
        return not (len(collected) == 2 and outcome == "emergency")

    def journal(**kwargs):
        journaled.append(kwargs["broker_snapshot"])
        if outcome == "journal_delay":
            current[:] = [NOW + timedelta(seconds=12), 112.0]
        return ()

    monkeypatch.setattr(runtime.exit_observations, "facts_for_exit", collect)
    monkeypatch.setattr(runtime.exit_observations, "closed_emergency_clear", emergency_clear)
    monkeypatch.setattr(runtime.exit_recovery, "current_exit_work", current_work, raising=False)
    monkeypatch.setattr(runtime.exit_application_workflow, "record_broker_observations", journal)
    monkeypatch.setattr(worker_module.time, "monotonic", lambda: current[1])
    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True), factory=FakeFactory(paper=runtime),
        now=NOW, clock=lambda: current[0],
    )
    assert len(collected) == 2
    assert collected[1]["now"] == NOW + timedelta(seconds=6.2)
    assert report.status == (WorkerCycleStatus.IDLE if outcome == "fresh"
                             else WorkerCycleStatus.BLOCKED)
    assert not report.submission_attempted
    assert report.exit_broker_calls == 0
    assert "exit-apply" not in events and "exit-recover" not in events
    assert len(journaled) == (1 if outcome in {"fresh", "journal_delay"} else 0)
    if journaled:
        assert journaled[0].observed_at == NOW + timedelta(seconds=7)
