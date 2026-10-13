"""PS-091: an entry fill gets its initial GTC stop within seconds, not ~40 s.

ABBV, 2026-10-05: the buy was acknowledged at 18:56:47.26Z (``new``), filled
at 18:56:50.31Z (3 s later, between cycles), and its stop went in only at
18:57:28.68Z: the next cycle first ran exit supervision (which can only report
INITIAL_PROTECTION_PENDING for it) and only then entry recovery placed the
stop. Every entry since 2026-09-21 had the same ~38-41 s fill-to-stop gap.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from test_paper_execution_workflow import (
    NOW,
    ORDER_ID,
    FakeBroker,
    FakeJournal,
    FakeQuoteSource,
    _alpaca_order,
    _open_gates,
    _plan,
)
from test_worker import (
    FakeFactory,
    _exit_facts,
    _preflight,
    _runtime,
    _settings,
    _stable_exit_work,
)

from swing_trading_assistant.brokers import AlpacaPaperError, AlpacaPaperOrder, PaperOrderSide
from swing_trading_assistant.execution import (
    ApprovalStatus,
    CommandKind,
    ExecutionApproval,
    ExecutionCommand,
    PaperExecution,
    PaperExecutionState,
    PaperExitPhase,
    PaperExitTransition,
    new_paper_execution,
    new_paper_exit,
)
from swing_trading_assistant.workflows.paper_execution import (
    ENTRY_FILL_OBSERVATION_PAUSE_SECONDS,
    ENTRY_FILL_OBSERVATION_READS,
    JournaledDispatch,
    PaperExecutionWorkflow,
)

APPROVAL = ExecutionApproval(ApprovalStatus.NOT_REQUIRED)


class SequencedBroker(FakeBroker):
    """Returns successive broker views of the entry, one per GET."""

    def __init__(self, events: list[str], reads: list[AlpacaPaperOrder | Exception]) -> None:
        super().__init__(events)
        self.reads = reads

    def get_order(self, broker_order_id: str) -> AlpacaPaperOrder:
        self.events.append(f"broker:get:{broker_order_id}")
        value = self.reads.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def _observing_workflow(
    events: list[str], reads: list[AlpacaPaperOrder | Exception],
    *, observation_reads: int = ENTRY_FILL_OBSERVATION_READS,
) -> tuple[PaperExecutionWorkflow, SequencedBroker, Clock, list[float]]:
    clock = Clock()
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        events.append("sleep")
        clock.sleep(seconds)

    broker = SequencedBroker(events, reads)
    workflow = PaperExecutionWorkflow(
        journal=FakeJournal(events),
        quote_source=FakeQuoteSource(events),
        broker=broker,
        clock=clock,
        entry_fill_observation_reads=observation_reads,
        sleep=sleep,
    )
    return workflow, broker, clock, sleeps


def _activate(workflow: PaperExecutionWorkflow, execution: PaperExecution):
    return workflow.activate(
        plan=_plan(), execution=execution, gates=_open_gates(), approval=APPROVAL,
        now=NOW, regular_session_open=True,
    )


def test_ps_091_runtime_wires_a_bounded_same_cycle_fill_observation() -> None:
    # 6 reads 0.75 s apart (4.5 s) cover every Paper fill seen 09-10..10-05
    # (0.49-3.24 s after submission); the cycle stays well inside 30 s.
    assert ENTRY_FILL_OBSERVATION_READS == 6
    assert ENTRY_FILL_OBSERVATION_PAUSE_SECONDS == 0.75
    import inspect

    from swing_trading_assistant import paper_worker_runtime

    source = inspect.getsource(paper_worker_runtime)
    assert "entry_fill_observation_reads=ENTRY_FILL_OBSERVATION_READS" in source
    with pytest.raises(ValueError):
        PaperExecutionWorkflow(
            journal=FakeJournal([]), quote_source=FakeQuoteSource([]),
            broker=FakeBroker([]), entry_fill_observation_reads=11,
        )
    with pytest.raises(ValueError):
        PaperExecutionWorkflow(
            journal=FakeJournal([]), quote_source=FakeQuoteSource([]),
            broker=FakeBroker([]), entry_fill_observation_pause_seconds=2.0,
        )


def test_ps_091_abbv_fill_after_ack_is_protected_in_the_same_cycle() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    working = _alpaca_order(execution, status="new")
    filled = _alpaca_order(execution, status="filled", filled=str(plan.quantity))
    events: list[str] = []
    # ACK `new`; still working 0.75 s later; filled by the read at 1.5 s
    # (ABBV filled ~3 s after its ACK, inside the 4.5 s observation window).
    workflow, broker, clock, sleeps = _observing_workflow(events, [working, filled])
    broker.entry_order = working

    result = _activate(workflow, execution)

    assert result.execution.state is PaperExecutionState.FILLED
    assert result.execution.protected_quantity == plan.quantity
    assert result.entry_submission_attempted
    stops = [order for order in broker.submissions if order.side is PaperOrderSide.SELL]
    assert len(stops) == 1
    assert stops[0].quantity == plan.quantity
    assert stops[0].stop_price == plan.initial_stop
    assert stops[0].idempotency_key == f"protect:{execution.client_order_id}:{plan.quantity}"
    # Intent before call: the fill and its stop intent commit before the POST,
    # and the SENT boundary commits before the POST too.
    assert events.index("journal:transition:FILLED") < events.index("broker:submit:sell")
    sent = [index for index, event in enumerate(events) if event.startswith("journal:sent:")]
    assert sent[-1] < events.index("broker:submit:sell")
    # Bounded: two reads, then stop observing once the fill is protected.
    assert events.count(f"broker:get:{ORDER_ID}") == 2
    assert sleeps == [0.75, 0.75]
    assert clock.now - NOW == timedelta(seconds=1.5)
    # The unchanged working read was not journaled.
    assert events.count("journal:transition:SUBMITTED") == 1


def test_ps_091_partial_fill_is_protected_for_the_filled_quantity_only() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    working = _alpaca_order(execution, status="new")
    partial = _alpaca_order(execution, status="partially_filled", filled="7")
    canceled = _alpaca_order(execution, status="canceled", filled="7")
    events: list[str] = []
    workflow, broker, _, _ = _observing_workflow(events, [partial, canceled])
    broker.entry_order = working

    result = _activate(workflow, execution)

    stops = [order for order in broker.submissions if order.side is PaperOrderSide.SELL]
    assert [order.quantity for order in stops] == [7]
    assert stops[0].stop_price == plan.initial_stop
    assert result.execution.filled_quantity == 7
    assert result.execution.protected_quantity == 7
    assert result.execution.state is PaperExecutionState.CANCELED
    # PS-101 (c): cancel the remainder first; the stop goes only after the BUY
    # is terminal (Alpaca rejects a SELL stop while the BUY can still cross).
    assert (
        events.index("journal:transition:PARTIALLY_FILLED")
        < events.index(f"broker:cancel:{ORDER_ID}")
        < events.index("journal:transition:CANCELED")
        < events.index("broker:submit:sell")
    )
    # One fill read, one terminal read right after the cancel (no pause).
    assert events.count(f"broker:get:{ORDER_ID}") == 2


def test_ps_091_unfilled_entry_is_read_a_bounded_number_of_times_without_mutation() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    working = _alpaca_order(execution, status="new")
    events: list[str] = []
    workflow, broker, clock, sleeps = _observing_workflow(
        events, [working] * ENTRY_FILL_OBSERVATION_READS,
    )
    broker.entry_order = working

    result = _activate(workflow, execution)

    assert result.execution.state is PaperExecutionState.SUBMITTED
    assert events.count(f"broker:get:{ORDER_ID}") == ENTRY_FILL_OBSERVATION_READS
    assert len(sleeps) == ENTRY_FILL_OBSERVATION_READS
    assert clock.now - NOW == timedelta(seconds=4.5)
    assert [order.side for order in broker.submissions] == [PaperOrderSide.BUY]
    assert not any(event.startswith("broker:cancel") for event in events)
    assert result.broker_calls == 1 + ENTRY_FILL_OBSERVATION_READS


def test_ps_091_failed_read_stops_observation_without_retrying_any_mutation() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    working = _alpaca_order(execution, status="new")
    events: list[str] = []
    workflow, broker, _, _ = _observing_workflow(
        events, [AlpacaPaperError("read unavailable"), working],
    )
    broker.entry_order = working

    result = _activate(workflow, execution)

    assert result.execution.state is PaperExecutionState.SUBMITTED
    assert events.count(f"broker:get:{ORDER_ID}") == 1
    assert [order.side for order in broker.submissions] == [PaperOrderSide.BUY]


def test_ps_091_ambiguous_stop_after_in_cycle_fill_is_resolved_by_lookup_only() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    working = _alpaca_order(execution, status="new")
    filled = _alpaca_order(execution, status="filled", filled=str(plan.quantity))
    events: list[str] = []
    workflow, broker, _, _ = _observing_workflow(events, [filled])
    broker.entry_order = working
    from swing_trading_assistant.brokers import AlpacaPaperAmbiguousSubmission

    original_submit = broker.submit_order
    stop_order: list[AlpacaPaperOrder] = []

    def submit(order):
        result = original_submit(order)
        if order.side is PaperOrderSide.SELL:
            stop_order.append(result)
            broker.client_orders[result.client_order_id] = result
            raise AlpacaPaperAmbiguousSubmission("timeout after send")
        return result

    broker.submit_order = submit  # type: ignore[method-assign]

    result = _activate(workflow, execution)

    sells = [order for order in broker.submissions if order.side is PaperOrderSide.SELL]
    assert len(sells) == 1  # never a second POST
    assert f"broker:lookup:{stop_order[0].client_order_id}" in events
    assert result.execution.protected_quantity == plan.quantity


def test_ps_091_default_workflow_does_not_observe() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    events: list[str] = []
    workflow = PaperExecutionWorkflow(
        journal=FakeJournal(events), quote_source=FakeQuoteSource(events),
        broker=(broker := FakeBroker(events)), clock=lambda: NOW,
        sleep=lambda _: pytest.fail("no observation pause expected"),
    )
    broker.entry_order = _alpaca_order(execution, status="new")
    result = _activate(workflow, execution)
    assert result.execution.state is PaperExecutionState.SUBMITTED
    assert not any(event.startswith("broker:get:") for event in events)


# Worker ordering: the next cycle protects a between-cycle fill before exit
# supervision, so exit supervision sees the stop instead of reporting
# INITIAL_PROTECTION_PENDING, and recovery no longer adds
# EXISTING_INTENT_REQUIRES_ATTENTION for it.


def _pristine_exit_work(plan):
    from swing_trading_assistant.worker import PaperExitRecoveryWork

    initial = new_paper_exit(plan)
    return PaperExitRecoveryWork(
        plan=plan, previous_exit=initial, transition=PaperExitTransition(initial),
    )


def _submitted(plan) -> PaperExecution:
    return replace(
        new_paper_execution(plan), state=PaperExecutionState.SUBMITTED,
        submission_requested=True, broker_order_id=ORDER_ID,
    )


def _real_workflow(events: list[str], lookup: AlpacaPaperOrder) -> tuple[
    PaperExecutionWorkflow, FakeBroker,
]:
    broker = FakeBroker(events)
    broker.lookup_order = lookup
    workflow = PaperExecutionWorkflow(
        journal=FakeJournal(events), broker=broker, quote_source=FakeQuoteSource(events),
        clock=lambda: NOW,
    )
    return workflow, broker


def test_ps_091_between_cycle_fill_is_protected_before_exit_supervision() -> None:
    from swing_trading_assistant.worker import (
        PaperExecutionWork,
        PaperExitRecoveryBatch,
        WorkerCycleStatus,
        run_worker_cycle,
    )

    plan = _plan()
    submitted = _submitted(plan)
    events: list[str] = []
    workflow, broker = _real_workflow(
        events, _alpaca_order(submitted, status="filled", filled=str(plan.quantity)),
    )
    exit_work = _pristine_exit_work(plan)
    # Facts read after the stop went in: the position is protected.
    protected = _exit_facts(_stable_exit_work(plan))
    runtime, _ = _runtime(
        events, exit_batch=PaperExitRecoveryBatch((exit_work,)), exit_facts=protected,
        preflight=_preflight(candidate_plan=None),
        recovery=(PaperExecutionWork(plan, submitted),),
    )

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=replace(runtime, execution_workflow=workflow)), now=NOW,
    )

    stop_at = events.index("broker:submit:sell")
    assert events.index("journal:transition:FILLED") < stop_at
    assert stop_at < events.index("exit-observe")
    assert [order.side for order in broker.submissions] == [PaperOrderSide.SELL]
    assert broker.submissions[0].quantity == plan.quantity
    assert broker.submissions[0].stop_price == plan.initial_stop
    # One entry read and one stop in the cycle: the later pass reuses the result.
    assert events.count(f"broker:get:{ORDER_ID}") == 1
    assert "INITIAL_PROTECTION_PENDING" not in report.reason_codes
    assert "EXISTING_INTENT_REQUIRES_ATTENTION" not in report.reason_codes
    assert report.status != WorkerCycleStatus.FAILED_CLOSED
    assert not report.submission_attempted


@pytest.mark.parametrize("case", ["exit_owned", "exit_chain", "submit_entry", "quarantined"])
def test_ps_091_early_pass_leaves_other_work_after_exit_supervision(case: str) -> None:
    from swing_trading_assistant.worker import (
        PaperExecutionWork,
        PaperExitRecoveryBatch,
        run_worker_cycle,
    )

    plan = _plan()
    execution = _submitted(plan)
    exit_work = _pristine_exit_work(plan)
    dispatches: tuple[JournaledDispatch, ...] = ()
    if case == "exit_owned":
        exit_work = _stable_exit_work(plan)
        assert exit_work.exit.phase is PaperExitPhase.INITIAL_PROTECTION
    elif case == "exit_chain":
        pending = replace(new_paper_exit(plan), pending_command_id="exit-command")
        exit_work = replace(exit_work, transition=PaperExitTransition(pending))
    elif case == "submit_entry":
        execution = replace(
            new_paper_execution(plan), state=PaperExecutionState.SUBMISSION_PENDING,
            submission_requested=True,
        )
        dispatches = (JournaledDispatch(
            "dispatch-1",
            ExecutionCommand(
                CommandKind.SUBMIT_ENTRY, f"paper-entry:{plan.decision_hash}", plan.quantity,
                maximum_limit_price=plan.maximum_entry, order_type="LIMIT",
                time_in_force="DAY",
            ),
            True, True, True, True,
        ),)
    else:
        execution = replace(
            execution, state=PaperExecutionState.QUARANTINED,
            discrepancy_codes=("BROKER_STATUS_FILL_MISMATCH",),
        )
    events: list[str] = []
    workflow, broker = _real_workflow(
        events, _alpaca_order(execution, status="filled", filled=str(plan.quantity)),
    )
    runtime, _ = _runtime(
        events, exit_batch=PaperExitRecoveryBatch((exit_work,)),
        exit_facts=_exit_facts(_stable_exit_work(plan)),
        preflight=_preflight(candidate_plan=None),
        recovery=(PaperExecutionWork(plan, execution, recovery_dispatches=dispatches),),
    )
    run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=replace(runtime, execution_workflow=workflow)), now=NOW,
    )
    first_exit_observe = events.index("exit-observe") if "exit-observe" in events else len(
        events)
    assert not any(
        event.startswith(("broker:", "journal:")) for event in events[:first_exit_observe]
    )


def test_ps_091_early_pass_failure_still_runs_exit_supervision() -> None:
    from swing_trading_assistant.worker import (
        PaperExecutionWork,
        PaperExitRecoveryBatch,
        run_worker_cycle,
    )

    plan = _plan()
    events: list[str] = []
    runtime, _ = _runtime(
        events, exit_batch=PaperExitRecoveryBatch((_stable_exit_work(plan),)),
        exit_facts=_exit_facts(_stable_exit_work(plan)),
        preflight=_preflight(candidate_plan=None),
        recovery=(PaperExecutionWork(plan, _submitted(plan)),),
    )
    recovery = runtime.recovery
    calls = {"count": 0}

    class FailingOnce:
        def recoverable_work(self, *, now: datetime):
            calls["count"] += 1
            if calls["count"] == 1:
                events.append("recovery-failed")
                raise RuntimeError("database unavailable")
            return recovery.recoverable_work(now=now)

    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=replace(runtime, recovery=FailingOnce())), now=NOW,
    )
    assert events[0] == "recovery-failed"
    assert "exit-observe" in events and "exit-apply" in events
    assert report.mode == "PAPER"
    assert "WORKER_CYCLE_FAILED" not in report.reason_codes


def assert_postgres_pre_exit_protection_known_through_cycle_start(
    factory, connection, plan, portfolio_id, now,
):
    """PS-091 on the real journal: the early stop is journal-known at cycle start.

    Called from the claimed-plan Postgres fixture (rolled back). The entry is
    acknowledged at ``now`` and fills between cycles; the next cycle starts at
    ``now + 30 s`` and protects it before exit supervision. The broker records
    the stop's submission ~11 s into the cycle (ABBV: 18:57:28.68Z for a cycle
    that started 18:57:17.55Z), but the journal stamps the intent, the SENT
    boundary and the ACK at the cycle start. That is what lets the same cycle's
    preflight, which reads journal-known orders through the cycle start,
    recognize the new stop (and why PS-091 keeps cycle-start journal times).
    """
    from decimal import Decimal
    from uuid import uuid4

    from sqlalchemy import text

    from swing_trading_assistant.brokers import client_order_id_for
    from swing_trading_assistant.execution import (
        EligibilityOutcome,
        EligibilityReview,
        request_submission,
    )
    from swing_trading_assistant.persistence.paper_execution import (
        _known_open_orders_from_session,
    )
    from swing_trading_assistant.persistence.paper_workflow import PostgresPaperExecutionJournal
    from swing_trading_assistant.worker import _execution_gates
    from swing_trading_assistant.workflows.paper_execution import DispatchOutcome

    requested = request_submission(
        new_paper_execution(plan), plan, EligibilityReview(EligibilityOutcome.ELIGIBLE, (), ())
    )
    journal = PostgresPaperExecutionJournal(factory)
    dispatch = journal.prepare_entry_submission(
        plan=plan, execution=requested.execution, command=requested.commands[0], prepared_at=now,
    )
    assert journal.mark_dispatch_sent(dispatch_id=dispatch.dispatch_id, sent_at=now)
    entry_id = str(uuid4())

    def entry(status: str, filled: int) -> AlpacaPaperOrder:
        return AlpacaPaperOrder(
            broker_order_id=entry_id, client_order_id=requested.execution.client_order_id,
            symbol=plan.symbol, quantity=Decimal(plan.quantity),
            filled_quantity=Decimal(filled), side=PaperOrderSide.BUY, order_type="limit",
            time_in_force="day", status=status, limit_price=plan.maximum_entry,
            stop_price=None, submitted_at=now.isoformat(),
            filled_at=(now + timedelta(seconds=3)).isoformat() if filled else None,
            canceled_at=None,
        )

    acknowledged = entry("new", 0)
    journal.record_dispatch_outcome(
        dispatch_id=dispatch.dispatch_id, outcome=DispatchOutcome.ACKNOWLEDGED,
        broker_order=acknowledged, recorded_at=now,
    )
    reader = PaperExecutionWorkflow(
        journal=journal, quote_source=FakeQuoteSource([]), broker=FakeBroker([]),
        clock=lambda: now,
    )
    submitted = reader._transition_for_order(plan, requested.execution, acknowledged, now)
    journal.journal_transition(
        plan=plan, transition=submitted, broker_order=acknowledged, recorded_at=now,
    )
    assert submitted.execution.state is PaperExecutionState.SUBMITTED

    cycle_start = now + timedelta(seconds=30)
    stop_submitted_at = cycle_start + timedelta(seconds=11)

    class Broker(FakeBroker):
        def get_order(self, broker_order_id: str) -> AlpacaPaperOrder:
            assert broker_order_id == entry_id
            self.events.append("broker:get")
            return entry("filled", plan.quantity)

        def submit_order(self, order):
            stop = super().submit_order(order)
            return replace(
                stop, broker_order_id=str(uuid4()), status="new",
                submitted_at=stop_submitted_at.isoformat(),
            )

    broker = Broker([])
    workflow = PaperExecutionWorkflow(
        journal=journal, quote_source=FakeQuoteSource([]), broker=broker,
        clock=lambda: stop_submitted_at,
    )
    gates = _execution_gates(
        _settings(provider=True, paper=True),
        _preflight(candidate_plan=None, reconciliation_clear=False, bootstrap_clear=False),
    )
    result = workflow.reconcile(
        plan=plan, execution=submitted.execution, gates=gates, approval=APPROVAL,
        now=cycle_start,
    )
    assert result.execution.state is PaperExecutionState.FILLED
    assert result.execution.protected_quantity == plan.quantity
    assert [order.side for order in broker.submissions] == [PaperOrderSide.SELL]
    assert broker.submissions[0].stop_price == plan.initial_stop
    assert broker.submissions[0].quantity == plan.quantity
    stop_client_id = client_order_id_for(
        f"protect:{requested.execution.client_order_id}:{plan.quantity}"
    )
    created_at = connection.execute(text(
        "SELECT created_at FROM order_intents WHERE client_order_id=:id"
    ), {"id": stop_client_id}).scalar_one()
    assert created_at == cycle_start
    sent_at = connection.execute(text(
        "SELECT event.observed_at FROM paper_order_attempt_events event "
        "JOIN paper_order_attempts attempt ON attempt.id = event.attempt_id "
        "WHERE attempt.client_order_id=:id AND event.event_type='SENT'"
    ), {"id": stop_client_id}).scalar_one()
    assert sent_at == cycle_start < stop_submitted_at
    with factory.begin() as session:
        opened = _known_open_orders_from_session(
            session, portfolio_id=portfolio_id, observed_through=cycle_start, limit=500,
        )
    assert opened.complete, opened.discrepancy_codes
    assert stop_client_id in opened.client_order_ids
