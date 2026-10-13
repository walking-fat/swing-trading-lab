"""PS-101: a quarantined partial entry is protected and never crashes a cycle.

ADI, 2026-10-13 (docs/reviews/2026-10-13-adi-quarantine-incident.md): a BUY
LIMIT for 28 @ 413.53 partially filled 10. The same-cycle protective SELL STOP
(10 @ 396.20 GTC) went out while the 18-share BUY remainder was still working;
Alpaca rejected it (wash-trade check), the entry went QUARANTINED
(PROTECTIVE_SUBMISSION_REJECTED), and the remainder cancel was acknowledged.
Every later cycle read the order ``canceled`` (10 filled) and raised
``Invalid order-intent transition: QUARANTINED -> CANCELED``; ADI had no stop.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from test_paper_execution_workflow import FakeBroker, FakeJournal, FakeQuoteSource

from swing_trading_assistant.brokers import (
    AlpacaPaperClient,
    AlpacaPaperError,
    AlpacaPaperOrder,
    AlpacaPaperPosition,
    AlpacaPositionSide,
    PaperOrderRequest,
    PaperOrderSide,
    PaperOrderType,
    PaperTimeInForce,
    client_order_id_for,
)
from swing_trading_assistant.execution import (
    ApprovalStatus,
    BrokerOrderObservation,
    BrokerOrderStatus,
    CommandKind,
    EligibilityOutcome,
    EligibilityReview,
    ExecutionApproval,
    ExecutionCommand,
    PaperExecution,
    PaperExecutionGates,
    PaperExecutionState,
    apply_broker_observation,
    new_paper_execution,
    protection_recovery_idempotency_key,
    quarantine_execution,
    request_submission,
)
from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.planning import (
    PaperTradePlan,
    PortfolioSnapshot,
    build_paper_trade_plan,
)
from swing_trading_assistant.strategy.champion_v1 import Regime, SignalCandidate
from swing_trading_assistant.workflows.paper_execution import (
    DispatchOutcome,
    JournaledDispatch,
    PaperExecutionWorkflow,
)

# The live sequence's offsets (ACK 16:00:46Z, partial +2 s, first crash +36 s),
# placed before the shared worker-test clock (2025-03-10 14:00Z).
ACK_AT = datetime(2025, 3, 10, 13, 50, 46, tzinfo=UTC)
PARTIAL_AT = ACK_AT + timedelta(seconds=2)
CYCLE_AT = ACK_AT + timedelta(seconds=36)
ENTRY_ID = "e06288d7-f652-4724-9d2e-6843246e4bc8"
FILLED = 10
APPROVAL = ExecutionApproval(ApprovalStatus.NOT_REQUIRED)
WASH_TRADE = AlpacaPaperError(
    "Alpaca Paper submit order failed with HTTP 403.",
    http_status=403,
    broker_error_code="40310000",
    broker_error_message="potential wash trade detected. use complex orders",
)


def _adi_plan() -> PaperTradePlan:
    candidate = SignalCandidate(
        pivot_session=date(2025, 3, 6),
        signal_session=date(2025, 3, 7),
        pivot_high=Decimal("414"),
        pullback_low=Decimal("398"),
        pullback_depth=Decimal("0.04"),
        atr14=Decimal("7"),
        confirmation_count=3,
        confirmation_predicates=(True, True, True),
        entry_trigger=Decimal("410.00"),
        maximum_entry=Decimal("413.53"),
        initial_stop=Decimal("396.20"),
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
        symbol="ADI",
        candidate=candidate,
        regime=Regime.GREEN,
        portfolio=PortfolioSnapshot(Decimal("100000"), Decimal("100000")),
        activation_sessions=sessions,
    )
    assert plan is not None
    assert (plan.quantity, plan.maximum_entry, plan.initial_stop) == (
        28, Decimal("413.53"), Decimal("396.20"),
    )
    return plan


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


def _entry_order(
    plan: PaperTradePlan, execution: PaperExecution, status: str, filled: int,
) -> AlpacaPaperOrder:
    return AlpacaPaperOrder(
        broker_order_id=ENTRY_ID,
        client_order_id=execution.client_order_id,
        symbol=plan.symbol,
        quantity=Decimal(plan.quantity),
        filled_quantity=Decimal(filled),
        side=PaperOrderSide.BUY,
        order_type="limit",
        time_in_force="day",
        status=status,
        limit_price=plan.maximum_entry,
        stop_price=None,
        submitted_at=ACK_AT.isoformat(),
        filled_at=None,
        canceled_at=None,
    )


def _observation(
    plan: PaperTradePlan, execution: PaperExecution, status: BrokerOrderStatus,
    filled: int, at: datetime,
) -> BrokerOrderObservation:
    return BrokerOrderObservation(
        broker_order_id=ENTRY_ID,
        client_order_id=execution.client_order_id,
        symbol=plan.symbol,
        side="BUY",
        requested_quantity=plan.quantity,
        limit_price=plan.maximum_entry,
        status=status,
        cumulative_filled_quantity=filled,
        observed_at=at,
    )


def adi_quarantined_execution(plan: PaperTradePlan) -> PaperExecution:
    """The journaled ADI entry at 16:00:48.252Z (execution v5), from the live sequence.

    SUBMIT 28 LIMIT DAY -> ACK ``new`` -> PS-091 re-read ``partially_filled``
    10/28 -> stop 10 @ 396.20 REJECTED (BUY remainder still open) -> remainder
    cancel ACKNOWLEDGED -> QUARANTINED (PROTECTIVE_SUBMISSION_REJECTED).
    """
    requested = request_submission(
        new_paper_execution(plan), plan, EligibilityReview(EligibilityOutcome.ELIGIBLE, (), ()),
    ).execution
    acknowledged = apply_broker_observation(
        requested, plan, _observation(plan, requested, BrokerOrderStatus.NEW, 0, ACK_AT),
    ).execution
    partial = apply_broker_observation(
        acknowledged, plan,
        _observation(plan, acknowledged, BrokerOrderStatus.PARTIALLY_FILLED, FILLED, PARTIAL_AT),
    )
    assert [command.kind for command in partial.commands] == [
        CommandKind.ENSURE_PROTECTIVE_STOP, CommandKind.CANCEL_ENTRY_REMAINDER,
    ]
    quarantined = quarantine_execution(partial.execution, "PROTECTIVE_SUBMISSION_REJECTED")
    execution = quarantined.execution
    assert execution.state is PaperExecutionState.QUARANTINED
    assert (execution.filled_quantity, execution.protected_quantity) == (FILLED, 0)
    assert execution.last_broker_status is BrokerOrderStatus.PARTIALLY_FILLED
    assert execution.cancel_requested and execution.risk_increase_frozen
    return execution


def _position(plan: PaperTradePlan, quantity: int) -> AlpacaPaperPosition:
    return AlpacaPaperPosition(
        asset_id=str(uuid4()),
        symbol=plan.symbol,
        quantity=Decimal(quantity),
        available_quantity=Decimal(quantity),
        side=AlpacaPositionSide.LONG,
        average_entry_price=Decimal("412.90"),
        current_price=Decimal("411.00"),
        market_value=Decimal("411.00") * quantity,
    )


def _open_sell(
    plan: PaperTradePlan, *, client_order_id: str, quantity: int,
    stop: Decimal | None = None, order_type: str = "stop",
) -> AlpacaPaperOrder:
    return AlpacaPaperOrder(
        broker_order_id=str(uuid4()),
        client_order_id=client_order_id,
        symbol=plan.symbol,
        quantity=Decimal(quantity),
        filled_quantity=Decimal(0),
        side=PaperOrderSide.SELL,
        order_type=order_type,
        time_in_force="gtc",
        status="new",
        limit_price=None,
        stop_price=stop if stop is not None else plan.initial_stop,
        submitted_at=CYCLE_AT.isoformat(),
        filled_at=None,
        canceled_at=None,
    )


class WashTradeBroker(FakeBroker):
    """Alpaca Paper as observed: a SELL stop is rejected while a BUY can cross.

    The entry fills 10 of 28, a cancel makes it ``canceled`` (10 filled), and
    any sell stop submitted while the BUY is open gets HTTP 403 / 40310000.
    """

    def __init__(self, events: list[str], plan: PaperTradePlan, execution: PaperExecution,
                 *, entry_status: str = "partially_filled",
                 statuses_after_cancel: tuple[str, ...] = ("canceled",)) -> None:
        super().__init__(events)
        self.plan = plan
        self.execution = execution
        self.entry_status = entry_status
        self.statuses_after_cancel = list(statuses_after_cancel)
        self.positions = (_position(plan, FILLED),)
        self.live_stops: list[AlpacaPaperOrder] = []
        self.rejections = 0

    def _entry(self) -> AlpacaPaperOrder:
        filled = 0 if self.entry_status == "new" else FILLED
        return _entry_order(self.plan, self.execution, self.entry_status, filled)

    def _buy_open(self) -> bool:
        return self.entry_status in {"new", "accepted", "partially_filled", "pending_cancel"}

    def submit_order(self, order: PaperOrderRequest) -> AlpacaPaperOrder:
        if order.side is PaperOrderSide.BUY:
            self.submissions.append(order)
            self.events.append("broker:submit:buy")
            self.entry_status = "new"
            return self._entry()
        if self._buy_open():
            self.submissions.append(order)
            self.events.append("broker:submit:sell:rejected")
            self.rejections += 1
            raise WASH_TRADE
        stop = super().submit_order(order)
        stop = replace(stop, broker_order_id=str(uuid4()), status="new")
        self.live_stops.append(stop)
        return stop

    def cancel_order(self, broker_order_id: str) -> None:
        assert broker_order_id == ENTRY_ID
        self.events.append(f"broker:cancel:{broker_order_id}")
        if self.statuses_after_cancel:
            self.entry_status = self.statuses_after_cancel.pop(0)

    def get_order(self, broker_order_id: str) -> AlpacaPaperOrder:
        assert broker_order_id == ENTRY_ID
        self.events.append(f"broker:get:{broker_order_id}")
        if self.entry_status == "new":
            self.entry_status = "partially_filled"
        elif self.entry_status == "pending_cancel" and self.statuses_after_cancel:
            self.entry_status = self.statuses_after_cancel.pop(0)
        return self._entry()

    def get_order_by_client_order_id(self, client_order_id: str) -> AlpacaPaperOrder:
        self.events.append(f"broker:lookup:{client_order_id}")
        for stop in self.live_stops:
            if stop.client_order_id == client_order_id:
                return stop
        raise AlpacaPaperError("not found")

    def list_orders(self, **values: object) -> tuple[AlpacaPaperOrder, ...]:
        assert values.get("status") == "open" and values.get("symbols") == (self.plan.symbol,)
        self.events.append("broker:open-orders")
        entry = (self._entry(),) if self._buy_open() else ()
        return (*entry, *self.live_stops, *self.open_orders)


def _workflow(
    broker: FakeBroker, events: list[str], *, clock_at: datetime = CYCLE_AT, reads: int = 0,
) -> tuple[PaperExecutionWorkflow, FakeJournal]:
    journal = FakeJournal(events)
    workflow = PaperExecutionWorkflow(
        journal=journal,
        quote_source=FakeQuoteSource(events, symbol="ADI"),
        broker=broker,
        clock=lambda: clock_at,
        entry_fill_observation_reads=reads,
        sleep=lambda _seconds: events.append("sleep"),
    )
    return workflow, journal


def _reconcile(workflow: PaperExecutionWorkflow, plan: PaperTradePlan, execution: PaperExecution):
    return workflow.reconcile(
        plan=plan, execution=execution, gates=_gates(), approval=APPROVAL, now=CYCLE_AT,
    )


def _sells(broker: FakeBroker) -> list[PaperOrderRequest]:
    return [order for order in broker.submissions if order.side is PaperOrderSide.SELL]


# (a) a terminal broker fact of a quarantined entry is recorded, never a crash.


@pytest.mark.parametrize("status", [BrokerOrderStatus.CANCELED, BrokerOrderStatus.EXPIRED])
def test_ps_101_terminal_status_of_quarantined_entry_is_recorded_not_regressed(
    status: BrokerOrderStatus,
) -> None:
    plan = _adi_plan()
    execution = adi_quarantined_execution(plan)

    transition = apply_broker_observation(
        execution, plan, _observation(plan, execution, status, FILLED, CYCLE_AT),
    )

    assert transition.execution.state is PaperExecutionState.QUARANTINED
    assert transition.execution.last_broker_status is status
    assert transition.execution.last_broker_observed_at == CYCLE_AT
    assert transition.execution.discrepancy_codes == ("PROTECTIVE_SUBMISSION_REJECTED",)
    assert transition.execution.risk_increase_frozen
    assert not transition.commands and not transition.discrepancy_codes
    # The same terminal fact again is a pure duplicate.
    again = apply_broker_observation(
        transition.execution, plan,
        _observation(plan, execution, status, FILLED, CYCLE_AT + timedelta(seconds=30)),
    )
    assert again.execution == transition.execution and not again.commands


# (b) recovery protection for the live ADI state.


def test_ps_101_adi_first_cycle_after_deploy_sends_exactly_one_recovery_stop() -> None:
    plan = _adi_plan()
    execution = adi_quarantined_execution(plan)
    events: list[str] = []
    broker = WashTradeBroker(events, plan, execution, entry_status="canceled")
    workflow, journal = _workflow(broker, events)

    result = _reconcile(workflow, plan, execution)

    sells = _sells(broker)
    assert len(sells) == 1
    stop = sells[0]
    assert stop.quantity == FILLED
    assert stop.stop_price == Decimal("396.20")
    assert stop.order_type is PaperOrderType.STOP
    assert stop.time_in_force is PaperTimeInForce.GTC
    assert stop.idempotency_key == protection_recovery_idempotency_key(
        execution.client_order_id, FILLED, 1
    )
    # Read entry -> journal it -> read broker truth -> journal the intent -> SENT -> POST.
    assert (
        events.index(f"broker:get:{ENTRY_ID}")
        < events.index("journal:transition:QUARANTINED")
        < events.index("broker:positions")
        < events.index("broker:open-orders")
        < events.index(f"journal:protection-recovery:{FILLED}")
        < max(index for index, event in enumerate(events) if event.startswith("journal:sent:"))
        < events.index("broker:submit:sell")
    )
    assert result.execution.state is PaperExecutionState.QUARANTINED
    assert result.execution.protected_quantity == FILLED
    assert result.execution.last_broker_status is BrokerOrderStatus.CANCELED
    assert not result.execution.risk_increase_frozen
    assert result.protection_recovery_codes == ("PS101_RECOVERY_STOP_CONFIRMED",)
    assert not result.reconciliation.clean  # still quarantined: owner review remains

    # Next cycle: the stop is confirmed in the journal; nothing more is sent.
    events.clear()
    again = _reconcile(workflow, plan, result.execution)
    assert len(_sells(broker)) == 1
    assert "broker:positions" not in events
    assert again.execution.protected_quantity == FILLED
    assert again.protection_recovery_codes == ()


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("open_buy", "PS101_OPEN_BUY_PRESENT"),
        ("external_sell", "PS101_UNKNOWN_OPEN_SELL_PRESENT"),
        ("manual_stop", "PS101_UNKNOWN_OPEN_SELL_PRESENT"),
        ("system_stop_live", "PS101_SYSTEM_PROTECTION_ALREADY_LIVE"),
        ("flat", "PS101_NO_BROKER_POSITION"),
        ("position_mismatch", "PS101_POSITION_FILL_MISMATCH"),
    ],
)
def test_ps_101_recovery_never_submits_against_unsafe_broker_truth(case: str, code: str) -> None:
    plan = _adi_plan()
    execution = adi_quarantined_execution(plan)
    events: list[str] = []
    broker = WashTradeBroker(events, plan, execution, entry_status="canceled")
    if case == "open_buy":
        other_buy = replace(
            _entry_order(plan, execution, "new", 0),
            broker_order_id=str(uuid4()), client_order_id="sta-v1-other-buy",
        )
        broker.open_orders = (other_buy,)
    elif case == "external_sell":
        broker.open_orders = (
            _open_sell(plan, client_order_id="manual-limit", quantity=FILLED, order_type="limit"),
        )
    elif case == "manual_stop":
        broker.open_orders = (_open_sell(plan, client_order_id="owner-stop", quantity=FILLED),)
    elif case == "system_stop_live":
        broker.open_orders = (
            _open_sell(
                plan, quantity=FILLED,
                client_order_id=client_order_id_for(f"protect:{execution.client_order_id}:10"),
            ),
        )
    elif case == "flat":
        broker.positions = ()
    else:
        broker.positions = (_position(plan, FILLED + 1),)
    workflow, journal = _workflow(broker, events)

    result = _reconcile(workflow, plan, execution)

    assert _sells(broker) == []
    assert not any(event.startswith("journal:protection-recovery:") for event in events)
    assert code in result.protection_recovery_codes
    assert code in journal.blocked_codes
    assert result.execution.state is PaperExecutionState.QUARANTINED
    assert result.execution.protected_quantity == 0


def test_ps_101_recovery_waits_while_the_entry_buy_is_still_open() -> None:
    plan = _adi_plan()
    execution = adi_quarantined_execution(plan)
    events: list[str] = []
    broker = WashTradeBroker(events, plan, execution, entry_status="pending_cancel",
                             statuses_after_cancel=())
    workflow, journal = _workflow(broker, events)

    result = _reconcile(workflow, plan, execution)

    assert _sells(broker) == []
    assert "broker:positions" not in events
    assert "PS101_ENTRY_ORDER_NOT_TERMINAL" in result.protection_recovery_codes
    assert result.execution.state is PaperExecutionState.QUARANTINED


def test_ps_101_untrusted_quarantine_reason_is_left_alone() -> None:
    plan = _adi_plan()
    execution = replace(
        adi_quarantined_execution(plan),
        discrepancy_codes=("PROTECTIVE_SUBMISSION_REJECTED", "SYMBOL_MISMATCH"),
    )
    events: list[str] = []
    broker = WashTradeBroker(events, plan, execution, entry_status="canceled")
    workflow, _ = _workflow(broker, events)

    result = _reconcile(workflow, plan, execution)

    assert _sells(broker) == []
    assert "broker:positions" not in events
    assert "PS101_QUARANTINE_REASON_NOT_RECOVERABLE" in result.protection_recovery_codes


def test_ps_101_recovery_attempts_are_bounded_and_rejections_are_diagnosable() -> None:
    plan = _adi_plan()
    execution = adi_quarantined_execution(plan)
    events: list[str] = []
    broker = WashTradeBroker(events, plan, execution, entry_status="canceled")
    broker.reject_protection = True
    broker.rejection = AlpacaPaperError(
        "Alpaca Paper submit order failed with HTTP 422.",
        http_status=422,
        broker_error_code="42210000",
        broker_error_message="stop price must not be greater than base price",
    )
    workflow, journal = _workflow(broker, events)

    current = execution
    for _ in range(4):
        result = _reconcile(workflow, plan, current)
        current = result.execution

    keys = [order.idempotency_key for order in _sells(broker)]
    assert keys == [
        protection_recovery_idempotency_key(execution.client_order_id, FILLED, 1),
        protection_recovery_idempotency_key(execution.client_order_id, FILLED, 2),
    ]
    assert "PS101_RECOVERY_ATTEMPTS_EXHAUSTED" in result.protection_recovery_codes
    assert current.state is PaperExecutionState.QUARANTINED
    assert current.protected_quantity == 0
    rejected = [
        outcome for outcome in journal.outcomes
        if outcome["outcome"] is DispatchOutcome.REJECTED
    ]
    assert len(rejected) == 2
    assert rejected[0]["rejection"] == {
        "http_status": 422,
        "broker_error_code": "42210000",
        "broker_error_message": "stop price must not be greater than base price",
    }


def test_ps_101_ambiguous_recovery_stop_is_resolved_by_lookup_only() -> None:
    plan = _adi_plan()
    execution = adi_quarantined_execution(plan)
    events: list[str] = []
    broker = WashTradeBroker(events, plan, execution, entry_status="canceled")
    workflow, journal = _workflow(broker, events)
    key = protection_recovery_idempotency_key(execution.client_order_id, FILLED, 1)
    # A previous worker crashed after SENT; the stop did reach the broker.
    accepted = replace(
        _open_sell(plan, client_order_id=client_order_id_for(key), quantity=FILLED),
    )
    broker.live_stops.append(accepted)
    sent = JournaledDispatch(
        "sent-recovery",
        ExecutionCommand(
            CommandKind.ENSURE_PROTECTIVE_STOP, key, FILLED, broker_order_id=ENTRY_ID,
            order_type="STOP_MARKET", time_in_force="GTC",
            protective_stop_price=plan.initial_stop,
        ),
        False, True, True, True, True,
    )
    canceled = apply_broker_observation(
        execution, plan,
        _observation(plan, execution, BrokerOrderStatus.CANCELED, FILLED, CYCLE_AT),
    ).execution

    result = workflow.recover_entry_dispatches(
        plan=plan, execution=canceled, dispatches=(sent,), gates=_gates(), approval=APPROVAL,
        now=CYCLE_AT,
    )

    assert _sells(broker) == []
    assert f"broker:lookup:{client_order_id_for(key)}" in events
    assert result.execution.protected_quantity == FILLED
    assert result.execution.state is PaperExecutionState.QUARANTINED


# (c) root cause: never send the stop while the BUY remainder is open.


def test_ps_101_adi_sequence_now_cancels_first_and_protects_without_rejection() -> None:
    plan = _adi_plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    broker = WashTradeBroker(events, plan, execution, entry_status="new")
    workflow, _ = _workflow(broker, events, clock_at=ACK_AT, reads=6)
    # ACK ``new``; the PS-091 same-cycle re-read sees 10/28 and runs follow-ups.
    acknowledged = apply_broker_observation(
        request_submission(
            execution, plan, EligibilityReview(EligibilityOutcome.ELIGIBLE, (), ()),
        ).execution,
        plan,
        _observation(plan, execution, BrokerOrderStatus.NEW, 0, ACK_AT),
    ).execution
    observed, calls = workflow._observe_acknowledged_entry(plan, acknowledged)

    assert broker.rejections == 0
    sells = _sells(broker)
    assert [(order.quantity, order.stop_price) for order in sells] == [
        (FILLED, Decimal("396.20")),
    ]
    assert (
        events.index(f"broker:cancel:{ENTRY_ID}")
        < events.index("journal:transition:CANCELED")
        < events.index("broker:submit:sell")
    )
    assert observed.state is PaperExecutionState.CANCELED
    assert observed.protected_quantity == FILLED
    assert not observed.discrepancy_codes
    assert calls >= 3


def test_ps_101_stop_stays_journaled_while_cancel_is_pending_then_goes_out() -> None:
    plan = _adi_plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    broker = WashTradeBroker(
        events, plan, execution, entry_status="new",
        statuses_after_cancel=("pending_cancel",),
    )
    workflow, _ = _workflow(broker, events, clock_at=ACK_AT, reads=2)
    acknowledged = apply_broker_observation(
        request_submission(
            execution, plan, EligibilityReview(EligibilityOutcome.ELIGIBLE, (), ()),
        ).execution,
        plan,
        _observation(plan, execution, BrokerOrderStatus.NEW, 0, ACK_AT),
    ).execution

    observed, _ = workflow._observe_acknowledged_entry(plan, acknowledged)

    assert broker.rejections == 0 and _sells(broker) == []
    assert observed.state is PaperExecutionState.CANCEL_PENDING
    assert observed.protected_quantity == 0
    assert not observed.discrepancy_codes

    # Next cycle: the cancel has landed; the still-unsent stop dispatch resumes.
    broker.entry_status = "canceled"
    pending = (
        JournaledDispatch(
            "pending-protection",
            ExecutionCommand(
                CommandKind.ENSURE_PROTECTIVE_STOP,
                f"protect:{execution.client_order_id}:{FILLED}", FILLED,
                broker_order_id=ENTRY_ID, order_type="STOP_MARKET", time_in_force="GTC",
                protective_stop_price=plan.initial_stop,
            ),
            True, True, True, True,
        ),
    )
    events.clear()
    resumed = workflow.recover_entry_dispatches(
        plan=plan, execution=observed, dispatches=pending, gates=_gates(), approval=APPROVAL,
        now=ACK_AT,
    )
    assert broker.rejections == 0
    assert [order.quantity for order in _sells(broker)] == [FILLED]
    assert events.index(f"broker:get:{ENTRY_ID}") < events.index("broker:submit:sell")
    assert resumed.execution.state is PaperExecutionState.CANCELED
    assert resumed.execution.protected_quantity == FILLED


# (d) rejected attempts keep the broker's status and error, nothing secret.


def test_ps_101_alpaca_rejection_keeps_status_code_and_message_only() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={"code": 40310000, "message": "potential wash trade detected. use complex orders"},
        )

    client = AlpacaPaperClient(
        "fake-key", "fake-secret", order_submission_enabled=True,
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(AlpacaPaperError) as raised:
            client.submit_order(PaperOrderRequest(
                symbol="ADI", quantity=10, side=PaperOrderSide.SELL,
                order_type=PaperOrderType.STOP, time_in_force=PaperTimeInForce.GTC,
                idempotency_key="protect:test:10", stop_price=Decimal("396.20"),
            ))
    finally:
        client.close()
    assert raised.value.rejection_details() == {
        "http_status": 403,
        "broker_error_code": "40310000",
        "broker_error_message": "potential wash trade detected. use complex orders",
    }
    assert "fake" not in str(raised.value.rejection_details())


def test_ps_101_alpaca_rejection_drops_credential_like_or_unparseable_bodies() -> None:
    responses = iter([
        httpx.Response(403, json={"code": 1, "message": "invalid APCA-API-KEY-ID fake-key"}),
        httpx.Response(422, content=b"<html>nope</html>"),
    ])
    client = AlpacaPaperClient(
        "fake-key", "fake-secret", order_submission_enabled=True,
        transport=httpx.MockTransport(lambda request: next(responses)),
    )
    request = PaperOrderRequest(
        symbol="ADI", quantity=10, side=PaperOrderSide.SELL,
        order_type=PaperOrderType.STOP, time_in_force=PaperTimeInForce.GTC,
        idempotency_key="protect:test:10", stop_price=Decimal("396.20"),
    )
    try:
        with pytest.raises(AlpacaPaperError) as first:
            client.submit_order(request)
        with pytest.raises(AlpacaPaperError) as second:
            client.submit_order(request)
    finally:
        client.close()
    assert first.value.rejection_details() == {"http_status": 403, "broker_error_code": "1"}
    assert second.value.rejection_details() == {"http_status": 422}


# Worker: the ADI cycle is BLOCKED (not FAILED_CLOSED) and other exits still run.


def test_ps_101_worker_cycle_with_adi_state_is_blocked_and_exits_still_run() -> None:
    from test_worker import (
        NOW,
        FakeFactory,
        _exit_facts,
        _preflight,
        _runtime,
        _settings,
        _stable_exit_work,
    )
    from test_worker import _plan as _other_plan

    from swing_trading_assistant.worker import (
        PaperExecutionWork,
        PaperExitRecoveryBatch,
        WorkerCycleStatus,
        run_worker_cycle,
    )

    plan = _adi_plan()
    execution = adi_quarantined_execution(plan)
    events: list[str] = []
    broker = WashTradeBroker(events, plan, execution, entry_status="canceled")
    workflow = PaperExecutionWorkflow(
        journal=FakeJournal(events), quote_source=FakeQuoteSource(events, symbol="ADI"),
        broker=broker, clock=lambda: NOW,
    )
    # A protected SNOW/ABBV-style holding under exit supervision.
    held = _stable_exit_work(_other_plan())
    runtime, _ = _runtime(
        events,
        exit_batch=PaperExitRecoveryBatch((held,)),
        exit_facts=_exit_facts(held),
        preflight=_preflight(candidate_plan=None),
        recovery=(PaperExecutionWork(plan, execution),),
    )

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=replace(runtime, execution_workflow=workflow)),
        now=NOW,
    )

    assert report.status == WorkerCycleStatus.BLOCKED
    assert "WORKER_CYCLE_FAILED" not in report.reason_codes
    assert "EXISTING_INTENT_REQUIRES_ATTENTION" in report.reason_codes
    assert "PS101_RECOVERY_STOP_CONFIRMED" in report.reason_codes
    assert report.review_states == ("QUARANTINED",)
    assert events.index("exit-apply") < events.index("broker:submit:sell")
    assert [(order.quantity, order.stop_price) for order in _sells(broker)] == [
        (FILLED, plan.initial_stop),
    ]
    assert not report.submission_attempted


def test_ps_101_recovery_adapter_accepts_followup_intents_of_the_same_plan() -> None:
    """A SENT stop owns its own intent; recovery must resolve it, not crash."""
    from test_paper_worker_runtime import FakeRepository

    from swing_trading_assistant.paper_worker_runtime import PostgresPaperRecoveryAdapter
    from swing_trading_assistant.persistence.paper_execution import (
        OutstandingDispatch,
        RecoverablePaperWork,
    )

    plan = _adi_plan()
    execution = adi_quarantined_execution(plan)
    key = protection_recovery_idempotency_key(execution.client_order_id, FILLED, 1)
    entry_intent, stop_intent, plan_id = uuid4(), uuid4(), uuid4()
    stop = OutstandingDispatch(
        uuid4(), stop_intent, "ENSURE_PROTECTIVE_STOP",
        ExecutionCommand(
            CommandKind.ENSURE_PROTECTIVE_STOP, key, FILLED, broker_order_id=ENTRY_ID,
            order_type="STOP_MARKET", time_in_force="GTC",
            protective_stop_price=plan.initial_stop,
        ),
        uuid4(), 1, "SENT", "PENDING", False, True,
    )
    repository = FakeRepository()
    repository.recoverable = (
        RecoverablePaperWork(entry_intent, plan_id, plan, execution, "QUARANTINED", (stop,)),
    )
    batch = PostgresPaperRecoveryAdapter(repository).recoverable_work(now=CYCLE_AT)
    assert batch.requires_lookup_count == 1
    assert batch.work_items[0].recovery_dispatches[0].command.idempotency_key == key

    foreign_entry = replace(
        stop, purpose="ENTRY",
        command=ExecutionCommand(
            CommandKind.SUBMIT_ENTRY, f"paper-entry:{plan.decision_hash}", plan.quantity,
            maximum_limit_price=plan.maximum_entry, order_type="LIMIT", time_in_force="DAY",
        ),
    )
    repository.recoverable = (
        RecoverablePaperWork(
            entry_intent, plan_id, plan, execution, "QUARANTINED", (foreign_entry,),
        ),
    )
    with pytest.raises(ValueError, match="different execution"):
        PostgresPaperRecoveryAdapter(repository).recoverable_work(now=CYCLE_AT)


# Real PostgreSQL journal (called from the rolled-back claimed-plan fixture in
# test_entry_claim_postgres.py; each case runs in its own savepoint).


def assert_postgres_ps101_quarantined_partial_entry(factory, connection, plan, portfolio_id, now):
    """Replay the ADI journal on PostgreSQL, then every terminal broker status.

    QUARANTINED + canceled/expired/rejected/filled must append the broker
    observation and an audit fact, keep the intent QUARANTINED, and never raise
    (on both the entry and the exit journal). From the canceled state the
    workflow then sends one recovery stop, journal-first, that the preflight
    recognizes as a known open order, and a restart resolves a SENT attempt by
    lookup only.
    """
    from sqlalchemy import text

    from swing_trading_assistant.persistence.paper_execution import (
        _known_open_orders_from_session,
    )
    from swing_trading_assistant.persistence.paper_exit import PostgresPaperExitJournal
    from swing_trading_assistant.persistence.paper_workflow import PostgresPaperExecutionJournal

    assert plan.quantity >= 2
    filled = max(1, plan.quantity // 3)
    journal = PostgresPaperExecutionJournal(factory)
    requested = request_submission(
        new_paper_execution(plan), plan, EligibilityReview(EligibilityOutcome.ELIGIBLE, (), ()),
    )
    dispatch = journal.prepare_entry_submission(
        plan=plan, execution=requested.execution, command=requested.commands[0], prepared_at=now,
    )
    assert journal.mark_dispatch_sent(dispatch_id=dispatch.dispatch_id, sent_at=now)
    entry_id = str(uuid4())
    client_id = requested.execution.client_order_id

    def entry(status: str, quantity_filled: int) -> AlpacaPaperOrder:
        return AlpacaPaperOrder(
            broker_order_id=entry_id, client_order_id=client_id, symbol=plan.symbol,
            quantity=Decimal(plan.quantity), filled_quantity=Decimal(quantity_filled),
            side=PaperOrderSide.BUY, order_type="limit", time_in_force="day", status=status,
            limit_price=plan.maximum_entry, stop_price=None, submitted_at=now.isoformat(),
            filled_at=None, canceled_at=None,
        )

    def observation(status, quantity_filled, at):
        return BrokerOrderObservation(
            broker_order_id=entry_id, client_order_id=client_id, symbol=plan.symbol,
            side="BUY", requested_quantity=plan.quantity, limit_price=plan.maximum_entry,
            status=status, cumulative_filled_quantity=quantity_filled, observed_at=at,
        )

    # The live sequence, journal-first, exactly as the old dispatch order wrote it.
    acknowledged = entry("new", 0)
    journal.record_dispatch_outcome(
        dispatch_id=dispatch.dispatch_id, outcome=DispatchOutcome.ACKNOWLEDGED,
        broker_order=acknowledged, recorded_at=now,
    )
    submitted = apply_broker_observation(
        requested.execution, plan, observation(BrokerOrderStatus.NEW, 0, now),
    )
    journal.journal_transition(
        plan=plan, transition=submitted, broker_order=acknowledged, recorded_at=now,
    )
    partial_at = now + timedelta(seconds=2)
    partial = apply_broker_observation(
        submitted.execution, plan,
        observation(BrokerOrderStatus.PARTIALLY_FILLED, filled, partial_at),
    )
    followups = journal.journal_transition(
        plan=plan, transition=partial, broker_order=entry("partially_filled", filled),
        recorded_at=partial_at,
    )
    protect = next(d for d in followups if d.command.kind is CommandKind.ENSURE_PROTECTIVE_STOP)
    cancel = next(d for d in followups if d.command.kind is CommandKind.CANCEL_ENTRY_REMAINDER)
    assert journal.mark_dispatch_sent(dispatch_id=protect.dispatch_id, sent_at=partial_at)
    journal.record_dispatch_outcome(
        dispatch_id=protect.dispatch_id, outcome=DispatchOutcome.REJECTED, broker_order=None,
        recorded_at=partial_at, rejection=WASH_TRADE.rejection_details(),
    )
    assert journal.mark_dispatch_sent(dispatch_id=cancel.dispatch_id, sent_at=partial_at)
    journal.record_dispatch_outcome(
        dispatch_id=cancel.dispatch_id, outcome=DispatchOutcome.CANCEL_REQUESTED,
        broker_order=None, recorded_at=partial_at,
    )
    quarantined = quarantine_execution(partial.execution, "PROTECTIVE_SUBMISSION_REJECTED")
    journal.journal_transition(
        plan=plan, transition=quarantined, broker_order=None, recorded_at=partial_at,
    )
    entry_intent = connection.execute(text(
        "SELECT id FROM order_intents WHERE client_order_id=:id"
    ), {"id": client_id}).scalar_one()

    def intent_state() -> str:
        return connection.execute(text(
            "SELECT state FROM order_intent_events WHERE order_intent_id=:id "
            "ORDER BY event_version DESC LIMIT 1"
        ), {"id": entry_intent}).scalar_one()

    assert intent_state() == "QUARANTINED"
    rejected = connection.execute(text(
        "SELECT event.event_data FROM paper_order_attempt_events event "
        "JOIN paper_order_attempts attempt ON attempt.id = event.attempt_id "
        "WHERE attempt.client_order_id=:id AND event.event_type='REJECTED'"
    ), {"id": client_order_id_for(protect.command.idempotency_key)}).scalar_one()
    assert rejected["broker_rejection"] == {
        "http_status": 403, "broker_error_code": "40310000",
        "broker_error_message": "potential wash trade detected. use complex orders",
    }

    cycle_at = partial_at + timedelta(seconds=34)
    cases = {
        "canceled": (BrokerOrderStatus.CANCELED, filled),
        "expired": (BrokerOrderStatus.EXPIRED, filled),
        "rejected": (BrokerOrderStatus.REJECTED, filled),
        "filled": (BrokerOrderStatus.FILLED, plan.quantity),
    }
    for status_text, (status, quantity_filled) in cases.items():
        with connection.begin_nested() as savepoint:
            order = entry(status_text, quantity_filled)
            transition = apply_broker_observation(
                quarantined.execution, plan, observation(status, quantity_filled, cycle_at),
            )
            assert transition.execution.state is PaperExecutionState.QUARANTINED
            # Formerly: ValueError Invalid order-intent transition: QUARANTINED -> ...
            journal.journal_transition(
                plan=plan, transition=transition, broker_order=order, recorded_at=cycle_at,
            )
            PostgresPaperExitJournal(factory).record_broker_observation(
                broker_order=order, observed_at=cycle_at + timedelta(seconds=1),
            )
            assert intent_state() == "QUARANTINED"
            assert connection.execute(text(
                "SELECT count(*) FROM paper_order_observations "
                "WHERE broker_order_id=:id AND status=:status"
            ), {"id": entry_id, "status": status.value}).scalar_one() >= 1
            audit = connection.execute(text(
                "SELECT event_data FROM audit_events "
                "WHERE action='BROKER_TERMINAL_OBSERVED_WHILE_QUARANTINED' AND entity_id=:id"
            ), {"id": entry_intent}).scalars().all()
            assert audit and all(row["intent_state"] == "QUARANTINED" for row in audit)
            assert {row["broker_status"] for row in audit} == {status_text}
            savepoint.rollback()

    # The first cycle after deploy, from the canceled state: one recovery stop.
    stop_id = str(uuid4())

    class LiveBroker(FakeBroker):
        def __init__(self) -> None:
            super().__init__([])
            self.positions = (_position(plan, filled),)

        def get_order(self, broker_order_id: str) -> AlpacaPaperOrder:
            assert broker_order_id == entry_id
            return entry("canceled", filled)

        def submit_order(self, order: PaperOrderRequest) -> AlpacaPaperOrder:
            stop = super().submit_order(order)
            stop = replace(stop, broker_order_id=stop_id, status="new",
                           submitted_at=cycle_at.isoformat())
            self.client_orders[stop.client_order_id] = stop
            return stop

    gates = _gates()
    with connection.begin_nested() as savepoint:
        broker = LiveBroker()
        workflow = PaperExecutionWorkflow(
            journal=journal, quote_source=FakeQuoteSource([]), broker=broker,
            clock=lambda: cycle_at,
        )
        result = workflow.reconcile(
            plan=plan, execution=quarantined.execution, gates=gates, approval=APPROVAL,
            now=cycle_at,
        )
        key = protection_recovery_idempotency_key(client_id, filled, 1)
        assert [(order.idempotency_key, order.quantity, order.stop_price)
                for order in _sells(broker)] == [(key, filled, plan.initial_stop)]
        assert result.execution.state is PaperExecutionState.QUARANTINED
        assert result.execution.protected_quantity == filled
        assert intent_state() == "QUARANTINED"
        events = connection.execute(text(
            "SELECT event.event_type FROM paper_order_attempt_events event "
            "JOIN paper_order_attempts attempt ON attempt.id = event.attempt_id "
            "WHERE attempt.client_order_id=:id ORDER BY event.event_sequence"
        ), {"id": client_order_id_for(key)}).scalars().all()
        assert events == ["SENT", "ACKNOWLEDGED"]
        assert connection.execute(text(
            "SELECT purpose FROM order_intents WHERE client_order_id=:id"
        ), {"id": client_order_id_for(key)}).scalar_one() == "ENSURE_PROTECTIVE_STOP"
        latest = connection.execute(text(
            "SELECT execution_snapshot FROM paper_execution_events WHERE order_intent_id=:id "
            "ORDER BY event_version DESC LIMIT 1"
        ), {"id": entry_intent}).scalar_one()
        assert latest["state"] == "QUARANTINED" and latest["protected_quantity"] == filled
        assert connection.execute(text(
            "SELECT count(*) FROM audit_events WHERE action='PAPER_PROTECTION_RECOVERY_PREPARED'"
        )).scalar_one() == 1
        with factory.begin() as session:
            opened = _known_open_orders_from_session(
                session, portfolio_id=portfolio_id, observed_through=cycle_at, limit=500,
            )
        # The recovery stop verifies as a journal-known open order, and the
        # snapshot is complete: PS-102 moved the rejected 16:00:48 stop's
        # intent to REJECTED when its refusal was recorded.
        assert opened.client_order_ids == (client_order_id_for(key),)
        assert opened.complete and opened.discrepancy_codes == ()
        rejected_stop = connection.execute(text(
            "SELECT event.state FROM order_intent_events event "
            "JOIN order_intents intent ON intent.id = event.order_intent_id "
            "WHERE intent.client_order_id=:id ORDER BY event.event_version DESC LIMIT 1"
        ), {"id": client_order_id_for(protect.command.idempotency_key)}).scalar_one()
        assert rejected_stop == "REJECTED"
        # Restart: the confirmed stop is journaled; nothing is sent again.
        again = PaperExecutionWorkflow(
            journal=journal, quote_source=FakeQuoteSource([]), broker=broker,
            clock=lambda: cycle_at + timedelta(seconds=30),
        ).reconcile(
            plan=plan, execution=result.execution, gates=gates, approval=APPROVAL,
            now=cycle_at + timedelta(seconds=30),
        )
        assert len(_sells(broker)) == 1
        assert again.execution.protected_quantity == filled
        savepoint.rollback()

    # A crash after SENT: the same attempt resumes, lookup only, never a 2nd POST.
    with connection.begin_nested() as savepoint:
        canceled = apply_broker_observation(
            quarantined.execution, plan,
            observation(BrokerOrderStatus.CANCELED, filled, cycle_at),
        )
        journal.journal_transition(
            plan=plan, transition=canceled, broker_order=entry("canceled", filled),
            recorded_at=cycle_at,
        )
        prepared = journal.prepare_protection_recovery(
            plan=plan, execution=canceled.execution, quantity=filled, prepared_at=cycle_at,
        )
        assert prepared is not None and prepared.should_dispatch
        assert journal.mark_dispatch_sent(dispatch_id=prepared.dispatch_id, sent_at=cycle_at)
        resumed = journal.prepare_protection_recovery(
            plan=plan, execution=canceled.execution, quantity=filled, prepared_at=cycle_at,
        )
        assert resumed is not None and resumed.requires_lookup
        assert resumed.dispatch_id == prepared.dispatch_id
        assert resumed.command == prepared.command
        broker = LiveBroker()
        sent_stop = replace(
            _open_sell(
                plan, client_order_id=client_order_id_for(prepared.command.idempotency_key),
                quantity=filled,
            ),
            broker_order_id=stop_id,
        )
        broker.client_orders[sent_stop.client_order_id] = sent_stop
        workflow = PaperExecutionWorkflow(
            journal=journal, quote_source=FakeQuoteSource([]), broker=broker,
            clock=lambda: cycle_at + timedelta(seconds=30),
        )
        result = workflow.recover_entry_dispatches(
            plan=plan, execution=canceled.execution, dispatches=(resumed,), gates=gates,
            approval=APPROVAL, now=cycle_at + timedelta(seconds=30),
        )
        assert _sells(broker) == []
        assert result.execution.protected_quantity == filled
        assert connection.execute(text(
            "SELECT count(*) FROM paper_dispatches WHERE idempotency_key LIKE :prefix"
        ), {"prefix": f"protect:{client_id}:{filled}:ps101-%"}).scalar_one() == 1
        savepoint.rollback()
