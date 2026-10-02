"""PS-087: gap-free runner-stop raise by one atomic broker replace (Alpaca PATCH)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from test_exit_action_workflow import Journal, Refresher
from test_exit_action_workflow import setup as versioned_setup
from test_paper_exit_application_workflow import (
    NOW,
    OPEN_GATES,
    STOP_ONE_ID,
    STOP_TWO_ID,
    FakeBroker,
    FakeJournal,
    _plan,
    _previous,
    _protective,
    _snapshot,
    _submitted,
    _transition,
)

from swing_trading_assistant.brokers import (
    AlpacaPaperAmbiguousSubmission,
    AlpacaPaperClient,
    AlpacaPaperError,
    AlpacaPaperOrder,
    AlpacaPaperOrderNotFound,
    PaperOrderRequest,
    PaperOrderSide,
    PaperOrderType,
    PaperTimeInForce,
    client_order_id_for,
)
from swing_trading_assistant.execution import PaperExitCommandKind, PaperExitPhase
from swing_trading_assistant.persistence.paper_execution import PersistenceConflict
from swing_trading_assistant.persistence.paper_exit import (
    _dispatch_value,
    _hydrate_action,
    _validate_transition_actions,
)
from swing_trading_assistant.workflows.paper_exit_application import (
    ExitApplicationStatus,
    ExitBrokerAction,
    ExitBrokerActionKind,
    ExitDispatchOutcome,
    PaperExitApplicationWorkflow,
    PaperExitReplaceBroker,
)

NEW_STOP_ID = "44444444-4444-4444-8444-444444444444"


class ReplaceBroker(FakeBroker):
    """Alpaca semantics: the old order becomes `replaced`, a new id is returned."""

    def __init__(self, events: list[str]) -> None:
        super().__init__(events)
        self.replace_calls: list[tuple[str, PaperOrderRequest]] = []
        self.mode = "ok"
        self.orders: dict[str, AlpacaPaperOrder] = {}
        self.replaced_by: dict[str, str] = {}

    def replace_order(self, broker_order_id: str, order: PaperOrderRequest) -> AlpacaPaperOrder:
        self.events.append(f"replace:{broker_order_id}:{order.stop_price}")
        self.replace_calls.append((broker_order_id, order))
        if self.mode == "reject":
            raise AlpacaPaperError("order is not replaceable")
        if self.mode == "lost":
            raise AlpacaPaperAmbiguousSubmission("no response, nothing happened")
        new = replace(_submitted(order), broker_order_id=NEW_STOP_ID, status="new")
        self.orders[broker_order_id] = replace(self.orders[broker_order_id], status="replaced")
        self.replaced_by[broker_order_id] = NEW_STOP_ID
        self.lookup_orders[new.client_order_id] = new
        if self.mode == "ambiguous":
            raise AlpacaPaperAmbiguousSubmission("response lost after the replace")
        return new

    def get_order_replaced_by(self, broker_order_id: str) -> tuple[AlpacaPaperOrder, str | None]:
        self.events.append(f"get-replaced:{broker_order_id}")
        return self.orders[broker_order_id], self.replaced_by.get(broker_order_id)

    def get_order_by_client_order_id(self, client_order_id: str) -> AlpacaPaperOrder:
        if client_order_id not in self.lookup_orders and client_order_id not in self.lookup_error:
            self.events.append(f"lookup:{client_order_id}")
            raise AlpacaPaperOrderNotFound("missing")
        return super().get_order_by_client_order_id(client_order_id)


def _runner_transition(plan, stop="100"):
    return _transition(
        plan,
        kind=PaperExitCommandKind.RAISE_RUNNER_STOP,
        quantity=5,
        release=5,
        stop_price=Decimal(stop),
    )


def _replace_workflow(events):
    journal, broker = FakeJournal(events), ReplaceBroker(events)
    broker.orders[STOP_ONE_ID] = _protective(quantity=5)
    workflow = PaperExitApplicationWorkflow(
        journal=journal, broker=broker, stop_replace_enabled=True
    )
    return workflow, journal, broker


def _apply(workflow, plan, *, protective=None, transition=None):
    return workflow.apply(
        plan=plan,
        previous_exit=_previous(plan, phase=PaperExitPhase.RUNNER),
        transition=transition or _runner_transition(plan),
        broker_snapshot=_snapshot(
            protective_orders=protective if protective is not None else (_protective(),)
        ),
        gates=OPEN_GATES,
        now=NOW,
    )


def test_ps_087_runner_raise_is_one_atomic_replace_without_cancel_or_new_order():
    plan = _plan()
    events: list[str] = []
    workflow, journal, broker = _replace_workflow(events)

    result = _apply(workflow, plan)

    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    (dispatch,) = journal.last_dispatches
    action = dispatch.action
    assert action.kind is ExitBrokerActionKind.REPLACE_STOP_SELL
    assert action.action_id == _runner_transition(plan).commands[0].command_id
    assert action.cancel_identity is not None
    assert action.cancel_identity.broker_order_id == STOP_ONE_ID
    assert action.request is not None and action.request.stop_price == Decimal("100")
    # Intent journaled, then SENT, then exactly one PATCH; no cancel, no POST.
    assert events == [
        "journal:1",
        f"sent:{dispatch.dispatch_id}",
        f"replace:{STOP_ONE_ID}:100",
        "outcome:ACKNOWLEDGED",
    ]
    assert broker.cancel_calls == [] and broker.submissions == []
    assert result.broker_calls == 1


@pytest.mark.parametrize(
    "protective",
    [
        # Two legs cannot be merged by one replace.
        (
            _protective(quantity=3),
            _protective(broker_id=STOP_TWO_ID, client_id="sta-v1-old-stop-two", quantity=2),
        ),
        # Alpaca does not replace an `accepted` (pending) order.
        (_protective(status="accepted"),),
    ],
)
def test_ps_087_cancel_then_submit_remains_where_replace_does_not_apply(protective):
    plan = _plan()
    events: list[str] = []
    workflow, journal, broker = _replace_workflow(events)
    for order in protective:
        broker.canceled_orders[order.broker_order_id] = order

    result = _apply(workflow, plan, protective=protective)

    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    assert broker.replace_calls == []
    assert {d.action.kind for d in journal.last_dispatches} == {
        ExitBrokerActionKind.CANCEL_ORDER,
        ExitBrokerActionKind.SUBMIT_STOP_SELL,
    }


def test_ps_087_other_commands_never_replace():
    plan = _plan()
    events: list[str] = []
    workflow, journal, broker = _replace_workflow(events)
    broker.canceled_orders[STOP_ONE_ID] = _protective(quantity=5)

    result = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan),
        transition=_transition(plan),  # First reduction: cancel, residual stop, market.
        broker_snapshot=_snapshot(protective_orders=(_protective(quantity=5),)),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.APPLIED
    assert broker.replace_calls == []
    assert [d.action.kind for d in journal.last_dispatches] == [
        ExitBrokerActionKind.CANCEL_ORDER,
        ExitBrokerActionKind.SUBMIT_STOP_SELL,
        ExitBrokerActionKind.SUBMIT_MARKET_SELL,
    ]


def test_ps_087_ambiguous_replace_is_resolved_by_lookup_never_resent():
    plan = _plan()
    events: list[str] = []
    workflow, journal, broker = _replace_workflow(events)
    broker.mode = "ambiguous"

    result = _apply(workflow, plan)

    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    assert len(broker.replace_calls) == 1
    assert journal.outcomes == [
        ExitDispatchOutcome.UNKNOWN,
        ExitDispatchOutcome.LOOKUP_ACKNOWLEDGED,
    ]
    assert f"get-replaced:{STOP_ONE_ID}" in events


@pytest.mark.parametrize("prior_status,filled", [("new", 0), ("filled", 5)])
def test_ps_087_rejected_replace_keeps_the_prior_stop_fail_closed(prior_status, filled):
    """E.g. the stop already filled: Alpaca refuses the PATCH; nothing else is sent."""
    plan = _plan()
    events: list[str] = []
    workflow, journal, broker = _replace_workflow(events)
    broker.mode = "reject"
    broker.orders[STOP_ONE_ID] = _protective(quantity=5, status=prior_status)
    if filled:
        broker.orders[STOP_ONE_ID] = replace(
            broker.orders[STOP_ONE_ID], filled_quantity=Decimal(filled)
        )

    result = _apply(workflow, plan)

    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == ("EXIT_REPLACE_NOT_APPLIED_PRIOR_STOP_KEPT",)
    assert journal.outcomes == [
        ExitDispatchOutcome.REJECTED,
        ExitDispatchOutcome.REPLACE_NOT_APPLIED,
    ]
    # Never a cancel, a new stop, or an emergency market exit.
    assert broker.cancel_calls == [] and broker.submissions == []
    assert len(broker.replace_calls) == 1


def test_ps_087_lost_replace_with_no_effect_is_not_applied_and_not_resent():
    plan = _plan()
    events: list[str] = []
    workflow, journal, broker = _replace_workflow(events)
    broker.mode = "lost"

    result = _apply(workflow, plan)

    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == ("EXIT_REPLACE_NOT_APPLIED_PRIOR_STOP_KEPT",)
    assert journal.outcomes[0] is ExitDispatchOutcome.UNKNOWN
    assert len(broker.replace_calls) == 1


def test_ps_087_two_working_stops_after_a_replace_are_a_mismatch_never_accepted():
    plan = _plan()
    events: list[str] = []
    workflow, journal, broker = _replace_workflow(events)
    broker.mode = "ambiguous"
    workflow_replace = broker.replace_order

    def replace_but_old_still_working(broker_order_id, order):
        try:
            return workflow_replace(broker_order_id, order)
        finally:
            broker.orders[STOP_ONE_ID] = _protective(quantity=5)
            broker.replaced_by.clear()

    broker.replace_order = replace_but_old_still_working

    result = _apply(workflow, plan)

    assert result.status is not ExitApplicationStatus.APPLIED
    assert "EXIT_SUBMISSION_LOOKUP_MISMATCH" in result.discrepancy_codes
    assert journal.outcomes[-1] is ExitDispatchOutcome.LOOKUP_UNRESOLVED
    assert broker.cancel_calls == [] and broker.submissions == []


def test_ps_087_pending_replace_stays_unresolved_for_the_next_cycle():
    plan = _plan()
    events: list[str] = []
    workflow, journal, broker = _replace_workflow(events)
    broker.mode = "lost"
    broker.orders[STOP_ONE_ID] = _protective(quantity=5, status="pending_replace")

    result = _apply(workflow, plan)

    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == ("EXIT_REPLACE_PENDING",)
    assert journal.outcomes[-1] is ExitDispatchOutcome.LOOKUP_UNRESOLVED


def test_ps_087_restart_after_sent_replace_is_lookup_only():
    plan = _plan()
    events: list[str] = []
    workflow, journal, broker = _replace_workflow(events)
    initial = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan, phase=PaperExitPhase.RUNNER),
        transition=_runner_transition(plan),
        broker_snapshot=_snapshot(),
        gates=type(OPEN_GATES)(),  # Gates closed: journaled, never sent.
        now=NOW,
    )
    assert initial.status is ExitApplicationStatus.BLOCKED
    (dispatch,) = journal.last_dispatches
    # The replace crossed SENT, then the worker crashed before the HTTP result.
    broker.replace_order(STOP_ONE_ID, dispatch.action.request)
    broker.replace_calls.clear()
    later = NOW + timedelta(seconds=1)

    result = workflow.recover(
        plan=plan,
        previous_exit=_previous(plan, phase=PaperExitPhase.RUNNER),
        transition=_runner_transition(plan),
        dispatches=(replace(dispatch, should_dispatch=False, requires_lookup=True),),
        broker_snapshot=_snapshot(observed_at=later),
        gates=OPEN_GATES,
        now=later,
    )

    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    assert broker.replace_calls == []
    assert journal.outcomes[-1] is ExitDispatchOutcome.LOOKUP_ACKNOWLEDGED


def test_ps_087_versioned_runner_raise_replaces_once_with_fresh_evidence():
    plan, transition, journal, _, _, _ = versioned_setup()
    events: list[str] = []
    journal = Journal(events)
    broker = ReplaceBroker(events)
    broker.orders[STOP_ONE_ID] = _protective()
    refresher = Refresher(broker)
    workflow = PaperExitApplicationWorkflow(
        journal=journal,
        broker=broker,
        clock=lambda: NOW,
        action_refresher=refresher,
        stop_replace_enabled=True,
    )

    result = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan),
        transition=transition,
        broker_snapshot=_snapshot(recent_orders=(_protective(),)),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    assert len(broker.replace_calls) == 1
    assert broker.cancel_calls == [] and broker.submissions == []
    assert len(journal.evidence) == 1


def test_ps_087_replace_needs_a_capable_broker_and_production_client_is_one():
    with pytest.raises(ValueError, match="replace"):
        PaperExitApplicationWorkflow(
            journal=FakeJournal([]), broker=FakeBroker([]), stop_replace_enabled=True
        )
    client = AlpacaPaperClient("unused", "unused")
    try:
        assert isinstance(client, PaperExitReplaceBroker)
    finally:
        client.close()


def _replace_action(plan, **request_changes):
    command = _runner_transition(plan).commands[0]
    request = PaperOrderRequest(
        symbol=plan.symbol,
        quantity=5,
        side=PaperOrderSide.SELL,
        order_type=PaperOrderType.STOP,
        time_in_force=PaperTimeInForce.GTC,
        idempotency_key=command.idempotency_key,
        stop_price=Decimal("100"),
    )
    request = replace(request, **request_changes)
    from swing_trading_assistant.workflows.paper_exit_application import _identity

    return command, ExitBrokerAction(
        command.command_id,
        ExitBrokerActionKind.REPLACE_STOP_SELL,
        command.command_id,
        cancel_identity=_identity(_protective(), 5, 0),
        request=request,
    )


def test_ps_087_journal_accepts_only_an_exact_runner_replace():
    plan = _plan()
    command, action = _replace_action(plan)
    _validate_transition_actions((command,), (action,))
    with pytest.raises(PersistenceConflict):
        _validate_transition_actions((command,), (replace(action, command_id="other"),))
    _, wrong_price = _replace_action(plan, stop_price=Decimal("101"))
    with pytest.raises(PersistenceConflict):
        _validate_transition_actions((command,), (wrong_price,))
    reduction = _transition(plan).commands[0]
    with pytest.raises(PersistenceConflict):
        _validate_transition_actions((reduction,), (action,))
    with pytest.raises(ValueError):
        ExitBrokerAction(action.action_id, action.kind, action.command_id, request=action.request)


def test_ps_087_replace_action_round_trips_and_not_applied_is_terminal():
    from swing_trading_assistant.persistence.paper_execution import canonical_hash, canonical_json
    from swing_trading_assistant.persistence.paper_exit import _action_snapshot

    plan = _plan()
    _, action = _replace_action(plan)
    raw = json.loads(canonical_json(_action_snapshot(action)))
    assert _hydrate_action(raw, canonical_hash(raw)) == action
    import uuid

    dispatch = _dispatch_value(
        uuid.uuid4(), action, "EXIT_REPLACE_NOT_APPLIED", "PENDING", allow_terminal=True
    )
    assert not dispatch.should_dispatch and not dispatch.requires_lookup
    assert not dispatch.compensation_required
    lookup = _dispatch_value(uuid.uuid4(), action, "SENT", "PENDING", allow_terminal=True)
    assert lookup.requires_lookup


def _client(handler):
    return AlpacaPaperClient(
        "unused", "unused", order_submission_enabled=True, transport=httpx.MockTransport(handler)
    )


def _stop_request():
    return PaperOrderRequest(
        symbol="AAPL",
        quantity=5,
        side=PaperOrderSide.SELL,
        order_type=PaperOrderType.STOP,
        time_in_force=PaperTimeInForce.GTC,
        idempotency_key="paper-exit:raise",
        stop_price=Decimal("100.5"),
    )


def _replacement_payload(**changes):
    payload = {
        "id": NEW_STOP_ID,
        "client_order_id": client_order_id_for("paper-exit:raise"),
        "symbol": "AAPL",
        "qty": "5",
        "filled_qty": "0",
        "side": "sell",
        "type": "stop",
        "time_in_force": "gtc",
        "status": "new",
        "limit_price": None,
        "stop_price": "100.5",
        "submitted_at": "2026-09-02T18:00:00Z",
        "filled_at": None,
        "canceled_at": None,
        "replaces": STOP_ONE_ID,
    }
    payload.update(changes)
    return payload


def test_ps_087_adapter_sends_one_patch_with_only_replaceable_fields():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json=_replacement_payload())

    order = _client(handler).replace_order(STOP_ONE_ID, _stop_request())
    assert order.broker_order_id == NEW_STOP_ID
    assert seen == [
        (
            "PATCH",
            f"/v2/orders/{STOP_ONE_ID}",
            {
                "qty": "5",
                "time_in_force": "gtc",
                "stop_price": "100.5",
                "client_order_id": client_order_id_for("paper-exit:raise"),
            },
        )
    ]


@pytest.mark.parametrize(
    "response,error",
    [
        (httpx.Response(422, json={"message": "order is not replaceable"}), AlpacaPaperError),
        (httpx.Response(503), AlpacaPaperAmbiguousSubmission),
        (httpx.Response(200, json=_replacement_payload(replaces=None)),
         AlpacaPaperAmbiguousSubmission),
        (httpx.Response(200, json=_replacement_payload(stop_price="99")),
         AlpacaPaperAmbiguousSubmission),
        (httpx.Response(200, json=_replacement_payload(id=STOP_ONE_ID)),
         AlpacaPaperAmbiguousSubmission),
    ],
)
def test_ps_087_adapter_never_trusts_an_unverifiable_replace(response, error):
    client = _client(lambda request: response)
    with pytest.raises(error) as raised:
        client.replace_order(STOP_ONE_ID, _stop_request())
    if error is AlpacaPaperError:
        assert not isinstance(raised.value, AlpacaPaperAmbiguousSubmission)


def test_ps_087_adapter_refuses_when_disabled_and_reads_replaced_by():
    disabled = AlpacaPaperClient("unused", "unused")
    with pytest.raises(AlpacaPaperError, match="disabled"):
        disabled.replace_order(STOP_ONE_ID, _stop_request())
    disabled.close()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_replacement_payload(
                id=STOP_ONE_ID, status="replaced", replaced_by=NEW_STOP_ID, replaces=None
            ),
        )

    order, replaced_by = _client(handler).get_order_replaced_by(STOP_ONE_ID)
    assert order.status == "replaced" and replaced_by == NEW_STOP_ID


def test_ps_087_replace_outcomes_are_known_health_vocabulary():
    from scripts.cloud_healthcheck import FAILURE_SUMMARY_REASONS

    assert {
        "EXIT_REPLACE_NOT_APPLIED_PRIOR_STOP_KEPT",
        "EXIT_REPLACE_PENDING",
        "EXIT_REPLACE_LOOKUP_UNKNOWN",
        "EXIT_REPLACE_UNSUPPORTED",
    } <= FAILURE_SUMMARY_REASONS
