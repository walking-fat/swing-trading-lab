"""W-29: the switch gate accepts terminally partial-filled protected positions.

Real PostgreSQL. Trade plans, ENTRY intents with their full order_intent_events
chain, broker order observations (written by the workflow's own
``_append_broker_order``), exit journals (built by ``apply_exit_observation`` and
written by ``_insert_exit_event``) and the broker checkpoint row are real. The
broker-side order/position snapshot readers (portfolio commitment, known open
and recent orders) are stubbed to match the checkpoint, because no fixture
builds a full GTC-stop order journal; their own tests cover them.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace as NS
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from test_paper_exit import _fills, _observation
from test_paper_exit import _plan as _exit_plan
from test_paper_research_activation import _seed_baseline, _seed_checkpoint, _seed_unsubmitted_plan

from swing_trading_assistant.brokers.alpaca import AlpacaPaperOrder, PaperOrderSide
from swing_trading_assistant.execution import (
    EntryIntentStatus,
    PaperExitPhase,
    apply_exit_observation,
    new_paper_exit,
)
from swing_trading_assistant.persistence.paper_execution import (
    PostgresPaperExecutionRepository,
    canonical_hash,
    canonical_json,
    validate_intent_transition,
)
from swing_trading_assistant.persistence.paper_exit import _exit_snapshot, _insert_exit_event
from swing_trading_assistant.persistence.paper_workflow import (
    _append_broker_order,
    _insert_intent_event,
)
from swing_trading_assistant.strategy import promotion, switch_safety

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires isolated PostgreSQL"
)

NOW = datetime(2026, 9, 2, 18, 0, tzinfo=UTC)
PRE_FILL = ("PROPOSED", "RISK_ACCEPTED", "OUTBOXED", "SUBMITTING", "ACKNOWLEDGED")
DEFERRED = {
    "PAPER_STRATEGY_SWITCH_DEFERRED_UNPROTECTED_POSITIONS",
    "PAPER_STRATEGY_SWITCH_DEFERRED_NONTERMINAL_ENTRY",
}


def _intent_chain(session: Session, intent: uuid.UUID, states: tuple[str, ...]) -> None:
    previous = None
    for version, state in enumerate(states, start=1):
        if previous is not None:
            validate_intent_transition(previous, state)
        _insert_intent_event(
            session, intent_id=intent, version=version, state=state,
            reason="DOMAIN_TRANSITION_RECORDED", data={"test": state},
            key=f"w29:{intent}:{state}", occurred_at=NOW - timedelta(minutes=10 - version),
        )
        previous = state


def _broker_order(
    plan: Any, client_order_id: str, status: str, filled: int, *, quantity: int | None = None,
) -> AlpacaPaperOrder:
    return AlpacaPaperOrder(
        broker_order_id=f"broker-{plan.symbol}", client_order_id=client_order_id,
        symbol=plan.symbol, quantity=Decimal(quantity or plan.quantity),
        filled_quantity=Decimal(filled), side=PaperOrderSide.BUY, order_type="limit",
        time_in_force="day", status=status, limit_price=Decimal("100"), stop_price=None,
        submitted_at=None, filled_at=None, canceled_at=None,
    )


def _seed_position(
    session: Session, base_id: uuid.UUID, symbol: str, planned: int, filled: int,
    ending: str, *, plan_state: str = "ACTIVE",
) -> dict[str, Any]:
    """One Champion plan with a real entry intent chain and a real exit journal.

    ``ending`` is the entry's final shape: CANCELED / EXPIRED (terminal partial),
    FILLED (full), PARTIALLY_FILLED / CANCEL_PENDING (still working), or
    QUARANTINED (cancel raced the fill; closed trade).
    """
    plan = replace(_exit_plan(quantity=planned), symbol=symbol, setup_key=f"w29:{symbol}")
    inputs = {
        k: v for k, v in asdict(plan).items()
        if k not in {"decision_hash", "state", "pullback_low", "planned_risk",
                     "maximum_notional"}
    }
    plan = replace(plan, decision_hash=canonical_hash(inputs))
    plan_id = _seed_unsubmitted_plan(session, base_id)
    session.execute(text("UPDATE instruments SET symbol=:s WHERE symbol='RESEARCHTEST'"),
                    {"s": symbol})
    session.execute(text(
        "UPDATE trade_plans SET state=:state,decision_snapshot=CAST(:snap AS jsonb),"
        "decision_hash=:hash,entry_trigger=:entry,maximum_entry=:maximum,initial_stop=:stop,"
        "quantity=:quantity,valid_from=:start,expires_at=:end,published_at=:start WHERE id=:id"
    ), {
        "id": plan_id, "state": plan_state, "snap": canonical_json(asdict(plan)),
        "hash": plan.decision_hash, "entry": plan.entry_trigger, "maximum": plan.maximum_entry,
        "stop": plan.initial_stop, "quantity": plan.quantity, "start": plan.valid_from,
        "end": plan.expires_at,
    })
    initial = new_paper_exit(plan)
    intent = uuid.uuid4()
    # Production: order_intents.state stays PROPOSED; only the events move.
    session.execute(text(
        "INSERT INTO order_intents (id,trade_plan_id,purpose,state,idempotency_key,"
        "request_snapshot,created_at,updated_at,request_hash,client_order_id) "
        "VALUES (:id,:plan,'ENTRY','PROPOSED',:key,'{}',:now,:now,:hash,:client)"
    ), {"id": intent, "plan": plan_id, "key": str(intent), "now": NOW,
        "hash": canonical_hash({}), "client": initial.entry_client_order_id})
    client = initial.entry_client_order_id
    if ending == "FILLED":
        _intent_chain(session, intent, PRE_FILL)
        _append_broker_order(session, intent_id=intent,
                             order=_broker_order(plan, client, "filled", filled),
                             observed_at=NOW - timedelta(minutes=2))
    elif ending == "EXPIRED":
        # A DAY order first observed already expired with a partial fill.
        _intent_chain(session, intent, PRE_FILL)
        _append_broker_order(session, intent_id=intent,
                             order=_broker_order(plan, client, "expired", filled),
                             observed_at=NOW - timedelta(minutes=2))
    elif ending == "CANCELED":
        _intent_chain(session, intent, (*PRE_FILL, "PARTIALLY_FILLED"))
        _append_broker_order(session, intent_id=intent,
                             order=_broker_order(plan, client, "partially_filled", filled),
                             observed_at=NOW - timedelta(minutes=3))
        _append_broker_order(session, intent_id=intent,
                             order=_broker_order(plan, client, "canceled", filled),
                             observed_at=NOW - timedelta(minutes=2))
    elif ending in {"PARTIALLY_FILLED", "CANCEL_PENDING"}:
        states = (*PRE_FILL, "PARTIALLY_FILLED")
        _intent_chain(session, intent, states if ending == "PARTIALLY_FILLED"
                      else (*states, "CANCEL_PENDING"))
        _append_broker_order(
            session, intent_id=intent,
            order=_broker_order(
                plan, client,
                "partially_filled" if ending == "PARTIALLY_FILLED" else "pending_cancel", filled,
            ),
            observed_at=NOW - timedelta(minutes=2),
        )
    elif ending == "QUARANTINED":
        _intent_chain(session, intent, (*PRE_FILL, "CANCEL_PENDING", "QUARANTINED"))
        _append_broker_order(session, intent_id=intent,
                             order=_broker_order(plan, client, "filled", filled),
                             observed_at=NOW - timedelta(minutes=2))
    else:  # pragma: no cover - test misuse
        raise AssertionError(ending)
    current = session.execute(text(
        "SELECT state FROM order_intent_events WHERE order_intent_id=:id "
        "ORDER BY event_version DESC LIMIT 1"
    ), {"id": intent}).scalar_one()
    assert current == ending, (symbol, current)
    entry_status = {
        "FILLED": EntryIntentStatus.FILLED, "EXPIRED": EntryIntentStatus.EXPIRED,
    }.get(ending, EntryIntentStatus.CANCELED)
    frozen = apply_exit_observation(
        initial, plan,
        _observation(plan=plan, entry_status=entry_status, entry_fills=_fills((filled, "99"))),
    ).exit
    assert frozen.phase is PaperExitPhase.INITIAL_PROTECTION
    assert frozen.frozen_entry_quantity == filled
    if plan_state == "CLOSED":
        frozen = replace(frozen, phase=PaperExitPhase.CLOSED, last_broker_position_quantity=0)
    for version, (exit, previous) in enumerate(
        ((initial, None), (frozen, canonical_hash(_exit_snapshot(initial)))), start=1,
    ):
        _insert_exit_event(
            session, plan_id=plan_id, exit=exit, previous_exit_hash=previous, commands=(),
            actions=(), discrepancy_codes=(), version=version, occurred_at=NOW,
        )
    return {"plan": plan, "plan_id": plan_id, "intent": intent, "filled": filled,
            "ending": ending, "stop": frozen.previous_confirmed_stop, "state": plan_state}


def _stop(position: dict[str, Any]) -> NS:
    plan = position["plan"]
    return NS(
        symbol=plan.symbol, client_order_id=f"stop-{plan.symbol}",
        quantity=Decimal(position["filled"]), side=NS(value="sell"), order_type="stop",
        time_in_force="gtc", status="new", filled_quantity=0, stop_price=position["stop"],
    )


def seed_book(
    session: Session, monkeypatch: pytest.MonkeyPatch, observed_at: datetime,
    *, shapes: tuple[tuple[str, int, int, str], ...], stop_quantities: dict[str, int] | None = None,
    closed_quarantined: bool = True, base_id: uuid.UUID | None = None,
) -> list[dict[str, Any]]:
    """Seed open positions plus a fresh CLEAR checkpoint; stub broker snapshot readers."""
    base_id = base_id or _seed_baseline(session)
    book = [_seed_position(session, base_id, *shape) for shape in shapes]
    if closed_quarantined:
        # Closed trade whose entry intent was QUARANTINED after CANCEL_PENDING.
        _seed_position(session, base_id, "WQRT", 28, 28, "QUARANTINED", plan_state="CLOSED")
    _seed_checkpoint(session, observed_at)
    session.execute(text(
        "CREATE TEMP TABLE paper_broker_checkpoints ON COMMIT DROP "
        "AS SELECT * FROM public.paper_broker_checkpoints"
    ))
    positions = {p["plan"].symbol: str(p["filled"]) for p in book}
    stops = tuple(_stop(p) for p in book)
    for stop in stops:
        if stop_quantities and stop.symbol in stop_quantities:
            stop.quantity = Decimal(stop_quantities[stop.symbol])
    session.execute(text(
        "UPDATE paper_broker_checkpoints SET actual_positions=CAST(:p AS jsonb),"
        "expected_positions=CAST(:p AS jsonb),open_order_client_ids=CAST(:o AS jsonb)"
    ), {"p": canonical_json(positions),
        "o": canonical_json(sorted(s.client_order_id for s in stops))})
    checkpoint = session.execute(text(
        "SELECT * FROM paper_broker_checkpoints ORDER BY broker_observed_at DESC LIMIT 1"
    )).mappings().one()
    commitment = NS(
        complete=True, snapshot_hash=checkpoint["portfolio_commitment_snapshot_hash"],
        positions={k: Decimal(v) for k, v in positions.items()},
        decision_hashes=tuple(p["plan"].decision_hash for p in book),
    )
    known = NS(complete=True, snapshot_hash=checkpoint["known_open_orders_snapshot_hash"],
               identities=stops)
    recent = NS(complete=True,
                snapshot_hash=checkpoint["known_terminal_recent_orders_snapshot_hash"])
    monkeypatch.setattr(switch_safety, "_portfolio_commitment_from_session",
                        lambda *a, **k: commitment)
    monkeypatch.setattr(switch_safety, "_known_open_orders_from_session", lambda *a, **k: known)
    monkeypatch.setattr(switch_safety, "_checkpoint_open_order_semantics",
                        lambda *a: known.identities)
    monkeypatch.setattr(switch_safety, "_known_terminal_recent_orders_from_session",
                        lambda *a, **k: recent)
    return book


# The production book on 2026-11-20: three terminal partials plus one full fill.
PRODUCTION_SHAPE = (
    ("WPRA", 11, 5, "CANCELED"),
    ("WPRB", 12, 2, "CANCELED"),
    ("WPRC", 26, 16, "CANCELED"),
    ("WFUL", 9, 9, "FILLED"),
)


def _run(monkeypatch: pytest.MonkeyPatch, check: Any, **book: Any) -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    try:
        with engine.connect() as connection, connection.begin() as outer:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            PostgresPaperExecutionRepository(factory).ensure_champion_portfolio(created_at=NOW)
            with factory.begin() as session:
                observed = NOW + timedelta(seconds=1)
                positions = seed_book(session, monkeypatch, observed, **book)
                check(session, observed + timedelta(seconds=1), positions)
            outer.rollback()
    finally:
        engine.dispose()


def test_production_book_of_terminal_partials_is_protected_and_switchable(monkeypatch):
    def check(session, now, book):
        protected = switch_safety.protected_open_contracts(session, now=now)
        assert protected is not None
        assert protected[1] == frozenset(p["plan"].decision_hash for p in book)
        assert not switch_safety.unresolved_entries(
            session, checkpoint=protected[0], protected_plan_hashes=protected[1]
        )
        # Both reason codes clear together; nothing else defers.
        assert promotion._switch_safety_reasons(session, now=now) == ()

    _run(monkeypatch, check, shapes=PRODUCTION_SHAPE)


def test_single_terminal_partial_and_expired_partial_are_protected(monkeypatch):
    def check(session, now, book):
        assert switch_safety.protected_open_contracts(session, now=now)[1] == frozenset(
            p["plan"].decision_hash for p in book
        )
        assert promotion._switch_safety_reasons(session, now=now) == ()

    _run(monkeypatch, check,
         shapes=(("WPRA", 11, 5, "CANCELED"), ("WEXP", 10, 4, "EXPIRED")),
         closed_quarantined=False)


@pytest.mark.parametrize("ending", ["PARTIALLY_FILLED", "CANCEL_PENDING"])
def test_partial_entry_still_working_defers(monkeypatch, ending):
    def check(session, now, book):
        assert switch_safety.protected_open_contracts(session, now=now) is None
        # Even with the plan claimed protected, the working entry vetoes.
        assert switch_safety.unresolved_entries(
            session,
            checkpoint=session.execute(text(
                "SELECT * FROM paper_broker_checkpoints ORDER BY broker_observed_at DESC LIMIT 1"
            )).mappings().one(),
            protected_plan_hashes=frozenset(p["plan"].decision_hash for p in book),
        )
        assert set(promotion._switch_safety_reasons(session, now=now)) >= DEFERRED

    _run(monkeypatch, check,
         shapes=(("WPRA", 11, 5, ending), *PRODUCTION_SHAPE[1:]))


def test_partial_with_stops_for_the_planned_quantity_defers(monkeypatch):
    def check(session, now, book):
        assert switch_safety.protected_open_contracts(session, now=now) is None
        assert set(promotion._switch_safety_reasons(session, now=now)) >= DEFERRED

    _run(monkeypatch, check, shapes=PRODUCTION_SHAPE, stop_quantities={"WPRA": 11})


def test_partial_with_mismatched_broker_observation_defers(monkeypatch):
    def check(session, now, book):
        target = book[0]
        client = new_paper_exit(target["plan"]).entry_client_order_id
        # A newer CURRENT observation claims one more filled share than was frozen.
        _append_broker_order(
            session, intent_id=target["intent"],
            order=_broker_order(target["plan"], client, "canceled", target["filled"] + 1),
            observed_at=NOW,
        )
        assert switch_safety.protected_open_contracts(session, now=now) is None

    _run(monkeypatch, check, shapes=PRODUCTION_SHAPE)


def test_closed_quarantined_entry_does_not_veto_a_flat_book(monkeypatch):
    def check(session, now, book):
        assert not switch_safety.unresolved_entries(
            session,
            checkpoint={"open_order_client_ids": []},
            protected_plan_hashes=frozenset(),
        )

    _run(monkeypatch, check, shapes=())
