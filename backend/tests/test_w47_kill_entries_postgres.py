"""W-47 Part A, Q5 fixtures on PostgreSQL: no entry crosses SENT under a killed authority.

k40, k41, k43, k43b and k44's fill case run inside the real claim harness
(``test_entry_claim_postgres.assert_real_research_plan_claim``), rolled back, through
``assert_postgres_w47_kill_entries``. k42 and k44 race or exercise the SENT boundary on
committed rows in a disposable schema. Every case asserts that nothing crosses SENT
under the killed authority. Synthetic data only.
"""

from __future__ import annotations

import os
import threading
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from test_unsent_entry_abandonment import _Broker, _NoQuotes, _RollbackSession

from swing_trading_assistant.brokers import AlpacaPaperOrder, PaperOrderSide
from swing_trading_assistant.strategy import checkpoint_kill as ck
from swing_trading_assistant.strategy import promotion

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL",
)


def _append_kill(
    session: Session, *, at: datetime, codes: tuple[str, ...] = ck.KILL_CODES,
) -> datetime:
    """A kill row on top of the harness's latest activation, as the governor writes it.

    ``codes`` is a Kill 2 (default) or Kill 3 kill row (K3-8: either is sufficient).
    """
    active = promotion._latest_activation(session)
    assert active is not None
    occurred = max(at, active["occurred_at"] + timedelta(seconds=1))
    session.execute(text(
        "SELECT pg_advisory_xact_lock(hashtextextended('portfolio-entry-claim:CHAMPION_PAPER', 0))"
    ))
    promotion._append_activation(
        session, strategy_version_id=active["strategy_version_id"],
        prior_strategy_version_id=active["prior_strategy_version_id"],
        trial_id=active["trial_id"], action="FROZEN", reason_codes=codes,
        paper_authority=False, now=occurred, identity_suffix=f"w47-test-kill:{uuid.uuid4()}",
    )
    return occurred


def assert_postgres_w47_kill_entries(factory, connection, plan, portfolio_id, now):  # type: ignore[no-untyped-def]
    from swing_trading_assistant.config import Settings
    from swing_trading_assistant.execution import (
        ApprovalStatus,
        EligibilityOutcome,
        EligibilityReview,
        ExecutionApproval,
        PaperExecutionState,
        new_paper_execution,
        request_submission,
    )
    from swing_trading_assistant.paper_worker_runtime import PostgresPaperRecoveryAdapter
    from swing_trading_assistant.persistence.paper_execution import (
        PostgresPaperExecutionRepository,
    )
    from swing_trading_assistant.persistence.paper_workflow import (
        PostgresPaperExecutionJournal,
    )
    from swing_trading_assistant.worker import PaperCyclePreflight, _execution_gates
    from swing_trading_assistant.workflows.paper_execution import (
        ENTRY_AUTHORITY_KILLED,
        EntryAuthorityKilledBeforeSent,
        PaperExecutionWorkflow,
    )

    rollback_factory = sessionmaker(
        bind=factory.kw["bind"], class_=_RollbackSession, expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    journal = PostgresPaperExecutionJournal(rollback_factory)
    repository = PostgresPaperExecutionRepository(rollback_factory)
    requested = request_submission(
        new_paper_execution(plan), plan, EligibilityReview(EligibilityOutcome.ELIGIBLE, (), ()),
    )
    execution = requested.execution
    client_id = execution.client_order_id
    dispatch = journal.prepare_entry_submission(
        plan=plan, execution=execution, command=requested.commands[0], prepared_at=now,
    )
    ids = connection.execute(text(
        "SELECT d.order_intent_id, d.attempt_id FROM paper_dispatches d WHERE d.id=:id"
    ), {"id": dispatch.dispatch_id}).mappings().one()

    def attempts() -> list[str]:
        return list(connection.execute(text(
            "SELECT event_type FROM paper_order_attempt_events WHERE attempt_id=:id "
            "ORDER BY event_sequence"), {"id": ids["attempt_id"]}).scalars())

    def report() -> dict[str, Any]:
        return ck.outstanding_entries(ck.session_runner(connection), strategy_version_id=None)

    assert attempts() == [] and not journal.entry_authority_killed()
    gates = _execution_gates(
        Settings(app_env="paper", provider_connectivity_enabled=True,
                 paper_order_submission_enabled=True),
        PaperCyclePreflight(reason_codes=("ENTRY_RECOVERY_CONTEXT_UNAVAILABLE",)),
    )

    def recover(at: datetime, broker: _Broker, dispatches: int = 1):  # type: ignore[no-untyped-def]
        batch = PostgresPaperRecoveryAdapter(repository).recoverable_work(now=at)
        work = [item for item in batch.work_items if item.plan.decision_hash == plan.decision_hash]
        assert len(work) == 1 and len(work[0].recovery_dispatches) == dispatches
        workflow = PaperExecutionWorkflow(
            journal=journal, quote_source=_NoQuotes(), broker=broker, clock=lambda: at,
        )
        return workflow, workflow.recover_entry_dispatches(
            plan=work[0].plan, execution=work[0].execution,
            dispatches=work[0].recovery_dispatches, gates=gates,
            approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), now=at,
        )

    # k40 and k41 under a Kill 2 kill row, then under a Kill 3 kill row (K3-5, K3-8:
    # the SENT refusal and the recovery abandon key on either kill code).
    for codes in (ck.KILL_CODES, ck.KILL3_CODES):
        # k40: claim committed, then the kill, then the dispatch reaches SENT.
        with connection.begin_nested() as k40:
            with rollback_factory.begin() as session:
                killed_at = _append_kill(session, at=now + timedelta(seconds=1), codes=codes)
            assert journal.entry_authority_killed()
            with pytest.raises(EntryAuthorityKilledBeforeSent):
                journal.mark_dispatch_sent(dispatch_id=dispatch.dispatch_id, sent_at=killed_at)
            assert attempts() == []  # nothing written
            assert report()["by_class"] == {"UNSENT_RESERVATION": 1}
            broker = _Broker()
            workflow = PaperExecutionWorkflow(
                journal=journal, quote_source=_NoQuotes(), broker=broker,
                clock=lambda killed_at=killed_at: killed_at,
            )
            abandoned, _calls, done = workflow._abandon_unsent_entry(
                plan, execution, dispatch, ENTRY_AUTHORITY_KILLED,
            )
            assert done and abandoned.state is PaperExecutionState.REJECTED
            assert broker.lookups == [client_id] and not broker.submissions
            assert attempts() == ["ABANDONED"]
            data = connection.execute(text(
                "SELECT event_data FROM paper_order_attempt_events WHERE attempt_id=:id"
            ), {"id": ids["attempt_id"]}).scalar_one()
            assert data["reason"] == ENTRY_AUTHORITY_KILLED
            assert data["broker_lookup"] == {"client_order_id": client_id, "result": "NOT_FOUND"}
            assert report()["count"] == 0  # a recorded terminal state
            k40.rollback()
        assert attempts() == []

        # k41: crash after PREPARED, then the kill, then a restart: recovery abandons.
        with connection.begin_nested() as k41:
            with rollback_factory.begin() as session:
                killed_at = _append_kill(session, at=now + timedelta(seconds=1), codes=codes)
            failing = _Broker()
            failing.get_order_by_client_order_id = _raise_unavailable  # type: ignore[method-assign]
            _workflow, pending = recover(killed_at + timedelta(seconds=30), failing)
            assert pending.execution.state is PaperExecutionState.SUBMISSION_PENDING
            assert attempts() == [] and not failing.submissions
            with pytest.raises(EntryAuthorityKilledBeforeSent):  # still refused next cycle
                journal.mark_dispatch_sent(dispatch_id=dispatch.dispatch_id, sent_at=killed_at)
            broker = _Broker()
            _workflow, result = recover(killed_at + timedelta(seconds=60), broker)
            assert result.execution.state is PaperExecutionState.REJECTED
            assert broker.lookups == [client_id] and not broker.submissions
            assert not result.entry_submission_attempted
            assert attempts() == ["ABANDONED"]
            assert connection.execute(text(
                "SELECT event_data->>'reason' FROM paper_order_attempt_events WHERE attempt_id=:id"
            ), {"id": ids["attempt_id"]}).scalar_one() == ENTRY_AUTHORITY_KILLED
            k41.rollback()
        assert attempts() == []

    def outstanding_kinds() -> list[str]:
        batch = PostgresPaperRecoveryAdapter(repository).recoverable_work(
            now=now + timedelta(days=1))
        return sorted(
            dispatch.command.kind.value
            for item in batch.work_items if item.plan.decision_hash == plan.decision_hash
            for dispatch in item.recovery_dispatches
        )

    def sent_entry_then_two_failed_lookups() -> datetime:
        """SENT before the kill, no ACK; the lookup fails, then its RECONCILE fails.

        The failed-lookup journal is kept (W-47 B1): both the lookup-only entry and
        its RECONCILE stay outstanding into the next recovery cycles.
        """
        assert journal.mark_dispatch_sent(dispatch_id=dispatch.dispatch_id, sent_at=now)
        with rollback_factory.begin() as session:
            killed_at = _append_kill(session, at=now + timedelta(seconds=1))
        assert not journal.mark_dispatch_sent(  # 14.1 item 2: lookup-only, no refusal
            dispatch_id=dispatch.dispatch_id, sent_at=killed_at)
        assert attempts() == ["SENT"]
        assert report()["by_class"] == {"SENT": 1}
        unavailable = _Broker()
        unavailable.get_order_by_client_order_id = (  # type: ignore[method-assign]
            _raise_unavailable)
        _workflow, unresolved = recover(killed_at + timedelta(seconds=30), unavailable)
        assert not unavailable.submissions
        assert unresolved.execution.state is PaperExecutionState.SUBMISSION_UNCERTAIN
        assert attempts() == ["SENT", "UNKNOWN"]
        assert report()["by_class"] == {"AMBIGUOUS": 1}  # listed until terminal
        assert outstanding_kinds() == ["RECONCILE", "SUBMIT_ENTRY"]
        # B1: the next cycle, broker still down, recovers the pair and does not
        # quarantine it; one lookup, no POST.
        calls: list[str] = []

        def still_unavailable(client_order_id: str) -> AlpacaPaperOrder:
            calls.append(client_order_id)
            return _raise_unavailable(client_order_id)

        unavailable.get_order_by_client_order_id = (  # type: ignore[method-assign]
            still_unavailable)
        _workflow, retried = recover(killed_at + timedelta(minutes=5), unavailable, 2)
        assert calls == [client_id] and not unavailable.submissions
        assert retried.execution.state is PaperExecutionState.SUBMISSION_UNCERTAIN
        assert "ENTRY_RECOVERY_DISPATCH_INVALID" not in retried.execution.discrepancy_codes
        assert report()["by_class"] == {"AMBIGUOUS": 1}
        assert outstanding_kinds() == ["RECONCILE", "SUBMIT_ENTRY"]
        return killed_at

    # k43: SENT before the kill, two failed lookups, then the broker reports EXPIRED.
    with connection.begin_nested() as k43:
        killed_at = sent_entry_then_two_failed_lookups()
        expired = _Broker(_order(plan, client_id, now, status="expired"))
        _workflow, terminal = recover(killed_at + timedelta(hours=8), expired, 2)
        assert expired.lookups == [client_id] and not expired.submissions
        assert terminal.broker_calls == 1
        assert terminal.execution.state is PaperExecutionState.EXPIRED
        assert not terminal.execution.discrepancy_codes
        assert report()["count"] == 0  # removed from the unresolved report
        assert outstanding_kinds() == []
        assert attempts() == ["SENT", "UNKNOWN", "LOOKUP_CONFIRMED_ORDER"]
        assert attempts().count("SENT") == 1  # the one original SENT, no second POST
        k43.rollback()
    assert attempts() == []

    # k43b: the same pair, but the broker reports a late FILL: recognised and protected.
    with connection.begin_nested() as k43b:
        killed_at = sent_entry_then_two_failed_lookups()
        filled = _FillBroker(_order(plan, client_id, now, status="filled"), plan)
        _workflow, late = recover(killed_at + timedelta(hours=1), filled, 2)
        assert filled.lookups == [client_id]
        assert [request.side for request in filled.submissions] == [PaperOrderSide.SELL]
        assert filled.submissions[0].stop_price == plan.initial_stop
        assert late.execution.filled_quantity == plan.quantity
        assert late.execution.protected_quantity == plan.quantity
        assert late.execution.discrepancy_codes == ("FILL_INCREASED_WHILE_RISK_FROZEN",)
        # No longer AMBIGUOUS; a fill seen under the risk freeze stays listed as
        # QUARANTINED (existing domain rule), now protected, for the owner.
        assert report()["by_class"] == {"QUARANTINED": 1}
        assert outstanding_kinds() == []
        assert attempts() == ["SENT", "UNKNOWN", "LOOKUP_CONFIRMED_ORDER"]
        k43b.rollback()
    assert attempts() == []

    # k44 (A7, tightened after GPT section 16): a working DAY entry fills part of its
    # quantity after the kill. The remainder is cancelled under the existing rule, the GTC
    # stop covers exactly the filled quantity, and the position's exit dispatch still
    # crosses SENT under the kill (only SUBMIT_ENTRY is refused).
    with connection.begin_nested() as k44:
        killed_at = sent_entry_then_two_failed_lookups()
        filled_quantity = max(1, min(5, int(plan.quantity) - 1))
        partial = _PartialBroker(
            _order(plan, client_id, now, status="partially_filled", filled=filled_quantity),
            plan, filled_quantity,
        )
        _workflow, partly = recover(killed_at + timedelta(hours=1), partial, 2)
        assert partial.lookups == [client_id]
        assert partly.execution.filled_quantity == filled_quantity  # 5 of 11
        assert partial.cancelled == [partial.order.broker_order_id]  # the remainder
        [stop] = partial.submissions
        assert stop.side is PaperOrderSide.SELL and stop.quantity == filled_quantity
        assert stop.stop_price == plan.initial_stop and stop.time_in_force.value == "gtc"
        assert partly.execution.protected_quantity == filled_quantity
        assert outstanding_kinds() == []
        assert attempts().count("SENT") == 1  # the entry was never re-posted
        exits = connection.execute(text("""
            SELECT d.command_kind, e.event_type FROM paper_dispatches d
            JOIN paper_order_attempt_events e ON e.attempt_id = d.attempt_id
            WHERE d.order_intent_id <> :entry AND e.event_type = 'SENT'
        """), {"entry": ids["order_intent_id"]}).mappings().all()
        assert exits and {row["event_type"] for row in exits} == {"SENT"}
        k44.rollback()
    assert attempts() == []


def _raise_unavailable(client_order_id: str) -> AlpacaPaperOrder:
    from swing_trading_assistant.brokers import AlpacaPaperError

    raise AlpacaPaperError("lookup unavailable")


def _order(plan, client_id: str, now: datetime, *, status: str,  # type: ignore[no-untyped-def]
           filled: int | None = None) -> AlpacaPaperOrder:
    return AlpacaPaperOrder(
        broker_order_id=str(uuid.uuid4()), client_order_id=client_id, symbol=plan.symbol,
        quantity=Decimal(plan.quantity),
        filled_quantity=Decimal(
            filled if filled is not None else plan.quantity if status == "filled" else 0),
        side=PaperOrderSide.BUY,
        order_type="limit", time_in_force="day", status=status,
        limit_price=plan.maximum_entry, stop_price=None,
        submitted_at=now.astimezone(UTC).isoformat(),
        filled_at=None if status != "filled" else (now + timedelta(minutes=1)).isoformat(),
        canceled_at=None if status != "expired" else (now + timedelta(hours=7)).isoformat(),
    )


class _FillBroker(_Broker):
    """B1 late fill: the entry is FILLED; positions match; a protective stop is accepted."""

    def __init__(self, order: AlpacaPaperOrder, plan) -> None:  # type: ignore[no-untyped-def]
        super().__init__(order)
        self.plan = plan

    def submit_order(self, request: Any) -> AlpacaPaperOrder:
        from swing_trading_assistant.brokers import client_order_id_for

        self.submissions.append(request)
        assert request.side is PaperOrderSide.SELL, "the entry is never re-posted"
        return AlpacaPaperOrder(
            broker_order_id=str(uuid.uuid4()),
            client_order_id=client_order_id_for(request.idempotency_key),
            symbol=request.symbol, quantity=Decimal(request.quantity),
            filled_quantity=Decimal(0), side=PaperOrderSide.SELL, order_type="stop",
            time_in_force="gtc", status="accepted", limit_price=None,
            stop_price=request.stop_price, submitted_at=datetime.now(UTC).isoformat(),
            filled_at=None, canceled_at=None,
        )

    def list_positions(self) -> tuple[Any, ...]:
        from swing_trading_assistant.brokers import AlpacaPaperPosition, AlpacaPositionSide

        quantity = Decimal(self.plan.quantity)
        return (AlpacaPaperPosition(
            asset_id=str(uuid.uuid4()), symbol=self.plan.symbol, quantity=quantity,
            available_quantity=quantity, side=AlpacaPositionSide.LONG,
            average_entry_price=self.plan.maximum_entry,
            current_price=self.plan.maximum_entry,
            market_value=self.plan.maximum_entry * quantity,
        ),)

    def list_orders(self, **values: object) -> tuple[AlpacaPaperOrder, ...]:
        return ()


class _PartialBroker(_FillBroker):
    """k44: the entry is partially filled after the kill; the remainder can be cancelled."""

    def __init__(self, order: AlpacaPaperOrder, plan, filled: int) -> None:  # type: ignore[no-untyped-def]
        super().__init__(order, plan)
        self.filled = filled
        self.cancelled: list[str] = []

    def cancel_order(self, broker_order_id: str) -> None:
        from dataclasses import replace

        self.cancelled.append(broker_order_id)
        assert self.order is not None
        self.order = replace(self.order, status="canceled",
                             canceled_at=datetime.now(UTC).isoformat())

    def list_positions(self) -> tuple[Any, ...]:
        from swing_trading_assistant.brokers import AlpacaPaperPosition, AlpacaPositionSide

        quantity = Decimal(self.filled)
        return (AlpacaPaperPosition(
            asset_id=str(uuid.uuid4()), symbol=self.plan.symbol, quantity=quantity,
            available_quantity=quantity, side=AlpacaPositionSide.LONG,
            average_entry_price=self.plan.maximum_entry,
            current_price=self.plan.maximum_entry,
            market_value=self.plan.maximum_entry * quantity,
        ),)


# --- k42, k44: the SENT boundary on committed rows, in a disposable schema ------------

_TABLES = ("paper_dispatches", "paper_order_attempt_events", "audit_events",
           "paper_strategy_activation_events")
ACTIVATED = datetime(2055, 4, 1, 14, tzinfo=UTC)


class _Schema:
    def __init__(self) -> None:
        self.name = f"w47_sent_{uuid.uuid4().hex}"
        self.admin = create_engine(os.environ["DATABASE_URL"])
        self.engine = create_engine(
            os.environ["DATABASE_URL"],
            connect_args={"options": f"-c search_path={self.name},public "
                                     "-c lock_timeout=10000ms"},
        )
        with self.admin.begin() as setup:
            setup.execute(text(f'CREATE SCHEMA "{self.name}"'))
            for table in _TABLES:
                setup.execute(text(f'CREATE TABLE "{self.name}".{table} '
                                   f"(LIKE public.{table} INCLUDING ALL)"))
        self.factory = sessionmaker(bind=self.engine)
        self._activation("EXPERIMENTAL", [promotion.OWNER_RESEARCH_REASON], True, ACTIVATED)

    def _activation(self, action: str, codes: list[str], authority: bool,
                    at: datetime, connection: Connection | None = None) -> None:
        statement = text(
            "INSERT INTO paper_strategy_activation_events (id, strategy_version_id, "
            "prior_strategy_version_id, action, reason_codes, idempotency_key, "
            "paper_authority, live_authority, occurred_at) VALUES (:id, :version, :prior, "
            ":action, CAST(:codes AS jsonb), :key, :authority, false, :at)")
        values = {"id": uuid.uuid4(), "version": uuid.UUID(int=0x47),
                  "prior": uuid.UUID(int=0x46), "action": action,
                  "codes": promotion._json(codes), "key": f"w47-{uuid.uuid4()}",
                  "authority": authority, "at": at}
        if connection is not None:
            connection.execute(statement, values)
            return
        with self.engine.begin() as own:
            own.execute(statement, values)

    def dispatch(self, kind: str = "SUBMIT_ENTRY") -> str:
        dispatch_id = uuid.uuid4()
        with self.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO paper_dispatches (id, trade_plan_id, order_intent_id, attempt_id, "
                "outbox_action_id, command_kind, idempotency_key, command_hash, "
                "command_snapshot, created_at) VALUES (:id, :plan, :intent, :attempt, "
                ":outbox, :kind, :key, :hash, '{}'::jsonb, :at)"),
                {"id": dispatch_id, "plan": uuid.uuid4(), "intent": uuid.uuid4(),
                 "attempt": uuid.uuid4(), "outbox": uuid.uuid4(), "kind": kind,
                 "key": f"w47-dispatch-{dispatch_id}", "hash": "d" * 64, "at": ACTIVATED})
        return str(dispatch_id)

    def attempts(self, dispatch_id: str) -> list[str]:
        with self.admin.connect() as check:
            return list(check.execute(text(
                f'SELECT event.event_type FROM "{self.name}".paper_order_attempt_events event '
                f'JOIN "{self.name}".paper_dispatches dispatch '
                "ON dispatch.attempt_id = event.attempt_id WHERE dispatch.id = :id "
                "ORDER BY event.event_sequence"), {"id": uuid.UUID(dispatch_id)}).scalars())

    def close(self) -> None:
        self.engine.dispose()
        with self.admin.begin() as cleanup:
            cleanup.execute(text(f'DROP SCHEMA IF EXISTS "{self.name}" CASCADE'))
        self.admin.dispose()


def test_k42_concurrent_sent_boundary_serializes_on_the_portfolio_lock() -> None:
    from swing_trading_assistant.persistence.paper_workflow import PostgresPaperExecutionJournal
    from swing_trading_assistant.workflows.paper_execution import EntryAuthorityKilledBeforeSent

    schema = _Schema()
    try:
        journal = PostgresPaperExecutionJournal(schema.factory)
        # Kill first: the governor holds the portfolio lock while it appends the kill
        # row; SENT waits on that lock, then reads the kill and is refused.
        killed_dispatch = schema.dispatch()
        locked, release = threading.Event(), threading.Event()
        outcome: dict[str, object] = {}

        def governor() -> None:
            with schema.engine.begin() as connection:
                connection.execute(text(
                    "SELECT pg_advisory_xact_lock("
                    "hashtextextended('portfolio-entry-claim:CHAMPION_PAPER', 0))"))
                schema._activation("FROZEN", list(ck.KILL_CODES), False,
                                   ACTIVATED + timedelta(hours=1), connection)
                locked.set()
                release.wait(timeout=10)

        def sender() -> None:
            locked.wait(timeout=10)
            try:
                outcome["sent"] = journal.mark_dispatch_sent(
                    dispatch_id=killed_dispatch, sent_at=ACTIVATED + timedelta(hours=1))
            except EntryAuthorityKilledBeforeSent as error:
                outcome["refused"] = error

        threads = [threading.Thread(target=governor), threading.Thread(target=sender)]
        for thread in threads:
            thread.start()
        locked.wait(timeout=10)
        threads[1].join(timeout=0.5)
        assert threads[1].is_alive()  # blocked on the portfolio lock, not reading early
        release.set()
        for thread in threads:
            thread.join(timeout=20)
        assert "refused" in outcome and "sent" not in outcome
        assert schema.attempts(killed_dispatch) == []
        # SENT first: committed before the kill, the entry is an outstanding
        # commitment; its replay after the kill stays lookup-only.
        with schema.engine.begin() as connection:
            connection.execute(text("DELETE FROM paper_strategy_activation_events "
                                    "WHERE action = 'FROZEN'"))
        sent_dispatch = schema.dispatch()
        assert journal.mark_dispatch_sent(dispatch_id=sent_dispatch,
                                          sent_at=ACTIVATED + timedelta(hours=2))
        schema._activation("FROZEN", list(ck.KILL_CODES), False, ACTIVATED + timedelta(hours=3))
        assert not journal.mark_dispatch_sent(dispatch_id=sent_dispatch,
                                              sent_at=ACTIVATED + timedelta(hours=3))
        assert schema.attempts(sent_dispatch) == ["SENT"]
        # A true race, both orders allowed, never a deadlock and never SENT after a
        # committed kill.
        with schema.engine.begin() as connection:
            connection.execute(text("DELETE FROM paper_strategy_activation_events "
                                    "WHERE action = 'FROZEN'"))
        for round_number in range(5):
            raced = schema.dispatch()
            barrier = threading.Barrier(2)
            results: dict[str, object] = {}
            at = ACTIVATED + timedelta(days=1 + round_number)

            def kill(at: datetime = at, barrier: threading.Barrier = barrier,
                     results: dict[str, object] = results) -> None:
                barrier.wait(timeout=10)
                with schema.engine.begin() as connection:
                    connection.execute(text(
                        "SELECT pg_advisory_xact_lock("
                        "hashtextextended('portfolio-entry-claim:CHAMPION_PAPER', 0))"))
                    schema._activation("FROZEN", list(ck.KILL_CODES), False, at, connection)
                    results["kill_committed"] = True

            def send(raced: str = raced, at: datetime = at,
                     barrier: threading.Barrier = barrier,
                     results: dict[str, object] = results) -> None:
                barrier.wait(timeout=10)
                try:
                    results["sent"] = journal.mark_dispatch_sent(dispatch_id=raced, sent_at=at)
                except EntryAuthorityKilledBeforeSent:
                    results["sent"] = "REFUSED"

            pair = [threading.Thread(target=kill), threading.Thread(target=send)]
            for thread in pair:
                thread.start()
            for thread in pair:
                thread.join(timeout=20)
                assert not thread.is_alive()
            assert results["kill_committed"] is True
            assert (results["sent"], schema.attempts(raced)) in (
                (True, ["SENT"]), ("REFUSED", []))
            with schema.engine.begin() as connection:
                connection.execute(text("DELETE FROM paper_strategy_activation_events "
                                        "WHERE action = 'FROZEN'"))
    finally:
        schema.close()


def test_k44_protection_and_remainder_dispatches_still_cross_sent_under_the_kill() -> None:
    """A partial fill after the kill keeps its GTC stop and remainder cancellation:
    the refusal applies to SUBMIT_ENTRY only. The actual 5 of 11 fill, the remainder
    cancellation, the GTC quantity and the exit dispatch are the k44 case inside
    ``assert_postgres_w47_kill_entries`` (the real claim harness)."""
    from swing_trading_assistant.persistence.paper_workflow import PostgresPaperExecutionJournal

    schema = _Schema()
    try:
        journal = PostgresPaperExecutionJournal(schema.factory)
        schema._activation("FROZEN", list(ck.KILL_CODES), False, ACTIVATED + timedelta(hours=1))
        assert journal.entry_authority_killed()
        for kind in ("ENSURE_PROTECTIVE_STOP", "CANCEL_ENTRY_REMAINDER"):
            dispatch = schema.dispatch(kind)
            assert journal.mark_dispatch_sent(dispatch_id=dispatch,
                                              sent_at=ACTIVATED + timedelta(hours=2))
            assert schema.attempts(dispatch) == ["SENT"]
    finally:
        schema.close()
