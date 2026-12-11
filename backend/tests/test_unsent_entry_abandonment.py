"""PS-107: a never-SENT entry reservation is abandoned on PostgreSQL, never sent late.

Replays the 2026-12-09 CTAS rows: plan ACTIVE; ENTRY intent PROPOSED,
RISK_ACCEPTED, OUTBOXED, SUBMITTING; execution PUBLISHED, SUBMISSION_PENDING;
one SUBMIT_ENTRY dispatch with no attempt event and its outbox PENDING; the exit
placeholder AWAITING_ENTRY_TERMINAL. Runs inside the real claim harness
(``test_entry_claim_postgres.assert_real_research_plan_claim``), rolled back.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.brokers import (
    AlpacaPaperOrder,
    AlpacaPaperOrderNotFound,
    PaperOrderSide,
)


class _RollbackSession(Session):
    """All production SQL runs; nested savepoints cannot reset isolation."""

    def execute(self, statement, *args, **kwargs):  # type: ignore[no-untyped-def]
        if str(statement).startswith("SET TRANSACTION ISOLATION LEVEL"):
            return None
        return super().execute(statement, *args, **kwargs)


class _Broker:
    def __init__(self, order: AlpacaPaperOrder | None = None) -> None:
        self.order = order
        self.lookups: list[str] = []
        self.submissions: list[object] = []

    def get_order_by_client_order_id(self, client_order_id: str) -> AlpacaPaperOrder:
        self.lookups.append(client_order_id)
        if self.order is None:
            raise AlpacaPaperOrderNotFound("not found")
        return self.order

    def submit_order(self, request: object) -> AlpacaPaperOrder:
        self.submissions.append(request)
        raise AssertionError("A stale never-SENT reservation must not be submitted.")

    def get_order(self, broker_order_id: str) -> AlpacaPaperOrder:
        assert self.order is not None
        return self.order


class _NoQuotes:
    def activation_snapshot(self, symbol: str):  # type: ignore[no-untyped-def]
        raise AssertionError("Abandonment never reads a quote.")


def assert_postgres_ps107_unsent_entry_abandonment(factory, connection, plan, portfolio_id, now):
    from swing_trading_assistant.config import Settings
    from swing_trading_assistant.execution import (
        ApprovalStatus,
        EligibilityOutcome,
        EligibilityReview,
        ExecutionApproval,
        PaperExecutionState,
        PaperExitTransition,
        new_paper_execution,
        new_paper_exit,
        request_submission,
    )
    from swing_trading_assistant.paper_worker_runtime import PostgresPaperRecoveryAdapter
    from swing_trading_assistant.persistence.paper_execution import (
        PostgresPaperExecutionRepository,
        _known_open_orders_from_session,
        _known_terminal_recent_orders_from_session,
        _portfolio_commitment_from_session,
    )
    from swing_trading_assistant.persistence.paper_exit import PostgresPaperExitJournal
    from swing_trading_assistant.persistence.paper_workflow import (
        PostgresPaperExecutionJournal,
        UnsentEntryDispatchAbandoned,
    )
    from swing_trading_assistant.worker import PaperCyclePreflight, _execution_gates
    from swing_trading_assistant.workflows.paper_execution import PaperExecutionWorkflow

    rollback_factory = sessionmaker(
        bind=factory.kw["bind"], class_=_RollbackSession, expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    journal = PostgresPaperExecutionJournal(rollback_factory)
    repository = PostgresPaperExecutionRepository(rollback_factory)
    exits = PostgresPaperExitJournal(rollback_factory)
    requested = request_submission(
        new_paper_execution(plan), plan, EligibilityReview(EligibilityOutcome.ELIGIBLE, (), ()),
    )
    execution = requested.execution
    client_id = execution.client_order_id
    dispatch = journal.prepare_entry_submission(
        plan=plan, execution=execution, command=requested.commands[0], prepared_at=now,
    )
    placeholder = new_paper_exit(plan)
    exits.initialize_exit(plan=plan, exit=placeholder, recorded_at=now)
    exits.journal_transition(
        plan=plan, recorded_at=now, actions=(),
        transition=PaperExitTransition(
            _observed(placeholder, now + timedelta(seconds=1)),
        ),
    )
    ids = connection.execute(text(
        "SELECT d.order_intent_id, d.attempt_id, d.outbox_action_id, d.trade_plan_id "
        "FROM paper_dispatches d WHERE d.id=:id"
    ), {"id": dispatch.dispatch_id}).mappings().one()

    def state() -> dict[str, object]:
        def column(sql: str, key: object) -> list[object]:
            return list(connection.execute(text(sql), {"id": key}).scalars().all())

        return {
            "intent": column(
                "SELECT state FROM order_intent_events WHERE order_intent_id=:id "
                "ORDER BY event_version", ids["order_intent_id"]),
            "execution": column(
                "SELECT state FROM paper_execution_events WHERE order_intent_id=:id "
                "ORDER BY event_version", ids["order_intent_id"]),
            "attempt": column(
                "SELECT event_type FROM paper_order_attempt_events WHERE attempt_id=:id "
                "ORDER BY event_sequence", ids["attempt_id"]),
            "outbox": column("SELECT state FROM outbox_actions WHERE id=:id",
                             ids["outbox_action_id"]),
            "plan": column("SELECT state FROM trade_plans WHERE id=:id", ids["trade_plan_id"]),
            "exit": column(
                "SELECT phase FROM paper_exit_events WHERE trade_plan_id=:id "
                "ORDER BY event_version DESC LIMIT 1", ids["trade_plan_id"]),
        }

    stuck = {
        "intent": ["PROPOSED", "RISK_ACCEPTED", "OUTBOXED", "SUBMITTING"],
        "execution": ["PUBLISHED", "SUBMISSION_PENDING"],
        "attempt": [], "outbox": ["PENDING"], "plan": ["ACTIVE"],
        "exit": ["AWAITING_ENTRY_TERMINAL"],
    }
    assert state() == stuck
    abandon = dict(
        plan=plan, execution=execution, dispatch_id=dispatch.dispatch_id,
        reason_code="UNSENT_RESERVATION_STALE",
    )

    # Race, SENT first: abandonment refuses under the same attempt lock.
    with connection.begin_nested() as sent_first:
        assert journal.mark_dispatch_sent(dispatch_id=dispatch.dispatch_id, sent_at=now)
        assert not journal.abandon_unsent_entry_dispatch(observed_at=now, **abandon)
        assert state() == {**stuck, "attempt": ["SENT"]}
        sent_first.rollback()

    # Race, abandonment first: SENT is refused for good; abandonment replays.
    with connection.begin_nested() as abandoned_first:
        assert journal.abandon_unsent_entry_dispatch(observed_at=now, **abandon)
        with pytest.raises(UnsentEntryDispatchAbandoned):
            journal.mark_dispatch_sent(dispatch_id=dispatch.dispatch_id, sent_at=now)
        assert journal.abandon_unsent_entry_dispatch(observed_at=now, **abandon)
        assert state()["attempt"] == ["ABANDONED"]
        abandoned_first.rollback()
    assert state() == stuck

    settings = Settings(
        app_env="paper", provider_connectivity_enabled=True,
        paper_order_submission_enabled=True,
    )
    # The live failure: the recovery context is unavailable every cycle.
    unavailable = _execution_gates(
        settings, PaperCyclePreflight(reason_codes=("ENTRY_RECOVERY_CONTEXT_UNAVAILABLE",)),
    )

    def recover(at: datetime, broker: _Broker):  # type: ignore[no-untyped-def]
        batch = PostgresPaperRecoveryAdapter(repository).recoverable_work(now=at)
        work = [item for item in batch.work_items if item.plan.decision_hash == plan.decision_hash]
        assert len(work) == 1 and len(work[0].recovery_dispatches) == 1
        recovered = work[0].recovery_dispatches[0]
        assert recovered.should_dispatch and recovered.prepared_at == now
        workflow = PaperExecutionWorkflow(
            journal=journal, quote_source=_NoQuotes(), broker=broker, clock=lambda: at,
        )
        return workflow.recover_entry_dispatches(
            plan=work[0].plan, execution=work[0].execution,
            dispatches=work[0].recovery_dispatches, gates=unavailable,
            approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=at,
        )

    # A young reservation with no recovery context is left alone (PS-067).
    young = _Broker()
    assert recover(now + timedelta(minutes=1), young).execution.state is (
        PaperExecutionState.SUBMISSION_PENDING
    )
    assert not young.lookups and not young.submissions and state() == stuck

    # Lookup finds the order: the ordinary ACK path, never abandonment.
    with connection.begin_nested() as found_rollback:
        found = _Broker(_order(plan, client_id, now))
        result = recover(now + timedelta(minutes=6), found)
        assert result.execution.state is PaperExecutionState.SUBMITTED
        assert not found.submissions
        assert state()["attempt"] == ["ACKNOWLEDGED"] and state()["plan"] == ["ACTIVE"]
        found_rollback.rollback()

    # Stale (and the lookup confirms absence): abandoned at the next cycle,
    # without the recovery context and without any submission.
    at = now + timedelta(minutes=6)
    broker = _Broker()
    result = recover(at, broker)
    assert broker.lookups == [client_id] and not broker.submissions
    assert result.execution.state is PaperExecutionState.REJECTED
    assert not result.entry_submission_attempted
    assert state() == {
        "intent": ["PROPOSED", "RISK_ACCEPTED", "OUTBOXED", "SUBMITTING", "REJECTED"],
        "execution": ["PUBLISHED", "SUBMISSION_PENDING", "REJECTED"],
        "attempt": ["ABANDONED"], "outbox": ["ABANDONED"], "plan": ["CLOSED"],
        "exit": ["CLOSED"],
    }
    data = connection.execute(text(
        "SELECT event_data FROM paper_order_attempt_events WHERE attempt_id=:id"
    ), {"id": ids["attempt_id"]}).scalar_one()
    expected_reason = "PLAN_EXPIRED" if at >= plan.expires_at else "UNSENT_RESERVATION_STALE"
    assert data == {
        "dispatch_id": dispatch.dispatch_id, "reason": expected_reason,
        "boundary": "ABANDONED_BEFORE_BROKER_HTTP",
        "broker_lookup": {"client_order_id": client_id, "result": "NOT_FOUND"},
    }
    assert connection.execute(text(
        "SELECT count(*) FROM audit_events WHERE action='PAPER_ENTRY_UNSENT_DISPATCH_ABANDONED'"
    )).scalar_one() == 1
    with pytest.raises(UnsentEntryDispatchAbandoned):
        journal.mark_dispatch_sent(dispatch_id=dispatch.dispatch_id, sent_at=at)

    # Next cycle: nothing to recover, the exit is terminal, and every journal
    # snapshot the broker checkpoint compares is complete (CLEAR-eligible).
    assert all(
        item.plan.decision_hash != plan.decision_hash
        for item in repository.list_recoverable_paper_work()
    )
    assert all(
        item.plan.decision_hash != plan.decision_hash for item in exits.list_recoverable_exits()
    )
    with rollback_factory.begin() as session:
        terminal = _known_terminal_recent_orders_from_session(
            session, portfolio_id=portfolio_id, observed_after=at - timedelta(days=7),
            observed_through=at, limit=500,
        )
        opened = _known_open_orders_from_session(
            session, portfolio_id=portfolio_id, observed_through=at, limit=500,
        )
        commitment = _portfolio_commitment_from_session(session, portfolio_id=portfolio_id)
    assert terminal.complete, terminal.discrepancy_codes
    assert opened.complete, opened.discrepancy_codes
    assert commitment.complete and plan.decision_hash not in commitment.decision_hashes
    # The absence proof is committed, but no broker identity is invented.
    assert client_id not in terminal.client_order_ids and not terminal.identities
    _assert_checkpoint_clear(rollback_factory, repository, at + timedelta(minutes=2))

    # A tampered abandonment is not a known terminal order (fail closed).
    from swing_trading_assistant.persistence.paper_execution import (
        KNOWN_TERMINAL_RECENT_ORDERS_SQL,
        _verified_entry_without_broker_order,
    )

    row = connection.execute(text(KNOWN_TERMINAL_RECENT_ORDERS_SQL), {
        "portfolio_id": portfolio_id, "observed_after": at - timedelta(days=7),
        "observed_through": at, "row_limit": 501,
    }).mappings().all()
    row = [item for item in row if item["client_order_id"] == client_id]
    assert len(row) == 1 and _verified_entry_without_broker_order(row[0])
    for changes in (
        {"latest_attempt_sequence": 2, "attempt_event_count": 2},
        {"broker_order_id": str(uuid4())},
        {"latest_intent_reason": "DOMAIN_TRANSITION_RECORDED"},
        {"latest_attempt_data": {**data, "broker_lookup": {"result": "FOUND"}}},
        {"latest_attempt_data": {**data, "boundary": "COMPENSATION_AFTER_DEFINITIVE_REJECTION"}},
        {"plan_maximum_entry": plan.maximum_entry + 1},
        {"purpose": "ENSURE_PROTECTIVE_STOP"},
    ):
        assert not _verified_entry_without_broker_order({**row[0], **changes}), changes


def _assert_checkpoint_clear(factory, repository, at: datetime) -> None:
    from test_paper_worker_runtime import FakeBootstrapBroker

    from swing_trading_assistant.paper_worker_runtime import (
        PostgresPaperPreflightAdapter,
        PostgresPaperReconciliationInputSource,
    )
    from swing_trading_assistant.workflows.paper_bootstrap import PaperBootstrapWorkflow

    preflight = PostgresPaperPreflightAdapter(
        repository=repository, bootstrap=PaperBootstrapWorkflow(FakeBootstrapBroker()),
        inputs=PostgresPaperReconciliationInputSource(factory=factory, commitments=repository),
        clock=lambda: at,
    ).run_preflight(now=at)
    assert preflight.checkpoint_id is not None, preflight.reason_codes
    assert preflight.reconciliation_complete and preflight.reconciliation_clear, (
        preflight.reason_codes
    )
    assert not {
        "KNOWN_TERMINAL_RECENT_ORDERS_INCOMPLETE", "KNOWN_OPEN_ORDERS_INCOMPLETE",
        "PORTFOLIO_COMMITMENT_INCOMPLETE",
    } & set(preflight.reason_codes)


def _observed(exit, at: datetime):  # type: ignore[no-untyped-def]
    # As live exit supervision records it (2026-12-09 CTAS rows): zero position
    # and evidence format version 1 on every observation after the first.
    from dataclasses import replace

    return replace(
        exit, last_broker_position_quantity=0, last_observed_at=at,
        observation_evidence_version=1,
    )


def test_observed_placeholder_rule_ignores_only_zero_exposure_bookkeeping() -> None:
    from dataclasses import replace

    from test_paper_exit import _plan

    from swing_trading_assistant.execution import (
        new_paper_exit,
        observed_pristine_entry_placeholder,
    )
    from swing_trading_assistant.worker import _clean_entry_placeholder

    plan = _plan()
    pristine = new_paper_exit(plan)
    at = datetime(2026, 12, 9, 16, 0, tzinfo=UTC)
    assert observed_pristine_entry_placeholder(pristine, plan)
    assert observed_pristine_entry_placeholder(_observed(pristine, at), plan)
    # W-40: the worker's recovery carve-out uses the same rule (it ignored the
    # evidence version before, so every observed placeholder looked unclean).
    assert _clean_entry_placeholder(_observed(pristine, at), plan)
    assert not _clean_entry_placeholder(
        replace(_observed(pristine, at), last_broker_position_quantity=1), plan,
    )
    assert observed_pristine_entry_placeholder(
        replace(_observed(pristine, at), last_full_trade_observed_at=at), plan,
    )
    for changes in (
        {"last_broker_position_quantity": 1},
        {"pending_command_id": "cmd"},
        {"discrepancy_codes": ("X",)},
        {"refused_stop_replaces": ("cmd",)},
    ):
        assert not observed_pristine_entry_placeholder(
            replace(_observed(pristine, at), **changes), plan,
        ), changes


def _order(plan, client_id: str, now: datetime) -> AlpacaPaperOrder:  # type: ignore[no-untyped-def]
    return AlpacaPaperOrder(
        broker_order_id=str(uuid4()), client_order_id=client_id, symbol=plan.symbol,
        quantity=Decimal(plan.quantity), filled_quantity=Decimal(0), side=PaperOrderSide.BUY,
        order_type="limit", time_in_force="day", status="new",
        limit_price=plan.maximum_entry, stop_price=None,
        submitted_at=(now + timedelta(minutes=5)).astimezone(UTC).isoformat(),
        filled_at=None, canceled_at=None,
    )
