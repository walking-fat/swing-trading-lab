"""PS-106: an entry intent already CANCELED by a broker fact, then QUARANTINED.

TMO, 2026-10-26 (docs/reviews/2026-10-26-tmo-crash-loop-incident.md): BUY 8
LIMIT @ 687.29 ACK, fills 6 then 1 within a second. The PS-091 re-read saw
6/8 and journaled stop ``protect:…:6`` plus the remainder cancel (2); the
cancel was sent and acknowledged. The next re-read (7 filled) re-emitted the
cancel with quantity 1 under the same key: ``PersistenceConflict``, rollback,
no stop. Exit supervision then recorded the BUY ``canceled`` 7/8 (entry intent
CANCELED), and every later cycle raised ``CANCELED -> QUARANTINED``.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from test_paper_execution_workflow import FakeBroker, FakeJournal, FakeQuoteSource
from test_ps101_quarantined_partial_entry import (
    APPROVAL,
    _gates,
    _open_sell,
    _position,
    _sells,
)

from swing_trading_assistant.brokers import (
    AlpacaPaperOrder,
    PaperOrderRequest,
    PaperOrderSide,
    client_order_id_for,
)
from swing_trading_assistant.execution import (
    BrokerOrderObservation,
    BrokerOrderStatus,
    CommandKind,
    EligibilityOutcome,
    EligibilityReview,
    ExecutionCommand,
    PaperExecution,
    PaperExecutionState,
    Transition,
    apply_broker_observation,
    new_paper_execution,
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

ACK_AT = datetime.fromisoformat("2025-03-10T13:47:39.777+00:00")
FIRST_READ_AT = ACK_AT + timedelta(milliseconds=910)
CYCLE_AT = ACK_AT + timedelta(seconds=40)
ENTRY_ID = "75531a4d-2934-48ea-8f31-a8818f909e8d"
ELIGIBLE = EligibilityReview(EligibilityOutcome.ELIGIBLE, (), ())


def _tmo_plan() -> PaperTradePlan:
    candidate = SignalCandidate(
        pivot_session=date(2025, 3, 6),
        signal_session=date(2025, 3, 7),
        pivot_high=Decimal("688"),
        pullback_low=Decimal("660"),
        pullback_depth=Decimal("0.04"),
        atr14=Decimal("12"),
        confirmation_count=3,
        confirmation_predicates=(True, True, True),
        entry_trigger=Decimal("685.00"),
        maximum_entry=Decimal("687.29"),
        initial_stop=Decimal("657.36"),
    )
    sessions = (
        MarketSession(
            date(2025, 3, 10),
            datetime.fromisoformat("2025-03-10T13:30:00+00:00"),
            datetime.fromisoformat("2025-03-10T20:00:00+00:00"),
        ),
        MarketSession(
            date(2025, 3, 11),
            datetime.fromisoformat("2025-03-11T13:30:00+00:00"),
            datetime.fromisoformat("2025-03-11T20:00:00+00:00"),
        ),
    )
    plan = build_paper_trade_plan(
        symbol="TMO",
        candidate=candidate,
        regime=Regime.GREEN,
        portfolio=PortfolioSnapshot(Decimal("100000"), Decimal("6000")),
        activation_sessions=sessions,
    )
    assert plan is not None
    assert (plan.quantity, plan.maximum_entry, plan.initial_stop) == (
        8, Decimal("687.29"), Decimal("657.36"),
    )
    return plan


def _observation(
    plan: PaperTradePlan, execution: PaperExecution, status: BrokerOrderStatus,
    filled: int, at: datetime, *, entry_id: str = ENTRY_ID,
) -> BrokerOrderObservation:
    return BrokerOrderObservation(
        broker_order_id=entry_id, client_order_id=execution.client_order_id,
        symbol=plan.symbol, side="BUY", requested_quantity=plan.quantity,
        limit_price=plan.maximum_entry, status=status, cumulative_filled_quantity=filled,
        observed_at=at,
    )


def _entry_order(
    plan: PaperTradePlan, client_id: str, status: str, filled: int,
    *, entry_id: str = ENTRY_ID, submitted_at: datetime = ACK_AT,
) -> AlpacaPaperOrder:
    return AlpacaPaperOrder(
        broker_order_id=entry_id, client_order_id=client_id, symbol=plan.symbol,
        quantity=Decimal(plan.quantity), filled_quantity=Decimal(filled),
        side=PaperOrderSide.BUY, order_type="limit", time_in_force="day", status=status,
        limit_price=plan.maximum_entry, stop_price=None,
        submitted_at=submitted_at.isoformat(), filled_at=None, canceled_at=None,
    )


def live_tmo_execution(plan: PaperTradePlan) -> PaperExecution:
    """Execution v4 as journaled at 13:47:40.687Z: PARTIALLY_FILLED 6/8, frozen."""
    requested = request_submission(new_paper_execution(plan), plan, ELIGIBLE).execution
    submitted = apply_broker_observation(
        requested, plan, _observation(plan, requested, BrokerOrderStatus.NEW, 0, ACK_AT),
    ).execution
    partial = apply_broker_observation(
        submitted, plan,
        _observation(plan, submitted, BrokerOrderStatus.PARTIALLY_FILLED, 6, ACK_AT),
    )
    assert [(c.kind, c.quantity) for c in partial.commands] == [
        (CommandKind.ENSURE_PROTECTIVE_STOP, 6), (CommandKind.CANCEL_ENTRY_REMAINDER, 2),
    ]
    execution = partial.execution
    assert execution.state is PaperExecutionState.PARTIALLY_FILLED
    assert execution.risk_increase_frozen and execution.cancel_requested
    return execution


def _pending_stop(plan: PaperTradePlan, execution: PaperExecution, filled: int, quantity: int):
    return JournaledDispatch(
        f"pending-protect-{filled}",
        ExecutionCommand(
            CommandKind.ENSURE_PROTECTIVE_STOP,
            f"protect:{execution.client_order_id}:{filled}", quantity,
            broker_order_id=execution.broker_order_id, order_type="STOP_MARKET",
            time_in_force="GTC", protective_stop_price=plan.initial_stop,
        ),
        True, True, True, True,
    )


class TmoBroker(FakeBroker):
    """Alpaca Paper after 13:48:12Z: the BUY is ``canceled`` with 7 filled."""

    def __init__(self, events: list[str], plan: PaperTradePlan, client_id: str,
                 *, entry_id: str = ENTRY_ID, filled: int = 7) -> None:
        super().__init__(events)
        self.plan = plan
        self.client_id = client_id
        self.entry_id = entry_id
        self.filled = filled
        self.positions = (_position(plan, filled),)
        self.live_stops: list[AlpacaPaperOrder] = []
        self.cancels: list[str] = []
        self.entry_status = "canceled"

    def get_order(self, broker_order_id: str) -> AlpacaPaperOrder:
        assert broker_order_id == self.entry_id
        self.events.append(f"broker:get:{broker_order_id}")
        return _entry_order(
            self.plan, self.client_id, self.entry_status, self.filled, entry_id=self.entry_id,
        )

    def cancel_order(self, broker_order_id: str) -> None:
        self.cancels.append(broker_order_id)
        super().cancel_order(broker_order_id)

    def submit_order(self, order: PaperOrderRequest) -> AlpacaPaperOrder:
        stop = replace(
            super().submit_order(order), broker_order_id=str(uuid4()), status="new",
        )
        self.client_orders[stop.client_order_id] = stop
        self.live_stops.append(stop)
        return stop

    def list_orders(self, **values: object) -> tuple[AlpacaPaperOrder, ...]:
        assert values.get("status") == "open" and values.get("symbols") == (self.plan.symbol,)
        self.events.append("broker:open-orders")
        entry = (
            (self.get_order(self.entry_id),)
            if self.entry_status in {"new", "partially_filled", "pending_cancel"}
            else ()
        )
        return (*entry, *self.live_stops, *self.open_orders)


def _workflow(broker: FakeBroker, events: list[str], at: datetime = CYCLE_AT):
    journal = FakeJournal(events)
    return PaperExecutionWorkflow(
        journal=journal, quote_source=FakeQuoteSource(events, symbol="TMO"), broker=broker,
        clock=lambda: at, entry_fill_observation_reads=1, sleep=lambda _s: None,
    ), journal


# Domain: a terminal BUY never gets a remainder cancel.


def test_ps_106_terminal_late_fill_quarantines_without_a_cancel() -> None:
    plan = _tmo_plan()
    execution = live_tmo_execution(plan)
    transition = apply_broker_observation(
        execution, plan,
        _observation(plan, execution, BrokerOrderStatus.CANCELED, 7, FIRST_READ_AT),
    )
    assert transition.execution.state is PaperExecutionState.QUARANTINED
    assert transition.execution.discrepancy_codes == ("FILL_INCREASED_WHILE_RISK_FROZEN",)
    assert [(c.kind, c.idempotency_key, c.quantity, c.protective_stop_price)
            for c in transition.commands] == [
        (CommandKind.ENSURE_PROTECTIVE_STOP, f"protect:{execution.client_order_id}:7", 1,
         Decimal("657.36")),
    ]


@pytest.mark.parametrize("status", [
    BrokerOrderStatus.CANCELED, BrokerOrderStatus.EXPIRED,
])
def test_ps_106_terminal_unfilled_remainder_emits_no_cancel(status: BrokerOrderStatus) -> None:
    plan = _tmo_plan()
    execution = live_tmo_execution(plan)
    transition = apply_broker_observation(
        execution, plan, _observation(plan, execution, status, 6, FIRST_READ_AT),
    )
    assert all(c.kind is not CommandKind.CANCEL_ENTRY_REMAINDER for c in transition.commands)
    assert transition.execution.state.value == status.value


def test_ps_106_working_remainder_still_gets_its_cancel() -> None:
    plan = _tmo_plan()
    execution = live_tmo_execution(plan)
    transition = apply_broker_observation(
        execution, plan,
        _observation(plan, execution, BrokerOrderStatus.PARTIALLY_FILLED, 7, FIRST_READ_AT),
    )
    assert [(c.kind, c.quantity) for c in transition.commands] == [
        (CommandKind.ENSURE_PROTECTIVE_STOP, 1), (CommandKind.CANCEL_ENTRY_REMAINDER, 1),
    ]
    filled = apply_broker_observation(
        execution, plan,
        _observation(plan, execution, BrokerOrderStatus.FILLED, 8, FIRST_READ_AT),
    )
    assert all(c.kind is not CommandKind.CANCEL_ENTRY_REMAINDER for c in filled.commands)


# Workflow: the first post-deploy cycle on the live TMO rows.


def test_ps_106_first_cycle_protects_seven_shares_at_the_plan_stop_once() -> None:
    plan = _tmo_plan()
    execution = live_tmo_execution(plan)
    events: list[str] = []
    broker = TmoBroker(events, plan, execution.client_order_id)
    workflow, journal = _workflow(broker, events)

    result = workflow.recover_entry_dispatches(
        plan=plan, execution=execution, dispatches=(_pending_stop(plan, execution, 6, 6),),
        gates=_gates(), approval=APPROVAL, now=CYCLE_AT,
    )

    assert [(o.idempotency_key, o.quantity, o.stop_price, o.time_in_force.value)
            for o in _sells(broker)] == [
        (f"protect:{execution.client_order_id}:6", 6, Decimal("657.36"), "gtc"),
        (f"protect:{execution.client_order_id}:7", 1, Decimal("657.36"), "gtc"),
    ]
    assert broker.cancels == []
    assert events.index(f"broker:get:{ENTRY_ID}") < events.index("broker:submit:sell")
    assert result.execution.state is PaperExecutionState.QUARANTINED
    assert (result.execution.filled_quantity, result.execution.protected_quantity) == (7, 7)
    assert journal.blocked_codes == []

    # Next cycle (nothing left pending): reconcile reads, sends nothing.
    again, _ = _workflow(broker, events, CYCLE_AT + timedelta(seconds=30))
    later = again.reconcile(
        plan=plan, execution=result.execution, gates=_gates(), approval=APPROVAL,
        now=CYCLE_AT + timedelta(seconds=30),
    )
    assert len(_sells(broker)) == 2 and broker.cancels == []
    assert later.execution.protected_quantity == 7


@pytest.mark.parametrize("case,code", [
    ("external_sell", "PS101_UNKNOWN_OPEN_SELL_PRESENT"),
    ("open_buy", "PS101_OPEN_BUY_PRESENT"),
])
def test_ps_106_unsafe_broker_truth_keeps_tmo_quarantined_and_sends_nothing(
    case: str, code: str,
) -> None:
    plan = _tmo_plan()
    execution = live_tmo_execution(plan)
    events: list[str] = []
    broker = TmoBroker(events, plan, execution.client_order_id)
    if case == "external_sell":
        # The owner's manual stop (7 @ 657.36 GTC) is not a system order.
        broker.open_orders = (
            _open_sell(plan, client_order_id="manual-tmo-stop", quantity=7),
        )
    else:
        broker.open_orders = (
            replace(
                _entry_order(plan, "other-buy", "new", 0, entry_id=str(uuid4())),
                filled_quantity=Decimal(0),
            ),
        )
    workflow, journal = _workflow(broker, events)

    result = workflow.recover_entry_dispatches(
        plan=plan, execution=execution, dispatches=(_pending_stop(plan, execution, 6, 6),),
        gates=_gates(), approval=APPROVAL, now=CYCLE_AT,
    )

    assert _sells(broker) == [] and broker.cancels == []
    assert result.execution.state is PaperExecutionState.QUARANTINED
    assert result.execution.protected_quantity == 0
    assert code in journal.blocked_codes
    assert code in result.protection_recovery_codes


# Worker: one plan's refused journal write no longer fails every plan's cycle.


def test_ps_106_refused_entry_recovery_is_isolated_to_its_plan() -> None:
    from test_ps101_quarantined_partial_entry import (
        FILLED,
        WashTradeBroker,
        _adi_plan,
        adi_quarantined_execution,
    )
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

    from swing_trading_assistant.persistence.paper_execution import (
        IntentTransitionRefused,
        PersistenceConflict,
    )
    from swing_trading_assistant.worker import (
        ENTRY_RECOVERY_JOURNAL_REFUSED,
        PaperExecutionWork,
        PaperExitRecoveryBatch,
        WorkerCycleStatus,
        run_worker_cycle,
    )

    tmo = _tmo_plan()
    tmo_execution = live_tmo_execution(tmo)
    adi = _adi_plan()
    adi_execution = adi_quarantined_execution(adi)
    events: list[str] = []
    broker = WashTradeBroker(events, adi, adi_execution, entry_status="canceled")
    real = PaperExecutionWorkflow(
        journal=FakeJournal(events), quote_source=FakeQuoteSource(events, symbol="ADI"),
        broker=broker, clock=lambda: NOW,
    )

    class RefusingWorkflow:
        def __getattr__(self, name: str):
            return getattr(real, name)

        def _refuse_tmo(self, plan: PaperTradePlan) -> None:
            if plan.symbol == "TMO":
                events.append("tmo:refused")
                raise IntentTransitionRefused(
                    "Invalid order-intent transition: CANCELED -> EXPIRED"
                )

        def recover_entry_dispatches(self, **values):
            self._refuse_tmo(values["plan"])
            return real.recover_entry_dispatches(**values)

        def reconcile(self, **values):
            self._refuse_tmo(values["plan"])
            return real.reconcile(**values)

    assert issubclass(IntentTransitionRefused, PersistenceConflict)
    assert issubclass(IntentTransitionRefused, ValueError)
    held = _stable_exit_work(_other_plan())
    runtime, _ = _runtime(
        events,
        exit_batch=PaperExitRecoveryBatch((held,)),
        exit_facts=_exit_facts(held),
        preflight=_preflight(candidate_plan=None),
        recovery=(
            PaperExecutionWork(tmo, tmo_execution),
            PaperExecutionWork(adi, adi_execution),
        ),
    )

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=replace(runtime, execution_workflow=RefusingWorkflow())),
        now=NOW,
    )

    assert report.status == WorkerCycleStatus.BLOCKED
    assert "WORKER_CYCLE_FAILED" not in report.reason_codes
    assert ENTRY_RECOVERY_JOURNAL_REFUSED in report.reason_codes
    assert "EXISTING_INTENT_REQUIRES_ATTENTION" in report.reason_codes
    # The other plan after the refused one still got its PS-101 stop.
    assert events.index("tmo:refused") < events.index("broker:submit:sell")
    assert [(o.quantity, o.stop_price) for o in _sells(broker)] == [
        (FILLED, adi.initial_stop),
    ]
    assert sorted(report.review_states) == ["PARTIALLY_FILLED", "QUARANTINED"]
    assert events.index("exit-apply") < events.index("tmo:refused")
    assert not report.submission_attempted


# Real PostgreSQL journal (called from the rolled-back claimed-plan fixture in
# test_entry_claim_postgres.py; each case runs in its own savepoint).


def assert_postgres_ps106_terminal_then_quarantine(factory, connection, plan, portfolio_id, now):
    """Replay the TMO journal on PostgreSQL, then the first post-deploy cycle.

    ACK, fill A (= quantity - 2) journaled with its stop and a remainder cancel
    of 2 (sent, acknowledged), fill B (= quantity - 1). The rolled-back re-read
    now commits with the same cancel; the exit journal's CANCELED fact comes
    first, then the entry's QUARANTINED is an append-only PS-106 escalation.
    The workflow sends the two journaled stops (A, then B - A) at the plan stop
    once, no DELETE; restarts send nothing; unsafe broker truth sends nothing.
    """
    from sqlalchemy import text

    from swing_trading_assistant.persistence.paper_execution import (
        IntentTransitionRefused,
        _known_open_orders_from_session,
    )
    from swing_trading_assistant.persistence.paper_exit import PostgresPaperExitJournal
    from swing_trading_assistant.persistence.paper_workflow import (
        PS106_REASON,
        PostgresPaperExecutionJournal,
    )

    assert plan.quantity >= 3
    first, second = plan.quantity - 2, plan.quantity - 1
    journal = PostgresPaperExecutionJournal(factory)
    requested = request_submission(new_paper_execution(plan), plan, ELIGIBLE)
    dispatch = journal.prepare_entry_submission(
        plan=plan, execution=requested.execution, command=requested.commands[0], prepared_at=now,
    )
    assert journal.mark_dispatch_sent(dispatch_id=dispatch.dispatch_id, sent_at=now)
    entry_id = str(uuid4())
    client_id = requested.execution.client_order_id

    def entry(status: str, filled: int) -> AlpacaPaperOrder:
        return _entry_order(plan, client_id, status, filled, entry_id=entry_id, submitted_at=now)

    def observation(status, filled, at):
        return _observation(plan, requested.execution, status, filled, at, entry_id=entry_id)

    # 13:47:39.777 ACK, 13:47:40.687 PS-091 read: partial A -> stop A + cancel 2.
    journal.record_dispatch_outcome(
        dispatch_id=dispatch.dispatch_id, outcome=DispatchOutcome.ACKNOWLEDGED,
        broker_order=entry("pending_new", 0), recorded_at=now,
    )
    submitted = apply_broker_observation(
        requested.execution, plan, observation(BrokerOrderStatus.NEW, 0, now),
    )
    journal.journal_transition(
        plan=plan, transition=submitted, broker_order=entry("new", 0), recorded_at=now,
    )
    partial_at = now + timedelta(seconds=1)
    partial = apply_broker_observation(
        submitted.execution, plan,
        observation(BrokerOrderStatus.PARTIALLY_FILLED, first, partial_at),
    )
    followups = journal.journal_transition(
        plan=plan, transition=partial, broker_order=entry("partially_filled", first),
        recorded_at=partial_at,
    )
    protect = next(d for d in followups if d.command.kind is CommandKind.ENSURE_PROTECTIVE_STOP)
    cancel = next(d for d in followups if d.command.kind is CommandKind.CANCEL_ENTRY_REMAINDER)
    assert (protect.command.quantity, cancel.command.quantity) == (first, 2)
    assert journal.mark_dispatch_sent(dispatch_id=cancel.dispatch_id, sent_at=partial_at)
    journal.record_dispatch_outcome(
        dispatch_id=cancel.dispatch_id, outcome=DispatchOutcome.CANCEL_REQUESTED,
        broker_order=None, recorded_at=partial_at,
    )
    entry_intent = connection.execute(text(
        "SELECT id FROM order_intents WHERE client_order_id=:id"
    ), {"id": client_id}).scalar_one()
    cancel_key = cancel.command.idempotency_key

    def intent_state() -> str:
        return connection.execute(text(
            "SELECT state FROM order_intent_events WHERE order_intent_id=:id "
            "ORDER BY event_version DESC LIMIT 1"
        ), {"id": entry_intent}).scalar_one()

    def cancel_rows() -> list[tuple[int, list[str]]]:
        rows = connection.execute(text(
            "SELECT dispatch.command_snapshot, dispatch.attempt_id FROM paper_dispatches dispatch "
            "WHERE dispatch.idempotency_key=:key"
        ), {"key": cancel_key}).mappings().all()
        return [
            (
                row["command_snapshot"]["quantity"],
                connection.execute(text(
                    "SELECT event_type FROM paper_order_attempt_events WHERE attempt_id=:id "
                    "ORDER BY event_sequence"
                ), {"id": row["attempt_id"]}).scalars().all(),
            )
            for row in rows
        ]

    # 13:47:40.907: the re-read with fill B while the cancel works. Formerly a
    # PersistenceConflict (cancel key, quantity 1); now the same cancel intent.
    with connection.begin_nested() as savepoint:
        later = apply_broker_observation(
            partial.execution, plan,
            observation(BrokerOrderStatus.PARTIALLY_FILLED, second, partial_at),
        )
        assert [c.quantity for c in later.commands
                if c.kind is CommandKind.CANCEL_ENTRY_REMAINDER] == [1]
        again = journal.journal_transition(
            plan=plan, transition=later, broker_order=entry("partially_filled", second),
            recorded_at=partial_at + timedelta(milliseconds=200),
        )
        reused = [d for d in again if d.command.kind is CommandKind.CANCEL_ENTRY_REMAINDER]
        assert [(d.dispatch_id, d.command.quantity, d.should_dispatch, d.requires_lookup)
                for d in reused] == [(cancel.dispatch_id, 2, False, False)]
        assert cancel_rows() == [(2, ["SENT", "ACKNOWLEDGED"])]
        assert intent_state() == "QUARANTINED"
        savepoint.rollback()

    # 13:48:14.314: exit supervision records the BUY canceled B/N first.
    canceled_at = partial_at + timedelta(seconds=34)
    PostgresPaperExitJournal(factory).record_broker_observation(
        broker_order=entry("canceled", second), observed_at=canceled_at,
    )
    assert intent_state() == "CANCELED"  # the live TMO rows

    # Any other transition out of a terminal intent is refused, typed, rolled back.
    with connection.begin_nested() as savepoint:
        with pytest.raises(IntentTransitionRefused):
            journal.journal_transition(
                plan=plan,
                transition=Transition(
                    replace(partial.execution, state=PaperExecutionState.EXPIRED)
                ),
                broker_order=None, recorded_at=canceled_at,
            )
        savepoint.rollback()
    assert intent_state() == "CANCELED"

    cycle_at = canceled_at + timedelta(seconds=30)
    gates = _gates()

    def run_cycle(broker, execution, dispatches, at):
        workflow = PaperExecutionWorkflow(
            journal=journal, quote_source=FakeQuoteSource([]), broker=broker,
            clock=lambda: at, entry_fill_observation_reads=1, sleep=lambda _s: None,
        )
        if dispatches:
            return workflow.recover_entry_dispatches(
                plan=plan, execution=execution, dispatches=dispatches, gates=gates,
                approval=APPROVAL, now=at,
            )
        return workflow.reconcile(
            plan=plan, execution=execution, gates=gates, approval=APPROVAL, now=at,
        )

    # Unsafe broker truth (the owner's manual stop): QUARANTINED, nothing sent.
    with connection.begin_nested() as savepoint:
        broker = TmoBroker([], plan, client_id, entry_id=entry_id, filled=second)
        broker.open_orders = (
            _open_sell(plan, client_order_id="manual-stop", quantity=second),
        )
        blocked = run_cycle(broker, partial.execution, (protect,), cycle_at)
        assert _sells(broker) == [] and broker.cancels == []
        assert "PS101_UNKNOWN_OPEN_SELL_PRESENT" in blocked.protection_recovery_codes
        assert intent_state() == "QUARANTINED"
        savepoint.rollback()

    # The first post-deploy cycle on the live rows.
    broker = TmoBroker([], plan, client_id, entry_id=entry_id, filled=second)
    result = run_cycle(broker, partial.execution, (protect,), cycle_at)
    assert [(o.idempotency_key, o.quantity, o.stop_price) for o in _sells(broker)] == [
        (f"protect:{client_id}:{first}", first, plan.initial_stop),
        (f"protect:{client_id}:{second}", second - first, plan.initial_stop),
    ]
    assert broker.cancels == []
    assert result.execution.state is PaperExecutionState.QUARANTINED
    assert (result.execution.filled_quantity, result.execution.protected_quantity) == (
        second, second,
    )
    assert intent_state() == "QUARANTINED"
    escalations = connection.execute(text(
        "SELECT event_data FROM order_intent_events WHERE order_intent_id=:id "
        "AND reason_code=:reason"
    ), {"id": entry_intent, "reason": PS106_REASON}).scalars().all()
    assert len(escalations) == 1
    assert escalations[0]["prior_state"] == "CANCELED"
    assert escalations[0]["discrepancy_codes"] == ["FILL_INCREASED_WHILE_RISK_FROZEN"]
    # The earlier CANCELED event is still there (append-only).
    assert connection.execute(text(
        "SELECT count(*) FROM order_intent_events WHERE order_intent_id=:id AND state='CANCELED'"
    ), {"id": entry_intent}).scalar_one() == 1
    # PS-101 fact for the terminal broker status (what PS-103 keys off).
    assert connection.execute(text(
        "SELECT count(*) FROM audit_events "
        "WHERE action='BROKER_TERMINAL_OBSERVED_WHILE_QUARANTINED' AND entity_id=:id"
    ), {"id": entry_intent}).scalar_one() == 1
    assert cancel_rows() == [(2, ["SENT", "ACKNOWLEDGED"])]
    for key in (f"protect:{client_id}:{first}", f"protect:{client_id}:{second}"):
        assert connection.execute(text(
            "SELECT event.event_type FROM paper_order_attempt_events event "
            "JOIN paper_order_attempts attempt ON attempt.id = event.attempt_id "
            "WHERE attempt.client_order_id=:id ORDER BY event.event_sequence"
        ), {"id": client_order_id_for(key)}).scalars().all() == ["SENT", "ACKNOWLEDGED"]
    latest = connection.execute(text(
        "SELECT execution_snapshot FROM paper_execution_events WHERE order_intent_id=:id "
        "ORDER BY event_version DESC LIMIT 1"
    ), {"id": entry_intent}).scalar_one()
    assert latest["state"] == "QUARANTINED"
    assert (latest["filled_quantity"], latest["protected_quantity"]) == (second, second)
    with factory.begin() as session:
        opened = _known_open_orders_from_session(
            session, portfolio_id=portfolio_id, observed_through=cycle_at, limit=500,
        )
    assert set(opened.client_order_ids) >= {
        client_order_id_for(f"protect:{client_id}:{first}"),
        client_order_id_for(f"protect:{client_id}:{second}"),
    }

    # Restarts: the journal view reconciles (one read) and the replayed
    # dispatch is past its SENT boundary. Nothing is sent, canceled or escalated.
    run_cycle(broker, result.execution, (), cycle_at + timedelta(seconds=30))
    replayed = journal.journal_transition(
        plan=plan,
        transition=Transition(result.execution, commands=(protect.command,)),
        broker_order=None, recorded_at=cycle_at + timedelta(seconds=60),
    )
    assert [(d.should_dispatch, d.requires_lookup) for d in replayed] == [(False, False)]
    run_cycle(broker, result.execution, (), cycle_at + timedelta(seconds=90))
    assert len(_sells(broker)) == 2 and broker.cancels == []
    assert connection.execute(text(
        "SELECT count(*) FROM order_intent_events WHERE order_intent_id=:id "
        "AND reason_code=:reason"
    ), {"id": entry_intent, "reason": PS106_REASON}).scalar_one() == 1
    assert intent_state() == "QUARANTINED"
