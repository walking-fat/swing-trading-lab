"""W-42 / PS-108 on the real PostgreSQL exit journal.

An exit sell (TIME_EXIT or the FIRST_REDUCTION half-sell) is journaled and sent
in session; it then ends after the close with shares left. The closed restore is
journaled once, survives a crash before SENT (resumed while closed) and after
SENT (resolved by lookup), its key blocks a second restore across a restart, and
the open confirms it into protection or review. No migration, no new event kind.
"""

from __future__ import annotations

import os
from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_paper_exit_application_workflow import NOW, _protective, _snapshot
from test_ps108_closed_restore_application import (
    AFTER_CLOSE,
    GATES,
    Broker,
    Live,
    _command_transition,
    _restore_key,
)

from swing_trading_assistant.brokers import PaperOrderType, PaperTimeInForce, client_order_id_for
from swing_trading_assistant.execution import (
    PaperExitCommandKind,
    PaperExitPhase,
    PaperExitTransition,
    apply_exit_observation,
)
from swing_trading_assistant.persistence.paper_execution import PersistenceConflict
from swing_trading_assistant.workflows.paper_exit_application import (
    CLOSED_SESSION_PROTECTION_RESTORED,
    FULL_EXIT_PROTECTION_RESTORE_UNAVAILABLE,
    ExitApplicationStatus,
    PaperExitApplicationWorkflow,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL"
)


def _seeded_journal(factory, kind: PaperExitCommandKind):
    """An ACTIVE AAPL plan with its stop, then the real in-session sell chain."""
    from sqlalchemy import text
    from test_paper_exit import _frozen_exit
    from test_paper_exit_application_workflow import _plan as _app_plan
    from test_paper_research_activation import _seed_baseline, _seed_unsubmitted_plan

    from swing_trading_assistant.persistence.paper_execution import (
        PostgresPaperExecutionRepository,
        canonical_hash,
        canonical_json,
    )
    from swing_trading_assistant.persistence.paper_exit import PostgresPaperExitJournal

    PostgresPaperExecutionRepository(factory).ensure_champion_portfolio(created_at=NOW)
    plan = _app_plan()
    inputs = {k: v for k, v in asdict(plan).items() if k not in {
        "decision_hash", "state", "pullback_low", "planned_risk", "maximum_notional",
    }}
    plan = replace(plan, decision_hash=canonical_hash(inputs))
    with factory.begin() as session:
        plan_id = _seed_unsubmitted_plan(session, _seed_baseline(session))
        session.execute(text("UPDATE instruments SET symbol='AAPL' WHERE symbol='RESEARCHTEST'"))
        session.execute(
            text(
                "UPDATE trade_plans SET state='ACTIVE',"
                "decision_snapshot=CAST(:snapshot AS jsonb),"
                "decision_hash=:hash,entry_trigger=:entry,maximum_entry=:maximum,"
                "initial_stop=:stop,quantity=:quantity,valid_from=:start,"
                "expires_at=:end,published_at=:start WHERE id=:id"
            ),
            {
                "id": plan_id, "snapshot": canonical_json(asdict(plan)),
                "hash": plan.decision_hash, "entry": plan.entry_trigger,
                "maximum": plan.maximum_entry, "stop": plan.initial_stop,
                "quantity": plan.quantity, "start": plan.valid_from, "end": plan.expires_at,
            },
        )
        owner = uuid4()
        session.execute(
            text(
                "INSERT INTO order_intents (id,trade_plan_id,purpose,state,"
                "idempotency_key,request_snapshot,created_at,updated_at,request_hash,"
                "client_order_id) VALUES (:id,:plan,'ENSURE_PROTECTIVE_STOP',"
                "'ACKNOWLEDGED',:key,'{}',:now,:now,:hash,:client)"
            ),
            {"id": owner, "plan": plan_id, "key": str(owner), "now": NOW,
             "hash": canonical_hash({}), "client": _protective().client_order_id},
        )
        session.execute(
            text(
                "INSERT INTO order_intent_events (id,order_intent_id,event_version,"
                "state,reason_code,event_hash,event_data,idempotency_key,occurred_at) "
                "VALUES (:id,:owner,1,'ACKNOWLEDGED','TEST',:hash,'{}',:key,:now)"
            ),
            {"id": uuid4(), "owner": owner, "key": str(owner), "now": NOW,
             "hash": canonical_hash({"intent_id": owner, "state": "ACKNOWLEDGED",
                                     "data": {}})},
        )
    journal = PostgresPaperExitJournal(factory)
    initial = replace(_frozen_exit(plan), last_observed_at=NOW - timedelta(seconds=1))
    journal.journal_transition(
        plan=plan, transition=PaperExitTransition(initial), actions=(),
        recorded_at=NOW - timedelta(seconds=1),
    )
    template = _command_transition(plan, kind)
    command = template.commands[0]
    if kind is PaperExitCommandKind.FIRST_REDUCTION:
        pending = replace(
            initial, phase=PaperExitPhase.FIRST_REDUCTION_PENDING,
            pending_command_id=command.command_id, first_reduction_quantity=2,
            first_reduction_filled_quantity=0, last_observed_at=NOW,
        )
    else:
        pending = replace(
            initial, phase=PaperExitPhase.FULL_EXIT_PENDING,
            pending_command_id=command.command_id, pending_full_exit_kind=kind,
            pending_full_exit_quantity=5, last_observed_at=NOW,
        )
    clock = [NOW]
    broker = Broker()
    live = Live(broker, clock)
    workflow = PaperExitApplicationWorkflow(
        journal=journal, broker=broker, clock=lambda: clock[0], action_refresher=live,
    )
    sold = workflow.apply(
        plan=plan, previous_exit=initial, transition=PaperExitTransition(pending, (command,)),
        broker_snapshot=_snapshot(recent_orders=(_protective(),)), gates=GATES, now=NOW,
    )
    assert sold.status is ExitApplicationStatus.APPLIED, sold.discrepancy_codes
    # A later in-session cycle journals a plain update: the latest event has no command.
    update = replace(sold.exit, last_observed_at=NOW + timedelta(seconds=40))
    journal.journal_transition(
        plan=plan, transition=PaperExitTransition(update), actions=(),
        recorded_at=NOW + timedelta(seconds=40),
    )
    return SimpleNamespace(
        plan=plan, plan_id=plan_id, journal=journal, broker=broker, live=live, clock=clock,
        workflow=workflow, command=command, update=update,
    )


def _with_database(body):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session, sessionmaker

    class RollbackSession(Session):
        """Production SQL inside the caller's rollback snapshot: nested sessions must
        not reset its isolation level (as test_ps104's PS-100 check)."""

        def execute(self, statement, *args, **kwargs):
            if str(statement).startswith("SET TRANSACTION ISOLATION LEVEL"):
                return None
            return super().execute(statement, *args, **kwargs)

    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    try:
        with engine.connect() as connection, connection.begin() as outer:
            factory = sessionmaker(
                bind=connection, class_=RollbackSession, expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            )
            body(factory)
            outer.rollback()
    finally:
        engine.dispose()


def _latest(s):
    from swing_trading_assistant.persistence.paper_exit import (
        _latest_exit_event,
        _verify_exit_event_chain,
    )

    with s.journal._factory.begin() as session:
        _verify_exit_event_chain(session, s.plan_id, s.plan)
        return _latest_exit_event(session, s.plan_id)


def _restore_chain(s):
    restore_id = client_order_id_for(_restore_key(s.plan, s.command))
    chain = s.journal.full_exit_command_chain(plan=s.plan, command_id=restore_id)
    assert chain is not None
    command, dispatches = chain
    assert command.kind is PaperExitCommandKind.RESTORE_PRIOR_PROTECTION
    return command, dispatches


def _close(s, *, status="expired", filled=0):
    s.clock[0] = AFTER_CLOSE
    s.live.closed = True
    s.live.market_status = status
    s.live.market_filled = filled


@pytest.mark.parametrize(
    "kind,filled",
    [
        (PaperExitCommandKind.TIME_EXIT, 0),
        (PaperExitCommandKind.TIME_EXIT, 2),
        (PaperExitCommandKind.FIRST_REDUCTION, 0),
        (PaperExitCommandKind.FIRST_REDUCTION, 1),
    ],
)
def test_real_journal_closed_restore_once_then_open_confirmation(kind, filled):
    def body(factory):
        s = _seeded_journal(factory, kind)
        sent = len(s.broker.submissions)
        _close(s, filled=filled)
        restored = s.workflow.restore_after_terminal_exit_sell(
            plan=s.plan, exit=s.update, gates=GATES, closed=True,
        )
        assert restored.status is ExitApplicationStatus.APPLIED, restored.discrepancy_codes
        assert restored.discrepancy_codes == (CLOSED_SESSION_PROTECTION_RESTORED,)
        uncovered = (2 if kind is PaperExitCommandKind.FIRST_REDUCTION else 5) - filled
        assert [(r.order_type, r.time_in_force, r.quantity, r.stop_price)
                for r in s.broker.submissions[sent:]] == [
            (PaperOrderType.STOP, PaperTimeInForce.GTC, uncovered, Decimal("90")),
        ]
        assert _latest(s)["phase"] == "PROTECTION_RESTORE_PENDING"
        command, dispatches = _restore_chain(s)
        assert command.idempotency_key == _restore_key(s.plan, s.command)
        assert all(not d.should_dispatch and not d.requires_lookup for d in dispatches)

        # Restart: the latest journaled exit is the restore; it never restores again.
        recovered = s.journal.get_exit(s.plan.decision_hash)
        assert recovered is not None
        again = s.workflow.restore_after_terminal_exit_sell(
            plan=s.plan, exit=recovered.transition.exit, gates=GATES, closed=True,
        )
        assert again.discrepancy_codes == (FULL_EXIT_PROTECTION_RESTORE_UNAVAILABLE,)
        # A stale caller replaying the pre-restore exit: the fresh broker read shows the
        # restore stop working, so nothing is journaled or sent.
        stale = s.workflow.restore_after_terminal_exit_sell(
            plan=s.plan, exit=s.update, gates=GATES, closed=True,
        )
        assert stale.status is ExitApplicationStatus.BLOCKED
        assert stale.discrepancy_codes == ("EXIT_PROTECTION_RECOVERY_CRITICAL",)
        # And the journal itself refuses a second restore under the same key.
        later = s.clock[0] + timedelta(seconds=30)
        with pytest.raises(PersistenceConflict):
            s.journal.journal_transition(
                plan=s.plan,
                transition=PaperExitTransition(
                    replace(recovered.transition.exit, last_observed_at=later), (command,),
                ),
                actions=tuple(d.action for d in dispatches),
                recorded_at=later,
            )
        assert len(s.broker.submissions) == sent + 1

        # The open: the existing confirmation, unchanged.
        from test_paper_exit import _observation

        s.clock[0] = AFTER_CLOSE + timedelta(hours=17, minutes=30)
        restored_exit = recovered.transition.exit
        position = 5 - filled
        confirmed = apply_exit_observation(
            restored_exit, s.plan,
            _observation(
                plan=s.plan, observed_at=s.clock[0], position=position,
                runner_stop_id=restored_exit.pending_command_id,
                reduction_filled=filled if kind is PaperExitCommandKind.FIRST_REDUCTION else 0,
            ),
        )
        if kind is PaperExitCommandKind.FIRST_REDUCTION:
            assert confirmed.discrepancy_codes == ()
            assert confirmed.exit.phase is PaperExitPhase.INITIAL_PROTECTION
            assert confirmed.exit.first_reduction_filled_quantity == filled
            assert confirmed.exit.first_reduction_quantity == (2 if filled else None)
        elif filled:
            assert confirmed.discrepancy_codes == ("MANDATORY_PARTIAL_REVIEW_REQUIRED",)
        else:
            assert confirmed.discrepancy_codes == ()
            assert confirmed.exit.phase is PaperExitPhase.INITIAL_PROTECTION
            # The next TIME_EXIT is the bounded :retry1 identity.
            assert confirmed.exit.restored_actions[-1][0] == "TIME_EXIT"
        if not confirmed.discrepancy_codes:
            s.journal.journal_transition(
                plan=s.plan, transition=confirmed, actions=(), recorded_at=s.clock[0],
            )
            assert _latest(s)["phase"] == "INITIAL_PROTECTION"

    _with_database(body)


@pytest.mark.parametrize("kind", [PaperExitCommandKind.TIME_EXIT,
                                  PaperExitCommandKind.FIRST_REDUCTION])
def test_real_journal_crash_before_sent_resumes_while_closed(kind):
    def body(factory):
        s = _seeded_journal(factory, kind)
        sent = len(s.broker.submissions)
        _close(s)
        real_mark = s.journal.mark_dispatch_sent

        def crash(**kwargs):
            raise RuntimeError("worker crashed before the SENT boundary")

        s.journal.mark_dispatch_sent = crash
        with pytest.raises(RuntimeError, match="before the SENT"):
            s.workflow.restore_after_terminal_exit_sell(
                plan=s.plan, exit=s.update, gates=GATES, closed=True,
            )
        s.journal.mark_dispatch_sent = real_mark
        assert len(s.broker.submissions) == sent
        # The restarted worker hydrates the journaled, unsent restore.
        recovered = s.journal.list_recoverable_exits()
        work = [item for item in recovered if item.plan.decision_hash == s.plan.decision_hash]
        assert len(work) == 1
        transition, dispatches = work[0].transition, work[0].dispatches
        assert transition.exit.phase is PaperExitPhase.PROTECTION_RESTORE_PENDING
        assert [d.should_dispatch for d in dispatches] == [True]
        s.clock[0] = AFTER_CLOSE + timedelta(minutes=1)
        resumed = s.workflow.recover_action_evidence(
            plan=s.plan, transition=transition, dispatches=dispatches, gates=GATES,
        )
        assert resumed.status is ExitApplicationStatus.APPLIED, resumed.discrepancy_codes
        uncovered = 2 if kind is PaperExitCommandKind.FIRST_REDUCTION else 5
        assert [(r.order_type, r.quantity) for r in s.broker.submissions[sent:]] == [
            (PaperOrderType.STOP, uncovered),
        ]
        _, settled = _restore_chain(s)
        assert all(not d.should_dispatch and not d.requires_lookup for d in settled)

    _with_database(body)


def test_real_journal_crash_after_sent_is_resolved_by_lookup_while_closed():
    def body(factory):
        s = _seeded_journal(factory, PaperExitCommandKind.TIME_EXIT)
        sent = len(s.broker.submissions)
        _close(s)
        s.broker.crash_after_accept = True
        with pytest.raises(RuntimeError, match="after the broker accepted"):
            s.workflow.restore_after_terminal_exit_sell(
                plan=s.plan, exit=s.update, gates=GATES, closed=True,
            )
        command, dispatches = _restore_chain(s)
        assert [d.requires_lookup for d in dispatches] == [True]
        recovered = s.journal.get_exit(s.plan.decision_hash)
        s.clock[0] = AFTER_CLOSE + timedelta(minutes=1)
        resolved = s.workflow.recover_action_evidence(
            plan=s.plan, transition=PaperExitTransition(recovered.transition.exit, (command,)),
            dispatches=dispatches, gates=GATES,
        )
        assert resolved.status is ExitApplicationStatus.APPLIED, resolved.discrepancy_codes
        assert len(s.broker.submissions) == sent + 1  # Looked up, never sent twice.
        _, settled = _restore_chain(s)
        assert all(not d.should_dispatch and not d.requires_lookup for d in settled)

    _with_database(body)


def test_real_journal_closed_restore_keeps_the_open_order_journal_known():
    """PS-079/PS-100: the restore stop is journal-known before it is sent, so the next
    pre-entry checkpoint sees no unknown open order (CLEAR), or the cycle that sent it
    defers its entry preflight (ENTRY_PREFLIGHT_DEFERRED_EXIT_ACTIONS)."""
    from swing_trading_assistant.persistence.paper_execution import (
        PostgresPaperExecutionRepository,
    )

    def body(factory):
        s = _seeded_journal(factory, PaperExitCommandKind.TIME_EXIT)
        _close(s)
        restored = s.workflow.restore_after_terminal_exit_sell(
            plan=s.plan, exit=s.update, gates=GATES, closed=True,
        )
        assert restored.status is ExitApplicationStatus.APPLIED
        restore_request = s.broker.submissions[-1]
        repository = PostgresPaperExecutionRepository(factory)
        portfolio_id = repository.ensure_champion_portfolio(created_at=NOW)
        known_open = repository.list_known_open_orders(
            portfolio_id=portfolio_id, observed_through=s.clock[0] + timedelta(seconds=1),
        )
        assert known_open.complete, known_open.discrepancy_codes
        assert client_order_id_for(restore_request.idempotency_key) in known_open.client_order_ids
        assert all(
            identity.order_type != "market" for identity in known_open.identities
            if identity.client_order_id == client_order_id_for(restore_request.idempotency_key)
        )

    _with_database(body)


def test_real_journal_closed_snapshot_never_journals_a_market_sell():
    """Invariant 1 on the real journal: a closed apply of a sell command journals no
    command and no action, and nothing reaches the broker."""
    def body(factory):
        s = _seeded_journal(factory, PaperExitCommandKind.FIRST_REDUCTION)
        sold = s.journal.get_exit(s.plan.decision_hash).transition.exit
        held = replace(sold, phase=PaperExitPhase.INITIAL_PROTECTION, pending_command_id=None,
                       first_reduction_quantity=None)
        template = _command_transition(s.plan, PaperExitCommandKind.EMERGENCY_EXIT)
        command = template.commands[0]
        at = NOW + timedelta(seconds=50)
        transition = PaperExitTransition(
            replace(held, phase=PaperExitPhase.FULL_EXIT_PENDING,
                    pending_command_id=command.command_id,
                    pending_full_exit_kind=PaperExitCommandKind.EMERGENCY_EXIT,
                    pending_full_exit_quantity=5, last_observed_at=at),
            (command,),
        )
        sent = len(s.broker.submissions)
        s.clock[0] = at
        result = s.workflow.apply(
            plan=s.plan, previous_exit=sold, transition=transition,
            broker_snapshot=_snapshot(recent_orders=(_protective(),),
                                      regular_session_open=False, observed_at=at),
            gates=GATES, now=at,
        )
        assert result.status is not ExitApplicationStatus.APPLIED
        assert "EXIT_REGULAR_SESSION_CLOSED" in result.discrepancy_codes
        assert s.journal.full_exit_command_chain(plan=s.plan,
                                                 command_id=command.command_id) is None
        assert len(s.broker.submissions) == sent

    _with_database(body)
