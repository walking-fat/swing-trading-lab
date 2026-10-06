"""W-04 PS-093..PS-096: a v2 chandelier raise is only ever the atomic broker replace.

The raise reuses RAISE_RUNNER_STOP and the PS-087/PS-088 replace path. Unlike
the legacy runner raise it never falls back to cancel-then-submit: where the
replace is unavailable nothing is journaled or sent and the prior stop stays.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest
from test_exit_replace_retry import _refused_pending, _retry_transition, _runner_predecessor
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

from swing_trading_assistant.brokers import client_order_id_for
from swing_trading_assistant.execution import (
    PaperExitCommandKind,
    PaperExitPhase,
    PaperExitTransition,
)
from swing_trading_assistant.execution.paper_exit import (
    MAX_REFUSED_STOP_REPLACES,
    MAX_V2_REFUSED_STOP_REPLACES_TOTAL,
    refused_replaces_counted,
)
from swing_trading_assistant.persistence.paper_execution import (
    PersistenceConflict,
    canonical_hash,
)
from swing_trading_assistant.persistence.paper_exit import (
    _exit_snapshot,
    _hydrate_exit,
    _json_safe,
    _validate_exit_command,
    _validate_exit_state,
    refused_replace_release,
)
from swing_trading_assistant.planning.champion import exit_lifecycle_for
from swing_trading_assistant.strategy.exit_policy import (
    CONDITIONAL_EXIT_POLICY,
    TRAILING_V2_POLICY,
)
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
def test_ps_093_v2_raise_is_one_atomic_replace(phase):
    plan = _v2_plan()
    events: list[str] = []
    workflow, journal, broker = _replace_workflow(events)

    result = _apply(workflow, plan, phase=phase)

    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    (dispatch,) = journal.last_dispatches
    assert dispatch.action.kind is ExitBrokerActionKind.REPLACE_STOP_SELL
    assert broker.cancel_calls == [] and broker.submissions == []
    assert len(broker.replace_calls) == 1


def test_ps_094_v2_ambiguous_acknowledgement_resolves_by_lookup_never_resent():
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


def test_ps_096_v2_refused_replace_keeps_the_prior_stop():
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
        # PS-095: a partial entry fill left two stop legs; one replace cannot merge them.
        (
            _protective(quantity=3),
            _protective(broker_id=STOP_TWO_ID, client_id="sta-v1-old-stop-two", quantity=2),
        ),
        # Alpaca does not replace an `accepted` (pending) order.
        (_protective(status="accepted"),),
    ],
)
def test_ps_095_v2_never_cancels_then_submits_where_replace_does_not_apply(protective):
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


def test_ps_095_legacy_raise_still_uses_its_documented_fallback():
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


def test_ps_096_v2_after_the_refusal_bound_escalates_instead_of_cancelling():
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


def test_ps_096_v2_without_replace_capability_never_cancels():
    plan = _v2_plan()
    events: list[str] = []
    journal, broker = FakeJournal(events), FakeBroker(events)
    broker.canceled_orders[STOP_ONE_ID] = _protective(quantity=5)
    workflow = PaperExitApplicationWorkflow(journal=journal, broker=broker)

    result = _apply(workflow, plan)

    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == (UNAVAILABLE,)
    assert events == [] and broker.cancel_calls == [] and broker.submissions == []


def test_ps_096_v2_codes_are_known_health_vocabulary():
    from scripts.cloud_healthcheck import FAILURE_SUMMARY_REASONS

    assert {UNAVAILABLE, EXHAUSTED} <= FAILURE_SUMMARY_REASONS


# W-04 follow-up (PS-096): for v2 the PS-088 refusal bound applies per raise
# episode (one target level), so two refusals no longer freeze the stop forever.


def _v2_retry(plan, refused, targets, *, stop):
    transition = _retry_transition(plan, refused, stop=stop)
    return replace(transition, exit=replace(transition.exit, refused_stop_targets=targets))


def _apply_v2_retry(plan, refused, targets, *, stop):
    events: list[str] = []
    workflow, journal, broker = _retry_workflow(events)
    result = workflow.apply(
        plan=plan,
        previous_exit=replace(
            _previous(plan, phase=PaperExitPhase.RUNNER),
            refused_stop_replaces=refused,
            refused_stop_targets=targets,
        ),
        transition=_v2_retry(plan, refused, targets, stop=stop),
        broker_snapshot=_snapshot(protective_orders=(_protective(),)),
        gates=OPEN_GATES,
        now=NOW,
    )
    return result, events, journal, broker


def test_ps_096_v2_counts_only_refusals_of_this_raise_episode():
    exit = replace(
        _previous(_v2_plan(), phase=PaperExitPhase.RUNNER),
        refused_stop_replaces=("a", "b", "c"),
        refused_stop_targets=(Decimal("100"), Decimal("101"), Decimal("101")),
    )
    assert refused_replaces_counted(exit, TRAILING_V2_POLICY, Decimal("101")) == 2
    assert refused_replaces_counted(exit, TRAILING_V2_POLICY, Decimal("101.01")) == 0
    # A level at or below a refused one is not a new episode (fail closed).
    assert refused_replaces_counted(exit, TRAILING_V2_POLICY, Decimal("100")) == 3
    # Legacy policies keep the whole-exit PS-088 bound.
    assert refused_replaces_counted(exit, CONDITIONAL_EXIT_POLICY, Decimal("102")) == 3
    # Anything inconsistent counts as spent.
    capped = tuple(f"r{n}" for n in range(MAX_V2_REFUSED_STOP_REPLACES_TOTAL))
    for broken, stop in (
        (replace(exit, refused_stop_targets=()), Decimal("102")),
        (exit, None),
        (
            replace(
                exit,
                refused_stop_replaces=capped,
                refused_stop_targets=(Decimal("1"),) * len(capped),
            ),
            Decimal("102"),
        ),
    ):
        assert refused_replaces_counted(broken, TRAILING_V2_POLICY, stop) >= (
            MAX_REFUSED_STOP_REPLACES
        )


def test_ps_096_v2_new_higher_target_gets_a_fresh_bound_after_exhaustion():
    """Two refusals at 100 no longer freeze the stop: a raise to 101 is replaced."""
    plan = _v2_plan()
    refused = tuple(f"sta-v1-refused-{n}" for n in range(MAX_REFUSED_STOP_REPLACES))
    targets = (Decimal("100"),) * len(refused)

    same, events, _, broker = _apply_v2_retry(plan, refused, targets, stop="100")
    assert same.status is ExitApplicationStatus.BLOCKED
    assert same.discrepancy_codes == (EXHAUSTED,)
    assert events == [] and broker.replace_calls == [] and broker.cancel_calls == []

    higher, _, journal, broker = _apply_v2_retry(plan, refused, targets, stop="101")
    assert higher.status is ExitApplicationStatus.APPLIED, higher.discrepancy_codes
    assert "EXIT_REPLACE_FALLBACK_CANCEL_THEN_SUBMIT" not in higher.discrepancy_codes
    (dispatch,) = journal.last_dispatches
    assert dispatch.action.kind is ExitBrokerActionKind.REPLACE_STOP_SELL
    # The identity still counts the whole history: no command ID is ever reused.
    assert dispatch.action.request.idempotency_key.endswith(f":rr{len(refused)}")
    assert len(broker.replace_calls) == 1
    assert broker.cancel_calls == [] and broker.submissions == []


def test_ps_096_v2_inconsistent_refusal_history_fails_closed():
    plan = _v2_plan()
    refused = tuple(f"sta-v1-refused-{n}" for n in range(MAX_REFUSED_STOP_REPLACES))

    result, events, _, broker = _apply_v2_retry(plan, refused, (), stop="101")

    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == (EXHAUSTED,)
    assert events == [] and broker.replace_calls == [] and broker.cancel_calls == []


def _v2_refused_pending(plan, refused, targets, stop):
    """A v2 raise to ``stop`` pending after its replace was refused."""
    base, dispatch = _refused_pending(plan)
    retry = _v2_retry(plan, refused, targets, stop=stop)
    command = retry.commands[0]
    exit = replace(
        retry.exit,
        previous_confirmed_stop=base.exit.previous_confirmed_stop,
        last_observed_at=base.exit.last_observed_at,
    )
    action = replace(
        dispatch.action,
        action_id=command.command_id,
        command_id=command.command_id,
        request=replace(
            dispatch.action.request,
            idempotency_key=command.idempotency_key,
            stop_price=Decimal(stop),
        ),
    )
    return PaperExitTransition(exit, retry.commands), replace(dispatch, action=action)


@pytest.mark.parametrize(
    ("refused", "targets", "stop", "code"),
    [
        ((), (), "100", "EXIT_REPLACE_REFUSED_1_OF_2"),
        (("r0",), (Decimal("100"),), "100", "EXIT_REPLACE_REFUSED_2_OF_2"),
        # A new higher level after two refusals starts its own episode.
        (("r0", "r1"), (Decimal("100"),) * 2, "101", "EXIT_REPLACE_REFUSED_1_OF_2"),
    ],
)
def test_ps_096_v2_release_records_the_refused_level(refused, targets, stop, code):
    plan = _v2_plan()
    events: list[str] = []
    workflow, journal, broker = _retry_workflow(events)
    transition, dispatch = _v2_refused_pending(plan, refused, targets, stop)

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
    assert result.discrepancy_codes == (code,)
    assert result.exit.phase is PaperExitPhase.RUNNER
    assert result.exit.previous_confirmed_stop == Decimal("90")  # Prior stop unchanged.
    assert result.exit.refused_stop_replaces == (*refused, dispatch.action.action_id)
    assert result.exit.refused_stop_targets == (*targets, Decimal(stop))
    assert broker.replace_calls == [] and broker.cancel_calls == []
    assert broker.submissions == [] and result.broker_calls == 0
    # The durable journal accepts exactly this release.
    assert refused_replace_release(
        transition.exit, PaperExitTransition(result.exit), exit_policy=TRAILING_V2_POLICY
    )


def test_ps_096_journal_binds_the_v2_release_to_its_level():
    plan = _v2_plan()
    pending = replace(
        _retry_transition(plan, (), stop="100").exit,
        last_observed_at=NOW,
        previous_confirmed_stop=Decimal(90),
    )
    released = replace(
        pending,
        phase=PaperExitPhase.RUNNER,
        pending_command_id=None,
        pending_runner_stop=None,
        refused_stop_replaces=(pending.pending_command_id,),
        refused_stop_targets=(Decimal("100"),),
    )
    assert refused_replace_release(
        pending, PaperExitTransition(released), exit_policy=TRAILING_V2_POLICY
    )
    for bad in (
        replace(released, refused_stop_targets=()),
        replace(released, refused_stop_targets=(Decimal("99"),)),
    ):
        assert not refused_replace_release(
            pending, PaperExitTransition(bad), exit_policy=TRAILING_V2_POLICY
        )
    # Legacy policies never record a level.
    assert not refused_replace_release(pending, PaperExitTransition(released))
    # Two refusals at this level: a third release at the same level is refused...
    spent = replace(
        pending,
        refused_stop_replaces=("a", "b"),
        refused_stop_targets=(Decimal("100"),) * 2,
    )
    third = replace(
        released,
        refused_stop_replaces=("a", "b", pending.pending_command_id),
        refused_stop_targets=(Decimal("100"),) * 3,
    )
    assert not refused_replace_release(
        spent, PaperExitTransition(third), exit_policy=TRAILING_V2_POLICY
    )
    # ...but after two refusals at a lower level, this level is a new episode.
    lower = replace(spent, refused_stop_targets=(Decimal("99"),) * 2)
    assert refused_replace_release(
        lower,
        PaperExitTransition(
            replace(third, refused_stop_targets=(Decimal("99"), Decimal("99"), Decimal("100")))
        ),
        exit_policy=TRAILING_V2_POLICY,
    )


def test_ps_096_v2_refusal_history_persists_and_stays_bounded():
    plan = _v2_plan()
    exit = replace(
        _previous(plan, phase=PaperExitPhase.RUNNER),
        refused_stop_replaces=("a", "b", "c"),
        refused_stop_targets=(Decimal("100"), Decimal("100"), Decimal("101.5")),
    )
    _validate_exit_state(plan, exit)
    raw = _json_safe(_exit_snapshot(exit))
    assert _hydrate_exit(raw, canonical_hash(raw), plan) == exit
    # No refusal: both keys stay absent, so existing snapshots hash unchanged.
    snapshot = _exit_snapshot(_previous(plan))
    assert "refused_stop_targets" not in snapshot
    assert "refused_stop_replaces" not in snapshot
    over = tuple(f"r{n}" for n in range(MAX_V2_REFUSED_STOP_REPLACES_TOTAL + 1))
    for broken in (
        replace(exit, refused_stop_targets=exit.refused_stop_targets[:2]),
        replace(exit, refused_stop_targets=(Decimal("100"), Decimal("0"), Decimal("101"))),
        replace(
            exit,
            refused_stop_replaces=over,
            refused_stop_targets=(Decimal("1"),) * len(over),
        ),
    ):
        with pytest.raises(PersistenceConflict):
            _validate_exit_state(plan, broken)
    legacy = _plan()
    legacy_exit = _previous(legacy, phase=PaperExitPhase.RUNNER)
    for broken in (
        replace(legacy_exit, refused_stop_replaces=("a",), refused_stop_targets=(Decimal(1),)),
        replace(legacy_exit, refused_stop_replaces=("a", "b", "c")),
    ):
        with pytest.raises(PersistenceConflict):
            _validate_exit_state(legacy, broken)


def test_ps_096_v2_retry_identity_past_the_legacy_bound_is_well_formed():
    plan = _v2_plan()
    command = _retry_transition(plan, ("a", "b", "c"), stop="101").commands[0]
    assert command.kind is PaperExitCommandKind.RAISE_RUNNER_STOP
    assert command.idempotency_key.endswith(":rr3")
    assert command.command_id == client_order_id_for(command.idempotency_key)
    _validate_exit_command(command)
