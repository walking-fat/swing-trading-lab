"""PS-103: a QUARANTINED entry order with a journaled terminal broker fact is known.

ADI 2026-10-13: after PS-101 and PS-102 the entry order ``sta-v1-c6cf0a63…``
(intent 0e0213a4, QUARANTINED, PROTECTIVE_SUBMISSION_REJECTED; broker
``canceled`` with 10/28 filled) was in the broker's 7-day recent orders but not
in the journal's known-terminal set, so every checkpoint stayed ``MISMATCH``
(``UNKNOWN_RECENT_ORDERS_PRESENT`` and
``BROKER_JOURNAL_RECENT_ORDER_SEMANTIC_MISMATCH``) until 2026-10-20.

Reconciliation now knows such an order only with its exact PS-101
``BROKER_TERMINAL_OBSERVED_WHILE_QUARANTINED`` fact and a fully verified
terminal observation; the intent stays QUARANTINED. Unit tests cover the
verifier; ``assert_postgres_ps103_quarantined_entry_known_terminal`` replays
the live rows on PostgreSQL (called from ``test_entry_claim_postgres.py``).
"""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from test_paper_execution_persistence import NOW, PaperExecutionPersistenceContractTest

from swing_trading_assistant.brokers import (
    AlpacaPaperOrder,
    PaperOrderSemanticIdentity,
    PaperOrderSide,
)
from swing_trading_assistant.persistence.paper_execution import (
    KNOWN_OPEN_ORDERS_SQL,
    KNOWN_TERMINAL_RECENT_ORDERS_SQL,
    _known_terminal_recent_orders_from_rows,
    canonical_hash,
)

AFTER = NOW - timedelta(days=7)


def _quarantined_row(
    *, status: str = "canceled", filled: int = 1, fact_status: str | None = None
) -> dict[str, object]:
    """The fixture's verified entry row, reshaped to the ADI quarantine."""
    row = PaperExecutionPersistenceContractTest()._known_terminal_order_row()
    reason = "DOMAIN_TRANSITION_RECORDED"
    row.update(
        latest_intent_state="QUARANTINED",
        latest_intent_reason=reason,
        latest_intent_hash=canonical_hash(
            {"intent_id": row["order_intent_id"], "state": "QUARANTINED", "reason_code": reason}
        ),
        broker_status=status,
        cumulative_filled_quantity=Decimal(filled),
    )
    raw = dict(row["raw_snapshot"])  # type: ignore[arg-type]
    raw.update(status=status, filled_quantity=str(filled), filled_at=None)
    row["raw_snapshot"] = raw
    row["content_hash"] = canonical_hash(
        {"intent_id": row["order_intent_id"], "broker_order_id": row["broker_order_id"],
         "snapshot": raw}
    )
    target = {"canceled": "CANCELED", "expired": "EXPIRED", "rejected": "REJECTED",
              "filled": "FILLED"}.get(status, "CANCELED")
    row.update(
        quarantine_fact_count=1,
        quarantine_fact_id="11111111-1111-4111-8111-111111111111",
        quarantine_fact_key=(
            f"broker-terminal-quarantined:{row['order_intent_id']}:{target}:"
            f"{row['broker_order_id']}"
        ),
        quarantine_fact_entity_type="order_intent",
        quarantine_fact_data={
            "broker": "ALPACA_PAPER",
            "broker_order_id": row["broker_order_id"],
            "broker_status": fact_status or status,
            "intent_state": "QUARANTINED",
            "unrecorded_target_state": target,
        },
    )
    return row


def _broker_order(row: dict[str, object], **changes: object) -> AlpacaPaperOrder:
    raw = row["raw_snapshot"]
    assert isinstance(raw, dict)
    order = AlpacaPaperOrder(
        broker_order_id=str(row["broker_order_id"]), client_order_id=str(row["client_order_id"]),
        symbol="TEST", quantity=Decimal(2), filled_quantity=Decimal(raw["filled_quantity"]),
        side=PaperOrderSide.BUY, order_type="limit", time_in_force="day",
        status=str(raw["status"]), limit_price=Decimal("100"), stop_price=None,
        submitted_at=NOW.isoformat(), filled_at=None, canceled_at=NOW.isoformat(),
    )
    return replace(order, **changes)  # type: ignore[arg-type]


def _known(rows: list[dict[str, object]]):
    return _known_terminal_recent_orders_from_rows(
        portfolio_id=rows[0]["portfolio_id"],  # type: ignore[arg-type]
        observed_after=AFTER, observed_through=NOW + timedelta(minutes=1), limit=500,
        rows=rows,  # type: ignore[arg-type]
    )


def test_ps_103_sql_admits_only_quarantined_entries_with_their_terminal_fact() -> None:
    assert "intent.purpose = 'ENTRY' AND intent_event.state = 'QUARANTINED'" in (
        KNOWN_TERMINAL_RECENT_ORDERS_SQL
    )
    assert "BROKER_TERMINAL_OBSERVED_WHILE_QUARANTINED" in KNOWN_TERMINAL_RECENT_ORDERS_SQL
    assert "fact.occurred_at <= :observed_through" in KNOWN_TERMINAL_RECENT_ORDERS_SQL
    # The open-order read is unchanged: QUARANTINED is never an open order.
    assert "quarantine_fact" not in KNOWN_OPEN_ORDERS_SQL


def test_ps_103_quarantined_terminal_entry_is_known_with_broker_semantics() -> None:
    row = _quarantined_row()
    known = _known([row])
    assert known.complete and known.discrepancy_codes == ()
    assert known.client_order_ids == (row["client_order_id"],)
    # Built from the journaled observation; equal to what the broker reports.
    assert known.identities == (PaperOrderSemanticIdentity.from_order(_broker_order(row)),)
    # The intent row itself is untouched (reconciliation knowledge only).
    assert row["latest_intent_state"] == "QUARANTINED"


@pytest.mark.parametrize(
    "changes",
    [
        {"filled_quantity": Decimal(2)},
        {"status": "expired"},
        {"limit_price": Decimal("101")},
        {"quantity": Decimal(3)},
        {"time_in_force": "gtc"},
        {"side": PaperOrderSide.SELL},
        {"symbol": "OTHER"},
    ],
)
def test_ps_103_broker_semantics_differing_from_the_journal_still_mismatch(
    changes: dict[str, object],
) -> None:
    row = _quarantined_row()
    known = _known([row])
    broker = PaperOrderSemanticIdentity.from_order(_broker_order(row, **changes))
    # The checkpoint compares these tuples: any difference stays a mismatch.
    assert known.identities != (broker,)


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda row: row.update(quarantine_fact_count=0,
                                            quarantine_fact_data=None), id="no-fact"),
        pytest.param(lambda row: row.update(quarantine_fact_count=None,
                                            quarantine_fact_data=None,
                                            quarantine_fact_key=None,
                                            quarantine_fact_id=None,
                                            quarantine_fact_entity_type=None),
                     id="no-fact-join"),
        pytest.param(lambda row: row.update(quarantine_fact_count=2), id="two-facts"),
        pytest.param(lambda row: row["quarantine_fact_data"].update(broker_status="expired"),
                     id="fact-status-differs"),
        pytest.param(lambda row: row["quarantine_fact_data"].update(broker_order_id="other"),
                     id="fact-order-differs"),
        pytest.param(lambda row: row["quarantine_fact_data"].update(
            unrecorded_target_state="FILLED"), id="fact-target-differs"),
        pytest.param(lambda row: row.update(quarantine_fact_key="other"), id="fact-key-differs"),
        pytest.param(lambda row: row.update(quarantine_fact_entity_type="paper_plan"),
                     id="fact-entity-differs"),
        pytest.param(lambda row: row["quarantine_fact_data"].update(extra=True),
                     id="fact-shape-differs"),
        pytest.param(lambda row: row.update(purpose="ENSURE_PROTECTIVE_STOP"),
                     id="not-an-entry"),
        pytest.param(lambda row: row.update(content_hash="0" * 64), id="observation-corrupt"),
        pytest.param(lambda row: row.update(latest_intent_hash="0" * 64),
                     id="intent-history-corrupt"),
        pytest.param(lambda row: row.update(latest_attempt_event="SENT"),
                     id="outcome-unverified"),
    ],
)
def test_ps_103_unverified_quarantined_entry_stays_excluded(mutate) -> None:
    row = _quarantined_row()
    mutate(row)
    known = _known([row])
    assert row["client_order_id"] not in known.client_order_ids
    assert known.identities == ()
    # Excluded exactly as before PS-103: the broker's copy stays unknown.


def test_ps_103_quarantined_but_not_terminal_at_the_broker_stays_excluded() -> None:
    for status in ("partially_filled", "new", "pending_cancel"):
        row = _quarantined_row(status=status)
        known = _known([row])
        assert row["client_order_id"] not in known.client_order_ids, status


def test_ps_103_normal_rows_keep_their_exact_snapshot() -> None:
    normal = PaperExecutionPersistenceContractTest()._known_terminal_order_row()
    before = _known([deepcopy(normal)])
    with_null_fact = dict(normal, quarantine_fact_count=None, quarantine_fact_id=None,
                          quarantine_fact_key=None, quarantine_fact_data=None,
                          quarantine_fact_entity_type=None)
    after = _known([with_null_fact])
    assert before == after and before.complete
    # The verified quarantined row's digest binds its fact as well.
    quarantined = _quarantined_row()
    bound = _known([quarantined])
    changed = deepcopy(quarantined)
    changed["quarantine_fact_id"] = "22222222-2222-4222-8222-222222222222"
    rebound = _known([changed])
    assert bound.complete and rebound.complete
    assert bound.client_order_ids == rebound.client_order_ids
    assert bound.snapshot_hash != rebound.snapshot_hash


def assert_postgres_ps103_quarantined_entry_known_terminal(
    factory, connection, plan, portfolio_id, now
):
    """Replay the live ADI rows after PS-101+PS-102; the checkpoint inputs are CLEAR."""
    from uuid import uuid4

    from sqlalchemy import text
    from test_paper_execution_workflow import FakeBroker, FakeQuoteSource
    from test_paper_exit import _observation
    from test_ps101_quarantined_partial_entry import APPROVAL, WASH_TRADE, _gates, _position

    from swing_trading_assistant.brokers import client_order_id_for
    from swing_trading_assistant.execution import (
        BrokerOrderObservation,
        BrokerOrderStatus,
        CommandKind,
        EligibilityOutcome,
        EligibilityReview,
        EntryFillFact,
        EntryIntentStatus,
        PaperExecutionState,
        PaperExitPhase,
        apply_broker_observation,
        apply_exit_observation,
        new_paper_execution,
        new_paper_exit,
        quarantine_execution,
        request_submission,
    )
    from swing_trading_assistant.persistence.paper_execution import (
        _known_open_orders_from_session,
        _known_terminal_recent_orders_from_session,
        _portfolio_commitment_from_session,
    )
    from swing_trading_assistant.persistence.paper_exit import PostgresPaperExitJournal
    from swing_trading_assistant.persistence.paper_workflow import PostgresPaperExecutionJournal
    from swing_trading_assistant.workflows.paper_bootstrap import _validate_known_order_identities
    from swing_trading_assistant.workflows.paper_execution import (
        DispatchOutcome,
        PaperExecutionWorkflow,
    )

    assert plan.quantity >= 2
    filled = max(1, plan.quantity // 3)
    journal = PostgresPaperExecutionJournal(factory)
    requested = request_submission(
        new_paper_execution(plan), plan, EligibilityReview(EligibilityOutcome.ELIGIBLE, (), ()),
    )
    dispatch = journal.prepare_entry_submission(
        plan=plan, execution=requested.execution, command=requested.commands[0], prepared_at=now,
    )
    assert journal.mark_dispatch_sent(dispatch_id=dispatch.dispatch_id, sent_at=now)
    entry_id = str(uuid4())
    client_id = requested.execution.client_order_id

    def entry(status: str, quantity_filled: int) -> AlpacaPaperOrder:
        return AlpacaPaperOrder(
            broker_order_id=entry_id, client_order_id=client_id, symbol=plan.symbol,
            quantity=Decimal(plan.quantity), filled_quantity=Decimal(quantity_filled),
            side=PaperOrderSide.BUY, order_type="limit", time_in_force="day", status=status,
            limit_price=plan.maximum_entry, stop_price=None, submitted_at=now.isoformat(),
            filled_at=None, canceled_at=None,
        )

    def observation(status, quantity_filled, at):
        return BrokerOrderObservation(
            broker_order_id=entry_id, client_order_id=client_id, symbol=plan.symbol,
            side="BUY", requested_quantity=plan.quantity, limit_price=plan.maximum_entry,
            status=status, cumulative_filled_quantity=quantity_filled, observed_at=at,
        )

    # The live sequence (16:00:46Z ack, +2 s partial, refused stop, quarantine).
    acknowledged = entry("new", 0)
    journal.record_dispatch_outcome(
        dispatch_id=dispatch.dispatch_id, outcome=DispatchOutcome.ACKNOWLEDGED,
        broker_order=acknowledged, recorded_at=now,
    )
    submitted = apply_broker_observation(
        requested.execution, plan, observation(BrokerOrderStatus.NEW, 0, now),
    )
    journal.journal_transition(
        plan=plan, transition=submitted, broker_order=acknowledged, recorded_at=now,
    )
    partial_at = now + timedelta(seconds=2)
    partial = apply_broker_observation(
        submitted.execution, plan,
        observation(BrokerOrderStatus.PARTIALLY_FILLED, filled, partial_at),
    )
    followups = journal.journal_transition(
        plan=plan, transition=partial, broker_order=entry("partially_filled", filled),
        recorded_at=partial_at,
    )
    protect = next(d for d in followups if d.command.kind is CommandKind.ENSURE_PROTECTIVE_STOP)
    cancel = next(d for d in followups if d.command.kind is CommandKind.CANCEL_ENTRY_REMAINDER)
    assert journal.mark_dispatch_sent(dispatch_id=protect.dispatch_id, sent_at=partial_at)
    journal.record_dispatch_outcome(
        dispatch_id=protect.dispatch_id, outcome=DispatchOutcome.REJECTED, broker_order=None,
        recorded_at=partial_at, rejection=WASH_TRADE.rejection_details(),
    )
    assert journal.mark_dispatch_sent(dispatch_id=cancel.dispatch_id, sent_at=partial_at)
    journal.record_dispatch_outcome(
        dispatch_id=cancel.dispatch_id, outcome=DispatchOutcome.CANCEL_REQUESTED,
        broker_order=None, recorded_at=partial_at,
    )
    quarantined = quarantine_execution(partial.execution, "PROTECTIVE_SUBMISSION_REJECTED")
    journal.journal_transition(
        plan=plan, transition=quarantined, broker_order=None, recorded_at=partial_at,
    )
    entry_intent = connection.execute(text(
        "SELECT id FROM order_intents WHERE client_order_id=:id"
    ), {"id": client_id}).scalar_one()

    def intent_states() -> list[str]:
        return list(connection.execute(text(
            "SELECT state FROM order_intent_events WHERE order_intent_id=:id "
            "ORDER BY event_version"
        ), {"id": entry_intent}).scalars().all())

    def known(at: datetime):
        with factory.begin() as session:
            return _known_terminal_recent_orders_from_session(
                session, portfolio_id=portfolio_id, observed_after=at - timedelta(days=7),
                observed_through=at, limit=500,
            )

    # Quarantined while the BUY is still partially filled (no terminal fact):
    # excluded exactly as before PS-103.
    assert intent_states()[-1] == "QUARANTINED"
    before = known(partial_at + timedelta(seconds=1))
    assert before.complete and client_id not in before.client_order_ids

    # PS-101 first cycle: the canceled observation and its audit fact, then one
    # recovery stop (the live 17:48Z sequence).
    cycle_at = partial_at + timedelta(seconds=34)
    stop_id = str(uuid4())

    class LiveBroker(FakeBroker):
        def __init__(self) -> None:
            super().__init__([])
            self.positions = (_position(plan, filled),)

        def get_order(self, broker_order_id: str) -> AlpacaPaperOrder:
            assert broker_order_id == entry_id
            return entry("canceled", filled)

        def submit_order(self, order):
            stop = super().submit_order(order)
            stop = replace(stop, broker_order_id=stop_id, status="new",
                           submitted_at=cycle_at.isoformat())
            self.client_orders[stop.client_order_id] = stop
            return stop

    broker = LiveBroker()
    result = PaperExecutionWorkflow(
        journal=journal, quote_source=FakeQuoteSource([]), broker=broker,
        clock=lambda: cycle_at,
    ).reconcile(plan=plan, execution=quarantined.execution, gates=_gates(), approval=APPROVAL,
                now=cycle_at)
    assert result.execution.state is PaperExecutionState.QUARANTINED
    assert result.execution.protected_quantity == filled
    recovery_stop = next(iter(broker.client_orders.values()))
    recovery_key = recovery_stop.client_order_id
    facts = connection.execute(text(
        "SELECT event_data FROM audit_events "
        "WHERE action='BROKER_TERMINAL_OBSERVED_WHILE_QUARANTINED' AND entity_id=:id"
    ), {"id": entry_intent}).scalars().all()
    assert len(facts) == 1 and facts[0]["broker_status"] == "canceled"

    # Exit supervision adopts the 10 shares with the PS-101 stop (17:48:54Z v2).
    exit_journal = PostgresPaperExitJournal(factory)
    adopted_at = cycle_at + timedelta(seconds=30)
    exit_journal.initialize_exit(plan=plan, exit=new_paper_exit(plan), recorded_at=now)
    adoption = apply_exit_observation(new_paper_exit(plan), plan, _observation(
        plan=plan, observed_at=adopted_at, entry_status=EntryIntentStatus.CANCELED,
        entry_fills=(EntryFillFact("adi-fill-10", filled, plan.maximum_entry, partial_at),),
        stop=plan.initial_stop, last_trade=plan.maximum_entry,
        highest_close=plan.maximum_entry,
    ))
    assert adoption.exit.phase is PaperExitPhase.INITIAL_PROTECTION, adoption
    assert not adoption.commands
    exit_journal.journal_transition(
        plan=plan, transition=adoption, actions=(), recorded_at=adopted_at,
    )

    # The checkpoint inputs one cycle later (broker unchanged).
    checkpoint_at = adopted_at + timedelta(seconds=5)
    terminal = known(checkpoint_at)
    with factory.begin() as session:
        opened = _known_open_orders_from_session(
            session, portfolio_id=portfolio_id, observed_through=checkpoint_at, limit=500,
        )
        commitment = _portfolio_commitment_from_session(session, portfolio_id=portfolio_id)
    broker_recent = (entry("canceled", filled), recovery_stop)
    broker_open = (recovery_stop,)

    # Recent orders: the quarantined entry is now known, and its identity is
    # exactly the broker's; the refused stop never reached the broker (PS-102).
    assert terminal.complete and terminal.discrepancy_codes == ()
    assert terminal.client_order_ids == (client_id,)
    broker_terminal = tuple(
        PaperOrderSemanticIdentity.from_order(order) for order in broker_recent
        if order.client_order_id not in {o.client_order_id for o in broker_open}
    )
    assert terminal.identities == broker_terminal
    _validate_known_order_identities(terminal.identities, terminal=True)
    unknown = [
        order.client_order_id for order in broker_recent
        if order.client_order_id not in set(terminal.client_order_ids) | {recovery_key}
    ]
    assert unknown == []  # no UNKNOWN_RECENT_ORDERS_PRESENT
    # Open orders: only the PS-101 stop, matching the broker exactly.
    assert opened.complete and opened.discrepancy_codes == ()
    assert opened.client_order_ids == (recovery_key,)
    assert opened.identities == tuple(PaperOrderSemanticIdentity.from_order(o) for o in broker_open)
    assert recovery_key == client_order_id_for(
        f"protect:{client_id}:{filled}:ps101-1"
    )
    # Positions and commitment: the 10 shares are the adopted ADI position.
    assert commitment.complete, commitment.discrepancy_codes
    assert {str(k): v for k, v in commitment.positions.items()} == {
        str(connection.execute(text(
            "SELECT signal.instrument_id FROM trade_plans plan "
            "JOIN signals signal ON signal.id = plan.signal_id WHERE plan.decision_hash=:h"
        ), {"h": plan.decision_hash}).scalar_one()): Decimal(filled)
    }
    # The intent stays QUARANTINED and nothing was appended to it by PS-103.
    assert intent_states()[-1] == "QUARANTINED"

    # A broker that reports different semantics still mismatches.
    for changed in (entry("canceled", filled + 1), replace(entry("canceled", filled),
                                                             status="expired")):
        assert terminal.identities != (PaperOrderSemanticIdentity.from_order(changed),)

    # A second terminal fact for the same intent is ambiguous: excluded again.
    with connection.begin_nested() as savepoint:
        connection.execute(text(
            "INSERT INTO audit_events (id, actor, action, entity_type, entity_id, event_data, "
            "occurred_at, idempotency_key) VALUES (:id, 'test', "
            "'BROKER_TERMINAL_OBSERVED_WHILE_QUARANTINED', 'order_intent', :intent, "
            "CAST(:data AS jsonb), :at, :key)"
        ), {"id": uuid4(), "intent": entry_intent, "at": cycle_at,
            "key": f"ps103-test-ambiguous:{entry_intent}",
            "data": json.dumps({
                "broker": "ALPACA_PAPER", "broker_order_id": entry_id,
                "broker_status": "expired", "intent_state": "QUARANTINED",
                "unrecorded_target_state": "EXPIRED",
            })})
        assert client_id not in known(checkpoint_at).client_order_ids
        savepoint.rollback()
