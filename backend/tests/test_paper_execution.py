from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from swing_trading_assistant.execution import (
    ActivationObservation,
    ApprovalStatus,
    BrokerOrderObservation,
    BrokerOrderStatus,
    CommandKind,
    EligibilityOutcome,
    ExecutionApproval,
    PaperExecutionGates,
    PaperExecutionState,
    apply_broker_observation,
    build_review_report,
    check_plan_eligibility,
    confirm_protection,
    engage_kill_switch,
    mark_submission_uncertain,
    new_paper_execution,
    reconcile_execution,
    request_submission,
)
from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.planning import PortfolioSnapshot, build_paper_trade_plan
from swing_trading_assistant.strategy.champion_v1 import Regime, SignalCandidate

NOW = datetime(2025, 3, 10, 14, 0, tzinfo=UTC)


def _plan():
    candidate = SignalCandidate(
        pivot_session=date(2025, 3, 6),
        signal_session=date(2025, 3, 7),
        pivot_high=Decimal("100"),
        pullback_low=Decimal("95"),
        pullback_depth=Decimal("0.05"),
        atr14=Decimal("2"),
        confirmation_count=3,
        confirmation_predicates=(True, True, True),
        entry_trigger=Decimal("99.01"),
        maximum_entry=Decimal("100.00"),
        initial_stop=Decimal("94.50"),
    )
    sessions = (
        MarketSession(
            date(2025, 3, 10),
            datetime(2025, 3, 10, 13, 30, tzinfo=UTC),
            datetime(2025, 3, 10, 20, 0, tzinfo=UTC),
        ),
        MarketSession(
            date(2025, 3, 11),
            datetime(2025, 3, 11, 13, 30, tzinfo=UTC),
            datetime(2025, 3, 11, 20, 0, tzinfo=UTC),
        ),
    )
    plan = build_paper_trade_plan(
        symbol="TEST",
        candidate=candidate,
        regime=Regime.GREEN,
        portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
        activation_sessions=sessions,
    )
    assert plan is not None
    return plan


def _open_gates(**changes: bool) -> PaperExecutionGates:
    values = {
        "provider_connectivity_enabled": True,
        "paper_order_submission_enabled": True,
        "data_eligible": True,
        "event_eligible": True,
        "research_eligible": True,
        "cash_eligible": True,
        "exposure_eligible": True,
        "broker_policy_eligible": True,
        "reconciliation_clean": True,
    }
    values.update(changes)
    return PaperExecutionGates(**values)


def _observation(**changes: object) -> ActivationObservation:
    values: dict[str, object] = {
        "source": "ALPACA_MARKET_DATA",
        "symbol": "TEST",
        "feed": "iex",
        "observed_at": NOW,
        "last_trade": Decimal("99.50"),
        "bid": Decimal("99.45"),
        "ask": Decimal("99.55"),
        "last_trade_at": NOW - timedelta(seconds=1),
        "quote_at": NOW - timedelta(seconds=1),
        "regular_session_open": True,
        "quote_conditions": ("R",),
        "trade_conditions": ("@",),
    }
    values.update(changes)
    return ActivationObservation(**values)  # type: ignore[arg-type]


def _review(plan, execution, **changes: object):
    values = {
        "plan": plan,
        "execution": execution,
        "gates": _open_gates(),
        "approval": ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        "observation": _observation(),
        "now": NOW,
    }
    values.update(changes)
    return check_plan_eligibility(**values)  # type: ignore[arg-type]


def _broker_observation(execution, **changes: object) -> BrokerOrderObservation:
    values: dict[str, object] = {
        "broker_order_id": "paper-order-1",
        "client_order_id": execution.client_order_id,
        "symbol": "TEST",
        "side": "BUY",
        "requested_quantity": execution.requested_quantity,
        "limit_price": Decimal("100.00"),
        "status": BrokerOrderStatus.NEW,
        "cumulative_filled_quantity": 0,
        "observed_at": NOW + timedelta(seconds=1),
    }
    values.update(changes)
    return BrokerOrderObservation(**values)  # type: ignore[arg-type]


def _submitted():
    plan = _plan()
    execution = new_paper_execution(plan)
    requested = request_submission(execution, plan, _review(plan, execution)).execution
    submitted = apply_broker_observation(
        requested, plan, _broker_observation(requested)
    ).execution
    return plan, submitted


def test_default_gates_fail_closed_and_disabled_submission_only_blocks() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    default_review = _review(plan, execution, gates=PaperExecutionGates())
    assert default_review.outcome is EligibilityOutcome.CANCEL_PERMANENTLY
    assert "DATA_ELIGIBLE_FAILED" in default_review.reasons

    disabled_review = _review(
        plan,
        execution,
        gates=_open_gates(
            provider_connectivity_enabled=False,
            paper_order_submission_enabled=False,
        ),
    )
    assert disabled_review.outcome is EligibilityOutcome.BLOCKED
    assert disabled_review.reasons == (
        "PROVIDER_CONNECTIVITY_DISABLED",
        "PAPER_ORDER_SUBMISSION_DISABLED",
    )


def test_approval_is_bound_to_the_immutable_plan_hash() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    review = _review(
        plan,
        execution,
        approval=ExecutionApproval(ApprovalStatus.APPROVED, "wrong-plan-hash"),
    )
    assert review.outcome is EligibilityOutcome.CANCEL_PERMANENTLY
    assert review.reasons == ("APPROVAL_PLAN_HASH_MISMATCH",)


def test_wide_mrk_quote_cannot_permanently_cancel_an_untriggered_setup() -> None:
    """PS-059: an ask-only anomaly must not retire an otherwise valid setup."""
    plan = replace(
        _plan(), symbol="MRK", entry_trigger=Decimal("149.61"),
        maximum_entry=Decimal("151.42"), initial_stop=Decimal("145.28"),
        pullback_low=Decimal("146.281"),
    )
    execution = new_paper_execution(plan)
    review = _review(plan, execution, observation=_observation(
        symbol="MRK", bid=Decimal("143.15"), ask=Decimal("153.77"),
        last_trade=Decimal("148.565"),
    ))
    assert review.outcome is EligibilityOutcome.WAIT
    assert review.reasons == ("SPREAD_TOO_WIDE",)
    assert request_submission(execution, plan, review).commands == ()

    recovered = _review(plan, execution, observation=_observation(
        symbol="MRK", bid=Decimal("149.65"), ask=Decimal("149.70"),
        last_trade=Decimal("149.68"),
    ))
    assert recovered.outcome is EligibilityOutcome.ELIGIBLE


@pytest.mark.parametrize(("bid", "ask", "last", "reason"), [
    ("99.95", "100.05", "99.99", "MAXIMUM_ENTRY_EXCEEDED"),
    ("90", "110", "101", "MAXIMUM_ENTRY_EXCEEDED"),
    ("90", "110", "95", "SETUP_PRICE_FLOOR_BREACHED"),
])
def test_quote_fix_preserves_genuine_price_invalidations(bid, ask, last, reason) -> None:
    plan = _plan()
    review = _review(plan, new_paper_execution(plan), observation=_observation(
        bid=Decimal(bid), ask=Decimal(ask), last_trade=Decimal(last),
    ))
    assert review.outcome is EligibilityOutcome.CANCEL_PERMANENTLY
    assert review.reasons == (reason,)


def test_submit_once_binds_simple_limit_day_without_attached_protection() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    review = _review(plan, execution)
    assert review.outcome is EligibilityOutcome.ELIGIBLE

    first = request_submission(execution, plan, review)
    assert first.execution.state is PaperExecutionState.SUBMISSION_PENDING
    assert first.execution.submission_requested
    assert len(first.commands) == 1
    command = first.commands[0]
    assert command.kind is CommandKind.SUBMIT_ENTRY
    assert command.order_type == "LIMIT"
    assert command.time_in_force == "DAY"
    assert command.order_class is None
    assert command.maximum_limit_price == plan.maximum_entry
    assert command.protective_stop_price is None

    retry = request_submission(first.execution, plan, review)
    assert retry.execution == first.execution
    assert retry.commands == ()


def test_uncertain_submission_requires_reconciliation_and_never_resubmits() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    requested = request_submission(execution, plan, _review(plan, execution)).execution
    uncertain = mark_submission_uncertain(requested)
    assert uncertain.execution.state is PaperExecutionState.SUBMISSION_UNCERTAIN
    assert uncertain.execution.risk_increase_frozen
    assert [command.kind for command in uncertain.commands] == [CommandKind.RECONCILE]
    assert uncertain.commands[0].idempotency_key.endswith(uncertain.execution.client_order_id)
    assert uncertain.commands[0].lookup_client_order_id == uncertain.execution.client_order_id

    retry = request_submission(uncertain.execution, plan, _review(plan, uncertain.execution))
    assert retry.commands == ()


def test_partial_fill_freezes_risk_requests_protection_and_cancels_remainder() -> None:
    plan, submitted = _submitted()
    partial_observation = _broker_observation(
        submitted,
        status=BrokerOrderStatus.PARTIALLY_FILLED,
        cumulative_filled_quantity=3,
        observed_at=NOW + timedelta(seconds=2),
    )
    partial = apply_broker_observation(submitted, plan, partial_observation)
    assert partial.execution.state is PaperExecutionState.PARTIALLY_FILLED
    assert partial.execution.filled_quantity == 3
    assert partial.execution.risk_increase_frozen
    assert partial.execution.cancel_requested
    assert [command.kind for command in partial.commands] == [
        CommandKind.ENSURE_PROTECTIVE_STOP,
        CommandKind.CANCEL_ENTRY_REMAINDER,
    ]
    assert partial.commands[0].quantity == 3
    assert partial.commands[0].order_type == "STOP_MARKET"
    assert partial.commands[0].time_in_force == "GTC"
    assert partial.commands[0].protective_stop_price == plan.initial_stop

    protected = confirm_protection(partial.execution, protected_quantity=3).execution
    assert protected.protected_quantity == 3
    assert not protected.risk_increase_frozen
    canceled = apply_broker_observation(
        protected,
        plan,
        _broker_observation(
            protected,
            status=BrokerOrderStatus.CANCELED,
            cumulative_filled_quantity=3,
            observed_at=NOW + timedelta(seconds=3),
        ),
    )
    assert canceled.execution.state is PaperExecutionState.CANCELED
    assert canceled.execution.filled_quantity == 3


def test_fill_growth_while_protection_is_unconfirmed_quarantines() -> None:
    plan, submitted = _submitted()
    partial = apply_broker_observation(
        submitted,
        plan,
        _broker_observation(
            submitted,
            status=BrokerOrderStatus.PARTIALLY_FILLED,
            cumulative_filled_quantity=2,
            observed_at=NOW + timedelta(seconds=2),
        ),
    ).execution
    unsafe_growth = apply_broker_observation(
        partial,
        plan,
        _broker_observation(
            partial,
            status=BrokerOrderStatus.PARTIALLY_FILLED,
            cumulative_filled_quantity=3,
            observed_at=NOW + timedelta(seconds=3),
        ),
    )
    assert unsafe_growth.execution.state is PaperExecutionState.QUARANTINED
    assert unsafe_growth.execution.filled_quantity == 3
    assert unsafe_growth.discrepancy_codes == ("FILL_INCREASED_WHILE_RISK_FROZEN",)
    assert [command.kind for command in unsafe_growth.commands] == [
        CommandKind.ENSURE_PROTECTIVE_STOP,
        CommandKind.CANCEL_ENTRY_REMAINDER,
    ]
    assert unsafe_growth.commands[0].quantity == 1


def test_each_new_partial_fill_protects_only_its_increment() -> None:
    plan, submitted = _submitted()
    first_partial = apply_broker_observation(
        submitted,
        plan,
        _broker_observation(
            submitted,
            status=BrokerOrderStatus.PARTIALLY_FILLED,
            cumulative_filled_quantity=2,
            observed_at=NOW + timedelta(seconds=2),
        ),
    ).execution
    protected = confirm_protection(first_partial, protected_quantity=2).execution
    second_partial = apply_broker_observation(
        protected,
        plan,
        _broker_observation(
            protected,
            status=BrokerOrderStatus.PARTIALLY_FILLED,
            cumulative_filled_quantity=3,
            observed_at=NOW + timedelta(seconds=3),
        ),
    )
    assert [command.kind for command in second_partial.commands] == [
        CommandKind.ENSURE_PROTECTIVE_STOP,
        CommandKind.CANCEL_ENTRY_REMAINDER,
    ]
    assert second_partial.commands[0].quantity == 1
    assert second_partial.commands[1].quantity == submitted.requested_quantity - 3


def test_broker_rejection_is_terminal() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    requested = request_submission(execution, plan, _review(plan, execution)).execution
    rejected = apply_broker_observation(
        requested,
        plan,
        _broker_observation(
            requested,
            status=BrokerOrderStatus.REJECTED,
            observed_at=NOW + timedelta(seconds=2),
        ),
    )
    assert rejected.execution.state is PaperExecutionState.REJECTED
    assert rejected.commands == ()


def test_kill_switch_prevents_new_entry_and_cancels_a_working_remainder_once() -> None:
    plan = _plan()
    fresh = new_paper_execution(plan)
    killed = engage_kill_switch(fresh)
    assert killed.execution.state is PaperExecutionState.KILLED
    assert killed.commands == ()

    _, submitted = _submitted()
    cancel = engage_kill_switch(submitted)
    assert cancel.execution.state is PaperExecutionState.CANCEL_PENDING
    assert cancel.execution.risk_increase_frozen
    assert [command.kind for command in cancel.commands] == [
        CommandKind.CANCEL_ENTRY_REMAINDER
    ]
    duplicate = engage_kill_switch(cancel.execution)
    assert duplicate.commands == ()


def test_cancel_intent_survives_uncertain_lookup_and_cancels_bound_order() -> None:
    plan = _plan()
    fresh = new_paper_execution(plan)
    pending = request_submission(fresh, plan, _review(plan, fresh)).execution
    uncertain = engage_kill_switch(pending).execution
    assert uncertain.state is PaperExecutionState.SUBMISSION_UNCERTAIN
    assert uncertain.cancel_requested

    bound = apply_broker_observation(
        uncertain,
        plan,
        _broker_observation(uncertain, status=BrokerOrderStatus.NEW),
    )
    assert bound.execution.state is PaperExecutionState.CANCEL_PENDING
    assert bound.execution.cancel_requested
    assert [command.kind for command in bound.commands] == [
        CommandKind.CANCEL_ENTRY_REMAINDER
    ]


def test_reconciliation_discrepancies_are_visible_in_review_report() -> None:
    plan, submitted = _submitted()
    reconciliation = reconcile_execution(
        submitted,
        plan,
        _broker_observation(
            submitted,
            client_order_id="foreign-client-order",
            cumulative_filled_quantity=1,
            status=BrokerOrderStatus.PARTIALLY_FILLED,
        ),
        broker_position_quantity=1,
        protected_quantity=0,
    )
    assert not reconciliation.clean
    assert reconciliation.discrepancy_codes == (
        "CLIENT_ORDER_ID_MISMATCH",
        "LOCAL_BROKER_FILL_MISMATCH",
        "LOCAL_BROKER_STATUS_MISMATCH",
        "POSITION_FILL_MISMATCH",
        "UNPROTECTED_FILLED_QUANTITY",
    )
    eligibility = _review(plan, submitted)
    report = build_review_report(submitted, eligibility, reconciliation)
    assert not report.safe_to_submit
    assert not report.reconciliation_clean
    assert report.discrepancy_codes == reconciliation.discrepancy_codes


def test_quote_and_window_rules_fail_closed() -> None:
    plan = _plan()
    execution = new_paper_execution(plan)
    stale = _review(
        plan,
        execution,
        observation=_observation(quote_at=NOW - timedelta(seconds=6)),
    )
    assert stale.outcome is EligibilityOutcome.WAIT
    assert stale.reasons == ("STALE_OR_FUTURE_OBSERVATION",)

    future_trade = _review(
        plan,
        execution,
        observation=_observation(last_trade_at=NOW + timedelta(seconds=1)),
    )
    assert future_trade.reasons == ("STALE_OR_FUTURE_OBSERVATION",)

    # Owner decision 2: a sparse last trade no longer defers entry when the quote
    # is fresh; the quote midpoint is the reference price.
    sparse_trade = _review(
        plan,
        execution,
        observation=_observation(last_trade_at=NOW - timedelta(minutes=10)),
    )
    assert sparse_trade.reasons != ("STALE_OR_FUTURE_OBSERVATION",)
    assert sparse_trade.outcome == _review(plan, execution).outcome

    sparse_wide = _review(
        plan,
        execution,
        observation=_observation(
            last_trade_at=NOW - timedelta(minutes=10), bid=Decimal("99.00"),
        ),
    )
    assert sparse_wide.outcome is EligibilityOutcome.WAIT
    assert sparse_wide.reasons == ("SPREAD_TOO_WIDE",)

    gap = _review(
        plan,
        execution,
        observation=_observation(last_trade=Decimal("100.01"), ask=Decimal("100.02")),
    )
    assert gap.outcome is EligibilityOutcome.CANCEL_PERMANENTLY
    assert gap.reasons == ("MAXIMUM_ENTRY_EXCEEDED",)

    expired = _review(plan, execution, now=plan.expires_at + timedelta(microseconds=1))
    assert expired.outcome is EligibilityOutcome.CANCEL_PERMANENTLY
    assert expired.reasons == ("PLAN_EXPIRED",)
