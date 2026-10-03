"""PS-088: a refused runner-stop replace is retried later, bounded, then falls back."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from test_exit_stop_replace import ReplaceBroker, _replace_action
from test_paper_exit_application_workflow import (
    NOW,
    OPEN_GATES,
    STOP_ONE_ID,
    FakeJournal,
    _plan,
    _previous,
    _protective,
    _snapshot,
    _transition,
)

from swing_trading_assistant.brokers import client_order_id_for
from swing_trading_assistant.execution import (
    PaperExitCommandKind,
    PaperExitPhase,
    PaperExitTransition,
)
from swing_trading_assistant.execution.paper_exit import (
    MAX_REFUSED_STOP_REPLACES,
    refused_replace_key_suffix,
)
from swing_trading_assistant.persistence.paper_execution import (
    PersistenceConflict,
    canonical_hash,
)
from swing_trading_assistant.persistence.paper_exit import (
    _exit_snapshot,
    _json_safe,
    _validate_exit_command,
    refused_replace_release,
)
from swing_trading_assistant.workflows.paper_exit_application import (
    ExitApplicationStatus,
    ExitBrokerActionKind,
    JournaledExitDispatch,
    PaperExitApplicationWorkflow,
)

REFUSED_ID = "sta-v1-refused-raise-one"


def _retry_transition(plan, refused: tuple[str, ...], stop="100"):
    """A runner raise computed after ``refused`` replaces were refused."""
    base = _transition(
        plan,
        kind=PaperExitCommandKind.RAISE_RUNNER_STOP,
        quantity=5,
        release=5,
        stop_price=Decimal(stop),
    )
    command = base.commands[0]
    key = command.idempotency_key + (f":rr{len(refused)}" if refused else "")
    command = replace(command, idempotency_key=key, command_id=client_order_id_for(key))
    exit = replace(
        base.exit, pending_command_id=command.command_id, refused_stop_replaces=refused
    )
    return PaperExitTransition(exit, (command,))


def _workflow(events):
    journal, broker = FakeJournal(events), ReplaceBroker(events)
    broker.orders[STOP_ONE_ID] = _protective(quantity=5)
    broker.canceled_orders[STOP_ONE_ID] = _protective(quantity=5)
    return (
        PaperExitApplicationWorkflow(journal=journal, broker=broker, stop_replace_enabled=True),
        journal,
        broker,
    )


def _apply(workflow, plan, transition, *, stop=None):
    return workflow.apply(
        plan=plan,
        previous_exit=replace(
            _previous(plan, phase=PaperExitPhase.RUNNER),
            refused_stop_replaces=transition.exit.refused_stop_replaces,
        ),
        transition=transition,
        broker_snapshot=_snapshot(protective_orders=(stop or _protective(),)),
        gates=OPEN_GATES,
        now=NOW,
    )


def _refused_pending(plan, refused=()):
    transition = _retry_transition(plan, refused)
    exit = replace(
        transition.exit,
        previous_confirmed_stop=Decimal("90"),
        last_observed_at=NOW - timedelta(seconds=30),
    )
    command, action = _replace_action(plan)
    command = transition.commands[0]
    action = replace(
        action,
        action_id=command.command_id,
        command_id=command.command_id,
        request=replace(action.request, idempotency_key=command.idempotency_key),
    )
    dispatch = JournaledExitDispatch(
        str(uuid.uuid4()), action, False, True, True, True, replace_not_applied=True
    )
    return replace(transition, exit=exit), dispatch


def _runner_predecessor(pending):
    return replace(
        pending,
        phase=PaperExitPhase.RUNNER,
        pending_command_id=None,
        pending_runner_stop=None,
        last_observed_at=NOW - timedelta(seconds=60),
    )


def test_ps_088_refused_replace_is_released_for_a_bounded_retry():
    plan = _plan()
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    transition, dispatch = _refused_pending(plan)

    result = workflow.recover(
        plan=plan,
        previous_exit=_runner_predecessor(transition.exit),
        transition=transition,
        dispatches=(dispatch,),
        broker_snapshot=_snapshot(),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == ("EXIT_REPLACE_REFUSED_1_OF_2",)
    assert result.exit.phase is PaperExitPhase.RUNNER
    assert result.exit.pending_command_id is None
    assert result.exit.previous_confirmed_stop == Decimal("90")  # Prior stop unchanged.
    assert result.exit.refused_stop_replaces == (dispatch.action.action_id,)
    assert journal.latest == result.exit
    assert broker.replace_calls == [] and broker.cancel_calls == []
    assert broker.submissions == [] and result.broker_calls == 0


@pytest.mark.parametrize(
    "stop",
    [
        _protective(status="filled"),  # The stop did its job: the state machine closes.
        _protective(stop=Decimal("95")),  # Not the replaced stop any more.
    ],
)
def test_ps_088_release_only_while_the_prior_stop_is_confirmed_working(stop):
    plan = _plan()
    events: list[str] = []
    workflow, journal, _ = _workflow(events)
    transition, dispatch = _refused_pending(plan)

    result = workflow.recover(
        plan=plan,
        previous_exit=_runner_predecessor(transition.exit),
        transition=transition,
        dispatches=(dispatch,),
        broker_snapshot=_snapshot(protective_orders=(stop,)),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.APPLIED
    assert result.exit == transition.exit
    assert events == []


def test_ps_088_retry_prefers_another_replace_with_a_fresh_identity():
    plan = _plan()
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    transition = _retry_transition(plan, (REFUSED_ID,))

    result = _apply(workflow, plan, transition)

    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    (dispatch,) = journal.last_dispatches
    assert dispatch.action.kind is ExitBrokerActionKind.REPLACE_STOP_SELL
    assert dispatch.action.request.idempotency_key.endswith(":rr1")
    assert len(broker.replace_calls) == 1 and broker.cancel_calls == []


def test_ps_088_retry_waits_for_a_new_stop_instead_of_cancelling():
    plan = _plan()
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    transition = _retry_transition(plan, (REFUSED_ID,))

    result = _apply(workflow, plan, transition, stop=_protective(status="accepted"))

    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == ("EXIT_REPLACE_RETRY_WAITING_FOR_NEW_STOP",)
    assert events == []  # Nothing journaled, nothing sent; the prior stop protects.


def test_ps_088_after_the_bound_the_raise_falls_back_to_cancel_then_submit():
    plan = _plan()
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    refused = tuple(f"sta-v1-refused-{n}" for n in range(MAX_REFUSED_STOP_REPLACES))
    transition = _retry_transition(plan, refused)

    result = _apply(workflow, plan, transition)

    assert result.status is ExitApplicationStatus.APPLIED
    assert result.discrepancy_codes == ("EXIT_REPLACE_FALLBACK_CANCEL_THEN_SUBMIT",)
    assert broker.replace_calls == []
    assert [d.action.kind for d in journal.last_dispatches] == [
        ExitBrokerActionKind.CANCEL_ORDER,
        ExitBrokerActionKind.SUBMIT_STOP_SELL,
    ]
    # The confirmed cancel precedes the new stop, exactly as before PS-087.
    assert events.index(f"get:{STOP_ONE_ID}") < events.index("submit:stop:5")


def test_ps_088_state_machine_and_journal_bind_the_retry_identity():
    plan = _plan()
    base = _retry_transition(plan, ())
    retried = _retry_transition(plan, (REFUSED_ID,))
    assert refused_replace_key_suffix(retried.exit, PaperExitCommandKind.RAISE_RUNNER_STOP) == (
        ":rr1"
    )
    assert refused_replace_key_suffix(retried.exit, PaperExitCommandKind.TIME_EXIT) == ""
    assert retried.commands[0].command_id != base.commands[0].command_id
    _validate_exit_command(retried.commands[0])
    reduction = _transition(plan).commands[0]
    key = reduction.idempotency_key + ":rr1"
    with pytest.raises(PersistenceConflict):
        _validate_exit_command(
            replace(reduction, idempotency_key=key, command_id=client_order_id_for(key))
        )


def test_ps_088_journal_records_a_refusal_only_by_its_release():
    plan = _plan()
    pending = replace(
        _retry_transition(plan, ()).exit, last_observed_at=NOW, previous_confirmed_stop=Decimal(90)
    )
    released = replace(
        pending,
        phase=PaperExitPhase.RUNNER,
        pending_command_id=None,
        pending_runner_stop=None,
        refused_stop_replaces=(pending.pending_command_id,),
        last_observed_at=NOW + timedelta(seconds=1),
    )
    assert refused_replace_release(pending, PaperExitTransition(released))
    for bad in (
        replace(released, refused_stop_replaces=("other",)),
        replace(released, previous_confirmed_stop=Decimal(95)),
        replace(released, phase=PaperExitPhase.RUNNER_STOP_PENDING),
    ):
        assert not refused_replace_release(pending, PaperExitTransition(bad))
    full = replace(pending, refused_stop_replaces=("a", "b"))
    assert not refused_replace_release(
        full, PaperExitTransition(replace(released, refused_stop_replaces=("a", "b", "c")))
    )


def test_ps_088_snapshot_omits_an_empty_history_and_keeps_a_recorded_one():
    plan = _plan()
    exit = _previous(plan, phase=PaperExitPhase.RUNNER)
    assert "refused_stop_replaces" not in _exit_snapshot(exit)
    recorded = _json_safe(_exit_snapshot(replace(exit, refused_stop_replaces=(REFUSED_ID,))))
    assert recorded["refused_stop_replaces"] == (REFUSED_ID,)
    assert canonical_hash(recorded) != canonical_hash(_exit_snapshot(exit))


def test_ps_088_health_vocabulary_names_the_bound():
    from scripts.cloud_healthcheck import FAILURE_SUMMARY_REASONS

    assert {
        "EXIT_REPLACE_REFUSED_1_OF_2",
        "EXIT_REPLACE_REFUSED_2_OF_2",
        "EXIT_REPLACE_RETRY_WAITING_FOR_NEW_STOP",
        "EXIT_REPLACE_FALLBACK_CANCEL_THEN_SUBMIT",
    } <= FAILURE_SUMMARY_REASONS
    assert MAX_REFUSED_STOP_REPLACES == 2
