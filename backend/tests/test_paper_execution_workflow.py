from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from swing_trading_assistant.brokers import (
    AlpacaPaperAmbiguousSubmission,
    AlpacaPaperError,
    AlpacaPaperOrder,
    AlpacaPaperOrderNotFound,
    AlpacaPaperPosition,
    AlpacaPositionSide,
    PaperOrderRequest,
    PaperOrderSide,
    client_order_id_for,
)
from swing_trading_assistant.execution import (
    MAX_PROTECTION_RECOVERY_ATTEMPTS,
    ApprovalStatus,
    CommandKind,
    ExecutionApproval,
    ExecutionCommand,
    PaperExecution,
    PaperExecutionGates,
    PaperExecutionState,
    ReconciliationReport,
    Transition,
    check_plan_eligibility,
    new_paper_execution,
    protection_recovery_idempotency_key,
    request_submission,
)
from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.persistence import (
    entry_client_order_id,
    entry_intent_idempotency_key,
)
from swing_trading_assistant.planning import (
    PaperTradePlan,
    PortfolioSnapshot,
    build_paper_trade_plan,
)
from swing_trading_assistant.providers.alpaca_market_data import AlpacaActivationSnapshot
from swing_trading_assistant.strategy.champion_v1 import Regime, SignalCandidate
from swing_trading_assistant.workflows.paper_execution import (
    DispatchOutcome,
    EntryAuthorityKilledBeforeSent,
    JournaledDispatch,
    PaperExecutionWorkflow,
    activation_observation_from_alpaca,
)

NOW = datetime(2025, 3, 10, 14, 0, tzinfo=UTC)
ORDER_ID = "11111111-1111-4111-8111-111111111111"
STOP_ID = "22222222-2222-4222-8222-222222222222"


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


def _open_gates(**changes: bool) -> PaperExecutionGates:
    values = {
        "provider_connectivity_enabled": True,
        "paper_order_submission_enabled": True,
        "data_eligible": True,
        "event_eligible": True,
        "research_eligible": True,
        "cash_eligible": True,
        "exposure_eligible": True,
        "broker_policy_eligible": True,
        "reconciliation_clean": True,
    }
    values.update(changes)
    return PaperExecutionGates(**values)


def _alpaca_order(
    execution: PaperExecution,
    *,
    status: str = "accepted",
    filled: str = "0",
    client_order_id: str | None = None,
) -> AlpacaPaperOrder:
    return AlpacaPaperOrder(
        broker_order_id=ORDER_ID,
        client_order_id=client_order_id or execution.client_order_id,
        symbol="TEST",
        quantity=Decimal(execution.requested_quantity),
        filled_quantity=Decimal(filled),
        side=PaperOrderSide.BUY,
        order_type="limit",
        time_in_force="day",
        status=status,
        limit_price=Decimal("100.00"),
        stop_price=None,
        submitted_at=NOW.isoformat(),
        filled_at=None,
        canceled_at=None,
    )


class FakeQuoteSource:
    def __init__(self, events: list[str], *, symbol: str = "TEST") -> None:
        self.events = events
        self.symbol = symbol

    def activation_snapshot(self, symbol: str) -> AlpacaActivationSnapshot:
        self.events.append(f"quote:{symbol}")
        return AlpacaActivationSnapshot(
            symbol=self.symbol,
            feed="iex",
            bid=Decimal("99.45"),
            ask=Decimal("99.55"),
            last_trade=Decimal("99.50"),
            quote_at=NOW - timedelta(seconds=1),
            trade_at=NOW - timedelta(seconds=1),
            quote_conditions=("R",),
            trade_conditions=("@",),
        )


class FakeJournal:
    def __init__(
        self,
        events: list[str],
        *,
        entry_should_dispatch: bool = True,
        entry_requires_lookup: bool = False,
        followup_should_dispatch: bool = True,
        followup_requires_lookup: bool = False,
        sent_boundary_result: bool = True,
    ) -> None:
        self.events = events
        self.entry_should_dispatch = entry_should_dispatch
        self.entry_requires_lookup = entry_requires_lookup
        self.followup_should_dispatch = followup_should_dispatch
        self.followup_requires_lookup = followup_requires_lookup
        self.sent_boundary_result = sent_boundary_result
        self.reviews: list[object] = []
        self.recovery_attempts: list[ExecutionCommand] = []
        self.blocked_codes: list[str] = []
        self.outcomes: list[dict[str, object]] = []
        self.abandoned: list[dict[str, object]] = []
        self.abandon_result = True
        self._sequence = 0

    def _prepared(
        self,
        command: ExecutionCommand,
        *,
        should_dispatch: bool = True,
        requires_lookup: bool = False,
    ) -> JournaledDispatch:
        self._sequence += 1
        return JournaledDispatch(
            f"dispatch-{self._sequence}",
            command,
            should_dispatch,
            True,
            True,
            True,
            requires_lookup,
        )

    def prepare_entry_submission(self, **values: object) -> JournaledDispatch:
        self.events.append("journal:intent+outbox+attempt")
        return self._prepared(
            values["command"],  # type: ignore[arg-type]
            should_dispatch=self.entry_should_dispatch,
            requires_lookup=self.entry_requires_lookup,
        )

    def journal_transition(self, **values: object) -> tuple[JournaledDispatch, ...]:
        transition = values["transition"]
        assert isinstance(transition, Transition)
        self.events.append(f"journal:transition:{transition.execution.state.value}")
        return tuple(
            self._prepared(
                command,
                should_dispatch=self.followup_should_dispatch,
                requires_lookup=self.followup_requires_lookup,
            )
            for command in transition.commands
        )

    def record_dispatch_outcome(self, **values: object) -> None:
        outcome = values["outcome"]
        assert isinstance(outcome, DispatchOutcome)
        self.outcomes.append(dict(values))
        self.events.append(f"journal:outcome:{outcome.value}")

    kill_on_sent = False

    def mark_dispatch_sent(self, **values: object) -> bool:
        if self.kill_on_sent:
            # W-47: the journal refuses SENT under a killed authority, writing nothing.
            self.events.append(f"journal:sent-refused-killed:{values['dispatch_id']}")
            raise EntryAuthorityKilledBeforeSent("killed")
        self.events.append(f"journal:sent:{values['dispatch_id']}")
        return self.sent_boundary_result

    def abandon_unsent_entry_dispatch(self, **values: object) -> bool:
        self.abandoned.append(dict(values))
        self.events.append(f"journal:abandon:{values['reason_code']}")
        return self.abandon_result

    killed = False

    def entry_authority_killed(self) -> bool:
        return self.killed

    def prepare_protection_recovery(self, **values: object) -> JournaledDispatch | None:
        execution = values["execution"]
        plan = values["plan"]
        assert isinstance(execution, PaperExecution)
        assert isinstance(plan, PaperTradePlan)
        self.events.append(f"journal:protection-recovery:{values['quantity']}")
        attempt = len(self.recovery_attempts) + 1
        if attempt > MAX_PROTECTION_RECOVERY_ATTEMPTS:
            return None
        command = ExecutionCommand(
            CommandKind.ENSURE_PROTECTIVE_STOP,
            protection_recovery_idempotency_key(
                execution.client_order_id, execution.filled_quantity, attempt
            ),
            values["quantity"],  # type: ignore[arg-type]
            broker_order_id=execution.broker_order_id,
            order_type="STOP_MARKET",
            time_in_force="GTC",
            protective_stop_price=plan.initial_stop,
        )
        self.recovery_attempts.append(command)
        return self._prepared(command)

    def record_protection_recovery_blocked(self, **values: object) -> None:
        codes = values["codes"]
        assert isinstance(codes, tuple)
        self.blocked_codes.extend(codes)
        self.events.append("journal:protection-recovery-blocked:" + ",".join(codes))

    def reconciliation_report(self, **values: object) -> ReconciliationReport:
        execution = values["execution"]
        assert isinstance(execution, PaperExecution)
        clean = not execution.discrepancy_codes and (
            execution.protected_quantity >= execution.filled_quantity
        )
        return ReconciliationReport(
            clean,
            execution.discrepancy_codes,
            execution.filled_quantity,
            execution.filled_quantity if execution.broker_order_id else None,
            execution.filled_quantity,
            execution.protected_quantity,
        )

    def record_review(self, **values: object) -> None:
        self.events.append("journal:review")
        self.reviews.append(values["report"])


class FakeBroker:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.entry_order: AlpacaPaperOrder | None = None
        self.lookup_order: AlpacaPaperOrder | None = None
        self.ambiguous_entry = False
        self.reject_protection = False
        self.reject_cancel = False
        self.lookup_error = False
        self.submissions: list[PaperOrderRequest] = []
        self.client_orders: dict[str, AlpacaPaperOrder] = {}
        self.positions: tuple[AlpacaPaperPosition, ...] = ()
        self.open_orders: tuple[AlpacaPaperOrder, ...] = ()
        self.rejection: AlpacaPaperError | None = None
        self.after_cancel: AlpacaPaperOrder | None = None

    def submit_order(self, order: PaperOrderRequest) -> AlpacaPaperOrder:
        self.submissions.append(order)
        self.events.append(f"broker:submit:{order.side.value}")
        if order.side is PaperOrderSide.BUY:
            if self.ambiguous_entry:
                self.ambiguous_entry = False
                raise AlpacaPaperAmbiguousSubmission("unknown")
            assert self.entry_order is not None
            return self.entry_order
        if self.reject_protection:
            raise self.rejection or AlpacaPaperError("rejected")
        return AlpacaPaperOrder(
            broker_order_id=STOP_ID,
            client_order_id=client_order_id_for(order.idempotency_key),
            symbol=order.symbol,
            quantity=Decimal(order.quantity),
            filled_quantity=Decimal(0),
            side=PaperOrderSide.SELL,
            order_type="stop",
            time_in_force="gtc",
            status="accepted",
            limit_price=None,
            stop_price=order.stop_price,
            submitted_at=NOW.isoformat(),
            filled_at=None,
            canceled_at=None,
        )

    def cancel_order(self, broker_order_id: str) -> None:
        self.events.append(f"broker:cancel:{broker_order_id}")
        if self.reject_cancel:
            raise AlpacaPaperError("cancel outcome unknown")
        if self.after_cancel is not None:
            self.lookup_order = self.after_cancel

    def get_order(self, broker_order_id: str) -> AlpacaPaperOrder:
        self.events.append(f"broker:get:{broker_order_id}")
        assert self.lookup_order is not None
        return self.lookup_order

    def list_positions(self) -> tuple[AlpacaPaperPosition, ...]:
        self.events.append("broker:positions")
        return self.positions

    def list_orders(self, **values: object) -> tuple[AlpacaPaperOrder, ...]:
        assert values.get("status") == "open"
        self.events.append("broker:open-orders")
        return self.open_orders

    def get_order_by_client_order_id(self, client_order_id: str) -> AlpacaPaperOrder:
        self.events.append(f"broker:lookup:{client_order_id}")
        if self.lookup_error:
            raise AlpacaPaperError("lookup unavailable")
        if client_order_id in self.client_orders:
            return self.client_orders[client_order_id]
        if self.lookup_order is None:
            raise AlpacaPaperOrderNotFound("not found")
        return self.lookup_order


def _workflow(
    events: list[str],
    *,
    symbol: str = "TEST",
    entry_should_dispatch: bool = True,
    entry_requires_lookup: bool = False,
    followup_should_dispatch: bool = True,
    followup_requires_lookup: bool = False,
    sent_boundary_result: bool = True,
) -> tuple[PaperExecutionWorkflow, FakeJournal, FakeBroker]:
    journal = FakeJournal(
        events,
        entry_should_dispatch=entry_should_dispatch,
        entry_requires_lookup=entry_requires_lookup,
        followup_should_dispatch=followup_should_dispatch,
        followup_requires_lookup=followup_requires_lookup,
        sent_boundary_result=sent_boundary_result,
    )
    broker = FakeBroker(events)
    workflow = PaperExecutionWorkflow(
        journal=journal,
        quote_source=FakeQuoteSource(events, symbol=symbol),
        broker=broker,
        clock=lambda: NOW,
    )
    return workflow, journal, broker


def test_default_and_plan_only_gates_make_zero_external_calls() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    for gates in (
        PaperExecutionGates(),
        _open_gates(paper_order_submission_enabled=False),
    ):
        events: list[str] = []
        workflow, journal, broker = _workflow(events)
        result = workflow.activate(
            plan=plan,
            execution=execution,
            gates=gates,
            approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
            now=NOW,
            regular_session_open=True,
        )
        assert not any(event.startswith(("quote:", "broker:")) for event in events)
        assert broker.submissions == []
        assert result.broker_calls == 0
        assert len(journal.reviews) == 1


def test_entry_is_durably_prepared_before_one_submit_and_identity_matches_adapter() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    broker.entry_order = _alpaca_order(execution)
    result = workflow.activate(
        plan=plan,
        execution=execution,
        gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW,
        regular_session_open=True,
    )
    assert events.index("journal:intent+outbox+attempt") < events.index("broker:submit:buy")
    assert events.index("journal:sent:dispatch-1") < events.index("broker:submit:buy")
    assert len(broker.submissions) == 1
    request = broker.submissions[0]
    assert request.idempotency_key == f"paper-entry:{plan.decision_hash}"
    assert request.idempotency_key == entry_intent_idempotency_key(plan.decision_hash)
    assert client_order_id_for(request.idempotency_key) == execution.client_order_id
    assert execution.client_order_id == entry_client_order_id(plan.decision_hash)
    assert result.execution.state is PaperExecutionState.SUBMITTED


def test_claimed_activation_uses_exact_evidence_without_a_second_quote_read() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    broker.entry_order = _alpaca_order(execution)
    observation = activation_observation_from_alpaca(
        AlpacaActivationSnapshot(
            symbol=plan.symbol,
            feed="iex",
            bid=Decimal("99.45"),
            ask=Decimal("99.55"),
            last_trade=Decimal("99.50"),
            quote_at=NOW - timedelta(seconds=1),
            trade_at=NOW - timedelta(seconds=1),
            quote_conditions=("R",),
            trade_conditions=("@",),
        ),
        observed_at=NOW,
        regular_session_open=True,
    )

    result = workflow.activate(
        plan=plan,
        execution=execution,
        gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW,
        regular_session_open=True,
        activation_observation=observation,
    )

    assert not any(event.startswith("quote:") for event in events)
    assert result.execution.state is PaperExecutionState.SUBMITTED


def test_ps_004_durable_sent_entry_is_looked_up_and_never_reposts() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    workflow, _, broker = _workflow(events, sent_boundary_result=False)
    broker.lookup_order = _alpaca_order(execution)

    result = workflow.activate(
        plan=plan,
        execution=execution,
        gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW,
        regular_session_open=True,
    )

    assert broker.submissions == []
    assert f"broker:lookup:{execution.client_order_id}" in events
    assert result.execution.state is PaperExecutionState.SUBMITTED
    assert result.broker_calls == 1


def test_ps_004_persisted_sent_entry_replay_is_lookup_only() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    workflow, _, broker = _workflow(
        events,
        entry_should_dispatch=False,
        entry_requires_lookup=True,
    )
    broker.lookup_order = _alpaca_order(execution)

    result = workflow.activate(
        plan=plan,
        execution=execution,
        gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW,
        regular_session_open=True,
    )

    assert broker.submissions == []
    assert not any(event.startswith("journal:sent:") for event in events)
    assert f"broker:lookup:{execution.client_order_id}" in events
    assert result.execution.state is PaperExecutionState.SUBMITTED
    assert result.broker_calls == 1


def test_ps_004_unresolved_entry_replay_journals_uncertain_state() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    workflow, _, broker = _workflow(
        events,
        entry_should_dispatch=False,
        entry_requires_lookup=True,
        followup_should_dispatch=False,
    )
    broker.lookup_error = True

    result = workflow.activate(
        plan=plan,
        execution=execution,
        gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW,
        regular_session_open=True,
    )

    assert broker.submissions == []
    assert "journal:outcome:UNKNOWN" in events
    assert "journal:transition:SUBMISSION_UNCERTAIN" in events
    assert result.execution.state is PaperExecutionState.SUBMISSION_UNCERTAIN
    assert result.broker_calls == 1


def test_worker_recovers_persisted_sent_entry_with_lookup_only() -> None:
    plan = _plan()
    execution = replace(
        new_paper_execution(plan),
        state=PaperExecutionState.SUBMISSION_PENDING,
        submission_requested=True,
    )
    command = ExecutionCommand(
        CommandKind.SUBMIT_ENTRY,
        f"paper-entry:{plan.decision_hash}",
        plan.quantity,
        maximum_limit_price=plan.maximum_entry,
        order_type="LIMIT",
        time_in_force="DAY",
    )
    dispatch = JournaledDispatch(
        "persisted-entry-dispatch",
        command,
        False,
        True,
        True,
        True,
        requires_lookup=True,
    )
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    broker.lookup_order = _alpaca_order(execution)

    result = workflow.recover_entry_dispatches(
        plan=plan,
        execution=execution,
        dispatches=(dispatch,),
        regular_session_open=True,
        gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW,
    )

    assert broker.submissions == []
    assert not any(event.startswith("journal:sent:") for event in events)
    assert events.count(f"broker:lookup:{execution.client_order_id}") == 1
    assert result.execution.state is PaperExecutionState.SUBMITTED
    assert result.broker_calls == 1
    assert result.entry_submission_attempted is False


def test_worker_may_send_genuinely_pending_entry_once_after_sent_boundary() -> None:
    plan = _plan()
    execution = replace(
        new_paper_execution(plan),
        state=PaperExecutionState.SUBMISSION_PENDING,
        submission_requested=True,
    )
    command = ExecutionCommand(
        CommandKind.SUBMIT_ENTRY,
        f"paper-entry:{plan.decision_hash}",
        plan.quantity,
        maximum_limit_price=plan.maximum_entry,
        order_type="LIMIT",
        time_in_force="DAY",
    )
    dispatch = JournaledDispatch(
        "persisted-entry-dispatch",
        command,
        True,
        True,
        True,
        True,
    )
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    broker.entry_order = _alpaca_order(execution)

    result = workflow.recover_entry_dispatches(
        plan=plan,
        execution=execution,
        dispatches=(dispatch,),
        regular_session_open=True,
        gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW,
    )

    assert events.index("journal:sent:persisted-entry-dispatch") < events.index(
        "broker:submit:buy"
    )
    assert len(broker.submissions) == 1
    assert result.execution.state is PaperExecutionState.SUBMITTED
    assert result.entry_submission_attempted is True


def test_pending_recovery_respects_current_kill_switch_without_broker_side_effect() -> None:
    plan = _plan()
    execution = replace(
        new_paper_execution(plan),
        state=PaperExecutionState.SUBMISSION_PENDING,
        submission_requested=True,
    )
    command = ExecutionCommand(
        CommandKind.SUBMIT_ENTRY,
        f"paper-entry:{plan.decision_hash}",
        plan.quantity,
        maximum_limit_price=plan.maximum_entry,
        order_type="LIMIT",
        time_in_force="DAY",
    )
    dispatch = JournaledDispatch(
        "persisted-entry-dispatch",
        command,
        True,
        True,
        True,
        True,
    )
    events: list[str] = []
    workflow, _, broker = _workflow(events)

    result = workflow.recover_entry_dispatches(
        plan=plan,
        execution=execution,
        dispatches=(dispatch,),
        regular_session_open=True,
        gates=_open_gates(kill_switch_engaged=True),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW,
    )

    assert broker.submissions == []
    assert not any(event.startswith(("broker:", "journal:sent:")) for event in events)
    assert result.broker_calls == 0
    assert result.entry_submission_attempted is False


def test_ps_004_sent_protection_and_cancel_recover_by_lookup_without_replay() -> None:
    plan = _plan()
    execution = replace(
        new_paper_execution(plan),
        state=PaperExecutionState.CANCEL_PENDING,
        submission_requested=True,
        broker_order_id=ORDER_ID,
        filled_quantity=2,
        cancel_requested=True,
        risk_increase_frozen=True,
    )
    protection_key = f"protect:{execution.client_order_id}:2"
    protection = JournaledDispatch(
        "persisted-protection",
        ExecutionCommand(
            CommandKind.ENSURE_PROTECTIVE_STOP,
            protection_key,
            2,
            broker_order_id=ORDER_ID,
            order_type="STOP_MARKET",
            time_in_force="GTC",
            protective_stop_price=plan.initial_stop,
        ),
        False,
        True,
        True,
        True,
        requires_lookup=True,
    )
    cancel = JournaledDispatch(
        "persisted-cancel",
        ExecutionCommand(
            CommandKind.CANCEL_ENTRY_REMAINDER,
            f"cancel:{execution.client_order_id}:protection-pending",
            execution.remaining_quantity,
            broker_order_id=ORDER_ID,
        ),
        False,
        True,
        True,
        True,
        requires_lookup=True,
    )
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    protection_client_id = client_order_id_for(protection_key)
    broker.client_orders[protection_client_id] = AlpacaPaperOrder(
        broker_order_id=STOP_ID,
        client_order_id=protection_client_id,
        symbol=plan.symbol,
        quantity=Decimal(2),
        filled_quantity=Decimal(0),
        side=PaperOrderSide.SELL,
        order_type="stop",
        time_in_force="gtc",
        status="accepted",
        limit_price=None,
        stop_price=plan.initial_stop,
        submitted_at=NOW.isoformat(),
        filled_at=None,
        canceled_at=None,
    )
    broker.lookup_order = _alpaca_order(
        execution, status="partially_filled", filled="2"
    )

    result = workflow.recover_entry_dispatches(
        plan=plan,
        execution=execution,
        dispatches=(cancel, protection),
        gates=_open_gates(kill_switch_engaged=True),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW,
    )

    assert broker.submissions == []
    assert not any(event.startswith("broker:cancel:") for event in events)
    assert not any(event.startswith("journal:sent:") for event in events)
    assert events.index(f"broker:lookup:{protection_client_id}") < events.index(
        f"broker:get:{ORDER_ID}"
    )
    assert result.execution.protected_quantity == 2
    assert result.entry_submission_attempted is False


def test_ps_101_cancel_precedes_pending_protection_across_each_sent_boundary() -> None:
    plan = _plan()
    execution = replace(
        new_paper_execution(plan),
        state=PaperExecutionState.CANCEL_PENDING,
        submission_requested=True,
        broker_order_id=ORDER_ID,
        filled_quantity=2,
        cancel_requested=True,
        risk_increase_frozen=True,
    )
    protection = JournaledDispatch(
        "persisted-protection",
        ExecutionCommand(
            CommandKind.ENSURE_PROTECTIVE_STOP,
            f"protect:{execution.client_order_id}:2",
            2,
            broker_order_id=ORDER_ID,
            order_type="STOP_MARKET",
            time_in_force="GTC",
            protective_stop_price=plan.initial_stop,
        ),
        True,
        True,
        True,
        True,
    )
    cancel = JournaledDispatch(
        "persisted-cancel",
        ExecutionCommand(
            CommandKind.CANCEL_ENTRY_REMAINDER,
            f"cancel:{execution.client_order_id}:protection-pending",
            execution.remaining_quantity,
            broker_order_id=ORDER_ID,
        ),
        True,
        True,
        True,
        True,
    )
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    broker.after_cancel = _alpaca_order(execution, status="canceled", filled="2")

    result = workflow.recover_entry_dispatches(
        plan=plan,
        execution=execution,
        dispatches=(cancel, protection),
        gates=_open_gates(kill_switch_engaged=True, exposure_eligible=False),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW,
    )

    # PS-101 (c): cancel the BUY remainder, see it terminal, then send the stop.
    assert events.index("journal:sent:persisted-cancel") < events.index(
        f"broker:cancel:{ORDER_ID}"
    )
    assert events.index(f"broker:cancel:{ORDER_ID}") < events.index(
        f"broker:get:{ORDER_ID}"
    )
    assert events.index(f"broker:get:{ORDER_ID}") < events.index(
        "journal:sent:persisted-protection"
    )
    assert events.index("journal:sent:persisted-protection") < events.index(
        "broker:submit:sell"
    )
    assert result.execution.state is PaperExecutionState.CANCELED
    assert result.execution.protected_quantity == 2
    assert result.entry_submission_attempted is False


def test_replayed_journal_does_not_dispatch_a_second_submit() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    workflow, _, broker = _workflow(events, entry_should_dispatch=False)
    result = workflow.activate(
        plan=plan,
        execution=execution,
        gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW,
        regular_session_open=True,
    )
    assert result.execution.submission_requested
    assert broker.submissions == []
    assert not any(event.startswith("broker:") for event in events)


def test_ambiguous_submit_is_looked_up_by_exact_client_id_without_resubmit() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    broker.ambiguous_entry = True
    broker.lookup_order = _alpaca_order(execution)
    result = workflow.activate(
        plan=plan,
        execution=execution,
        gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW,
        regular_session_open=True,
    )
    assert [request.side for request in broker.submissions] == [PaperOrderSide.BUY]
    assert f"broker:lookup:{execution.client_order_id}" in events
    assert events.index("journal:outcome:UNKNOWN") < events.index(
        f"broker:lookup:{execution.client_order_id}"
    )
    assert result.execution.state is PaperExecutionState.SUBMITTED
    assert result.broker_calls == 2


def test_ps_101_partial_fill_cancels_remainder_then_protects_once_terminal() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    broker.entry_order = _alpaca_order(execution)
    submitted = workflow.activate(
        plan=plan,
        execution=execution,
        gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW,
        regular_session_open=True,
    ).execution
    events.clear()
    broker.submissions.clear()
    broker.lookup_order = _alpaca_order(submitted, status="partially_filled", filled="2")
    broker.after_cancel = _alpaca_order(submitted, status="canceled", filled="2")
    workflow._clock = lambda: NOW + timedelta(seconds=2)
    result = workflow.reconcile(
        plan=plan,
        execution=submitted,
        gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW + timedelta(seconds=2),
    )
    transition_index = events.index("journal:transition:PARTIALLY_FILLED")
    cancel_index = events.index(f"broker:cancel:{ORDER_ID}")
    terminal_index = events.index("journal:transition:CANCELED")
    protect_index = events.index("broker:submit:sell")
    assert transition_index < cancel_index < terminal_index < protect_index
    assert result.execution.state is PaperExecutionState.CANCELED
    assert result.execution.filled_quantity == 2
    assert result.execution.protected_quantity == 2
    assert not result.execution.risk_increase_frozen
    assert broker.submissions[0].side is PaperOrderSide.SELL
    assert broker.submissions[0].quantity == 2


def test_ps_004_sent_followups_recover_with_reads_and_no_mutation_replay() -> None:
    plan = _plan()
    initial_execution = new_paper_execution(plan)
    setup_events: list[str] = []
    setup_workflow, _, setup_broker = _workflow(setup_events)
    setup_broker.entry_order = _alpaca_order(initial_execution)
    submitted = setup_workflow.activate(
        plan=plan,
        execution=initial_execution,
        gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW,
        regular_session_open=True,
    ).execution

    events: list[str] = []
    workflow, _, broker = _workflow(
        events,
        followup_should_dispatch=False,
        followup_requires_lookup=True,
    )
    broker.lookup_order = _alpaca_order(
        submitted, status="partially_filled", filled="2"
    )
    protection_key = f"protect:{submitted.client_order_id}:2"
    protection_client_id = client_order_id_for(protection_key)
    broker.client_orders[protection_client_id] = AlpacaPaperOrder(
        broker_order_id=STOP_ID,
        client_order_id=protection_client_id,
        symbol=plan.symbol,
        quantity=Decimal(2),
        filled_quantity=Decimal(0),
        side=PaperOrderSide.SELL,
        order_type="stop",
        time_in_force="gtc",
        status="accepted",
        limit_price=None,
        stop_price=plan.initial_stop,
        submitted_at=NOW.isoformat(),
        filled_at=None,
        canceled_at=None,
    )

    result = workflow.reconcile(
        plan=plan,
        execution=submitted,
        gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW + timedelta(seconds=2),
    )

    assert broker.submissions == []
    assert not any(event.startswith("broker:cancel:") for event in events)
    assert not any(event.startswith("journal:sent:") for event in events)
    assert f"broker:lookup:{protection_client_id}" in events
    assert events.count(f"broker:get:{ORDER_ID}") == 2
    assert result.execution.protected_quantity == 2
    assert result.execution.state is PaperExecutionState.CANCEL_PENDING
    assert result.broker_calls == 3


def test_cancel_error_after_sent_is_unknown_not_a_proven_rejection() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    broker.entry_order = _alpaca_order(execution)
    submitted = workflow.activate(
        plan=plan,
        execution=execution,
        gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW,
        regular_session_open=True,
    ).execution
    events.clear()
    broker.submissions.clear()
    broker.reject_cancel = True
    broker.lookup_order = _alpaca_order(submitted, status="partially_filled", filled="2")

    workflow.reconcile(
        plan=plan,
        execution=submitted,
        gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW + timedelta(seconds=2),
    )

    cancel_index = events.index(f"broker:cancel:{ORDER_ID}")
    assert "journal:outcome:UNKNOWN" in events[cancel_index + 1 :]
    assert "journal:outcome:REJECTED" not in events[cancel_index + 1 :]


def test_untrusted_snapshot_symbol_cannot_reach_broker() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    workflow, _, broker = _workflow(events, symbol="WRONG")
    result = workflow.activate(
        plan=plan,
        execution=execution,
        gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW,
        regular_session_open=True,
    )
    assert result.eligibility.reasons == ("ACTIVATION_SYMBOL_MISMATCH",)
    assert broker.submissions == []
    assert not any(event.startswith("broker:") for event in events)


def test_protection_rejection_quarantines_but_still_cancels_entry_remainder() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    broker.entry_order = _alpaca_order(execution)
    submitted = workflow.activate(
        plan=plan,
        execution=execution,
        gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW,
        regular_session_open=True,
    ).execution
    events.clear()
    broker.submissions.clear()
    broker.reject_protection = True
    broker.lookup_order = _alpaca_order(submitted, status="partially_filled", filled="2")
    broker.after_cancel = _alpaca_order(submitted, status="canceled", filled="2")
    workflow._clock = lambda: NOW + timedelta(seconds=2)
    result = workflow.reconcile(
        plan=plan,
        execution=submitted,
        gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        now=NOW + timedelta(seconds=2),
    )
    assert events.index(f"broker:cancel:{ORDER_ID}") < events.index("broker:submit:sell")
    assert result.execution.state is PaperExecutionState.QUARANTINED
    assert result.execution.risk_increase_frozen
    assert "PROTECTIVE_SUBMISSION_REJECTED" in result.execution.discrepancy_codes


@pytest.mark.parametrize('at,closed,expected', [
    ('2025-03-10T19:50:00+00:00', False, PaperExecutionState.SUBMISSION_PENDING),
    ('2025-03-11T13:35:00+00:00', False, PaperExecutionState.SUBMISSION_PENDING),
    # PS-107: an expired plan's never-SENT reservation is abandoned (after a
    # not-found lookup), not quarantined and never sent.
    ('2025-03-11T19:45:00+00:00', False, PaperExecutionState.REJECTED),
    ('2025-03-10T17:00:00+00:00', True, PaperExecutionState.SUBMISSION_PENDING),
])
def test_ps_065_never_sent_recovery_rechecks_daily_window_expiry_and_exchange_close(
    monkeypatch, at, closed, expected,
):
    monkeypatch.setitem(globals(), 'NOW', datetime.fromisoformat(at))
    plan = _plan()
    execution = replace(new_paper_execution(plan), state=PaperExecutionState.SUBMISSION_PENDING,
                        submission_requested=True)
    command = ExecutionCommand(
        CommandKind.SUBMIT_ENTRY, f'paper-entry:{plan.decision_hash}', plan.quantity,
        maximum_limit_price=plan.maximum_entry, order_type='LIMIT', time_in_force='DAY',
    )
    dispatch = JournaledDispatch('pending', command, True, True, True, True)
    events = []
    workflow, journal, broker = _workflow(events)
    result = workflow.recover_entry_dispatches(
        plan=plan, execution=execution, dispatches=(dispatch,), gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=NOW,
        regular_session_open=True, regular_session_close_at=NOW if closed else None,
    )
    assert not broker.submissions
    assert not any(event.startswith('journal:sent:') for event in events)
    assert result.execution.state is expected
    if expected is PaperExecutionState.REJECTED:
        assert journal.abandoned[0]["reason_code"] == "PLAN_EXPIRED"
        assert events.index(f"broker:lookup:{execution.client_order_id}") < events.index(
            "journal:abandon:PLAN_EXPIRED"
        )
        # A later price/time reversal cannot resurrect a consumed invalid intent.
        monkeypatch.setitem(globals(), 'NOW', datetime(2025, 3, 11, 14, tzinfo=UTC))
        workflow.recover_entry_dispatches(
            plan=plan, execution=result.execution, dispatches=(dispatch,), gates=_open_gates(),
            approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=NOW,
            regular_session_open=True,
        )
        assert not broker.submissions


@pytest.mark.parametrize('stage', ['prepared', 'sent'])
@pytest.mark.parametrize('boundary', ['daily', 'early_close', 'freshness'])
def test_dispatch_revalidates_after_database_work_without_future_health(
    monkeypatch, stage, boundary,
):
    at = datetime(2025, 3, 10, 19, 44, 59, tzinfo=UTC)
    if boundary == 'early_close':
        at = at.replace(hour=16, minute=59)
    if boundary == 'freshness':
        at = at.replace(hour=14, minute=0)
    monkeypatch.setitem(globals(), 'NOW', at)
    current = [at]
    events = []
    workflow, journal, broker = _workflow(events)
    workflow._clock = lambda: current[0]
    method = 'prepare_entry_submission' if stage == 'prepared' else 'mark_dispatch_sent'
    original = getattr(journal, method)

    def delayed(**kwargs):
        result = original(**kwargs)
        current[0] += timedelta(seconds=6 if boundary == 'freshness' else 2)
        return result

    monkeypatch.setattr(journal, method, delayed)
    result = workflow.activate(
        plan=_plan(), execution=new_paper_execution(_plan()), gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=at,
        regular_session_open=True,
        regular_session_close_at=at + timedelta(seconds=1) if boundary == 'early_close' else None,
    )
    assert not broker.submissions
    assert not result.entry_submission_attempted
    # PS-107: a quote that aged past five seconds before SENT is re-read once;
    # when even the fresh read is not eligible the reservation is abandoned.
    assert result.execution.state is (
        PaperExecutionState.QUARANTINED if stage == 'sent'
        else PaperExecutionState.REJECTED if boundary == 'freshness'
        else PaperExecutionState.SUBMISSION_PENDING
    )
    if stage == 'prepared' and boundary == 'freshness':
        assert [item['reason_code'] for item in journal.abandoned] == [
            'DISPATCH_OBSERVATION_STALE'
        ]
        assert events.count('quote:TEST') == 2


@pytest.mark.parametrize('delay', [0, 2])
def test_dispatch_keeps_original_checkpoint_age_across_sent_transaction(monkeypatch, delay):
    events = []
    workflow, journal, broker = _workflow(events)
    current = [NOW]
    workflow._clock = lambda: current[0]
    original = journal.mark_dispatch_sent

    def delayed(**kwargs):
        result = original(**kwargs)
        current[0] += timedelta(seconds=delay)
        return result

    monkeypatch.setattr(journal, 'mark_dispatch_sent', delayed)
    workflow.activate(
        plan=_plan(), execution=new_paper_execution(_plan()), gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=NOW,
        regular_session_open=True,
        context_observed_at=NOW - timedelta(seconds=61 if delay == 0 else 59),
    )
    assert not broker.submissions


@pytest.mark.parametrize('recovery', [False, True])
@pytest.mark.parametrize('stage', ['before', 'prepared', 'sent', 'unexpired'])
def test_ps_069_protected_exit_deadline_survives_prepared_and_sent_delays(
    monkeypatch, recovery, stage,
):
    events = []
    workflow, journal, broker = _workflow(events)
    current = [NOW]
    workflow._clock = lambda: current[0]
    deadline = NOW + timedelta(seconds=1)
    if stage == 'before':
        current[0] += timedelta(seconds=1)
    elif stage in {'prepared', 'sent'}:
        method = 'prepare_entry_submission' if stage == 'prepared' else 'mark_dispatch_sent'
        original = getattr(journal, method)

        def delayed(**kwargs):
            result = original(**kwargs)
            current[0] += timedelta(seconds=1)
            return result

        monkeypatch.setattr(journal, method, delayed)
    plan = _plan()
    broker.entry_order = _alpaca_order(new_paper_execution(plan))
    if recovery:
        execution = new_paper_execution(plan)
        eligibility = check_plan_eligibility(
            plan=plan, execution=execution, gates=_open_gates(),
            approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
            observation=activation_observation_from_alpaca(
                FakeQuoteSource(events).activation_snapshot(plan.symbol),
                observed_at=NOW, regular_session_open=True,
            ), now=NOW,
        )
        transition = request_submission(execution, plan, eligibility)
        dispatch = journal.prepare_entry_submission(
            plan=plan, execution=transition.execution,
            command=transition.commands[0], prepared_at=NOW,
        )
        result = workflow.recover_entry_dispatches(
            plan=plan, execution=transition.execution, dispatches=(dispatch,),
            gates=_open_gates(), approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
            now=NOW, regular_session_open=True, portfolio_entry_valid_until=deadline,
        )
    else:
        result = workflow.activate(
            plan=plan, execution=new_paper_execution(plan), gates=_open_gates(),
            approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=NOW,
            regular_session_open=True, portfolio_entry_valid_until=deadline,
        )
    if stage == 'unexpired':
        assert result.entry_submission_attempted
    else:
        assert not result.entry_submission_attempted and not broker.submissions
        assert 'PROTECTED_EXIT_DEGRADATION_EXPIRED' in result.eligibility.reasons
        if stage == 'sent':
            assert result.execution.state is PaperExecutionState.QUARANTINED
        else:
            assert not any(event.startswith('journal:sent:') for event in events)


# --- PS-107: never-SENT entry reservations are refreshed, abandoned or sent once.


class _AgedQuoteSource:
    """Quote source whose snapshot time the test controls."""

    def __init__(self, events: list[str], quote_at: datetime) -> None:
        self.events = events
        self.quote_at = quote_at

    def activation_snapshot(self, symbol: str) -> AlpacaActivationSnapshot:
        self.events.append(f"quote:{symbol}")
        return AlpacaActivationSnapshot(
            symbol=symbol, feed="iex", bid=Decimal("99.45"), ask=Decimal("99.55"),
            last_trade=Decimal("99.50"), quote_at=self.quote_at, trade_at=self.quote_at,
            quote_conditions=("R",), trade_conditions=("@",),
        )


def _claim_observation_aged(age: float):
    return activation_observation_from_alpaca(
        _AgedQuoteSource([], NOW - timedelta(seconds=age)).activation_snapshot("TEST"),
        observed_at=NOW, regular_session_open=True,
    )


def _ps107_workflow(events, *, refreshed_quote_at):
    workflow, journal, broker = _workflow(events)
    workflow._quote_source = _AgedQuoteSource(events, refreshed_quote_at)
    workflow._clock = lambda: NOW + timedelta(seconds=0.3)
    return workflow, journal, broker


def test_ps_107_quote_aged_between_claim_and_dispatch_is_refreshed_and_sent_once() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    workflow, journal, broker = _ps107_workflow(
        events, refreshed_quote_at=NOW + timedelta(seconds=0.2),
    )
    broker.entry_order = _alpaca_order(execution)
    result = workflow.activate(
        plan=plan, execution=execution, gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=NOW,
        regular_session_open=True, activation_observation=_claim_observation_aged(4.9),
    )
    # 4.9 s at claim is eligible; +0.3 s at dispatch is not, so one fresh read.
    assert events.count("quote:TEST") == 1
    assert events.index("quote:TEST") < events.index("journal:sent:dispatch-1")
    assert events.index("journal:sent:dispatch-1") < events.index("broker:submit:buy")
    assert len(broker.submissions) == 1
    assert not journal.abandoned
    assert result.entry_submission_attempted
    assert result.execution.state is PaperExecutionState.SUBMITTED


def test_ps_107_still_stale_after_refresh_abandons_instead_of_leaving_pending() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    workflow, journal, broker = _ps107_workflow(
        events, refreshed_quote_at=NOW - timedelta(seconds=10),
    )
    result = workflow.activate(
        plan=plan, execution=execution, gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=NOW,
        regular_session_open=True, activation_observation=_claim_observation_aged(4.9),
    )
    assert not broker.submissions
    assert not any(event.startswith("journal:sent:") for event in events)
    assert events.index(f"broker:lookup:{execution.client_order_id}") < events.index(
        "journal:abandon:DISPATCH_OBSERVATION_STALE"
    )
    assert [item["dispatch_id"] for item in journal.abandoned] == ["dispatch-1"]
    assert result.execution.state is PaperExecutionState.REJECTED
    assert not result.entry_submission_attempted
    assert result.eligibility.reasons == ("STALE_OR_FUTURE_OBSERVATION",)


def test_ps_107_found_order_takes_the_ack_path_and_is_never_abandoned() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    workflow, journal, broker = _ps107_workflow(
        events, refreshed_quote_at=NOW - timedelta(seconds=10),
    )
    broker.lookup_order = _alpaca_order(execution)
    result = workflow.activate(
        plan=plan, execution=execution, gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=NOW,
        regular_session_open=True, activation_observation=_claim_observation_aged(4.9),
    )
    assert not broker.submissions and not journal.abandoned
    assert "journal:outcome:ACKNOWLEDGED" in events
    assert result.execution.state is PaperExecutionState.SUBMITTED


def test_ps_107_failed_absence_lookup_changes_nothing() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    workflow, journal, broker = _ps107_workflow(
        events, refreshed_quote_at=NOW - timedelta(seconds=10),
    )
    broker.lookup_error = True
    result = workflow.activate(
        plan=plan, execution=execution, gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=NOW,
        regular_session_open=True, activation_observation=_claim_observation_aged(4.9),
    )
    assert not broker.submissions and not journal.abandoned and not journal.outcomes
    # Left for recovery, which abandons it once stale and never sends it late.
    assert result.execution.state is PaperExecutionState.SUBMISSION_PENDING


def test_ps_107_dispatch_time_cancel_abandons_else_quarantines(monkeypatch) -> None:
    plan = _plan()
    at = plan.expires_at - timedelta(seconds=0.5)
    monkeypatch.setitem(globals(), "NOW", at)
    for lookup_error, expected in (
        (False, PaperExecutionState.REJECTED), (True, PaperExecutionState.QUARANTINED),
    ):
        events: list[str] = []
        workflow, journal, broker = _workflow(events)
        workflow._clock = lambda: plan.expires_at + timedelta(seconds=0.1)
        broker.lookup_error = lookup_error
        result = workflow.activate(
            plan=plan, execution=new_paper_execution(plan), gates=_open_gates(),
            approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=at,
            regular_session_open=True,
        )
        assert not broker.submissions
        assert result.eligibility.reasons == ("PLAN_EXPIRED",)
        assert result.execution.state is expected
        assert [item["reason_code"] for item in journal.abandoned] == (
            [] if lookup_error else ["DISPATCH_REVALIDATION_CANCELED"]
        )


def _pending_entry(plan: PaperTradePlan, prepared_at: datetime | None):
    execution = replace(
        new_paper_execution(plan), state=PaperExecutionState.SUBMISSION_PENDING,
        submission_requested=True,
    )
    command = ExecutionCommand(
        CommandKind.SUBMIT_ENTRY, f"paper-entry:{plan.decision_hash}", plan.quantity,
        maximum_limit_price=plan.maximum_entry, order_type="LIMIT", time_in_force="DAY",
    )
    return execution, JournaledDispatch(
        "reserved", command, True, True, True, True, prepared_at=prepared_at,
    )


@pytest.mark.parametrize("gates", [
    # The CTAS shape: recovery context unavailable (kill switch on, no data).
    PaperExecutionGates(provider_connectivity_enabled=True,
                        paper_order_submission_enabled=True, kill_switch_engaged=True),
    _open_gates(),
])
def test_ps_107_stale_reservation_is_abandoned_before_the_gate_and_never_sent(gates) -> None:
    plan = _plan()
    execution, dispatch = _pending_entry(plan, NOW - timedelta(minutes=5, seconds=1))
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    broker.entry_order = _alpaca_order(execution)
    result = workflow.recover_entry_dispatches(
        plan=plan, execution=execution, dispatches=(dispatch,), gates=gates,
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=NOW,
        regular_session_open=True,
    )
    assert not broker.submissions
    assert not any(event.startswith(("quote:", "journal:sent:")) for event in events)
    assert [item["reason_code"] for item in journal.abandoned] == ["UNSENT_RESERVATION_STALE"]
    assert result.execution.state is PaperExecutionState.REJECTED
    assert not result.entry_submission_attempted


def test_ps_107_young_reservation_still_recovers_and_sends_once() -> None:
    plan = _plan()
    execution, dispatch = _pending_entry(plan, NOW - timedelta(minutes=4))
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    broker.entry_order = _alpaca_order(execution)
    result = workflow.recover_entry_dispatches(
        plan=plan, execution=execution, dispatches=(dispatch,), gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=NOW,
        regular_session_open=True,
    )
    assert len(broker.submissions) == 1 and not journal.abandoned
    assert result.execution.state is PaperExecutionState.SUBMITTED


def test_ps_107_abandon_reason_vocabulary_matches_the_terminal_verifier() -> None:
    from swing_trading_assistant.persistence.paper_execution import (
        ENTRY_UNSENT_ABANDON_REASONS,
    )
    from swing_trading_assistant.workflows.paper_execution import (
        UNSENT_ENTRY_ABANDON_REASONS,
    )

    assert UNSENT_ENTRY_ABANDON_REASONS == ENTRY_UNSENT_ABANDON_REASONS


# --- W-47 Part A (A4a, 14.1 item 2): no entry crosses SENT under a killed authority ---


def test_w47_dispatch_refused_at_sent_is_abandoned_as_authority_killed() -> None:
    """k40 (workflow half): the kill committed between claim and SENT."""
    plan = _plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    journal.kill_on_sent = True
    broker.entry_order = _alpaca_order(execution)
    result = workflow.activate(
        plan=plan, execution=execution, gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=NOW,
        regular_session_open=True,
    )
    assert not broker.submissions
    assert not any(event.startswith("journal:sent:") for event in events)
    assert events.index("journal:sent-refused-killed:dispatch-1") < events.index(
        f"broker:lookup:{execution.client_order_id}"
    ) < events.index("journal:abandon:ENTRY_AUTHORITY_KILLED")
    assert [item["reason_code"] for item in journal.abandoned] == ["ENTRY_AUTHORITY_KILLED"]
    assert result.execution.state is PaperExecutionState.REJECTED
    assert not result.entry_submission_attempted


def test_w47_failed_lookup_after_kill_leaves_the_reservation_pending_and_unsent() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    journal.kill_on_sent = True
    broker.lookup_error = True
    result = workflow.activate(
        plan=plan, execution=execution, gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=NOW,
        regular_session_open=True,
    )
    assert not broker.submissions and not journal.abandoned
    assert result.execution.state is PaperExecutionState.SUBMISSION_PENDING


@pytest.mark.parametrize("gates", [
    PaperExecutionGates(provider_connectivity_enabled=True,
                        paper_order_submission_enabled=True, kill_switch_engaged=True),
    _open_gates(),
])
def test_w47_recovery_abandons_a_young_reservation_under_the_kill(gates) -> None:
    """k41 (workflow half): recovery abandons before the submission gate."""
    plan = _plan()
    execution, dispatch = _pending_entry(plan, NOW - timedelta(minutes=1))
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    journal.killed = True
    broker.entry_order = _alpaca_order(execution)
    result = workflow.recover_entry_dispatches(
        plan=plan, execution=execution, dispatches=(dispatch,), gates=gates,
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=NOW,
        regular_session_open=True,
    )
    assert not broker.submissions
    assert not any(event.startswith(("quote:", "journal:sent:")) for event in events)
    assert [item["reason_code"] for item in journal.abandoned] == ["ENTRY_AUTHORITY_KILLED"]
    assert result.execution.state is PaperExecutionState.REJECTED


def test_w47_sent_replay_after_the_kill_stays_lookup_only_and_never_reposts() -> None:
    """14.1 item 2 and k43: a replay of an existing SENT attempt is lookup-only."""
    plan = _plan()
    execution = replace(
        new_paper_execution(plan), state=PaperExecutionState.SUBMISSION_UNCERTAIN,
        submission_requested=True,
    )
    command = ExecutionCommand(
        CommandKind.SUBMIT_ENTRY, f"paper-entry:{plan.decision_hash}", plan.quantity,
        maximum_limit_price=plan.maximum_entry, order_type="LIMIT", time_in_force="DAY",
    )
    sent = JournaledDispatch("sent", command, False, True, True, True, True)
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    journal.killed = True
    journal.kill_on_sent = True
    result = workflow.recover_entry_dispatches(
        plan=plan, execution=execution, dispatches=(sent,), gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=NOW,
        regular_session_open=True,
    )
    assert not broker.submissions and not journal.abandoned
    assert events.count(f"broker:lookup:{execution.client_order_id}") == 1
    assert not any(event.startswith("journal:sent") for event in events)
    assert result.execution.state is not PaperExecutionState.REJECTED


def test_w47_kill_reason_joins_both_abandon_vocabularies() -> None:
    from swing_trading_assistant.persistence.paper_execution import (
        ENTRY_UNSENT_ABANDON_REASONS,
    )
    from swing_trading_assistant.workflows.paper_execution import (
        ENTRY_AUTHORITY_KILLED,
        UNSENT_ENTRY_ABANDON_REASONS,
    )

    assert ENTRY_AUTHORITY_KILLED in UNSENT_ENTRY_ABANDON_REASONS
    assert ENTRY_AUTHORITY_KILLED in ENTRY_UNSENT_ABANDON_REASONS


# --- W-47 B1: the failed-lookup pair (lookup-only SUBMIT_ENTRY + its RECONCILE) ---


def _uncertain_pair(
    plan: PaperTradePlan,
    *,
    entry_lookup: bool = True,
    reconcile_client_id: str | None = None,
    reconcile_quantity: int | None = None,
    state: PaperExecutionState = PaperExecutionState.SUBMISSION_UNCERTAIN,
) -> tuple[PaperExecution, JournaledDispatch, JournaledDispatch]:
    execution = replace(
        new_paper_execution(plan), state=state, submission_requested=True,
        risk_increase_frozen=state is PaperExecutionState.SUBMISSION_UNCERTAIN,
    )
    entry_command = ExecutionCommand(
        CommandKind.SUBMIT_ENTRY, f"paper-entry:{plan.decision_hash}", plan.quantity,
        maximum_limit_price=plan.maximum_entry, order_type="LIMIT", time_in_force="DAY",
    )
    client_id = reconcile_client_id or execution.client_order_id
    reconcile_command = ExecutionCommand(
        CommandKind.RECONCILE, f"reconcile:{client_id}",
        reconcile_quantity if reconcile_quantity is not None else execution.requested_quantity,
        lookup_client_order_id=client_id,
    )
    entry = JournaledDispatch(
        "entry-sent", entry_command, not entry_lookup, True, True, True, entry_lookup,
    )
    reconcile = JournaledDispatch(
        "reconcile-unresolved", reconcile_command, False, True, True, True, True,
    )
    return execution, entry, reconcile


def _recover_pair(
    workflow: PaperExecutionWorkflow,
    plan: PaperTradePlan,
    execution: PaperExecution,
    dispatches: tuple[JournaledDispatch, ...],
):  # type: ignore[no-untyped-def]
    return workflow.recover_entry_dispatches(
        plan=plan, execution=execution, dispatches=dispatches, gates=_open_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=NOW,
        regular_session_open=True,
    )


def test_w47_b1_failed_lookup_pair_reconciles_to_terminal_without_resubmit() -> None:
    plan = _plan()
    execution, entry, reconcile = _uncertain_pair(plan)
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    broker.lookup_order = _alpaca_order(execution, status="expired")

    result = _recover_pair(workflow, plan, execution, (entry, reconcile))

    assert result.execution.state is PaperExecutionState.EXPIRED
    assert "ENTRY_RECOVERY_DISPATCH_INVALID" not in result.execution.discrepancy_codes
    assert not broker.submissions
    assert not any(event.startswith("journal:sent") for event in events)
    assert events.count(f"broker:lookup:{execution.client_order_id}") == 1
    assert result.broker_calls == 1
    assert [(o["dispatch_id"], o["outcome"]) for o in journal.outcomes] == [
        ("reconcile-unresolved", DispatchOutcome.LOOKUP_ACKNOWLEDGED),
    ]
    assert result.entry_submission_attempted is False


def test_w47_b1_failed_lookup_pair_recognises_a_late_fill_and_protects_it() -> None:
    plan = _plan()
    execution, entry, reconcile = _uncertain_pair(plan)
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    broker.lookup_order = _alpaca_order(
        execution, status="filled", filled=str(execution.requested_quantity),
    )
    broker.positions = (AlpacaPaperPosition(
        asset_id="asset-test", symbol=plan.symbol,
        quantity=Decimal(execution.requested_quantity),
        available_quantity=Decimal(execution.requested_quantity),
        side=AlpacaPositionSide.LONG, average_entry_price=Decimal("100.00"),
        current_price=Decimal("100.00"),
        market_value=Decimal("100.00") * execution.requested_quantity,
    ),)

    result = _recover_pair(workflow, plan, execution, (entry, reconcile))

    # A fill seen while risk is frozen quarantines with a protection-recoverable
    # code (existing domain rule); the guarded stop is still placed at once.
    assert result.execution.state is PaperExecutionState.QUARANTINED
    assert result.execution.discrepancy_codes == ("FILL_INCREASED_WHILE_RISK_FROZEN",)
    assert result.execution.filled_quantity == execution.requested_quantity
    assert result.execution.protected_quantity == execution.requested_quantity
    assert [order.side for order in broker.submissions] == [PaperOrderSide.SELL]
    assert broker.submissions[0].stop_price == plan.initial_stop
    assert events.count(f"broker:lookup:{execution.client_order_id}") == 1
    assert journal.outcomes[0]["dispatch_id"] == "reconcile-unresolved"
    assert journal.outcomes[0]["outcome"] is DispatchOutcome.LOOKUP_ACKNOWLEDGED


def test_w47_b1_pair_whose_lookup_fails_again_stays_recoverable() -> None:
    plan = _plan()
    execution, entry, reconcile = _uncertain_pair(plan)
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    broker.lookup_error = True

    result = _recover_pair(workflow, plan, execution, (entry, reconcile))

    assert result.execution == execution  # not quarantined; retried next cycle
    assert not broker.submissions and result.broker_calls == 1
    assert [(o["dispatch_id"], o["outcome"]) for o in journal.outcomes] == [
        ("reconcile-unresolved", DispatchOutcome.LOOKUP_UNRESOLVED),
    ]


def _two_entries(plan, execution, entry, reconcile):  # type: ignore[no-untyped-def]
    second = replace(entry, dispatch_id="entry-second")
    return execution, (entry, second)


def _foreign_reconcile(plan, execution, entry, reconcile):  # type: ignore[no-untyped-def]
    _, _, foreign = _uncertain_pair(plan, reconcile_client_id="paper-other-client-id")
    return execution, (entry, foreign)


def _unsent_entry_with_reconcile(plan, execution, entry, reconcile):  # type: ignore[no-untyped-def]
    pending, unsent, matching = _uncertain_pair(
        plan, entry_lookup=False, state=PaperExecutionState.SUBMISSION_PENDING,
    )
    return pending, (unsent, matching)


def _pair_on_pending_execution(plan, execution, entry, reconcile):  # type: ignore[no-untyped-def]
    pending, sent, matching = _uncertain_pair(
        plan, state=PaperExecutionState.SUBMISSION_PENDING,
    )
    return pending, (sent, matching)


def _partial_reconcile(plan, execution, entry, reconcile):  # type: ignore[no-untyped-def]
    _, _, smaller = _uncertain_pair(plan, reconcile_quantity=plan.quantity - 1)
    return execution, (entry, smaller)


def _pair_plus_a_second_reconcile(plan, execution, entry, reconcile):  # type: ignore[no-untyped-def]
    extra = replace(reconcile, dispatch_id="reconcile-extra")
    return execution, (entry, reconcile, extra)


@pytest.mark.parametrize(
    "combine",
    [
        _two_entries,
        _foreign_reconcile,
        _unsent_entry_with_reconcile,
        _pair_on_pending_execution,
        _partial_reconcile,
        _pair_plus_a_second_reconcile,
    ],
)
def test_w47_b1_other_entry_combinations_still_quarantine(combine) -> None:  # type: ignore[no-untyped-def]
    plan = _plan()
    execution, entry, reconcile = _uncertain_pair(plan)
    execution, dispatches = combine(plan, execution, entry, reconcile)
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    broker.lookup_order = _alpaca_order(execution, status="expired")

    result = _recover_pair(workflow, plan, execution, dispatches)

    assert result.execution.state is PaperExecutionState.QUARANTINED
    assert result.execution.discrepancy_codes == ("ENTRY_RECOVERY_DISPATCH_INVALID",)
    assert result.broker_calls == 0
    assert not broker.submissions
    assert not any(event.startswith("broker:") for event in events)
    assert journal.outcomes == []
