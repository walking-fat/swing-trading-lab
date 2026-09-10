"""First-fill ownership and narrowly audited recovery of the old handoff race."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from test_paper_exit import NOW, _observation, _plan
from test_paper_exit_application_workflow import (
    FakeBroker,
    FakeJournal,
    _entry,
    _fill,
    _protective,
    _snapshot,
)

from swing_trading_assistant.brokers import client_order_id_for
from swing_trading_assistant.execution import (
    EntryFillFact,
    EntryIntentStatus,
    PaperExitPhase,
    PaperExitTransition,
    apply_exit_observation,
    new_paper_exit,
)
from swing_trading_assistant.execution.paper_exit import (
    initial_protection_pending,
    initial_protection_quarantine,
    initial_protection_recovery_transition,
)
from swing_trading_assistant.persistence.paper_execution import PersistenceConflict
from swing_trading_assistant.persistence.paper_exit import _validate_exit_transition
from swing_trading_assistant.workflows.paper_exit_application import (
    ExitApplicationStatus,
    PaperExitApplicationGates,
    PaperExitApplicationWorkflow,
)


def _legacy(plan):
    return replace(
        new_paper_exit(plan),
        phase=PaperExitPhase.QUARANTINED,
        discrepancy_codes=("UNPROTECTED_POSITION", "EXIT_TRANSITION_NOT_ACTIONABLE"),
    )


def test_only_initial_protection_owner_can_defer_unprotected_observation():
    plan = _plan()
    initial = new_paper_exit(plan)
    unprotected = _observation(plan=plan, protected=0, open_sells=0, available=5, stop=None)
    assert initial_protection_pending(initial, plan, unprotected)
    assert not initial_protection_pending(
        initial, plan, replace(unprotected, entry_client_order_id="wrong")
    )
    protected = apply_exit_observation(initial, plan, _observation(plan=plan)).exit
    assert not initial_protection_pending(
        protected, plan, replace(unprotected, observed_at=NOW + timedelta(seconds=1))
    )
    # Pure exit policy still treats missing established protection as unsafe.
    assert (
        apply_exit_observation(protected, plan, unprotected).exit.phase
        is PaperExitPhase.QUARANTINED
    )


def test_legacy_recovery_is_command_free_and_durably_validated():
    plan = _plan()
    legacy = _legacy(plan)
    transition = apply_exit_observation(legacy, plan, _observation(plan=plan))
    assert transition.exit.phase is PaperExitPhase.INITIAL_PROTECTION
    assert not transition.commands
    assert initial_protection_recovery_transition(legacy, plan, transition)
    _validate_exit_transition(plan, legacy, transition)
    assert legacy.discrepancy_codes == ("UNPROTECTED_POSITION", "EXIT_TRANSITION_NOT_ACTIONABLE")
    for invalid in (
        replace(legacy, discrepancy_codes=("UNPROTECTED_POSITION",)),
        replace(
            legacy, discrepancy_codes=(*legacy.discrepancy_codes, "FROZEN_ENTRY_FILLS_CHANGED")
        ),
        replace(legacy, pending_command_id="unknown"),
        replace(legacy, last_broker_position_quantity=5),
    ):
        assert not initial_protection_quarantine(invalid, plan)
        assert apply_exit_observation(invalid, plan, _observation(plan=plan)).exit == invalid
        with pytest.raises(PersistenceConflict):
            _validate_exit_transition(plan, invalid, transition)
    for invalid in (
        replace(transition.exit, previous_confirmed_stop=Decimal("89")),
        replace(transition.exit, pending_command_id="unexpected"),
        replace(transition.exit, phase=PaperExitPhase.RUNNER),
    ):
        with pytest.raises(PersistenceConflict):
            _validate_exit_transition(plan, legacy, PaperExitTransition(invalid))


@pytest.mark.parametrize("changes", [
    {"protected": 0, "open_sells": 0, "available": 5, "stop": None},
    {"protected": 4, "open_sells": 4, "available": 1},
    {"stop": Decimal("89")},
    {"entry_status": EntryIntentStatus.WORKING},
    {"market_current": False},
    {"broker_age_seconds": 6},
    {"position": 4, "protected": 4, "open_sells": 4},
    {"protective_triggered": True},
])
def test_legacy_recovery_rejects_incomplete_or_unprotected_facts(changes):
    plan = _plan()
    legacy = _legacy(plan)
    assert apply_exit_observation(legacy, plan, _observation(plan=plan, **changes)).exit == legacy


def test_application_rechecks_exact_broker_protection_and_fills_without_orders():
    plan = _plan()
    legacy = _legacy(plan)
    observation = _observation(plan=plan)
    transition = apply_exit_observation(legacy, plan, observation)
    entry = replace(_entry(plan, status="filled"), filled_quantity=Decimal(5))
    stop = replace(
        _protective(),
        client_order_id=client_order_id_for(f"protect:{entry.client_order_id}:5"),
    )
    fills = tuple(
        replace(
            _fill(entry, activity_id=fill.fill_id),
            quantity=Decimal(fill.quantity),
            price=fill.price,
            transaction_at=fill.filled_at,
        )
        for fill in observation.entry_fills
    )
    snapshot = _snapshot(entry_order=entry, protective_orders=(stop,), recent_fills=fills)
    for facts, expected in (
        (snapshot, ExitApplicationStatus.APPLIED),
        (replace(snapshot, protective_orders=()), ExitApplicationStatus.QUARANTINED),
        (replace(snapshot, recent_fills=()), ExitApplicationStatus.QUARANTINED),
        (replace(snapshot, entry_order=None), ExitApplicationStatus.QUARANTINED),
        (replace(snapshot, protective_orders=(replace(stop, client_order_id="manual-stop"),)),
         ExitApplicationStatus.QUARANTINED),
        (replace(snapshot, observed_at=NOW - timedelta(seconds=6)),
         ExitApplicationStatus.QUARANTINED),
    ):
        events = []
        workflow = PaperExitApplicationWorkflow(
            journal=FakeJournal(events), broker=FakeBroker(events)
        )
        result = workflow.apply(
            plan=plan, previous_exit=legacy, transition=transition, broker_snapshot=facts,
            gates=PaperExitApplicationGates(True, True), now=NOW,
        )
        assert result.status is expected
        assert result.broker_calls == 0
        assert events == ["journal:0"]


def assert_postgres_handoff_chain(factory, connection, plan, now):
    """Run against the planner/claim fixture's real ACTIVE immutable plan."""
    from sqlalchemy import text

    from swing_trading_assistant.persistence.paper_exit import (
        RECOVERABLE_EXITS_SQL,
        PostgresPaperExitJournal,
        _hydrate_exit,
        _hydrate_verified_plan,
        _verify_exit_event_chain,
    )

    journal = PostgresPaperExitJournal(factory)
    legacy = _legacy(plan)
    journal.initialize_exit(plan=plan, exit=new_paper_exit(plan), recorded_at=now)
    journal.journal_transition(
        plan=plan,
        transition=PaperExitTransition(
            legacy, discrepancy_codes=("EXIT_TRANSITION_NOT_ACTIONABLE",)
        ),
        actions=(), recorded_at=now + timedelta(seconds=1),
    )
    prior = connection.execute(text(
        "SELECT exit_hash,transition_hash,exit_snapshot FROM paper_exit_events "
        "WHERE plan_decision_hash=:hash AND event_version=2"
    ), {"hash": plan.decision_hash}).one()
    observation = _observation(
        plan=plan, observed_at=now + timedelta(seconds=3),
        entry_fills=(EntryFillFact("pg-fill", plan.quantity, plan.maximum_entry, now),),
        stop=plan.initial_stop,
    )
    transition = apply_exit_observation(legacy, plan, observation)
    assert transition.exit.phase is PaperExitPhase.INITIAL_PROTECTION
    for _ in range(2):
        assert journal.journal_transition(
            plan=plan, transition=transition, actions=(), recorded_at=now + timedelta(seconds=3)
        ) == ()
    rows = connection.execute(text(
        "SELECT event_version,phase FROM paper_exit_events "
        "WHERE plan_decision_hash=:hash ORDER BY event_version"
    ), {"hash": plan.decision_hash}).all()
    assert rows == [(1, "AWAITING_ENTRY_TERMINAL"), (2, "QUARANTINED"), (3, "INITIAL_PROTECTION")]
    assert prior == connection.execute(text(
        "SELECT exit_hash,transition_hash,exit_snapshot FROM paper_exit_events "
        "WHERE plan_decision_hash=:hash AND event_version=2"
    ), {"hash": plan.decision_hash}).one()
    # The fixture rolls back an outer transaction. Execute the production read
    # SQL and hydrators here without its new-transaction isolation statement.
    with factory.begin() as session:
        row = session.execute(text(RECOVERABLE_EXITS_SQL), {
            "decision_hash": plan.decision_hash, "include_terminal": False, "limit": 1,
        }).mappings().one()
        assert _hydrate_verified_plan(row) == plan
        _verify_exit_event_chain(session, row["id"], plan)
        assert _hydrate_exit(row["exit_snapshot"], row["exit_hash"], plan) == transition.exit
