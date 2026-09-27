"""Holdings describe immutable exit contracts without claiming continuation eligibility."""
from dataclasses import replace
from decimal import Decimal

import pytest
from test_paper_execution_persistence import PaperExecutionPersistenceContractTest
from test_ui_positions import INSTRUMENT, NOW, checkpoint, item

from swing_trading_assistant.execution import EntryFillFact, PaperExitPhase, new_paper_exit
from swing_trading_assistant.persistence.paper_execution import canonical_hash
from swing_trading_assistant.persistence.paper_exit import _exit_snapshot, _hydrate_verified_plan
from swing_trading_assistant.ui_api.positions import PositionCondition, project_positions


def _facts(policy=None):
    row = PaperExecutionPersistenceContractTest()._claimable_row()
    if policy:
        snapshot = row["decision_snapshot"]
        snapshot["exit_lifecycle"]["exit_policy"] = policy
        decision = {key: value for key, value in snapshot.items()
                    if key not in {"pullback_low", "planned_risk", "maximum_notional",
                                   "decision_hash", "state"}}
        row["decision_hash"] = snapshot["decision_hash"] = canonical_hash(decision)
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
    return cp, observed, row


def test_legacy_time_exit_json_remains_exact_and_new_fields_absent_nested():
    cp, observed, row = _facts()
    view = project_positions(cp, [observed], [row], {}, now=NOW)
    condition = next(c for c in view.model_dump(mode="json")["items"][0]["conditions"]
                     if c["kind"] == "TIME_EXIT")
    assert condition == {"kind": "TIME_EXIT", "price": None, "quantity": None,
                         "holding_day": 10, "filled_quantity": None,
                         "trigger_time_et": "15:45", "state": "REFERENCE"}
    assert PositionCondition(kind="INITIAL_STOP", price="94.50").model_dump() == {
        "kind": "INITIAL_STOP", "price": "94.50", "quantity": None,
        "holding_day": None, "filled_quantity": None, "trigger_time_et": None,
        "state": "REFERENCE",
    }


def test_conditional_time_exit_separates_day10_evaluation_from_day15_maximum():
    cp, observed, row = _facts("conditional-hold-v1")
    view = project_positions(cp, [observed], [row], {}, now=NOW)
    position = view.items[0]
    condition = next(c for c in position.conditions if c.kind == "TIME_EXIT")
    assert condition.holding_day == 10
    assert condition.maximum_holding_day == 15
    assert condition.exit_policy == "conditional-hold-v1"
    assert condition.trigger_time_et is None
    assert condition.cutoff_rule == "EARLIER_OF_15_45_ET_OR_SESSION_CLOSE_MINUS_15_MINUTES"
    for clause in ("连续6日", "前一完整交易日", "0.5", "未知", "不允许延期", "止损", "不代表当前"):
        assert clause in condition.description
    assert condition.state == "REFERENCE"
    assert position.execution_authority is False
    wire = view.model_dump(mode="json")["items"][0]["conditions"][-1]
    assert wire["maximum_holding_day"] == 15 and wire["holding_day"] == 10
    # Reading the projection does not mutate the persisted exit policy or risk contract.
    assert row["decision_snapshot"]["exit_lifecycle"]["time_exit_holding_day"] == 10
    assert row["decision_snapshot"]["exit_lifecycle"]["initial_stop"] == "94.50"


@pytest.mark.parametrize("bad", ["hash", "unknown_policy", "checkpoint"])
def test_unverified_conditional_plan_never_emits_extension_claim(bad):
    cp, observed, row = _facts("conditional-hold-v1")
    if bad == "hash":
        row["exit_hash"] = "f" * 64
    elif bad == "unknown_policy":
        row["decision_snapshot"]["exit_lifecycle"]["exit_policy"] = "hold-forever"
    else:
        cp["status"] = "MISMATCH"
    view = project_positions(cp, [observed], [row], {}, now=NOW).items[0]
    assert view.conditions == ()
    assert view.plan_id is None
    assert "POSITION_PLAN_UNVERIFIED" in view.reason_codes


def test_openapi_keeps_typed_legacy_and_optional_conditional_fields() -> None:
    from swing_trading_assistant.ui_api.app import app

    schema = app.openapi()["components"]["schemas"]["PositionCondition"]
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["kind"]
    assert schema["properties"]["kind"]["enum"] == [
        "INITIAL_STOP", "PARTIAL_TAKE_PROFIT", "TRAILING_STOP", "TIME_EXIT", "EVENT_EXIT"
    ]
    assert {"price", "holding_day", "exit_policy", "maximum_holding_day",
            "cutoff_rule", "description"} <= schema["properties"].keys()
