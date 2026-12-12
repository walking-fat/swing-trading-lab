"""W-42 / PS-108: the application side of the closed-session stop restore.

Invariants pinned here:
1. A closed-session snapshot never journals or sends a MARKET or DAY order. The
   only command it can carry is RESTORE_PRIOR_PROTECTION as a GTC stop
   (``_application_codes``, the closed action check in ``_apply`` and
   ``_run_versioned_dispatches``).
2. The restore is placed at the released stop's price for exactly the uncovered
   shares, never while the exit sell is non-terminal.
3. One restore per original sell command, across a crash before and after SENT.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256

import pytest
from test_exit_action_workflow import Journal
from test_paper_exit_application_workflow import (
    NOW,
    STOP_ONE_ID,
    FakeBroker,
    _entry,
    _previous,
    _protective,
    _snapshot,
    _submitted,
    _transition,
    _workflow,
)
from test_paper_exit_application_workflow import _plan as _app_plan

from swing_trading_assistant.brokers import (
    AlpacaPaperOrder,
    PaperOrderRequest,
    PaperOrderSide,
    PaperOrderType,
    PaperTimeInForce,
    client_order_id_for,
)
from swing_trading_assistant.execution import (
    PaperExitCommand,
    PaperExitCommandKind,
    PaperExitPhase,
    PaperExitTransition,
)
from swing_trading_assistant.execution.exit_evidence import ExitActionEvidence, ExitEvidenceAction
from swing_trading_assistant.execution.paper_exit import PriorProtection
from swing_trading_assistant.providers.alpaca_market_data import AlpacaExitSnapshot
from swing_trading_assistant.workflows.paper_exit_application import (
    CLOSED_SESSION_PROTECTION_RESTORED,
    EXIT_CLOSED_SESSION_ACTION_REFUSED,
    FULL_EXIT_PROTECTION_RESTORE_UNAVAILABLE,
    FULL_EXIT_TERMINAL_PROTECTION_RESTORED,
    ExitApplicationStatus,
    ExitBrokerAction,
    ExitBrokerActionKind,
    PaperExitApplicationGates,
    PaperExitApplicationWorkflow,
    _application_codes,
    closed_session_action_allowed,
    closed_session_command_allowed,
)

GATES = PaperExitApplicationGates(True, True)
# NOW is 14:00 EDT; the regular session closed at 16:00 EDT.
AFTER_CLOSE = NOW + timedelta(hours=2, minutes=5)  # 16:05 ET
NON_RESTORE_KINDS = tuple(
    kind
    for kind in PaperExitCommandKind
    if kind is not PaperExitCommandKind.RESTORE_PRIOR_PROTECTION
)
SELL_KINDS = (
    PaperExitCommandKind.FIRST_REDUCTION,
    PaperExitCommandKind.TIME_EXIT,
    PaperExitCommandKind.EVENT_EXIT,
    PaperExitCommandKind.EMERGENCY_EXIT,
)
_WORKING = {"new", "accepted", "pending_new", "partially_filled", "done_for_day"}


class Broker(FakeBroker):
    """The fake broker, plus the orders it accepted (read back by ``Live``)."""

    def __init__(self) -> None:
        super().__init__([])
        self.accepted: list[AlpacaPaperOrder] = []
        self.crash_after_accept = False
        self.canceled_orders[STOP_ONE_ID] = _protective()

    def submit_order(self, order: PaperOrderRequest) -> AlpacaPaperOrder:
        result = super().submit_order(order)
        self.accepted.append(result)
        self.lookup_orders[result.client_order_id] = result
        if self.crash_after_accept:
            self.crash_after_accept = False
            raise RuntimeError("worker crashed after the broker accepted the order")
        return result

    def market_requests(self) -> list[PaperOrderRequest]:
        return [r for r in self.submissions if r.order_type is PaperOrderType.MARKET]


class Live:
    """A consistent broker read: the original stop, then whatever was accepted."""

    def __init__(self, broker: Broker, clock: list) -> None:
        self.broker = broker
        self.clock = clock
        self.closed = False
        self.fail = False
        self.market_status: str | None = None
        self.market_filled = 0
        self.closed_reads = 0

    def orders(self) -> tuple[AlpacaPaperOrder, ...]:
        orders = [_protective(status="canceled" if self.broker.cancel_calls else "new")]
        for order in self.broker.accepted:
            if order.order_type == "market" and self.market_status is not None:
                order = replace(
                    order, status=self.market_status, filled_quantity=Decimal(self.market_filled)
                )
            orders.append(order)
        return tuple(orders)

    def snapshot(self):
        orders = self.orders()
        stops = tuple(o for o in orders if o.order_type == "stop" and o.status in _WORKING)
        sold = sum(int(o.filled_quantity) for o in orders if o.order_type == "market")
        selling = sum(
            int(o.quantity - o.filled_quantity)
            for o in orders
            if o.order_type == "market" and o.status in _WORKING
        )
        position = 5 - sold
        open_sells = sum(int(o.quantity) for o in stops) + selling
        return _snapshot(
            protective_orders=stops, recent_orders=orders, open_sells=open_sells,
            available=position - open_sells, position=position, observed_at=self.clock[0],
            regular_session_open=not self.closed,
        )

    def quote(self) -> AlpacaExitSnapshot:
        at = self.clock[0]
        return AlpacaExitSnapshot(
            "AAPL", "sip", Decimal("113.99"), Decimal("114.01"), Decimal("114"), at, at, (), (),
        )

    def refresh_action_facts(self, **kwargs):
        if self.fail or self.closed:
            return None  # The regular-session read refuses a closed clock (PS-064).
        return self.snapshot(), self.quote()

    def refresh_restore_facts(self, **kwargs):
        if self.fail:
            return None
        if self.closed:
            self.closed_reads += 1
            return self.snapshot(), None
        return self.snapshot(), self.quote()


class ChainJournal(Journal):
    """The test journal, plus the PS-104 chain read and crash points."""

    def __init__(self) -> None:
        super().__init__([])
        self.crash_before_sent_call: int | None = None
        self.sent_calls = 0

    def mark_dispatch_sent(self, *, dispatch_id, sent_at):
        self.sent_calls += 1
        if self.sent_calls == self.crash_before_sent_call:
            raise RuntimeError("worker crashed before the SENT boundary")
        return super().mark_dispatch_sent(dispatch_id=dispatch_id, sent_at=sent_at)

    def current(self, dispatches):
        return tuple(
            replace(
                d,
                should_dispatch=d.dispatch_id not in self.states,
                requires_lookup=self.states.get(d.dispatch_id)
                in {"SENT", "UNKNOWN", "REJECTED", "LOOKUP_UNRESOLVED"},
                compensation_required=self.states.get(d.dispatch_id) == "ABANDONED",
            )
            for d in dispatches
        )

    def full_exit_command_chain(self, *, plan, command_id):
        for transition, dispatches in self.chains:
            if transition.commands and transition.commands[0].command_id == command_id:
                return transition.commands[0], self.current(dispatches)
        return None

    def restart(self, index: int = -1):
        transition, dispatches = self.chains[index]
        return transition, self.current(dispatches)


def _evidence(plan, kind: PaperExitCommandKind) -> ExitActionEvidence:
    action = {
        PaperExitCommandKind.FIRST_REDUCTION: ExitEvidenceAction.TRADE_TARGET,
        PaperExitCommandKind.CANCEL_ENTRY_REMAINDER: ExitEvidenceAction.TRADE_TARGET,
        PaperExitCommandKind.RAISE_RUNNER_STOP: ExitEvidenceAction.RUNNER_STOP,
    }.get(kind, ExitEvidenceAction.MANDATORY_EXIT)
    return ExitActionEvidence(
        action, plan.decision_hash, plan.symbol, NOW, NOW, NOW, Decimal("113.99"),
        Decimal("114.01"), NOW, Decimal("114"), NOW + timedelta(minutes=5),
        NOW + timedelta(hours=2), NOW - timedelta(minutes=1), Decimal("110"), True,
    )


def _command_transition(plan, kind: PaperExitCommandKind, *, evidence: bool = True):
    shapes = {
        PaperExitCommandKind.CANCEL_ENTRY_REMAINDER: {"quantity": 3, "release": 0},
        PaperExitCommandKind.FIRST_REDUCTION: {"quantity": 2, "release": 2},
        PaperExitCommandKind.RAISE_RUNNER_STOP: {
            "quantity": 5, "release": 5, "stop_price": Decimal("100"),
        },
    }
    transition = _transition(
        plan, kind=kind, maximum_aggregate=5,
        **shapes.get(kind, {"quantity": 5, "release": 5}),
    )
    command = transition.commands[0]
    if evidence:
        command = replace(command, action_evidence=_evidence(plan, kind))
    return replace(
        transition,
        exit=replace(transition.exit, last_observed_at=NOW),
        commands=(command,),
    )


def _rig():
    plan = _app_plan()
    clock = [NOW]
    journal, broker = ChainJournal(), Broker()
    live = Live(broker, clock)
    workflow = PaperExitApplicationWorkflow(
        journal=journal, broker=broker, clock=lambda: clock[0], action_refresher=live,
    )
    return plan, clock, journal, broker, live, workflow


def _executed(kind: PaperExitCommandKind):
    """Run the real in-session chain: cancel the stop, (residual stop,) market sell."""
    plan, clock, journal, broker, live, workflow = _rig()
    transition = _command_transition(plan, kind)
    result = workflow.apply(
        plan=plan, previous_exit=_previous(plan), transition=transition,
        broker_snapshot=_snapshot(recent_orders=(_protective(),)), gates=GATES, now=NOW,
    )
    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    expected = (
        [("stop", 3), ("market", 2)] if kind is PaperExitCommandKind.FIRST_REDUCTION
        else [("market", 5)]
    )
    assert [(r.order_type.value, r.quantity) for r in broker.submissions] == expected
    command = journal.chains[0][0].commands[0]
    assert command.compensation is not None
    # A later in-session cycle journaled a plain update without the command.
    latest = replace(result.exit, last_observed_at=NOW + timedelta(seconds=60))
    journal.latest = latest
    return plan, clock, journal, broker, live, workflow, command, latest


def _restore_key(plan, command) -> str:
    return (
        f"paper-exit:{plan.decision_hash}:RESTORE_PRIOR_PROTECTION:"
        + sha256(command.command_id.encode()).hexdigest()[:24]
    )


def _close(clock, live, *, status: str, filled: int, at=AFTER_CLOSE) -> None:
    clock[0] = at
    live.closed = True
    live.market_status = status
    live.market_filled = filled


def _stop_requests(broker, start: int):
    return [
        (r.order_type, r.time_in_force, r.quantity, r.stop_price, r.limit_price)
        for r in broker.submissions[start:]
    ]


# --- Invariant 1: nothing but the restore GTC stop from a closed snapshot --------------


@pytest.mark.parametrize("kind", NON_RESTORE_KINDS)
@pytest.mark.parametrize("evidence", [True, False])
def test_every_non_restore_kind_is_refused_with_a_closed_snapshot(kind, evidence) -> None:
    plan = _app_plan()
    workflow, journal, broker = _workflow([])
    transition = _command_transition(plan, kind, evidence=evidence)
    snapshot = _snapshot(
        recent_orders=(_protective(),), regular_session_open=False,
        entry_order=_entry(plan) if kind is PaperExitCommandKind.CANCEL_ENTRY_REMAINDER else None,
    )
    codes = _application_codes(
        plan, _previous(plan), transition, snapshot, NOW,
        require_regular_session=True, validate_current_command_capacity=True,
    )
    assert "EXIT_REGULAR_SESSION_CLOSED" in codes
    result = workflow.apply(
        plan=plan, previous_exit=_previous(plan), transition=transition,
        broker_snapshot=snapshot, gates=GATES, now=NOW,
    )
    assert result.status is not ExitApplicationStatus.APPLIED
    assert "EXIT_REGULAR_SESSION_CLOSED" in result.discrepancy_codes
    assert broker.submissions == [] and broker.cancel_calls == []
    assert all(event in {"journal:0"} for event in journal.events if event.startswith("journal"))
    assert not any(event.startswith(("sent:", "submit:", "cancel:")) for event in journal.events)
    # The same command in session is not refused for the session.
    open_codes = _application_codes(
        plan, _previous(plan), transition, replace(snapshot, regular_session_open=True), NOW,
        require_regular_session=True, validate_current_command_capacity=True,
    )
    assert "EXIT_REGULAR_SESSION_CLOSED" not in open_codes


def _restore_command(plan, *, quantity: int = 5, **changes) -> PaperExitCommand:
    prior = PriorProtection("original", Decimal("90"), 5, "stop-client", STOP_ONE_ID, "TIME_EXIT",
                            "original")
    key = (
        f"paper-exit:{plan.decision_hash}:RESTORE_PRIOR_PROTECTION:"
        + sha256(b"original").hexdigest()[:24]
    )
    command = PaperExitCommand(
        client_order_id_for(key), key, PaperExitCommandKind.RESTORE_PRIOR_PROTECTION,
        plan.symbol, quantity, True, stop_price=Decimal("90"),
        maximum_aggregate_sell_quantity=5, compensation=prior,
    )
    return replace(command, **changes)


def _restore_action(command: PaperExitCommand, **request_changes) -> ExitBrokerAction:
    request = PaperOrderRequest(
        symbol=command.symbol, quantity=command.quantity, side=PaperOrderSide.SELL,
        order_type=PaperOrderType.STOP, time_in_force=PaperTimeInForce.GTC,
        idempotency_key=command.idempotency_key, stop_price=command.stop_price,
    )
    return ExitBrokerAction(
        command.command_id, ExitBrokerActionKind.SUBMIT_STOP_SELL, command.command_id,
        request=replace(request, **request_changes),
    )


def test_only_the_restore_gtc_stop_is_a_closed_session_command_or_action() -> None:
    plan = _app_plan()
    restore = _restore_command(plan)
    assert closed_session_command_allowed(restore)
    assert closed_session_action_allowed(restore, _restore_action(restore))
    for changed in (
        replace(restore, compensation=None),
        replace(restore, stop_price=Decimal("91")),
        replace(restore, required_protective_release_quantity=1),
        replace(restore, reduce_only=False),
        replace(restore, kind=PaperExitCommandKind.TIME_EXIT),
    ):
        assert not closed_session_command_allowed(changed)
    for request_changes in (
        {"order_type": PaperOrderType.MARKET, "stop_price": None},
        {"time_in_force": PaperTimeInForce.DAY},
        {"stop_price": Decimal("91")},
        {"quantity": 4},
        {"limit_price": Decimal("89")},
    ):
        assert not closed_session_action_allowed(restore, _restore_action(restore,
                                                                          **request_changes))
    market = ExitBrokerAction(
        restore.command_id, ExitBrokerActionKind.SUBMIT_MARKET_SELL, restore.command_id,
        request=PaperOrderRequest(
            symbol=plan.symbol, quantity=5, side=PaperOrderSide.SELL,
            order_type=PaperOrderType.MARKET, time_in_force=PaperTimeInForce.DAY,
            idempotency_key=restore.idempotency_key,
        ),
    )
    assert not closed_session_action_allowed(restore, market)
    for kind in NON_RESTORE_KINDS:
        command = _command_transition(plan, kind).commands[0]
        assert not closed_session_command_allowed(command)


def test_a_closed_restore_command_passes_the_session_gate() -> None:
    plan = _app_plan()
    restore = _restore_command(plan)
    exit = replace(
        _previous(plan, phase=PaperExitPhase.PROTECTION_RESTORE_PENDING),
        pending_command_id=restore.command_id, pending_runner_stop=Decimal("90"),
        last_broker_position_quantity=5, last_observed_at=NOW,
    )
    snapshot = _snapshot(protective_orders=(), open_sells=0, available=5,
                         regular_session_open=False)
    codes = _application_codes(
        plan, _previous(plan, phase=PaperExitPhase.FULL_EXIT_PENDING),
        PaperExitTransition(exit, (restore,)), snapshot, NOW,
        require_regular_session=True, validate_current_command_capacity=True,
    )
    assert "EXIT_REGULAR_SESSION_CLOSED" not in codes


@pytest.mark.parametrize(
    "kind", [*SELL_KINDS, PaperExitCommandKind.RAISE_RUNNER_STOP]
)
def test_a_journaled_unsent_chain_is_never_dispatched_from_a_closed_read(kind) -> None:
    """Journaled in session with the gate closed; recovered overnight: nothing is sent.

    The stop was never canceled, so it still protects: no restore either.
    """
    plan, clock, journal, broker, live, workflow = _rig()
    transition = _command_transition(plan, kind)
    held = workflow.apply(
        plan=plan, previous_exit=_previous(plan), transition=transition,
        broker_snapshot=_snapshot(recent_orders=(_protective(),)),
        gates=PaperExitApplicationGates(True, False), now=NOW,
    )
    assert held.discrepancy_codes == ("PAPER_EXIT_APPLICATION_DISABLED",)
    clock[0], live.closed = AFTER_CLOSE, True
    recovered, dispatches = journal.restart(0)
    assert all(d.should_dispatch for d in dispatches)
    result = workflow.recover_action_evidence(
        plan=plan, transition=recovered, dispatches=dispatches, gates=GATES,
    )
    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == ("EXIT_PROTECTION_RECOVERY_CRITICAL",)
    assert broker.submissions == [] and broker.cancel_calls == []
    assert journal.states == {} and len(journal.chains) == 1


# --- E: a confirmed cancel near the close whose sell was never sent ---------------------


@pytest.mark.parametrize("kind", SELL_KINDS)
def test_cancel_confirmed_but_sell_never_sent_restores_in_the_first_closed_cycle(kind) -> None:
    plan, clock, journal, broker, live, workflow = _rig()
    transition = _command_transition(plan, kind)
    # The worker dies at the SENT boundary of the leg after the confirmed cancel.
    journal.crash_before_sent_call = 2
    with pytest.raises(RuntimeError, match="before the SENT"):
        workflow.apply(
            plan=plan, previous_exit=_previous(plan), transition=transition,
            broker_snapshot=_snapshot(recent_orders=(_protective(),)), gates=GATES, now=NOW,
        )
    assert broker.cancel_calls == [STOP_ONE_ID] and broker.submissions == []
    clock[0], live.closed = AFTER_CLOSE, True
    recovered, dispatches = journal.restart(0)
    result = workflow.recover_action_evidence(
        plan=plan, transition=recovered, dispatches=dispatches, gates=GATES,
    )
    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    assert result.exit.phase is PaperExitPhase.PROTECTION_RESTORE_PENDING
    # The one order: the released stop for the whole position, GTC, at its price.
    assert _stop_requests(broker, 0) == [
        (PaperOrderType.STOP, PaperTimeInForce.GTC, 5, Decimal("90"), None)
    ]
    assert broker.market_requests() == []
    restore = journal.chains[-1][0].commands[0]
    assert restore.kind is PaperExitCommandKind.RESTORE_PRIOR_PROTECTION
    assert restore.idempotency_key == _restore_key(plan, transition.commands[0])
    # Every unsent leg of the original chain (residual stop, market sell) is retired.
    original = journal.chains[0][1]
    assert [journal.states.get(d.dispatch_id) for d in original[1:]] == ["ABANDONED"] * (
        len(original) - 1
    )
    assert live.closed_reads >= 1


def test_cancel_still_unconfirmed_overnight_sends_nothing() -> None:
    plan, clock, journal, broker, live, workflow = _rig()
    transition = _command_transition(plan, PaperExitCommandKind.TIME_EXIT)
    journal.crash_before_sent_call = 1  # Not even the cancel crossed SENT.
    with pytest.raises(RuntimeError):
        workflow.apply(
            plan=plan, previous_exit=_previous(plan), transition=transition,
            broker_snapshot=_snapshot(recent_orders=(_protective(),)), gates=GATES, now=NOW,
        )
    clock[0], live.closed = AFTER_CLOSE, True
    recovered, dispatches = journal.restart(0)
    result = workflow.recover_action_evidence(
        plan=plan, transition=recovered, dispatches=dispatches, gates=GATES,
    )
    assert result.discrepancy_codes == ("EXIT_PROTECTION_RECOVERY_CRITICAL",)
    assert broker.submissions == [] and broker.cancel_calls == []


# --- C: the closed restore after an ended exit sell --------------------------------------


@pytest.mark.parametrize(
    "kind,status,filled",
    [
        (PaperExitCommandKind.TIME_EXIT, "expired", 0),
        (PaperExitCommandKind.TIME_EXIT, "expired", 2),
        (PaperExitCommandKind.EVENT_EXIT, "canceled", 1),
        (PaperExitCommandKind.EMERGENCY_EXIT, "rejected", 0),
        (PaperExitCommandKind.FIRST_REDUCTION, "expired", 0),
        (PaperExitCommandKind.FIRST_REDUCTION, "expired", 1),
        (PaperExitCommandKind.FIRST_REDUCTION, "canceled", 1),
    ],
)
def test_closed_restore_places_the_prior_stop_for_exactly_the_uncovered_shares(
    kind, status, filled
) -> None:
    plan, clock, journal, broker, live, workflow, command, latest = _executed(kind)
    sent = len(broker.submissions)
    _close(clock, live, status=status, filled=filled)

    result = workflow.restore_after_terminal_exit_sell(
        plan=plan, exit=latest, gates=GATES, closed=True,
    )

    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    assert result.discrepancy_codes == (CLOSED_SESSION_PROTECTION_RESTORED,)
    assert result.exit.phase is PaperExitPhase.PROTECTION_RESTORE_PENDING
    uncovered = (2 if kind is PaperExitCommandKind.FIRST_REDUCTION else 5) - filled
    assert _stop_requests(broker, sent) == [
        (PaperOrderType.STOP, PaperTimeInForce.GTC, uncovered, Decimal("90"), None)
    ]
    assert broker.submissions[sent].idempotency_key == _restore_key(plan, command)
    assert len(broker.market_requests()) == 1  # Only the original in-session sell.
    assert broker.cancel_calls == [STOP_ONE_ID]
    assert result.exit.pending_command_id == client_order_id_for(_restore_key(plan, command))
    assert result.exit.pending_runner_stop == Decimal("90")
    assert result.exit.restore_context.original_kind == kind.value
    assert result.exit.last_broker_position_quantity == 5 - filled
    if kind is PaperExitCommandKind.FIRST_REDUCTION:
        assert result.exit.first_reduction_filled_quantity == filled
    restore = journal.chains[-1][0].commands[0]
    assert restore.kind is PaperExitCommandKind.RESTORE_PRIOR_PROTECTION
    assert restore.action_evidence.action is ExitEvidenceAction.RESTORE_PRIOR_PROTECTION
    assert restore.action_evidence.quote_at is None
    assert live.closed_reads >= 2  # The restore decision and its dispatch read.

    # Once per original command: the restored exit can never restore again.
    again = workflow.restore_after_terminal_exit_sell(
        plan=plan, exit=result.exit, gates=GATES, closed=True,
    )
    assert again.discrepancy_codes == (FULL_EXIT_PROTECTION_RESTORE_UNAVAILABLE,)
    assert len(broker.submissions) == sent + 1


@pytest.mark.parametrize("kind", [PaperExitCommandKind.TIME_EXIT,
                                  PaperExitCommandKind.FIRST_REDUCTION])
@pytest.mark.parametrize("status", ["done_for_day", "new", "accepted", "partially_filled"])
def test_no_restore_while_the_exit_sell_is_not_terminal(kind, status) -> None:
    """Owner Q2: done_for_day and every still-working status hold the shares."""
    plan, clock, journal, broker, live, workflow, command, latest = _executed(kind)
    sent, chains = len(broker.submissions), len(journal.chains)
    _close(clock, live, status=status, filled=1 if status == "partially_filled" else 0)
    result = workflow.restore_after_terminal_exit_sell(
        plan=plan, exit=latest, gates=GATES, closed=True,
    )
    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == ("EXIT_PROTECTION_RECOVERY_CRITICAL",)
    assert len(broker.submissions) == sent and len(journal.chains) == chains


def test_in_session_reduction_restore_uses_the_same_path() -> None:
    plan, clock, journal, broker, live, workflow, command, latest = _executed(
        PaperExitCommandKind.FIRST_REDUCTION
    )
    sent = len(broker.submissions)
    clock[0] = NOW + timedelta(seconds=90)
    live.market_status, live.market_filled = "canceled", 1
    result = workflow.restore_after_terminal_exit_sell(plan=plan, exit=latest, gates=GATES)
    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    assert result.discrepancy_codes == (FULL_EXIT_TERMINAL_PROTECTION_RESTORED,)
    assert _stop_requests(broker, sent) == [
        (PaperOrderType.STOP, PaperTimeInForce.GTC, 1, Decimal("90"), None)
    ]
    assert live.closed_reads == 0


def test_full_exit_wrapper_never_restores_a_reduction() -> None:
    plan, clock, journal, broker, live, workflow, command, latest = _executed(
        PaperExitCommandKind.FIRST_REDUCTION
    )
    _close(clock, live, status="expired", filled=0)
    result = workflow.restore_after_terminal_full_exit(plan=plan, exit=latest, gates=GATES)
    assert result.discrepancy_codes == (FULL_EXIT_PROTECTION_RESTORE_UNAVAILABLE,)


def test_reduction_restore_requires_the_journaled_reduction_quantity() -> None:
    plan, clock, journal, broker, live, workflow, command, latest = _executed(
        PaperExitCommandKind.FIRST_REDUCTION
    )
    _close(clock, live, status="expired", filled=0)
    result = workflow.restore_after_terminal_exit_sell(
        plan=plan, exit=replace(latest, first_reduction_quantity=3), gates=GATES, closed=True,
    )
    assert result.discrepancy_codes == (FULL_EXIT_PROTECTION_RESTORE_UNAVAILABLE,)


# --- Crash safety of the closed restore ---------------------------------------------------


def test_crash_during_the_reads_journals_and_sends_nothing() -> None:
    plan, clock, journal, broker, live, workflow, command, latest = _executed(
        PaperExitCommandKind.TIME_EXIT
    )
    sent, chains = len(broker.submissions), len(journal.chains)
    _close(clock, live, status="expired", filled=0)
    live.fail = True
    result = workflow.restore_after_terminal_exit_sell(
        plan=plan, exit=latest, gates=GATES, closed=True,
    )
    assert result.discrepancy_codes == ("EXIT_PROTECTION_RECOVERY_CRITICAL",)
    assert len(broker.submissions) == sent and len(journal.chains) == chains


@pytest.mark.parametrize("kind", [PaperExitCommandKind.TIME_EXIT,
                                  PaperExitCommandKind.FIRST_REDUCTION])
def test_crash_after_journal_before_sent_resumes_while_closed_once(kind) -> None:
    plan, clock, journal, broker, live, workflow, command, latest = _executed(kind)
    sent = len(broker.submissions)
    _close(clock, live, status="expired", filled=0)
    journal.crash_before_sent_call = journal.sent_calls + 1
    with pytest.raises(RuntimeError, match="before the SENT"):
        workflow.restore_after_terminal_exit_sell(plan=plan, exit=latest, gates=GATES,
                                                  closed=True)
    assert len(broker.submissions) == sent
    restored, dispatches = journal.restart()
    assert restored.commands[0].kind is PaperExitCommandKind.RESTORE_PRIOR_PROTECTION
    assert [d.should_dispatch for d in dispatches] == [True]

    clock[0] = AFTER_CLOSE + timedelta(minutes=1)  # The next closed cycle.
    result = workflow.recover_action_evidence(
        plan=plan, transition=restored, dispatches=dispatches, gates=GATES,
    )
    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    uncovered = 2 if kind is PaperExitCommandKind.FIRST_REDUCTION else 5
    assert _stop_requests(broker, sent) == [
        (PaperOrderType.STOP, PaperTimeInForce.GTC, uncovered, Decimal("90"), None)
    ]
    # Settled now: a restart has nothing left to send.
    _, settled = journal.restart()
    assert not any(d.should_dispatch or d.requires_lookup for d in settled)


def test_crash_after_sent_is_resolved_by_lookup_while_closed() -> None:
    plan, clock, journal, broker, live, workflow, command, latest = _executed(
        PaperExitCommandKind.TIME_EXIT
    )
    sent = len(broker.submissions)
    _close(clock, live, status="expired", filled=0)
    broker.crash_after_accept = True
    with pytest.raises(RuntimeError, match="after the broker accepted"):
        workflow.restore_after_terminal_exit_sell(plan=plan, exit=latest, gates=GATES,
                                                  closed=True)
    restored, dispatches = journal.restart()
    assert [d.requires_lookup for d in dispatches] == [True]
    clock[0] = AFTER_CLOSE + timedelta(minutes=1)
    result = workflow.recover_action_evidence(
        plan=plan, transition=restored, dispatches=dispatches, gates=GATES,
    )
    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    assert len(broker.submissions) == sent + 1  # Looked up, never sent twice.
    assert journal.states[dispatches[0].dispatch_id] == "LOOKUP_ACKNOWLEDGED"


def test_rejected_closed_restore_is_never_retried() -> None:
    """Owner Q6: the key is spent; page and wait."""
    plan, clock, journal, broker, live, workflow, command, latest = _executed(
        PaperExitCommandKind.TIME_EXIT
    )
    sent = len(broker.submissions)
    _close(clock, live, status="expired", filled=0)
    broker.reject_stop = True
    result = workflow.restore_after_terminal_exit_sell(
        plan=plan, exit=latest, gates=GATES, closed=True,
    )
    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == ("EXIT_PROTECTION_RECOVERY_CRITICAL",)
    assert len(broker.submissions) == sent + 1
    rejected = broker.submissions[-1]
    broker.lookup_orders[client_order_id_for(rejected.idempotency_key)] = replace(
        _submitted(rejected), status="rejected",
    )
    restored, dispatches = journal.restart()
    for minutes in (1, 2):
        clock[0] = AFTER_CLOSE + timedelta(minutes=minutes)
        again = workflow.recover_action_evidence(
            plan=plan, transition=restored, dispatches=dispatches, gates=GATES,
        )
        assert again.status is ExitApplicationStatus.BLOCKED
        assert again.discrepancy_codes == ("EXIT_PROTECTION_RECOVERY_CRITICAL",)
    assert len(broker.submissions) == sent + 1


def test_closed_action_check_refuses_any_other_derived_action_in_apply(monkeypatch) -> None:
    """The second assertion: even an allowed restore command journals nothing from a
    closed snapshot unless every derived action is its one GTC stop."""
    from swing_trading_assistant.workflows import paper_exit_application as module

    plan = _app_plan()
    workflow, journal, broker = _workflow([])
    restore = _restore_command(plan)
    exit = replace(
        _previous(plan, phase=PaperExitPhase.PROTECTION_RESTORE_PENDING),
        pending_command_id=restore.command_id, pending_runner_stop=Decimal("90"),
        last_broker_position_quantity=5, last_observed_at=NOW,
    )
    snapshot = _snapshot(protective_orders=(), open_sells=0, available=5,
                         regular_session_open=False)
    day_sell = ExitBrokerAction(
        restore.command_id, ExitBrokerActionKind.SUBMIT_MARKET_SELL, restore.command_id,
        request=PaperOrderRequest(
            symbol=plan.symbol, quantity=5, side=PaperOrderSide.SELL,
            order_type=PaperOrderType.MARKET, time_in_force=PaperTimeInForce.DAY,
            idempotency_key=restore.idempotency_key,
        ),
    )
    for derived in ((day_sell,), (_restore_action(restore, time_in_force=PaperTimeInForce.DAY),)):
        monkeypatch.setattr(module, "_actions_for", lambda *args, _d=derived, **kw: (_d, []))
        result = workflow.apply(
            plan=plan, previous_exit=_previous(plan, phase=PaperExitPhase.FULL_EXIT_PENDING),
            transition=PaperExitTransition(exit, (restore,)), broker_snapshot=snapshot,
            gates=GATES, now=NOW,
        )
        assert EXIT_CLOSED_SESSION_ACTION_REFUSED in result.discrepancy_codes
        assert result.status is not ExitApplicationStatus.APPLIED
        assert broker.submissions == []
        assert not any(e.startswith(("sent:", "submit:")) for e in journal.events)
        assert all(e == "journal:0" for e in journal.events if e.startswith("journal"))


def test_restore_is_only_ever_at_the_last_confirmed_stop_price() -> None:
    plan, clock, journal, broker, live, workflow, command, latest = _executed(
        PaperExitCommandKind.TIME_EXIT
    )
    sent = len(broker.submissions)
    _close(clock, live, status="expired", filled=0)
    moved = replace(latest, previous_confirmed_stop=Decimal("91"))
    result = workflow.restore_after_terminal_exit_sell(
        plan=plan, exit=moved, gates=GATES, closed=True,
    )
    assert result.discrepancy_codes == (FULL_EXIT_PROTECTION_RESTORE_UNAVAILABLE,)
    assert len(broker.submissions) == sent
    confirmed = replace(latest, previous_confirmed_stop=Decimal("90"))
    result = workflow.restore_after_terminal_exit_sell(
        plan=plan, exit=confirmed, gates=GATES, closed=True,
    )
    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    assert broker.submissions[sent].stop_price == Decimal("90")
