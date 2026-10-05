"""W-04 PS-091..PS-093: a v2 chandelier raise is only ever the atomic broker replace.

The raise reuses RAISE_RUNNER_STOP and the PS-087/PS-088 replace path. Unlike
the legacy runner raise it never falls back to cancel-then-submit: where the
replace is unavailable nothing is journaled or sent and the prior stop stays.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest
from test_exit_replace_retry import _retry_transition
from test_exit_replace_retry import _workflow as _retry_workflow
from test_exit_stop_replace import _replace_workflow, _runner_transition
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
)

from swing_trading_assistant.execution import PaperExitPhase
from swing_trading_assistant.execution.paper_exit import MAX_REFUSED_STOP_REPLACES
from swing_trading_assistant.planning.champion import exit_lifecycle_for
from swing_trading_assistant.strategy.exit_policy import TRAILING_V2_POLICY
from swing_trading_assistant.workflows.paper_exit_application import (
    ExitApplicationStatus,
    ExitBrokerActionKind,
    ExitDispatchOutcome,
    PaperExitApplicationWorkflow,
)

UNAVAILABLE = "EXIT_V2_RAISE_REPLACE_UNAVAILABLE_PRIOR_STOP_KEPT"
EXHAUSTED = "EXIT_V2_REPLACE_REFUSALS_EXHAUSTED_PRIOR_STOP_KEPT"


def _v2_plan():
    plan = _plan()
    lifecycle = plan.exit_lifecycle
    return replace(plan, exit_lifecycle=exit_lifecycle_for(
        TRAILING_V2_POLICY, initial_stop=plan.initial_stop,
        pullback_low=plan.pullback_low, fixed_atr14=Decimal(lifecycle.fixed_atr14),
    ))


def _apply(workflow, plan, *, protective=None, transition=None, phase=PaperExitPhase.RUNNER):
    return workflow.apply(
        plan=plan,
        previous_exit=_previous(plan, phase=phase),
        transition=transition or _runner_transition(plan),
        broker_snapshot=_snapshot(
            protective_orders=protective if protective is not None else (_protective(),)
        ),
        gates=OPEN_GATES,
        now=NOW,
    )


@pytest.mark.parametrize(
    "phase", [PaperExitPhase.INITIAL_PROTECTION, PaperExitPhase.RUNNER]
)
def test_ps_090_v2_raise_is_one_atomic_replace(phase):
    plan = _v2_plan()
    events: list[str] = []
    workflow, journal, broker = _replace_workflow(events)

    result = _apply(workflow, plan, phase=phase)

    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    (dispatch,) = journal.last_dispatches
    assert dispatch.action.kind is ExitBrokerActionKind.REPLACE_STOP_SELL
    assert broker.cancel_calls == [] and broker.submissions == []
    assert len(broker.replace_calls) == 1


def test_ps_091_v2_ambiguous_acknowledgement_resolves_by_lookup_never_resent():
    plan = _v2_plan()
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
    assert broker.cancel_calls == [] and broker.submissions == []


def test_ps_093_v2_refused_replace_keeps_the_prior_stop():
    plan = _v2_plan()
    events: list[str] = []
    workflow, journal, broker = _replace_workflow(events)
    broker.mode = "reject"

    result = _apply(workflow, plan)

    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == ("EXIT_REPLACE_NOT_APPLIED_PRIOR_STOP_KEPT",)
    assert broker.cancel_calls == [] and broker.submissions == []


@pytest.mark.parametrize(
    "protective",
    [
        # PS-092: a partial entry fill left two stop legs; one replace cannot merge them.
        (
            _protective(quantity=3),
            _protective(broker_id=STOP_TWO_ID, client_id="sta-v1-old-stop-two", quantity=2),
        ),
        # Alpaca does not replace an `accepted` (pending) order.
        (_protective(status="accepted"),),
    ],
)
def test_ps_092_v2_never_cancels_then_submits_where_replace_does_not_apply(protective):
    plan = _v2_plan()
    events: list[str] = []
    workflow, journal, broker = _replace_workflow(events)
    for order in protective:
        broker.canceled_orders[order.broker_order_id] = order

    result = _apply(workflow, plan, protective=protective)

    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == (UNAVAILABLE,)
    assert result.exit == _previous(plan, phase=PaperExitPhase.RUNNER)
    assert events == []  # Nothing journaled, nothing sent; the prior stops protect.
    assert broker.replace_calls == [] and broker.cancel_calls == []


def test_ps_092_legacy_raise_still_uses_its_documented_fallback():
    """Unchanged PS-087 behaviour for conditional-hold / fixed plans."""
    plan = _plan()
    events: list[str] = []
    workflow, journal, broker = _replace_workflow(events)
    protective = (_protective(status="accepted"),)
    broker.canceled_orders[STOP_ONE_ID] = protective[0]

    result = _apply(workflow, plan, protective=protective)

    assert result.status is ExitApplicationStatus.APPLIED
    assert {d.action.kind for d in journal.last_dispatches} == {
        ExitBrokerActionKind.CANCEL_ORDER,
        ExitBrokerActionKind.SUBMIT_STOP_SELL,
    }


def test_ps_093_v2_after_the_refusal_bound_escalates_instead_of_cancelling():
    plan = _v2_plan()
    events: list[str] = []
    workflow, journal, broker = _retry_workflow(events)
    refused = tuple(f"sta-v1-refused-{n}" for n in range(MAX_REFUSED_STOP_REPLACES))
    transition = _retry_transition(plan, refused)

    result = workflow.apply(
        plan=plan,
        previous_exit=replace(
            _previous(plan, phase=PaperExitPhase.RUNNER), refused_stop_replaces=refused
        ),
        transition=transition,
        broker_snapshot=_snapshot(protective_orders=(_protective(),)),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == (EXHAUSTED,)
    assert events == []
    assert broker.replace_calls == [] and broker.cancel_calls == []
    assert broker.submissions == []


def test_ps_093_v2_without_replace_capability_never_cancels():
    plan = _v2_plan()
    events: list[str] = []
    journal, broker = FakeJournal(events), FakeBroker(events)
    broker.canceled_orders[STOP_ONE_ID] = _protective(quantity=5)
    workflow = PaperExitApplicationWorkflow(journal=journal, broker=broker)

    result = _apply(workflow, plan)

    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == (UNAVAILABLE,)
    assert events == [] and broker.cancel_calls == [] and broker.submissions == []


def test_ps_093_v2_codes_are_known_health_vocabulary():
    from scripts.cloud_healthcheck import FAILURE_SUMMARY_REASONS

    assert {UNAVAILABLE, EXHAUSTED} <= FAILURE_SUMMARY_REASONS
