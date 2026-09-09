from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from swing_trading_assistant.ui_api.positions import (
    _protection,
    project_positions,
    unavailable_positions,
)

NOW = datetime(2026, 9, 8, 15, tzinfo=UTC)
INSTRUMENT = UUID(int=1)
PLAN = UUID(int=2)


def checkpoint():
    return dict(broker_observed_at=NOW, recorded_at=NOW, checkpoint_broker="ALPACA_PAPER",
                account_broker="ALPACA_PAPER", position_broker="ALPACA_PAPER",
                currency="USD", account_complete=True, positions_complete=True,
                account_at=NOW, position_at=NOW, actual_positions={str(INSTRUMENT): "5"},
                status="CLEAR", portfolio_id=UUID(int=3), equity=Decimal("10000.12"),
                cash=Decimal("9500.12"), non_marginable_buying_power=Decimal("9500.12"),
                open_orders_complete=True, known_open_orders_complete=True,
                known_open_order_semantic_snapshot=[])


def item():
    return dict(instrument_id=INSTRUMENT, symbol="AMZN", quantity=Decimal(5),
                average_entry=Decimal("100.00000001"))


def order(**kwargs):
    return dict(broker_order_id="broker-1", client_order_id="stop-1", symbol="AMZN",
                quantity="5", filled_quantity="0", side="sell", order_type="stop",
                time_in_force="gtc", status="new", limit_price=None, stop_price="90", **kwargs)


def test_keeps_exact_observations_without_fabricating_price_or_strategy():
    result = project_positions(checkpoint(), [item()], [], {}, now=NOW)
    assert result.availability == "AVAILABLE" and result.total == 1
    assert result.account.equity == "10000.12"
    assert result.items[0].average_entry == "100.00000001"
    assert result.items[0].current_price is None and result.items[0].unrealized_pnl is None
    assert result.items[0].plan_id is None and result.items[0].conditions == ()
    assert result.items[0].protection == "UNKNOWN"
    assert result.items[0].attention and result.execution_authority is False


def test_stale_snapshot_retains_observation_time_without_refreshing_evidence():
    result = project_positions(checkpoint(), [item()], [], {}, now=NOW + timedelta(minutes=5))
    assert result.freshness == "STALE"
    assert result.observed_at == NOW and result.fresh_until == NOW + timedelta(seconds=120)
    assert result.items[0].observed_at == NOW


@pytest.mark.parametrize("change", [
    {"positions_complete": False}, {"account_complete": False},
    {"position_at": NOW - timedelta(seconds=1)}, {"currency": "EUR"},
    {"broker_observed_at": NOW + timedelta(seconds=1)}, {"actual_positions": {}},
])
def test_incomplete_or_inconsistent_evidence_never_becomes_empty(change):
    result = project_positions({**checkpoint(), **change}, [item()], [], {}, now=NOW)
    assert result.availability == "UNAVAILABLE" and result.total is None and result.account is None


def test_real_empty_and_missing_are_distinct():
    result = project_positions({**checkpoint(), "actual_positions": {}}, [], [], {}, now=NOW)
    assert result.availability == "EMPTY" and result.total == 0
    assert unavailable_positions(NOW, "MISSING").total is None


def test_mismatch_keeps_broker_facts_but_does_not_claim_verified_protection():
    result = project_positions({**checkpoint(), "status": "MISMATCH"}, [item()], [], {}, now=NOW)
    assert result.total == 1 and result.reconciliation == "MISMATCH"
    assert result.items[0].protection == "UNKNOWN"


@pytest.mark.parametrize("quantity,filled,expected", [
    ("5", "0", "COVERED"), ("5", "2", "PARTIAL"), ("8", "0", "CONFLICT"),
])
def test_protection_counts_remaining_quantity_not_order_size(quantity, filled, expected):
    stop = {**order(), "quantity": quantity, "filled_quantity": filled}
    result = _protection(item(), {**checkpoint(), "known_open_order_semantic_snapshot": [stop]},
                         PLAN, {"stop-1": PLAN})
    assert result["protection"] == expected
    assert Decimal(result["protected_quantity"]) == Decimal(quantity) - Decimal(filled)


@pytest.mark.parametrize("status", ["pending_cancel", "pending_replace", "replaced", "canceled"])
def test_pending_or_terminal_order_never_means_protected(status):
    stop = {**order(), "status": status}
    assert _protection(item(), {**checkpoint(), "known_open_order_semantic_snapshot": [stop]},
                       PLAN, {"stop-1": PLAN}) == {}


def test_other_plan_order_and_duplicate_order_are_not_counted():
    current = {**checkpoint(), "known_open_order_semantic_snapshot": [order()]}
    assert _protection(item(), current, PLAN, {"stop-1": UUID(int=9)}) == {}
    current["known_open_order_semantic_snapshot"] = [order(), order()]
    assert _protection(item(), current, PLAN, {"stop-1": PLAN}) == {}


def test_position_id_is_stable_between_checkpoints_not_symbol_only():
    first = project_positions(checkpoint(), [item()], [], {}, now=NOW).items[0]
    second = project_positions(
        checkpoint(), [item()], [], {}, now=NOW + timedelta(seconds=1),
    ).items[0]
    other = project_positions(
        {**checkpoint(), "portfolio_id": UUID(int=6)}, [item()], [], {}, now=NOW,
    ).items[0]
    assert first.position_id == second.position_id != other.position_id


def test_verified_lifecycle_preserves_partial_target_and_rejects_ambiguous_plan():
    from dataclasses import replace

    from test_paper_execution_persistence import PaperExecutionPersistenceContractTest

    from swing_trading_assistant.execution import EntryFillFact, PaperExitPhase, new_paper_exit
    from swing_trading_assistant.persistence.paper_execution import canonical_hash
    from swing_trading_assistant.persistence.paper_exit import (
        _exit_snapshot,
        _hydrate_verified_plan,
    )

    row = PaperExecutionPersistenceContractTest()._claimable_row()
    plan = _hydrate_verified_plan(row)
    state = replace(new_paper_exit(plan), phase=PaperExitPhase.INITIAL_PROTECTION,
                    frozen_entry_fills=(EntryFillFact("fill-1", 8, Decimal(100), NOW),),
                    frozen_entry_quantity=8, frozen_entry_notional=Decimal(800),
                    actual_entry=Decimal(100), initial_risk=Decimal("5.50"),
                    first_target=Decimal("108.25"), first_reduction_quantity=4,
                    previous_confirmed_stop=Decimal("94.50"),
                    last_broker_position_quantity=8, last_observed_at=NOW)
    snapshot = _exit_snapshot(state)
    row.update(instrument_id=INSTRUMENT, exit_snapshot=snapshot, exit_hash=canonical_hash(snapshot))
    observed = {**item(), "symbol": "TEST", "quantity": Decimal(8)}
    cp = {**checkpoint(), "actual_positions": {str(INSTRUMENT): "8"}}
    view = project_positions(cp, [observed], [row], {}, now=NOW).items[0]
    assert view.plan_id == row["id"]
    target = next(c for c in view.conditions if c.kind == "PARTIAL_TAKE_PROFIT")
    assert target.price == "108.25" and target.quantity == "4"
    assert view.protection == "NONE"  # A strategy stop is not a broker order.
    for plans in ([row, {**row, "id": UUID(int=99)}], [{**row, "exit_hash": "f" * 64}]):
        view = project_positions(cp, [observed], plans, {}, now=NOW).items[0]
        assert view.plan_id is None and view.conditions == ()


def test_retained_marks_compute_signed_pnl_and_do_not_claim_quote_time():
    observed = {**item(), "current_price": "90", "market_value": "450"}
    view = project_positions(checkpoint(), [observed], [], {}, now=NOW).items[0]
    assert view.current_price == "90" and view.market_value == "450"
    assert Decimal(view.unrealized_pnl) == Decimal("-50.00000005")
    assert view.price_as_of is None and view.price_status == "BROKER_MARK"
    invalid = project_positions(checkpoint(), [{**observed, "current_price": "NaN"}],
                                [], {}, now=NOW)
    assert invalid.total == 1 and invalid.items[0].current_price is None
