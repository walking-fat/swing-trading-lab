"""PS-067: real claim/prepare lineage distinguishes reservations from broker orders."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.persistence.paper_execution import (
    KNOWN_OPEN_ORDERS_SQL,
    _known_open_orders_from_session,
    _portfolio_commitment_from_session,
    _unsent_entry_reservation,
    verified_unsent_entry_reservation,
)


def assert_unsent_reservation_recovery(factory, plan, portfolio_id, now):
    from swing_trading_assistant.execution import (
        EligibilityOutcome,
        EligibilityReview,
        new_paper_execution,
        request_submission,
    )
    from swing_trading_assistant.persistence.paper_workflow import PostgresPaperExecutionJournal

    requested = request_submission(
        new_paper_execution(plan), plan, EligibilityReview(EligibilityOutcome.ELIGIBLE, (), ())
    )
    journal = PostgresPaperExecutionJournal(factory)
    dispatch = journal.prepare_entry_submission(
        plan=plan, execution=requested.execution, command=requested.commands[0], prepared_at=now,
    )
    with factory.begin() as session:
        reservation = verified_unsent_entry_reservation(
            session, portfolio_id=portfolio_id, decision_hash=plan.decision_hash,
            observed_through=now,
        )
        assert reservation is not None
        row = session.execute(text(KNOWN_OPEN_ORDERS_SQL), {
            "portfolio_id": portfolio_id, "observed_after": datetime(1970, 1, 1, tzinfo=UTC),
            "observed_through": now, "row_limit": 501,
        }).mappings().one()
        for changes in (
            {"latest_attempt_event": "SENT", "attempt_event_count": 1},
            {"latest_attempt_event": "UNKNOWN", "attempt_event_count": 1},
            {"latest_attempt_event": "ERROR", "attempt_event_count": 1},
            {"attempt_request_hash": "0" * 64}, {"intent_request_hash": "0" * 64},
            {"broker_order_id": str(uuid4())}, {"attempt_number": 2},
            {"latest_intent_hash": "0" * 64}, {"plan_quantity": plan.quantity + 1},
        ):
            assert _unsent_entry_reservation(session, {**row, **changes}) is None, changes
        opened = _known_open_orders_from_session(
            session, portfolio_id=portfolio_id, observed_through=now, limit=500,
        )
        assert opened.complete, opened.discrepancy_codes
        assert not opened.identities and not opened.client_order_ids
        commitment = _portfolio_commitment_from_session(session, portfolio_id=portfolio_id)
        assert commitment.complete
        assert commitment.active_plan_count == 1
        assert commitment.decision_hashes == (plan.decision_hash,)
        assert commitment.planned_risk == plan.planned_risk
        assert commitment.maximum_notional == plan.maximum_notional
    _assert_recovery_context_and_submission(factory, plan, now, dispatch, journal)
    from swing_trading_assistant.execution import (
        PaperExitPhase,
        PaperExitTransition,
        new_paper_exit,
    )
    from swing_trading_assistant.persistence.paper_exit import PostgresPaperExitJournal

    exits = PostgresPaperExitJournal(factory)
    pristine = new_paper_exit(plan)
    exits.initialize_exit(plan=plan, exit=pristine, recorded_at=now)
    for placeholder in (pristine, replace(pristine, last_broker_position_quantity=0,
                                          last_observed_at=now)):
        exits.journal_transition(plan=plan, transition=PaperExitTransition(placeholder),
                                 actions=(), recorded_at=now)
        with factory.begin() as session:
            capacity = _portfolio_commitment_from_session(session, portfolio_id=portfolio_id)
            assert capacity.complete and capacity.active_plan_count == 1
            assert capacity.planned_risk == plan.planned_risk and not capacity.positions
    exits.journal_transition(
        plan=plan, transition=PaperExitTransition(replace(
            pristine, phase=PaperExitPhase.QUARANTINED, discrepancy_codes=("UNVERIFIED",),
        )), actions=(), recorded_at=now,
    )
    with factory.begin() as session:
        assert verified_unsent_entry_reservation(
            session, portfolio_id=portfolio_id, decision_hash=plan.decision_hash,
            observed_through=now,
        ) is None
        assert not _portfolio_commitment_from_session(session, portfolio_id=portfolio_id).complete


def _assert_recovery_context_and_submission(factory, plan, now, dispatch, journal):
    from test_paper_worker_runtime import FakeBootstrapBroker, FixedInputs

    from swing_trading_assistant.brokers import (
        AlpacaPaperOrder,
        PaperOrderSide,
        client_order_id_for,
    )
    from swing_trading_assistant.config import Settings
    from swing_trading_assistant.execution import (
        ApprovalStatus,
        EligibilityOutcome,
        EligibilityReview,
        ExecutionApproval,
        new_paper_execution,
        request_submission,
    )
    from swing_trading_assistant.execution_starvation import (
        CycleExecutionHealth,
        PlanExecutionEvidenceCollector,
    )
    from swing_trading_assistant.paper_worker_runtime import (
        PostgresCandidateDatabaseContextSource,
        PostgresPaperPreflightAdapter,
        VerifiedCandidateProviderContext,
        VerifiedPaperCandidateContextSource,
    )
    from swing_trading_assistant.persistence.paper_execution import PostgresPaperExecutionRepository
    from swing_trading_assistant.providers.alpaca_market_data import AlpacaActivationSnapshot
    from swing_trading_assistant.worker import _execution_gates
    from swing_trading_assistant.workflows.paper_bootstrap import PaperBootstrapWorkflow
    from swing_trading_assistant.workflows.paper_execution import PaperExecutionWorkflow

    at = now + timedelta(seconds=2)
    recovered_at = at + timedelta(seconds=1)
    quote_at = at + timedelta(seconds=2)

    class Provider:
        def context_for_candidate(self, *, plan, now):
            return VerifiedCandidateProviderContext(
                plan.symbol, now, True, True, True,
                market_session_open_at=now - timedelta(hours=1),
                market_session_close_at=now + timedelta(hours=1),
            )

    order = AlpacaPaperOrder(
        broker_order_id=str(uuid4()),
        client_order_id=client_order_id_for(f"paper-entry:{plan.decision_hash}"),
        symbol=plan.symbol, quantity=Decimal(plan.quantity), filled_quantity=Decimal(0),
        side=PaperOrderSide.BUY, order_type="limit", time_in_force="day", status="new",
        limit_price=plan.maximum_entry, stop_price=None, submitted_at=at.isoformat(),
        filled_at=None, canceled_at=None,
    )

    class Broker(FakeBootstrapBroker):
        def __init__(self):
            super().__init__()
            self.submissions = []
            self.unexpected = False

        def list_orders(self, **kwargs):
            return (order,) if self.unexpected else ()

        def submit_order(self, request):
            self.submissions.append(request)
            return order

        def get_order_by_client_order_id(self, client_order_id):
            assert client_order_id == order.client_order_id
            return order

    class Quotes:
        def activation_snapshot(self, symbol):
            assert symbol == plan.symbol
            return AlpacaActivationSnapshot(
                symbol, "iex", plan.entry_trigger, plan.entry_trigger + Decimal("0.01"),
                plan.entry_trigger, quote_at, quote_at, ("R",), ("@",),
            )

    class Sink:
        def append_bucket(self, bucket):
            raise AssertionError("Recovery cannot alter pending-plan coverage")

    connection = factory.kw["bind"]
    # The caller owns the rollback snapshot; all production SQL still runs,
    # while nested sessions must not reset its already active isolation level.
    class RollbackSession(Session):
        def execute(self, statement, *args, **kwargs):
            if str(statement).startswith("SET TRANSACTION ISOLATION LEVEL"):
                return None
            return super().execute(statement, *args, **kwargs)

    factory = sessionmaker(
        bind=connection, class_=RollbackSession, expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    with connection.begin_nested() as rollback:
        repository = PostgresPaperExecutionRepository(factory)
        context = VerifiedPaperCandidateContextSource(
            database=PostgresCandidateDatabaseContextSource(factory, recovering_entry=True),
            provider=Provider(), commitments=repository,
        )
        collector = PlanExecutionEvidenceCollector(Sink())
        collector.begin_cycle(started_at=now)
        collector.mark_cycle_health(CycleExecutionHealth(
            broker_healthy=True, reconciliation_healthy=False, checkpoint_hash="a" * 64,
        ))
        broker = Broker()
        preflight = PostgresPaperPreflightAdapter(
            repository=repository, bootstrap=PaperBootstrapWorkflow(broker),
            inputs=FixedInputs(None), recovery_context=context, evidence=collector,
            clock=lambda: recovered_at,
        )
        assert preflight.run_preflight(now=at).candidate_plan is None
        # A different candidate already produced a checkpoint in this worker
        # cycle. Recovery must collect at its own real time, not reuse account
        # and position observations owned by that earlier checkpoint.
        inputs = context.inputs_for_candidate(plan=plan, now=at)
        assert inputs is not None
        prior = preflight._preflight_from_inputs(
            replace(inputs, candidate_plan=replace(
                plan, decision_hash="b" * 64, maximum_notional=plan.maximum_notional + Decimal(1),
            )),
            now=at, record_cycle_evidence=False,
        )
        assert prior.checkpoint_id is not None
        for invalid_at in (at - timedelta(seconds=1), at):
            preflight._clock = lambda invalid_at=invalid_at: invalid_at
            assert preflight.run_recovery_preflight(plan=plan, now=at).reason_codes == (
                "ENTRY_RECOVERY_CLOCK_INVALID",
            )
        with connection.begin_nested() as collision_rollback:
            with pytest.raises(IntegrityError, match="account_observation_id_key"):
                preflight._preflight_from_inputs(inputs, now=at, record_cycle_evidence=False)
            collision_rollback.rollback()
        preflight._clock = lambda: recovered_at
        checked = preflight.run_recovery_preflight(plan=plan, now=at)
        assert checked.broker_observed_at == recovered_at
        assert checked.checkpoint_id != prior.checkpoint_id
        assert checked.candidate_plan == plan
        assert checked.safe_for_new_entry, checked
        assert checked.reconciliation_clear
        # Fresh unexpected broker evidence still blocks, even with a valid local reservation.
        with connection.begin_nested() as unexpected_rollback:
            broker.unexpected = True
            with pytest.raises(ValueError, match="Known open-order semantic identities"):
                preflight.run_recovery_preflight(plan=plan, now=at)
            unexpected_rollback.rollback()
        broker.unexpected = False
        settings = Settings(
            app_env="paper", provider_connectivity_enabled=True,
            paper_order_submission_enabled=True,
        )
        workflow = PaperExecutionWorkflow(
            journal=journal, quote_source=Quotes(), broker=broker, clock=lambda: quote_at,
        )
        execution = request_submission(
            new_paper_execution(plan), plan, EligibilityReview(EligibilityOutcome.ELIGIBLE, (), ())
        ).execution
        arguments = dict(
            plan=plan, execution=execution, dispatches=(dispatch,),
            gates=_execution_gates(settings, checked),
            approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=at,
            regular_session_open=checked.market_session_open,
            regular_session_close_at=checked.market_session_close_at,
            context_observed_at=checked.broker_observed_at,
        )
        result = workflow.recover_entry_dispatches(**arguments)
        assert result.entry_submission_attempted
        assert len(broker.submissions) == 1
        with factory.begin() as session:
            portfolio_id = session.execute(text(
                "SELECT id FROM portfolios WHERE portfolio_key='CHAMPION_PAPER'"
            )).scalar_one()
            assert verified_unsent_entry_reservation(
                session, portfolio_id=portfolio_id, decision_hash=plan.decision_hash,
                observed_through=at,
            ) is None
        # Even a stale prepared dispatch cannot repeat the already durable SENT call.
        workflow.recover_entry_dispatches(**arguments)
        assert len(broker.submissions) == 1
        rollback.rollback()
