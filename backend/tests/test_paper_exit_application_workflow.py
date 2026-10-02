from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from inspect import signature
from typing import cast

import pytest
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.brokers import (
    AlpacaPaperAmbiguousSubmission,
    AlpacaPaperError,
    AlpacaPaperFill,
    AlpacaPaperOrder,
    AlpacaPaperOrderNotFound,
    PaperOrderRequest,
    PaperOrderSide,
    PaperOrderType,
    PaperTimeInForce,
    client_order_id_for,
)
from swing_trading_assistant.execution import (
    PaperExit,
    PaperExitCommand,
    PaperExitCommandKind,
    PaperExitPhase,
    PaperExitTransition,
)
from swing_trading_assistant.persistence.paper_execution import PersistenceConflict
from swing_trading_assistant.persistence.paper_exit import (
    PostgresPaperExitJournal,
    _same_observation_emergency_fallback,
)
from swing_trading_assistant.planning import ExitLifecycle, PaperTradePlan
from swing_trading_assistant.strategy.champion_v1 import Regime
from swing_trading_assistant.workflows.paper_exit_application import (
    ExitApplicationStatus,
    ExitDispatchOutcome,
    JournaledExitDispatch,
    PaperExitApplicationGates,
    PaperExitApplicationWorkflow,
    PaperExitBrokerSnapshot,
    PaperExitJournal,
)

NOW = datetime(2026, 9, 2, 18, 0, tzinfo=UTC)
ENTRY_ID = "11111111-1111-4111-8111-111111111111"
STOP_ONE_ID = "22222222-2222-4222-8222-222222222222"
STOP_TWO_ID = "33333333-3333-4333-8333-333333333333"


def _plan() -> PaperTradePlan:
    return PaperTradePlan(
        strategy_id="champion_trend_pullback",
        strategy_version="1.0.0",
        portfolio="CHAMPION_PAPER",
        symbol="AAPL",
        side="BUY_LONG",
        effective_regime=Regime.GREEN,
        portfolio_equity=Decimal("10000"),
        settled_unreserved_cash=Decimal("1000"),
        risk_budget=Decimal("25"),
        notional_cap=Decimal("1000"),
        sizing_risk_per_share=Decimal("10"),
        quantity=5,
        entry_order_type="BOUNDED_MARKETABLE_LIMIT",
        entry_trigger=Decimal("99"),
        maximum_entry=Decimal("100"),
        initial_stop=Decimal("90"),
        pullback_low=Decimal("91"),
        planned_risk=Decimal("50"),
        maximum_notional=Decimal("500"),
        valid_from=NOW - timedelta(hours=4),
        expires_at=NOW + timedelta(days=1),
        exit_lifecycle=ExitLifecycle(
            initial_protection="GTC_STOP_MARKET_AFTER_EACH_CONFIRMED_FILL",
            initial_stop="90",
            pullback_low="91",
            first_target_r_multiple="1.50",
            first_reduction_fraction="0.50_FLOOR",
            runner_floor="ACTUAL_ENTRY",
            runner_trailing_atr_multiple="2.00",
            fixed_atr14="5.00",
            time_exit_holding_day=10,
            after_hours_disabled=True,
        ),
        setup_key="champion:exit:application",
        decision_hash="c" * 64,
    )


def _transition(
    plan: PaperTradePlan,
    *,
    kind: PaperExitCommandKind = PaperExitCommandKind.FIRST_REDUCTION,
    quantity: int = 2,
    release: int = 2,
    stop_price: Decimal | None = None,
    maximum_aggregate: int = 5,
) -> PaperExitTransition:
    key = ":".join(
        (
            "paper-exit",
            plan.decision_hash,
            kind.value,
            str(quantity),
            str(release),
            "none" if stop_price is None else format(stop_price, "f"),
        )
    )
    command_id = client_order_id_for(key)
    phase = {
        PaperExitCommandKind.CANCEL_ENTRY_REMAINDER: PaperExitPhase.ENTRY_CANCEL_PENDING,
        PaperExitCommandKind.FIRST_REDUCTION: PaperExitPhase.FIRST_REDUCTION_PENDING,
        PaperExitCommandKind.RAISE_RUNNER_STOP: PaperExitPhase.RUNNER_STOP_PENDING,
        PaperExitCommandKind.EMERGENCY_EXIT: PaperExitPhase.FULL_EXIT_PENDING,
        PaperExitCommandKind.EVENT_EXIT: PaperExitPhase.FULL_EXIT_PENDING,
        PaperExitCommandKind.TIME_EXIT: PaperExitPhase.FULL_EXIT_PENDING,
    }[kind]
    exit = PaperExit(
        setup_key=plan.setup_key,
        plan_decision_hash=plan.decision_hash,
        symbol=plan.symbol,
        entry_client_order_id=client_order_id_for(f"paper-entry:{plan.decision_hash}"),
        phase=phase,
        pending_command_id=command_id,
        pending_full_exit_kind=(
            kind
            if kind
            in {
                PaperExitCommandKind.EMERGENCY_EXIT,
                PaperExitCommandKind.EVENT_EXIT,
                PaperExitCommandKind.TIME_EXIT,
            }
            else None
        ),
        pending_full_exit_quantity=(
            quantity
            if kind
            in {
                PaperExitCommandKind.EMERGENCY_EXIT,
                PaperExitCommandKind.EVENT_EXIT,
                PaperExitCommandKind.TIME_EXIT,
            }
            else None
        ),
        first_reduction_quantity=(
            quantity if kind is PaperExitCommandKind.FIRST_REDUCTION else None
        ),
        pending_runner_stop=(
            stop_price if kind is PaperExitCommandKind.RAISE_RUNNER_STOP else None
        ),
    )
    command = PaperExitCommand(
        command_id=command_id,
        idempotency_key=key,
        kind=kind,
        symbol=plan.symbol,
        quantity=quantity,
        reduce_only=kind is not PaperExitCommandKind.CANCEL_ENTRY_REMAINDER,
        stop_price=stop_price,
        required_protective_release_quantity=release,
        maximum_aggregate_sell_quantity=maximum_aggregate,
    )
    return PaperExitTransition(exit, (command,))


def _protective(
    *,
    broker_id: str = STOP_ONE_ID,
    client_id: str = "sta-v1-old-stop-one",
    quantity: int = 5,
    status: str = "new",
    stop: Decimal = Decimal("90"),
) -> AlpacaPaperOrder:
    return AlpacaPaperOrder(
        broker_order_id=broker_id,
        client_order_id=client_id,
        symbol="AAPL",
        quantity=Decimal(quantity),
        filled_quantity=Decimal(0),
        side=PaperOrderSide.SELL,
        order_type="stop",
        time_in_force="gtc",
        status=status,
        limit_price=None,
        stop_price=stop,
        submitted_at=NOW.isoformat(),
        filled_at=None,
        canceled_at=NOW.isoformat() if status == "canceled" else None,
    )


def _entry(plan: PaperTradePlan, *, status: str = "partially_filled") -> AlpacaPaperOrder:
    return AlpacaPaperOrder(
        broker_order_id=ENTRY_ID,
        client_order_id=client_order_id_for(f"paper-entry:{plan.decision_hash}"),
        symbol=plan.symbol,
        quantity=Decimal(5),
        filled_quantity=Decimal(2),
        side=PaperOrderSide.BUY,
        order_type="limit",
        time_in_force="day",
        status=status,
        limit_price=Decimal("100"),
        stop_price=None,
        submitted_at=NOW.isoformat(),
        filled_at=None,
        canceled_at=NOW.isoformat() if status == "canceled" else None,
    )


def _snapshot(
    *,
    protective_orders: tuple[AlpacaPaperOrder, ...] | None = None,
    recent_orders: tuple[AlpacaPaperOrder, ...] = (),
    recent_fills: tuple[AlpacaPaperFill, ...] = (),
    open_sells: int = 5,
    available: int = 0,
    position: int = 5,
    entry_order: AlpacaPaperOrder | None = None,
    complete: bool = True,
    observed_at: datetime = NOW,
    regular_session_open: bool = True,
) -> PaperExitBrokerSnapshot:
    return PaperExitBrokerSnapshot(
        observed_at=observed_at,
        complete=complete,
        regular_session_open=regular_session_open,
        symbol="AAPL",
        position_quantity=position,
        available_long_quantity=available,
        aggregate_open_sell_quantity=open_sells,
        entry_order=entry_order,
        protective_orders=protective_orders if protective_orders is not None else (_protective(),),
        recent_orders=recent_orders,
        recent_fills=recent_fills,
    )


def _fill(order: AlpacaPaperOrder, *, activity_id: str = "fill-1") -> AlpacaPaperFill:
    return AlpacaPaperFill(
        activity_id=activity_id,
        broker_order_id=order.broker_order_id,
        symbol=order.symbol,
        side=order.side,
        quantity=Decimal("1"),
        price=Decimal("99"),
        cumulative_quantity=Decimal("1"),
        leaves_quantity=order.quantity - Decimal("1"),
        transaction_at=NOW,
        order_status="partially_filled",
    )


def _previous(
    plan: PaperTradePlan,
    *,
    phase: PaperExitPhase = PaperExitPhase.INITIAL_PROTECTION,
) -> PaperExit:
    return PaperExit(
        setup_key=plan.setup_key,
        plan_decision_hash=plan.decision_hash,
        symbol=plan.symbol,
        entry_client_order_id=client_order_id_for(f"paper-entry:{plan.decision_hash}"),
        phase=phase,
    )


def _enforce_monotonic_observation(
    previous: PaperExit | None, transition: PaperExitTransition
) -> None:
    """The real journal's append-only observation rule (PS-083), for every fake."""
    if previous is None or previous.last_observed_at is None:
        return
    current = transition.exit.last_observed_at
    if current is None:
        return
    if transition.exit == previous and not transition.commands:
        return  # Idempotent replay of the latest event.
    restore = (
        transition.exit.phase is PaperExitPhase.PROTECTION_RESTORE_PENDING
        and len(transition.commands) == 1
        and transition.commands[0].kind is PaperExitCommandKind.RESTORE_PRIOR_PROTECTION
    )
    if current < previous.last_observed_at or (
        current == previous.last_observed_at
        and not restore
        and not _same_observation_emergency_fallback(previous, transition)
    ):
        raise PersistenceConflict("Paper exit observations must advance monotonically.")


class FakeJournal:
    def __init__(
        self,
        events: list[str],
        *,
        lookup_only: bool = False,
        mismatch: bool = False,
        dispatch_modes: tuple[str, ...] | None = None,
    ) -> None:
        self.events = events
        self.lookup_only = lookup_only
        self.mismatch = mismatch
        self.dispatch_modes = dispatch_modes
        self.outcomes: list[ExitDispatchOutcome] = []
        self.observations: list[AlpacaPaperOrder] = []
        self.fill_observations: list[AlpacaPaperFill] = []
        self.last_dispatches: tuple[JournaledExitDispatch, ...] = ()
        # Latest journaled exit; tests may seed it with the apply() predecessor.
        self.latest: PaperExit | None = None
        self.unrecorded_audits: list[tuple[object, ...]] = []
        self.audit_available = True

    def record_broker_observation(self, **values: object) -> None:
        order = values["broker_order"]
        assert isinstance(order, AlpacaPaperOrder)
        self.observations.append(order)
        self.events.append(f"observe:{order.client_order_id}:{order.status}")

    def record_broker_fill(self, **values: object) -> None:
        fill = values["broker_fill"]
        assert isinstance(fill, AlpacaPaperFill)
        self.fill_observations.append(fill)
        self.events.append(f"observe-fill:{fill.activity_id}")

    def journal_transition(self, **values: object) -> tuple[JournaledExitDispatch, ...]:
        actions = values["actions"]
        assert isinstance(actions, tuple)
        transition = values["transition"]
        assert isinstance(transition, PaperExitTransition)
        _enforce_monotonic_observation(self.latest, transition)
        self.latest = transition.exit
        self.events.append(f"journal:{len(actions)}")
        dispatches = tuple(
            JournaledExitDispatch(
                dispatch_id=str(uuid.UUID(int=index)),
                action=action,
                should_dispatch=(
                    self.dispatch_modes[index - 1] == "new"
                    if self.dispatch_modes is not None
                    else not self.lookup_only
                ),
                intent_persisted=True,
                outbox_persisted=True,
                attempt_persisted=True,
                requires_lookup=(
                    self.dispatch_modes[index - 1] == "lookup"
                    if self.dispatch_modes is not None
                    else self.lookup_only
                ),
            )
            for index, action in enumerate(actions, start=1)
        )
        if self.mismatch and dispatches:
            first = dispatches[0]
            wrong_action = replace(first.action, command_id="wrong-command")
            return (replace(first, action=wrong_action), *dispatches[1:])
        self.last_dispatches = dispatches
        return dispatches

    def mark_dispatch_sent(self, **values: object) -> bool:
        self.events.append(f"sent:{values['dispatch_id']}")
        return True

    def record_dispatch_outcome(self, **values: object) -> None:
        outcome = values["outcome"]
        assert isinstance(outcome, ExitDispatchOutcome)
        self.outcomes.append(outcome)
        self.events.append(f"outcome:{outcome.value}")

    def record_unrecorded_exit_discrepancy(self, **values: object) -> bool:
        # Same idempotency as the audit row: plan, code set and observation.
        key = (
            cast(PaperTradePlan, values["plan"]).decision_hash,
            tuple(sorted(cast(tuple[str, ...], values["discrepancy_codes"]))),
            values["observed_at"],
        )
        if key not in self.unrecorded_audits:
            self.unrecorded_audits.append(key)
        return self.audit_available


class FakeBroker:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.canceled_orders: dict[str, AlpacaPaperOrder] = {}
        self.lookup_orders: dict[str, AlpacaPaperOrder] = {}
        self.submissions: list[PaperOrderRequest] = []
        self.cancel_calls: list[str] = []
        self.ambiguous_market = False
        self.ambiguous_stop = False
        self.cancel_error = False
        self.reject_stop = False
        self.get_not_found: set[str] = set()
        self.lookup_not_found: set[str] = set()
        self.lookup_error: set[str] = set()
        self.cancel_confirmation_status = "canceled"
        self.cancel_confirmation_filled: Decimal | None = None

    def submit_order(self, order: PaperOrderRequest) -> AlpacaPaperOrder:
        self.events.append(f"submit:{order.order_type.value}:{order.quantity}")
        self.submissions.append(order)
        if order.order_type is PaperOrderType.STOP and self.reject_stop:
            raise AlpacaPaperError("stop rejected")
        if order.order_type is PaperOrderType.STOP and self.ambiguous_stop:
            self.ambiguous_stop = False
            raise AlpacaPaperAmbiguousSubmission("unknown")
        if order.order_type is PaperOrderType.MARKET and self.ambiguous_market:
            self.ambiguous_market = False
            raise AlpacaPaperAmbiguousSubmission("unknown")
        return _submitted(order)

    def cancel_order(self, broker_order_id: str) -> None:
        self.events.append(f"cancel:{broker_order_id}")
        self.cancel_calls.append(broker_order_id)
        if self.cancel_error:
            raise AlpacaPaperError("cancel outcome unknown")

    def get_order(self, broker_order_id: str) -> AlpacaPaperOrder:
        self.events.append(f"get:{broker_order_id}")
        if broker_order_id in self.get_not_found:
            raise AlpacaPaperOrderNotFound("missing")
        source = self.canceled_orders[broker_order_id]
        return replace(
            source,
            status=self.cancel_confirmation_status,
            filled_quantity=(
                self.cancel_confirmation_filled
                if self.cancel_confirmation_filled is not None
                else source.filled_quantity
            ),
            canceled_at=(
                NOW.isoformat() if self.cancel_confirmation_status == "canceled" else None
            ),
        )

    def get_order_by_client_order_id(self, client_order_id: str) -> AlpacaPaperOrder:
        self.events.append(f"lookup:{client_order_id}")
        if client_order_id in self.lookup_error:
            raise AlpacaPaperError("lookup unavailable")
        if client_order_id in self.lookup_not_found:
            raise AlpacaPaperOrderNotFound("missing")
        return self.lookup_orders[client_order_id]


def _submitted(request: PaperOrderRequest) -> AlpacaPaperOrder:
    return AlpacaPaperOrder(
        broker_order_id=f"broker-{client_order_id_for(request.idempotency_key)[7:19]}",
        client_order_id=client_order_id_for(request.idempotency_key),
        symbol=request.symbol,
        quantity=Decimal(request.quantity),
        filled_quantity=Decimal(0),
        side=request.side,
        order_type=request.order_type.value,
        time_in_force=request.time_in_force.value,
        status="accepted",
        limit_price=request.limit_price,
        stop_price=request.stop_price,
        submitted_at=NOW.isoformat(),
        filled_at=None,
        canceled_at=None,
    )


def _workflow(
    events: list[str],
    *,
    lookup_only: bool = False,
    mismatch: bool = False,
    dispatch_modes: tuple[str, ...] | None = None,
) -> tuple[PaperExitApplicationWorkflow, FakeJournal, FakeBroker]:
    journal = FakeJournal(
        events,
        lookup_only=lookup_only,
        mismatch=mismatch,
        dispatch_modes=dispatch_modes,
    )
    broker = FakeBroker(events)
    return PaperExitApplicationWorkflow(journal=journal, broker=broker), journal, broker


OPEN_GATES = PaperExitApplicationGates(True, True)


def test_postgres_journal_runtime_contract_matches_workflow_protocol() -> None:
    factory = cast(sessionmaker[Session], object())
    journal = PostgresPaperExitJournal(factory)

    assert isinstance(journal, PaperExitJournal)
    assert tuple(signature(journal.journal_transition).parameters) == (
        "plan",
        "transition",
        "actions",
        "recorded_at",
    )
    assert tuple(signature(journal.mark_dispatch_sent).parameters) == (
        "dispatch_id",
        "sent_at",
    )
    assert tuple(signature(journal.record_dispatch_outcome).parameters) == (
        "dispatch_id",
        "outcome",
        "broker_order",
        "recorded_at",
    )
    assert tuple(signature(journal.record_broker_observation).parameters) == (
        "broker_order",
        "observed_at",
    )
    assert tuple(signature(journal.record_broker_fill).parameters) == (
        "broker_fill",
        "observed_at",
    )
    PaperExitApplicationWorkflow(journal=journal, broker=FakeBroker([]))


def test_ps_025_complete_typed_later_terminal_order_is_journaled_before_use() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, journal, _ = _workflow(events)
    accepted = _protective(status="new")
    filled = replace(
        accepted,
        status="filled",
        filled_quantity=accepted.quantity,
        filled_at=NOW.isoformat(),
    )

    assert (
        workflow.record_broker_observations(
            broker_snapshot=_snapshot(
                entry_order=_entry(plan),
                protective_orders=(accepted,),
                recent_orders=(accepted,),
            ),
            observed_at=NOW,
        )
        == ()
    )
    assert (
        workflow.record_broker_observations(
            broker_snapshot=_snapshot(
                entry_order=_entry(plan),
                protective_orders=(filled,),
                recent_orders=(filled,),
            ),
            observed_at=NOW,
        )
        == ()
    )

    assert journal.observations == [_entry(plan), accepted, _entry(plan), filled]
    assert events[-1] == f"observe:{filled.client_order_id}:filled"


def test_complete_typed_fills_are_journaled_after_their_orders() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, journal, _ = _workflow(events)
    entry = _entry(plan)
    fill = _fill(entry)

    assert (
        workflow.record_broker_observations(
            broker_snapshot=_snapshot(
                entry_order=entry,
                recent_orders=(entry,),
                recent_fills=(fill,),
            ),
            observed_at=NOW,
        )
        == ()
    )

    assert journal.fill_observations == [fill]
    assert events[-1] == "observe-fill:fill-1"


def test_unowned_or_conflicting_fill_snapshot_never_reaches_journal() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, journal, _ = _workflow(events)
    entry = _entry(plan)
    unowned = replace(_fill(entry), broker_order_id="unknown")
    conflicting = replace(_fill(entry), price=Decimal("98"))

    assert workflow.record_broker_observations(
        broker_snapshot=_snapshot(
            entry_order=entry,
            recent_orders=(entry,),
            recent_fills=(unowned,),
        ),
        observed_at=NOW,
    ) == ("EXIT_BROKER_FILL_SNAPSHOT_INVALID",)
    assert workflow.record_broker_observations(
        broker_snapshot=_snapshot(
            entry_order=entry,
            recent_orders=(entry,),
            recent_fills=(_fill(entry), conflicting),
        ),
        observed_at=NOW,
    ) == ("EXIT_BROKER_FILL_IDENTITY_CONFLICT",)
    assert journal.fill_observations == []


def test_ps_025_incomplete_or_conflicting_observations_never_reach_journal() -> None:
    events: list[str] = []
    workflow, journal, _ = _workflow(events)
    order = _protective()
    conflict = replace(order, quantity=Decimal("4"))

    assert workflow.record_broker_observations(
        broker_snapshot=_snapshot(complete=False), observed_at=NOW
    ) == ("EXIT_BROKER_OBSERVATION_SNAPSHOT_INCOMPLETE",)
    assert workflow.record_broker_observations(
        broker_snapshot=_snapshot(protective_orders=(order,), recent_orders=(conflict,)),
        observed_at=NOW,
    ) == ("EXIT_BROKER_OBSERVATION_IDENTITY_CONFLICT",)
    assert journal.observations == []


def test_ps_032_unknown_terminal_order_fails_the_journal_ownership_gate() -> None:
    class OwnershipJournal(FakeJournal):
        def record_broker_observation(self, **values: object) -> None:
            order = values["broker_order"]
            assert isinstance(order, AlpacaPaperOrder)
            if order.client_order_id == "manual-order":
                raise RuntimeError("no matching immutable Paper intent")
            super().record_broker_observation(**values)

    plan = _plan()
    events: list[str] = []
    journal = OwnershipJournal(events)
    workflow = PaperExitApplicationWorkflow(journal=journal, broker=FakeBroker(events))
    manual = replace(
        _protective(status="canceled"),
        broker_order_id="manual-terminal-order",
        client_order_id="manual-order",
        filled_quantity=Decimal("0"),
    )

    assert workflow.record_broker_observations(
        broker_snapshot=_snapshot(
            entry_order=_entry(plan),
            recent_orders=(manual,),
        ),
        observed_at=NOW,
    ) == ("EXIT_BROKER_OBSERVATION_JOURNAL_FAILED",)


def test_dispatch_identity_requires_a_canonical_uuid_string() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, journal, _ = _workflow(events)
    result = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan),
        transition=_transition(plan),
        broker_snapshot=_snapshot(),
        gates=PaperExitApplicationGates(),
        now=NOW,
    )
    assert result.status is ExitApplicationStatus.BLOCKED

    dispatch = journal.last_dispatches[0]
    with pytest.raises(ValueError, match="canonical UUID"):
        replace(dispatch, dispatch_id=f"{{{dispatch.dispatch_id}}}")


def test_disabled_by_default_gates_journals_but_makes_no_broker_call() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, _, broker = _workflow(events)

    result = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan),
        transition=_transition(plan),
        broker_snapshot=_snapshot(),
        gates=PaperExitApplicationGates(),
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.BLOCKED
    assert events == ["journal:3"]
    assert broker.submissions == []
    assert broker.cancel_calls == []


def test_protection_is_confirmed_canceled_then_restored_before_market_reduction() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    old_stop = _protective(quantity=5)
    broker.canceled_orders[old_stop.broker_order_id] = old_stop

    result = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan),
        transition=_transition(plan),
        broker_snapshot=_snapshot(protective_orders=(old_stop,)),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.APPLIED
    assert result.broker_calls == 4
    assert events.index("journal:3") < events.index(f"sent:{uuid.UUID(int=1)}")
    assert events.index(f"cancel:{STOP_ONE_ID}") < events.index(f"get:{STOP_ONE_ID}")
    assert events.index(f"get:{STOP_ONE_ID}") < events.index("submit:stop:3")
    assert events.index("submit:stop:3") < events.index("submit:market:2")
    assert [request.quantity for request in broker.submissions] == [3, 2]
    assert broker.submissions[0].time_in_force is PaperTimeInForce.GTC
    assert broker.submissions[1].time_in_force is PaperTimeInForce.DAY
    assert all(request.side is PaperOrderSide.SELL for request in broker.submissions)


def test_exact_protective_slice_avoids_unnecessary_replacement() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    two = _protective(quantity=2)
    three = _protective(
        broker_id=STOP_TWO_ID,
        client_id="sta-v1-old-stop-two",
        quantity=3,
    )
    broker.canceled_orders[two.broker_order_id] = two

    result = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan),
        transition=_transition(plan),
        broker_snapshot=_snapshot(protective_orders=(three, two)),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.APPLIED
    assert broker.cancel_calls == [STOP_ONE_ID]
    assert [request.order_type for request in broker.submissions] == [PaperOrderType.MARKET]
    assert result.broker_calls == 3


def test_runner_stop_replacement_cancels_old_stop_before_new_stop_only() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    old_stop = _protective(quantity=5)
    broker.canceled_orders[old_stop.broker_order_id] = old_stop

    result = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan, phase=PaperExitPhase.RUNNER),
        transition=_transition(
            plan,
            kind=PaperExitCommandKind.RAISE_RUNNER_STOP,
            quantity=5,
            release=5,
            stop_price=Decimal("100"),
        ),
        broker_snapshot=_snapshot(protective_orders=(old_stop,)),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.APPLIED
    assert events.index(f"get:{STOP_ONE_ID}") < events.index("submit:stop:5")
    assert [request.order_type for request in broker.submissions] == [PaperOrderType.STOP]
    assert broker.submissions[0].stop_price == Decimal("100")


def test_rejected_runner_stop_recovers_with_journaled_emergency_market_exit() -> None:
    plan = _plan()
    transition = _transition(
        plan,
        kind=PaperExitCommandKind.RAISE_RUNNER_STOP,
        quantity=5,
        release=5,
        stop_price=Decimal("100"),
    )
    setup_events: list[str] = []
    workflow, journal, broker = _workflow(setup_events)
    initial = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan, phase=PaperExitPhase.RUNNER),
        transition=transition,
        broker_snapshot=_snapshot(),
        gates=PaperExitApplicationGates(),
        now=NOW,
    )
    assert initial.status is ExitApplicationStatus.BLOCKED
    cancel, replacement = journal.last_dispatches
    recovered_chain = (
        replace(cancel, should_dispatch=False, requires_lookup=False),
        replacement,
    )
    recovery_now = NOW + timedelta(seconds=1)
    broker.reject_stop = True

    result = workflow.recover(
        plan=plan,
        previous_exit=_previous(plan, phase=PaperExitPhase.RUNNER),
        transition=transition,
        dispatches=recovered_chain,
        broker_snapshot=_snapshot(
            protective_orders=(),
            open_sells=0,
            available=5,
            observed_at=recovery_now,
        ),
        gates=OPEN_GATES,
        now=recovery_now,
    )

    assert result.status is ExitApplicationStatus.APPLIED
    assert result.exit.phase is PaperExitPhase.FULL_EXIT_PENDING
    assert result.exit.pending_full_exit_kind is PaperExitCommandKind.EMERGENCY_EXIT
    assert result.discrepancy_codes == ("PROTECTIVE_REPLACEMENT_FAILED_EMERGENCY_EXIT",)
    assert [request.order_type for request in broker.submissions] == [
        PaperOrderType.STOP,
        PaperOrderType.MARKET,
    ]
    assert setup_events.index("submit:stop:5") < setup_events.index("journal:1")
    assert setup_events.index("journal:1") < setup_events.index("submit:market:5")


def test_cancel_ack_and_replacement_rejection_exits_in_the_same_apply_cycle() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    old_stop = _protective(quantity=5)
    broker.canceled_orders[old_stop.broker_order_id] = old_stop
    broker.reject_stop = True
    previous = replace(
        _previous(plan, phase=PaperExitPhase.RUNNER),
        last_observed_at=NOW - timedelta(seconds=1),
    )
    transition = _transition(
        plan,
        kind=PaperExitCommandKind.RAISE_RUNNER_STOP,
        quantity=5,
        release=5,
        stop_price=Decimal("100"),
    )
    transition = replace(
        transition,
        exit=replace(transition.exit, last_observed_at=NOW),
    )

    result = workflow.apply(
        plan=plan,
        previous_exit=previous,
        transition=transition,
        broker_snapshot=_snapshot(protective_orders=(old_stop,)),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.APPLIED
    assert result.exit.phase is PaperExitPhase.FULL_EXIT_PENDING
    assert [request.order_type for request in broker.submissions] == [
        PaperOrderType.STOP,
        PaperOrderType.MARKET,
    ]
    assert events.index(f"get:{STOP_ONE_ID}") < events.index("submit:stop:5")
    assert events.index("submit:stop:5") < events.index("journal:1")
    assert events.index("journal:1") < events.index("submit:market:5")


def test_ambiguous_replacement_with_lookup_timeout_stays_pending_without_sell() -> None:
    plan = _plan()
    transition = _transition(
        plan,
        kind=PaperExitCommandKind.RAISE_RUNNER_STOP,
        quantity=5,
        release=5,
        stop_price=Decimal("100"),
    )
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    old_stop = _protective(quantity=5)
    broker.canceled_orders[old_stop.broker_order_id] = old_stop
    broker.ambiguous_stop = True
    broker.lookup_error.add(transition.commands[0].command_id)

    result = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan, phase=PaperExitPhase.RUNNER),
        transition=transition,
        broker_snapshot=_snapshot(protective_orders=(old_stop,)),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.exit.phase is PaperExitPhase.RUNNER_STOP_PENDING
    assert result.discrepancy_codes == ("EXIT_SUBMISSION_LOOKUP_UNKNOWN",)
    assert [request.order_type for request in broker.submissions] == [PaperOrderType.STOP]
    assert "submit:market:5" not in events


def test_ambiguous_replacement_lookup_404_waits_for_fresh_snapshot_then_exits() -> None:
    plan = _plan()
    transition = _transition(
        plan,
        kind=PaperExitCommandKind.RAISE_RUNNER_STOP,
        quantity=5,
        release=5,
        stop_price=Decimal("100"),
    )
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    old_stop = _protective(quantity=5)
    broker.canceled_orders[old_stop.broker_order_id] = old_stop
    broker.ambiguous_stop = True
    broker.lookup_not_found.add(transition.commands[0].command_id)

    first = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan, phase=PaperExitPhase.RUNNER),
        transition=transition,
        broker_snapshot=_snapshot(protective_orders=(old_stop,)),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert first.status is ExitApplicationStatus.BLOCKED
    assert first.exit.phase is PaperExitPhase.RUNNER_STOP_PENDING
    assert ExitDispatchOutcome.LOOKUP_CONFIRMED_ABSENT in journal.outcomes
    assert [request.order_type for request in broker.submissions] == [PaperOrderType.STOP]
    cancel, replacement = journal.last_dispatches
    recovery_now = NOW + timedelta(seconds=1)

    result = workflow.recover(
        plan=plan,
        previous_exit=_previous(plan, phase=PaperExitPhase.RUNNER),
        transition=transition,
        dispatches=(
            replace(cancel, should_dispatch=False, requires_lookup=False),
            replace(replacement, should_dispatch=False, requires_lookup=True),
        ),
        broker_snapshot=_snapshot(
            protective_orders=(),
            open_sells=0,
            available=5,
            observed_at=recovery_now,
        ),
        gates=OPEN_GATES,
        now=recovery_now,
    )

    assert result.status is ExitApplicationStatus.APPLIED
    assert [request.order_type for request in broker.submissions] == [
        PaperOrderType.STOP,
        PaperOrderType.MARKET,
    ]
    assert events.count("submit:market:5") == 1


def test_replacement_lookup_404_triggers_one_journaled_emergency_exit() -> None:
    plan = _plan()
    transition = _transition(
        plan,
        kind=PaperExitCommandKind.RAISE_RUNNER_STOP,
        quantity=5,
        release=5,
        stop_price=Decimal("100"),
    )
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    workflow.apply(
        plan=plan,
        previous_exit=_previous(plan, phase=PaperExitPhase.RUNNER),
        transition=transition,
        broker_snapshot=_snapshot(),
        gates=PaperExitApplicationGates(),
        now=NOW,
    )
    cancel, replacement = journal.last_dispatches
    recovered_chain = (
        replace(cancel, should_dispatch=False, requires_lookup=False),
        replace(replacement, should_dispatch=False, requires_lookup=True),
    )
    broker.lookup_not_found.add(replacement.action.action_id)
    recovery_now = NOW + timedelta(seconds=1)

    result = workflow.recover(
        plan=plan,
        previous_exit=_previous(plan, phase=PaperExitPhase.RUNNER),
        transition=transition,
        dispatches=recovered_chain,
        broker_snapshot=_snapshot(
            protective_orders=(),
            open_sells=0,
            available=5,
            observed_at=recovery_now,
        ),
        gates=OPEN_GATES,
        now=recovery_now,
    )

    assert result.status is ExitApplicationStatus.APPLIED
    assert ExitDispatchOutcome.LOOKUP_CONFIRMED_ABSENT in journal.outcomes
    assert [request.order_type for request in broker.submissions] == [PaperOrderType.MARKET]
    assert events.count("submit:market:5") == 1


def test_replacement_lookup_eventually_confirms_stop_without_double_sell() -> None:
    plan = _plan()
    transition = _transition(
        plan,
        kind=PaperExitCommandKind.RAISE_RUNNER_STOP,
        quantity=5,
        release=5,
        stop_price=Decimal("100"),
    )
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    workflow.apply(
        plan=plan,
        previous_exit=_previous(plan, phase=PaperExitPhase.RUNNER),
        transition=transition,
        broker_snapshot=_snapshot(),
        gates=PaperExitApplicationGates(),
        now=NOW,
    )
    cancel, replacement = journal.last_dispatches
    request = replacement.action.request
    assert request is not None
    confirmed = _submitted(request)
    broker.lookup_orders[replacement.action.action_id] = confirmed
    recovery_now = NOW + timedelta(seconds=1)

    result = workflow.recover(
        plan=plan,
        previous_exit=_previous(plan, phase=PaperExitPhase.RUNNER),
        transition=transition,
        dispatches=(
            replace(cancel, should_dispatch=False, requires_lookup=False),
            replace(replacement, should_dispatch=False, requires_lookup=True),
        ),
        broker_snapshot=_snapshot(
            protective_orders=(confirmed,),
            open_sells=5,
            available=0,
            observed_at=recovery_now,
        ),
        gates=OPEN_GATES,
        now=recovery_now,
    )

    assert result.status is ExitApplicationStatus.APPLIED
    assert ExitDispatchOutcome.LOOKUP_ACKNOWLEDGED in journal.outcomes
    assert broker.submissions == []
    assert "submit:market:5" not in events


def test_crash_after_cancel_recovers_absent_cancel_then_submits_replacement() -> None:
    plan = _plan()
    transition = _transition(
        plan,
        kind=PaperExitCommandKind.RAISE_RUNNER_STOP,
        quantity=5,
        release=5,
        stop_price=Decimal("100"),
    )
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    workflow.apply(
        plan=plan,
        previous_exit=_previous(plan, phase=PaperExitPhase.RUNNER),
        transition=transition,
        broker_snapshot=_snapshot(),
        gates=PaperExitApplicationGates(),
        now=NOW,
    )
    cancel, replacement = journal.last_dispatches
    broker.get_not_found.add(STOP_ONE_ID)
    recovery_now = NOW + timedelta(seconds=1)

    result = workflow.recover(
        plan=plan,
        previous_exit=_previous(plan, phase=PaperExitPhase.RUNNER),
        transition=transition,
        dispatches=(
            replace(cancel, should_dispatch=False, requires_lookup=True),
            replacement,
        ),
        broker_snapshot=_snapshot(
            protective_orders=(),
            open_sells=0,
            available=5,
            observed_at=recovery_now,
        ),
        gates=OPEN_GATES,
        now=recovery_now,
    )

    assert result.status is ExitApplicationStatus.APPLIED
    assert ExitDispatchOutcome.LOOKUP_CONFIRMED_ABSENT in journal.outcomes
    assert broker.cancel_calls == []
    assert [request.order_type for request in broker.submissions] == [PaperOrderType.STOP]
    assert events.index(f"get:{STOP_ONE_ID}") < events.index("submit:stop:5")


def test_emergency_exit_can_sell_a_fully_available_unprotected_position() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, _, broker = _workflow(events)

    result = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan),
        transition=_transition(
            plan,
            kind=PaperExitCommandKind.EMERGENCY_EXIT,
            quantity=5,
            release=0,
        ),
        broker_snapshot=_snapshot(
            protective_orders=(),
            open_sells=0,
            available=5,
        ),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.APPLIED
    assert broker.cancel_calls == []
    assert [request.order_type for request in broker.submissions] == [PaperOrderType.MARKET]


def test_protective_fill_during_cancel_quarantines_before_replacement_or_sell() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    old_stop = _protective(quantity=5)
    broker.canceled_orders[old_stop.broker_order_id] = old_stop
    broker.cancel_confirmation_filled = Decimal(1)

    result = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan),
        transition=_transition(plan),
        broker_snapshot=_snapshot(protective_orders=(old_stop,)),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.QUARANTINED
    assert result.discrepancy_codes == ("EXIT_CANCEL_IDENTITY_MISMATCH",)
    assert broker.submissions == []


def test_ambiguous_market_post_is_looked_up_once_and_never_reposted() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    two = _protective(quantity=2)
    three = _protective(
        broker_id=STOP_TWO_ID,
        client_id="sta-v1-old-stop-two",
        quantity=3,
    )
    broker.canceled_orders[two.broker_order_id] = two
    transition = _transition(plan)
    command = transition.commands[0]
    market_request = PaperOrderRequest(
        symbol=plan.symbol,
        quantity=2,
        side=PaperOrderSide.SELL,
        order_type=PaperOrderType.MARKET,
        time_in_force=PaperTimeInForce.DAY,
        idempotency_key=command.idempotency_key,
    )
    broker.lookup_orders[command.command_id] = _submitted(market_request)
    broker.ambiguous_market = True

    result = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan),
        transition=transition,
        broker_snapshot=_snapshot(protective_orders=(two, three)),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.APPLIED
    assert len(broker.submissions) == 1
    assert events.count("submit:market:2") == 1
    assert events.count(f"lookup:{command.command_id}") == 1
    assert ExitDispatchOutcome.UNKNOWN in journal.outcomes
    assert ExitDispatchOutcome.LOOKUP_ACKNOWLEDGED in journal.outcomes


def test_ambiguous_cancel_is_confirmed_by_get_before_sell_and_not_replayed() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    two = _protective(quantity=2)
    three = _protective(
        broker_id=STOP_TWO_ID,
        client_id="sta-v1-old-stop-two",
        quantity=3,
    )
    broker.canceled_orders[two.broker_order_id] = two
    broker.cancel_error = True

    result = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan),
        transition=_transition(plan),
        broker_snapshot=_snapshot(protective_orders=(two, three)),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.APPLIED
    assert broker.cancel_calls == [STOP_ONE_ID]
    assert events.count(f"get:{STOP_ONE_ID}") == 1
    assert events.count("submit:market:2") == 1
    assert journal.outcomes[:2] == [
        ExitDispatchOutcome.UNKNOWN,
        ExitDispatchOutcome.LOOKUP_ACKNOWLEDGED,
    ]


def test_persisted_sent_actions_recover_by_get_only() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, _, broker = _workflow(events, lookup_only=True)
    old_stop = _protective(quantity=5)
    broker.canceled_orders[old_stop.broker_order_id] = old_stop
    transition = _transition(plan)
    command = transition.commands[0]
    residual_key = ":".join(
        (
            command.idempotency_key,
            "restore-protection",
            old_stop.client_order_id,
            "3",
            "90",
        )
    )
    residual_request = PaperOrderRequest(
        symbol=plan.symbol,
        quantity=3,
        side=PaperOrderSide.SELL,
        order_type=PaperOrderType.STOP,
        time_in_force=PaperTimeInForce.GTC,
        idempotency_key=residual_key,
        stop_price=Decimal("90"),
    )
    market_request = PaperOrderRequest(
        symbol=plan.symbol,
        quantity=2,
        side=PaperOrderSide.SELL,
        order_type=PaperOrderType.MARKET,
        time_in_force=PaperTimeInForce.DAY,
        idempotency_key=command.idempotency_key,
    )
    broker.lookup_orders[client_order_id_for(residual_key)] = _submitted(residual_request)
    broker.lookup_orders[command.command_id] = _submitted(market_request)

    result = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan),
        transition=transition,
        broker_snapshot=_snapshot(protective_orders=(old_stop,)),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.APPLIED
    assert broker.cancel_calls == []
    assert broker.submissions == []
    assert not any(event.startswith("sent:") for event in events)
    assert result.broker_calls == 3


def test_recovery_preserves_completed_lookup_and_new_action_order() -> None:
    plan = _plan()
    transition = _transition(plan)
    setup_events: list[str] = []
    workflow, journal, broker = _workflow(setup_events)
    initial = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan),
        transition=transition,
        broker_snapshot=_snapshot(),
        gates=PaperExitApplicationGates(),
        now=NOW,
    )
    assert initial.status is ExitApplicationStatus.BLOCKED
    cancel, residual, market = journal.last_dispatches
    recovered_chain = (
        replace(cancel, should_dispatch=False, requires_lookup=False),
        replace(residual, should_dispatch=False, requires_lookup=True),
        replace(market, should_dispatch=True, requires_lookup=False),
    )
    residual_request = residual.action.request
    assert residual_request is not None
    observed_residual = _submitted(residual_request)
    broker.lookup_orders[residual.action.action_id] = observed_residual
    events: list[str] = []
    broker.events = events
    journal.events = events

    result = workflow.recover(
        plan=plan,
        previous_exit=_previous(plan),
        transition=transition,
        dispatches=recovered_chain,
        broker_snapshot=_snapshot(
            protective_orders=(observed_residual,),
            open_sells=3,
            available=2,
        ),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.APPLIED
    assert broker.cancel_calls == []
    assert [request.order_type for request in broker.submissions] == [PaperOrderType.MARKET]
    assert events.index(f"lookup:{residual.action.action_id}") < events.index("submit:market:2")


def test_recovery_accepts_a_completed_chain_after_broker_position_changed() -> None:
    plan = _plan()
    transition = _transition(plan)
    setup_events: list[str] = []
    workflow, journal, broker = _workflow(setup_events)
    initial = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan),
        transition=transition,
        broker_snapshot=_snapshot(),
        gates=PaperExitApplicationGates(),
        now=NOW,
    )
    assert initial.status is ExitApplicationStatus.BLOCKED
    completed_chain = tuple(
        replace(item, should_dispatch=False, requires_lookup=False)
        for item in journal.last_dispatches
    )
    events: list[str] = []
    broker.events = events
    journal.events = events

    result = workflow.recover(
        plan=plan,
        previous_exit=_previous(plan),
        transition=transition,
        dispatches=completed_chain,
        broker_snapshot=_snapshot(
            protective_orders=(),
            open_sells=0,
            available=0,
            position=0,
            regular_session_open=False,
        ),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.APPLIED
    assert result.broker_calls == 0
    assert events == []


def test_previous_exit_mismatch_quarantines_before_journaled_actions() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    wrong_previous = replace(_previous(plan), plan_decision_hash="d" * 64)

    result = workflow.apply(
        plan=plan,
        previous_exit=wrong_previous,
        transition=_transition(plan),
        broker_snapshot=_snapshot(),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.QUARANTINED
    assert result.discrepancy_codes == ("EXIT_PREDECESSOR_BINDING_MISMATCH",)
    assert events == ["journal:0"]
    assert broker.cancel_calls == []
    assert broker.submissions == []


def test_nonterminal_cancel_stays_pending_and_blocks_later_sell() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, _, broker = _workflow(events, lookup_only=True)
    old_stop = _protective(quantity=5)
    broker.canceled_orders[old_stop.broker_order_id] = old_stop
    broker.cancel_confirmation_status = "new"

    result = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan),
        transition=_transition(plan),
        broker_snapshot=_snapshot(protective_orders=(old_stop,)),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == ("EXIT_CANCEL_NOT_TERMINAL",)
    assert broker.cancel_calls == []
    assert broker.submissions == []
    assert events.count("journal:0") == 0


def test_entry_remainder_cancel_is_journaled_and_confirmed_without_sell() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    entry = _entry(plan)
    broker.canceled_orders[ENTRY_ID] = entry
    transition = _transition(
        plan,
        kind=PaperExitCommandKind.CANCEL_ENTRY_REMAINDER,
        quantity=3,
        release=0,
        maximum_aggregate=2,
    )

    result = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan, phase=PaperExitPhase.AWAITING_ENTRY_TERMINAL),
        transition=transition,
        broker_snapshot=_snapshot(
            entry_order=entry,
            position=2,
            open_sells=2,
            protective_orders=(_protective(quantity=2),),
        ),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.APPLIED
    assert broker.cancel_calls == [ENTRY_ID]
    assert broker.submissions == []
    assert result.broker_calls == 2


def test_stale_incomplete_or_mismatched_facts_quarantine_before_broker() -> None:
    plan = _plan()
    cases = (
        _snapshot(complete=False),
        _snapshot(observed_at=NOW - timedelta(seconds=6)),
        replace(_snapshot(), symbol="MSFT"),
        _snapshot(protective_orders=(), open_sells=5),
        _snapshot(protective_orders=(_protective(status="unknown"),)),
    )
    for snapshot in cases:
        events: list[str] = []
        workflow, _, broker = _workflow(events)
        result = workflow.apply(
            plan=plan,
            previous_exit=_previous(plan),
            transition=_transition(plan),
            broker_snapshot=snapshot,
            gates=OPEN_GATES,
            now=NOW,
        )
        assert result.status is ExitApplicationStatus.QUARANTINED
        assert broker.cancel_calls == []
        assert broker.submissions == []
        assert events == ["journal:0"]


def test_journal_action_mismatch_quarantines_before_sent_boundary() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, _, broker = _workflow(events, mismatch=True)

    result = workflow.apply(
        plan=plan,
        previous_exit=_previous(plan),
        transition=_transition(plan),
        broker_snapshot=_snapshot(),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.QUARANTINED
    assert result.discrepancy_codes == ("JOURNALED_EXIT_ACTION_MISMATCH",)
    assert not any(event.startswith("sent:") for event in events)
    assert broker.cancel_calls == []
    assert broker.submissions == []


def _stamped_first_reduction(plan: PaperTradePlan) -> PaperExit:
    return replace(_transition(plan).exit, last_observed_at=NOW - timedelta(seconds=40))


def test_ps_078_unrecordable_state_machine_quarantine_is_blocked_not_journaled() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, _, broker = _workflow(events)
    previous = _stamped_first_reduction(plan)
    # The state machine quarantines without advancing the observation time.
    quarantined = replace(
        previous,
        phase=PaperExitPhase.QUARANTINED,
        discrepancy_codes=("UNPROTECTED_POSITION",),
    )

    result = workflow.apply(
        plan=plan,
        previous_exit=previous,
        transition=PaperExitTransition(quarantined, discrepancy_codes=("UNPROTECTED_POSITION",)),
        broker_snapshot=_snapshot(protective_orders=(_protective(quantity=3),)),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.exit == previous
    assert result.broker_calls == 0
    assert "UNPROTECTED_POSITION" in result.discrepancy_codes
    assert "EXIT_TRANSITION_NOT_ACTIONABLE" in result.discrepancy_codes
    assert result.discrepancy_codes[-1] == "EXIT_DISCREPANCY_NOT_RECORDED"
    assert events == []  # Nothing journaled, nothing sent to the broker.
    assert broker.submissions == [] and broker.cancel_calls == []


def test_ps_078_quarantine_with_a_newer_observation_is_still_journaled() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, _, _ = _workflow(events)
    previous = _stamped_first_reduction(plan)
    quarantined = replace(
        previous,
        phase=PaperExitPhase.QUARANTINED,
        discrepancy_codes=("FIRST_REDUCTION_POSITION_MISMATCH",),
        last_observed_at=NOW,
    )

    result = workflow.apply(
        plan=plan,
        previous_exit=previous,
        transition=PaperExitTransition(
            quarantined, discrepancy_codes=("FIRST_REDUCTION_POSITION_MISMATCH",)
        ),
        broker_snapshot=_snapshot(),
        gates=OPEN_GATES,
        now=NOW,
    )

    assert result.status is ExitApplicationStatus.QUARANTINED
    assert result.exit.phase is PaperExitPhase.QUARANTINED
    assert events == ["journal:0"]


def test_ps_083_fake_journal_rejects_a_non_advancing_quarantine() -> None:
    plan = _plan()
    journal = FakeJournal([])
    stamped = replace(_transition(plan).exit, last_observed_at=NOW)
    journal.journal_transition(
        plan=plan, transition=PaperExitTransition(stamped), actions=(), recorded_at=NOW,
    )
    quarantined = replace(stamped, phase=PaperExitPhase.QUARANTINED)
    with pytest.raises(PersistenceConflict, match="advance monotonically"):
        journal.journal_transition(
            plan=plan,
            transition=PaperExitTransition(quarantined, discrepancy_codes=("X",)),
            actions=(),
            recorded_at=NOW,
        )


def test_ps_083_post_dispatch_discrepancy_on_journaled_exit_blocks_instead_of_failing() -> None:
    """A cancel-identity mismatch after the stamped transition was journaled."""
    plan = _plan()
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    previous = _stamped_first_reduction(plan)
    journal.latest = previous
    transition = _transition(plan)
    transition = replace(transition, exit=replace(transition.exit, last_observed_at=NOW))
    old_stop = _protective(quantity=5)
    broker.canceled_orders[old_stop.broker_order_id] = old_stop
    broker.cancel_confirmation_filled = Decimal(1)

    result = workflow.apply(
        plan=plan,
        previous_exit=previous,
        transition=transition,
        broker_snapshot=_snapshot(protective_orders=(old_stop,)),
        gates=OPEN_GATES,
        now=NOW,
    )

    # Before PS-083 this re-quarantined the journaled exit with the same
    # observation time; the journal (and now the fake) raised PersistenceConflict.
    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == (
        "EXIT_CANCEL_IDENTITY_MISMATCH",
        "EXIT_DISCREPANCY_NOT_RECORDED",
    )
    assert result.exit == transition.exit
    assert journal.latest == transition.exit  # Only the original transition.
    assert len([event for event in events if event.startswith("journal:")]) == 1
    assert broker.submissions == []


def test_ps_086_unrecorded_discrepancy_is_audited_once_per_plan_codes_and_observation() -> None:
    plan = _plan()
    events: list[str] = []
    workflow, journal, broker = _workflow(events)
    previous = _stamped_first_reduction(plan)
    quarantined = replace(
        previous, phase=PaperExitPhase.QUARANTINED, discrepancy_codes=("UNPROTECTED_POSITION",)
    )
    transition = PaperExitTransition(quarantined, discrepancy_codes=("UNPROTECTED_POSITION",))

    for _ in range(3):  # Three worker cycles repeat the same non-advancing quarantine.
        result = workflow.apply(
            plan=plan,
            previous_exit=previous,
            transition=transition,
            broker_snapshot=_snapshot(protective_orders=(_protective(quantity=3),)),
            gates=OPEN_GATES,
            now=NOW,
        )
        assert result.status is ExitApplicationStatus.BLOCKED
        assert "EXIT_DISCREPANCY_AUDIT_FAILED" not in result.discrepancy_codes

    assert journal.unrecorded_audits == [
        (
            plan.decision_hash,
            (
                "EXIT_PREDECESSOR_OBSERVATION_NOT_ADVANCED",
                "EXIT_TRANSITION_NOT_ACTIONABLE",
                "UNPROTECTED_POSITION",
            ),
            previous.last_observed_at,
        )
    ]
    assert events == [] and broker.submissions == [] and broker.cancel_calls == []

    journal.audit_available = False
    result = workflow.apply(
        plan=plan,
        previous_exit=previous,
        transition=transition,
        broker_snapshot=_snapshot(protective_orders=(_protective(quantity=3),)),
        gates=OPEN_GATES,
        now=NOW,
    )
    # A failed audit write never fails the cycle; it is named and stays blocked.
    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.exit == previous
    assert result.discrepancy_codes[-2:] == (
        "EXIT_DISCREPANCY_NOT_RECORDED",
        "EXIT_DISCREPANCY_AUDIT_FAILED",
    )
