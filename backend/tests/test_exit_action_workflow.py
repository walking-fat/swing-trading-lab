"""Execute cancellation, rejection, crash recovery and protection compensation."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from test_paper_exit_application_workflow import (
    NOW,
    FakeBroker,
    FakeJournal,
    _plan,
    _previous,
    _protective,
    _snapshot,
    _submitted,
    _transition,
)

from swing_trading_assistant.brokers import AlpacaPaperError, PaperOrderType
from swing_trading_assistant.execution import PaperExitCommandKind, PaperExitPhase
from swing_trading_assistant.execution.exit_evidence import ExitActionEvidence, ExitEvidenceAction
from swing_trading_assistant.providers.alpaca_market_data import AlpacaExitSnapshot
from swing_trading_assistant.workflows.paper_exit_application import (
    ExitApplicationStatus,
    ExitDispatchOutcome,
    PaperExitApplicationGates,
    PaperExitApplicationWorkflow,
)


class Journal(FakeJournal):
    def __init__(self, events):
        super().__init__(events)
        self.states = {}
        self.chains = []
        self.evidence = []
        self.crash_after_abandon = False

    def journal_transition(self, **values):
        dispatches = super().journal_transition(**values)
        from uuid import UUID

        dispatches = tuple(
            replace(d, dispatch_id=str(UUID(int=100 * len(self.chains) + i)))
            for i, d in enumerate(dispatches, 1)
        )
        self.chains.append((values["transition"], dispatches))
        return dispatches

    def mark_dispatch_sent(self, *, dispatch_id, sent_at):
        if dispatch_id in self.states:
            return False
        self.states[dispatch_id] = "SENT"
        return True

    def record_dispatch_outcome(self, **values):
        super().record_dispatch_outcome(**values)
        self.states[values["dispatch_id"]] = values["outcome"].value

    def record_action_evidence(self, **values):
        self.evidence.append(values)

    def abandon_unsent_dispatch(self, *, dispatch_id, observed_at, reason_code):
        assert reason_code == "EXIT_ACTION_EVIDENCE_EXPIRED"
        if self.states.get(dispatch_id) not in (None, "ABANDONED"):
            return False
        self.states[dispatch_id] = "ABANDONED"
        if self.crash_after_abandon:
            self.crash_after_abandon = False
            raise RuntimeError("crash after durable abandonment")
        return True

    def retire_rejected_dispatch(self, *, dispatch_id, observed_at):
        if self.states.get(dispatch_id) not in (
            "REJECTED",
            "LOOKUP_CONFIRMED_REJECTED",
            "LOOKUP_TERMINAL_PARTIAL",
            "ABANDONED",
        ):
            return False
        self.states[dispatch_id] = "ABANDONED"
        return True

    def restart_chain(self):
        transition, dispatches = self.chains[0]
        return transition, tuple(
            replace(
                d,
                should_dispatch=d.dispatch_id not in self.states,
                requires_lookup=self.states.get(d.dispatch_id)
                in {
                    "SENT",
                    "UNKNOWN",
                    "REJECTED",
                    "LOOKUP_UNRESOLVED",
                },
                compensation_required=self.states.get(d.dispatch_id) == "ABANDONED",
            )
            for d in dispatches
        )


class Refresher:
    def __init__(self, broker):
        self.broker = broker
        self.missing_quote_after_cancel = False
        self.cancel_status = "canceled"
        self.filled = 0

    def refresh_action_facts(self, **kwargs):
        canceled = bool(self.broker.cancel_calls)
        stop = replace(
            _protective(),
            status=self.cancel_status if canceled else "new",
            filled_quantity=Decimal(self.filled if canceled else 0),
        )
        snapshot = _snapshot(
            protective_orders=() if canceled else (stop,),
            recent_orders=(stop,),
            open_sells=0 if canceled else 5,
            available=5 - self.filled if canceled else 0,
            position=5 - self.filled if canceled else 5,
        )
        quote = AlpacaExitSnapshot(
            "AAPL", "sip", Decimal("110"), Decimal("110.01"), None, NOW, None, (), ()
        )
        return snapshot, None if canceled and self.missing_quote_after_cancel else quote


def setup(plan=None):
    plan = plan or _plan()
    transition = _transition(
        plan,
        kind=PaperExitCommandKind.RAISE_RUNNER_STOP,
        quantity=5,
        release=5,
        maximum_aggregate=5,
        stop_price=Decimal("100"),
    )
    evidence = ExitActionEvidence(
        ExitEvidenceAction.RUNNER_STOP,
        plan.decision_hash,
        plan.symbol,
        NOW,
        NOW,
        NOW,
        Decimal("110"),
        Decimal("110.01"),
        None,
        None,
        NOW + timedelta(minutes=5),
        NOW + timedelta(hours=2),
        NOW - timedelta(minutes=1),
        Decimal("110"),
        True,
    )
    transition = replace(
        transition, commands=(replace(transition.commands[0], action_evidence=evidence),)
    )
    events = []
    journal, broker = Journal(events), FakeBroker(events)
    broker.canceled_orders[_protective().broker_order_id] = _protective()
    refresher = Refresher(broker)
    workflow = PaperExitApplicationWorkflow(
        journal=journal, broker=broker, clock=lambda: NOW, action_refresher=refresher
    )
    return plan, transition, journal, broker, refresher, workflow


def apply(plan, transition, workflow):
    return workflow.apply(
        plan=plan,
        previous_exit=_previous(plan),
        transition=transition,
        broker_snapshot=_snapshot(recent_orders=(_protective(),)),
        gates=PaperExitApplicationGates(True, True),
        now=NOW,
    )


def test_rejected_replacement_restores_original_stop_after_confirmed_cancel():
    plan, transition, journal, broker, refresher, workflow = setup()
    original = broker.submit_order

    def reject_once(request):
        broker.reject_stop = len(broker.submissions) == 0
        return original(request)

    broker.submit_order = reject_once
    result = apply(plan, transition, workflow)
    assert result.status is ExitApplicationStatus.APPLIED
    assert result.exit.phase is PaperExitPhase.PROTECTION_RESTORE_PENDING
    assert [r.stop_price for r in broker.submissions] == [Decimal("100"), Decimal("90")]
    assert len(broker.cancel_calls) == 1
    assert ExitDispatchOutcome.REJECTED in journal.outcomes
    assert len(journal.evidence) == 3


@pytest.mark.parametrize("status,filled", [("filled", 5), ("expired", 0), ("canceled", 2)])
def test_restore_uses_confirmed_cancel_and_exact_remaining_position(status, filled):
    plan, transition, journal, broker, refresher, workflow = setup()
    refresher.missing_quote_after_cancel = True
    refresher.cancel_status, refresher.filled = status, filled
    result = apply(plan, transition, workflow)
    if status == "canceled":
        assert result.status is ExitApplicationStatus.APPLIED
        assert broker.submissions[0].quantity == 3
        assert broker.submissions[0].stop_price == Decimal("90")
    else:
        assert result.status is ExitApplicationStatus.BLOCKED
        assert broker.submissions == []


def test_crash_after_abandon_preserves_obligation_and_restores_once():
    plan, transition, journal, broker, refresher, workflow = setup()
    refresher.missing_quote_after_cancel = True
    journal.crash_after_abandon = True
    with pytest.raises(RuntimeError, match="crash after"):
        apply(plan, transition, workflow)
    recovered, dispatches = journal.restart_chain()
    result = workflow.recover_action_evidence(
        plan=plan,
        transition=recovered,
        dispatches=dispatches,
        gates=PaperExitApplicationGates(True, True),
    )
    assert result.status is ExitApplicationStatus.APPLIED
    assert len(broker.cancel_calls) == 1
    assert len(broker.submissions) == 1
    assert broker.submissions[0].stop_price == Decimal("90")


def test_unknown_submission_only_looks_up_and_never_restores():
    plan, transition, journal, broker, refresher, workflow = setup()
    broker.ambiguous_stop = True
    broker.lookup_not_found.add(transition.commands[0].command_id)
    result = apply(plan, transition, workflow)
    assert result.status is ExitApplicationStatus.BLOCKED
    assert len(broker.submissions) == 1
    assert len(journal.chains) == 1


@pytest.mark.parametrize("session_open", [True, False])
def test_restart_compensation_uses_fresh_broker_not_expired_strategy_context(session_open):
    plan, transition, journal, broker, refresher, workflow = setup()
    refresher.missing_quote_after_cancel = True
    journal.crash_after_abandon = True
    with pytest.raises(RuntimeError, match="crash after"):
        apply(plan, transition, workflow)
    restarted_at = NOW + timedelta(hours=3)
    workflow._clock = lambda: restarted_at
    refresh = refresher.refresh_action_facts

    def fresh_broker(**kwargs):
        snapshot, quote = refresh(**kwargs)
        return replace(snapshot, observed_at=restarted_at, regular_session_open=session_open), quote

    refresher.refresh_action_facts = fresh_broker
    recovered, dispatches = journal.restart_chain()
    result = workflow.recover_action_evidence(
        plan=plan,
        transition=recovered,
        dispatches=dispatches,
        gates=PaperExitApplicationGates(True, True),
    )
    # PS-108 (amends PS-064, W-42 E): the compensation restore of a confirmed
    # cancel whose sell was never sent runs in or out of the regular session.
    # Either way the only order sent is the GTC stop at the released price;
    # a closed read never sends the abandoned market sell.
    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    assert result.exit.phase is PaperExitPhase.PROTECTION_RESTORE_PENDING
    assert [
        (r.order_type, r.time_in_force.value, r.stop_price) for r in broker.submissions
    ] == [(PaperOrderType.STOP, "gtc", Decimal("90"))]
    assert len(broker.cancel_calls) == 1


@pytest.mark.parametrize(
    "kind",
    [
        PaperExitCommandKind.EVENT_EXIT,
        PaperExitCommandKind.TIME_EXIT,
        PaperExitCommandKind.EMERGENCY_EXIT,
    ],
)
@pytest.mark.parametrize("trade_age", [None, 8, 24, 120])
def test_mandatory_cancel_and_market_chain_does_not_require_last_trade(kind, trade_age):
    plan, _, journal, broker, refresher, workflow = setup()
    transition = _transition(plan, kind=kind, quantity=5, release=5, maximum_aggregate=5)
    evidence = ExitActionEvidence(
        ExitEvidenceAction.MANDATORY_EXIT,
        plan.decision_hash,
        plan.symbol,
        NOW,
        NOW,
        NOW,
        Decimal("110"),
        Decimal("110.01"),
        None if trade_age is None else NOW - timedelta(seconds=trade_age),
        None if trade_age is None else Decimal("110"),
        NOW + timedelta(minutes=5),
        NOW + timedelta(hours=2),
    )
    transition = replace(
        transition, commands=(replace(transition.commands[0], action_evidence=evidence),)
    )
    result = apply(plan, transition, workflow)
    assert result.status is ExitApplicationStatus.APPLIED
    assert len(broker.cancel_calls) == 1
    assert len(broker.submissions) == 1
    assert broker.submissions[0].order_type.value == "market"
    assert len(journal.evidence) == 2


def test_expiry_during_sent_journal_never_reaches_broker():
    plan, transition, journal, broker, refresher, workflow = setup()
    now = [NOW]
    workflow._clock = lambda: now[0]
    sent = journal.mark_dispatch_sent

    def slow_sent(**kwargs):
        result = sent(**kwargs)
        now[0] += timedelta(seconds=6)
        return result

    journal.mark_dispatch_sent = slow_sent
    result = apply(plan, transition, workflow)
    assert result.status is ExitApplicationStatus.BLOCKED
    assert broker.cancel_calls == [] and broker.submissions == []
    assert journal.outcomes == [ExitDispatchOutcome.REJECTED]


@pytest.mark.parametrize("lose_quote_after_first_cancel", [False, True])
def test_multiple_original_stops_exit_or_restore_only_released_leg(lose_quote_after_first_cancel):
    plan, template, journal, broker, refresher, workflow = setup()
    stops = (
        replace(_protective(), quantity=Decimal(3)),
        replace(
            _protective(),
            quantity=Decimal(2),
            broker_order_id="second-stop",
            client_order_id="second-stop-client",
        ),
    )
    broker.canceled_orders = {o.broker_order_id: o for o in stops}
    transition = _transition(
        plan, kind=PaperExitCommandKind.TIME_EXIT, quantity=5, release=5, maximum_aggregate=5
    )
    evidence = replace(
        template.commands[0].action_evidence, action=ExitEvidenceAction.MANDATORY_EXIT
    )
    transition = replace(
        transition, commands=(replace(transition.commands[0], action_evidence=evidence),)
    )
    refresh = refresher.refresh_action_facts

    def actual_refresh(**kwargs):
        _, quote = refresh(**kwargs)
        current = tuple(
            replace(o, status="canceled") if o.broker_order_id in broker.cancel_calls else o
            for o in stops
        )
        working = tuple(o for o in current if o.status != "canceled")
        protected = sum(int(o.quantity) for o in working)
        snapshot = _snapshot(
            protective_orders=working,
            recent_orders=current,
            open_sells=protected,
            available=5 - protected,
        )
        return snapshot, None if lose_quote_after_first_cancel and broker.cancel_calls else quote

    refresher.refresh_action_facts = actual_refresh
    result = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan),
        transition=transition,
        broker_snapshot=_snapshot(protective_orders=stops, recent_orders=stops),
        gates=PaperExitApplicationGates(True, True),
        now=NOW,
    )
    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    assert len(broker.cancel_calls) == (1 if lose_quote_after_first_cancel else 2)
    assert len(broker.submissions) == 1
    released = sum(int(o.quantity) for o in stops if o.broker_order_id in broker.cancel_calls)
    assert broker.submissions[0].quantity == released
    assert broker.submissions[0].order_type is (
        PaperOrderType.STOP if lose_quote_after_first_cancel else PaperOrderType.MARKET
    )


@pytest.mark.parametrize("partial", [False, True])
def test_reduction_residual_stop_is_preserved_and_only_uncovered_shares_restored(partial):
    plan, _, journal, broker, refresher, workflow = setup()
    transition = _transition(plan, quantity=2, release=2, maximum_aggregate=5)
    evidence = ExitActionEvidence(
        ExitEvidenceAction.TRADE_TARGET,
        plan.decision_hash,
        plan.symbol,
        NOW,
        NOW,
        NOW,
        Decimal("110"),
        Decimal("110.01"),
        NOW,
        Decimal("110"),
        NOW + timedelta(minutes=5),
        NOW + timedelta(hours=2),
    )
    transition = replace(
        transition, commands=(replace(transition.commands[0], action_evidence=evidence),)
    )
    observed = []
    submit = broker.submit_order

    def actual_submit(request):
        if request.order_type is PaperOrderType.MARKET:
            broker.submissions.append(request)
            if partial:
                observed.append(
                    replace(_submitted(request), status="canceled", filled_quantity=Decimal(1))
                )
            raise AlpacaPaperError("explicit rejection")
        result = submit(request)
        observed.append(result)
        return result

    broker.submit_order = actual_submit
    refresh = refresher.refresh_action_facts

    def actual_refresh(**kwargs):
        snapshot, quote = refresh(**kwargs)
        stops = tuple(o for o in observed if o.order_type == "stop")
        filled = sum(int(o.filled_quantity) for o in observed if o.order_type == "market")
        if broker.cancel_calls:
            total = sum(int(o.quantity) for o in stops)
            snapshot = replace(
                snapshot,
                protective_orders=stops,
                recent_orders=(*snapshot.recent_orders, *observed),
                position_quantity=5 - filled,
                aggregate_open_sell_quantity=total,
                available_long_quantity=5 - filled - total,
            )
        quote = replace(quote, last_trade=Decimal("110"), trade_at=NOW)
        return snapshot, quote

    refresher.refresh_action_facts = actual_refresh
    result = apply(plan, transition, workflow)
    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    assert [r.quantity for r in broker.submissions] == [3, 2, 1 if partial else 2]
    assert result.exit.first_reduction_filled_quantity == (1 if partial else 0)
    assert len(broker.cancel_calls) == 1


def _flaky_after_cancel(refresher, broker, failures):
    """The first `failures` refreshes after the confirmed cancel are unusable."""
    refresh = refresher.refresh_action_facts
    state = {"left": failures}

    def flaky(**kwargs):
        if broker.cancel_calls and state["left"]:
            state["left"] -= 1
            return None
        return refresh(**kwargs)

    refresher.refresh_action_facts = flaky


@pytest.mark.parametrize("failures", [1, 3])
def test_ps_082_runner_stop_replacement_rereads_in_the_same_cycle_after_cancel(failures):
    """2026-10-02 13:33:28Z: the read after the NVDA stop cancel failed and the
    new runner stop went in one cycle (41 s) later, leaving 15 shares without a
    broker stop. Re-reads are read-only and happen in the same cycle."""
    plan, transition, journal, broker, refresher, workflow = setup()
    sleeps = []
    workflow._sleep = sleeps.append
    _flaky_after_cancel(refresher, broker, failures)

    result = apply(plan, transition, workflow)

    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    assert len(broker.cancel_calls) == 1  # The cancel is never repeated.
    assert [(r.order_type, r.stop_price) for r in broker.submissions] == [
        (PaperOrderType.STOP, Decimal("100"))
    ]
    assert len(sleeps) == failures


def test_ps_082_replacement_reread_is_bounded_and_fails_closed():
    plan, transition, journal, broker, refresher, workflow = setup()
    sleeps = []
    workflow._sleep = sleeps.append
    _flaky_after_cancel(refresher, broker, 99)

    result = apply(plan, transition, workflow)

    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == ("EXIT_PROTECTION_RECOVERY_CRITICAL",)
    assert len(broker.cancel_calls) == 1
    assert broker.submissions == []  # Nothing is sent on an unverified view.
    assert len(sleeps) == 3


def test_ps_082_no_reread_before_any_protective_cancel():
    plan, transition, journal, broker, refresher, workflow = setup()
    sleeps = []
    workflow._sleep = sleeps.append
    refresher.refresh_action_facts = lambda **kwargs: None

    result = apply(plan, transition, workflow)

    assert result.status is ExitApplicationStatus.BLOCKED
    assert broker.cancel_calls == [] and broker.submissions == []
    assert sleeps == []
