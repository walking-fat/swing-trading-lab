"""Holding references cannot turn entry expiry or zero availability into exit advice."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from swing_trading_assistant.advisor import _build_owner_recommendation_artifact
from swing_trading_assistant.recommendations import (
    PaperHoldingContext,
    _plan_item_is_current,
    effective_recommendation_snapshot,
    fail_closed_snapshot,
    parse_recommendation_snapshot,
)

NOW = datetime(2026, 9, 15, 18, tzinfo=UTC)


def _holding(*, available="0", checkpoint_age=timedelta(), phase="INITIAL_PROTECTION"):
    observed = NOW - checkpoint_age
    checkpoint = {
        "checkpoint_id": UUID(int=1), "status": "CLEAR", "broker": "ALPACA_PAPER",
        "broker_observed_at": observed, "recorded_at": observed,
        "position_snapshot_id": UUID(int=2), "position_snapshot_complete": True,
        "position_snapshot_broker": "ALPACA_PAPER", "position_snapshot_observed_at": observed,
        "actual_positions": {str(UUID(int=3)): "14"},
    }
    position = {
        "symbol": "MSFT", "quantity": Decimal("14"), "available_quantity": available,
        "average_entry": Decimal("495"), "initial_stop": Decimal("483.25"),
        "valid_from": NOW - timedelta(days=6), "expires_at": NOW - timedelta(days=4),
        "plan_id": UUID(int=4), "plan_state": "ACTIVE", "exit_event_id": UUID(int=5),
        "exit_phase": phase, "exit_discrepancy_codes": [],
    }
    return _build_owner_recommendation_artifact(
        candidates=(), plans=(), positions=(position,), checkpoint=checkpoint, as_of=NOW,
    )


@pytest.mark.parametrize("phase,action", [
    ("INITIAL_PROTECTION", "HOLD"), ("RUNNER", "HOLD"), ("FULL_EXIT_PENDING", "SELL"),
])
def test_held_reference_uses_exit_lifecycle_not_old_entry_expiry(phase, action):
    snapshot = _holding(phase=phase)
    item = snapshot.items[0]
    assert item.action == action and item.evidence_status == "VERIFIED"
    assert item.valid_from is None and item.expires_at is None
    assert item.holding_context.exit_phase == phase
    assert "PLAN_ENTRY_WINDOW_EXPIRED" not in item.evidence_reasons
    assert parse_recommendation_snapshot(snapshot.as_json_value()) == snapshot


@pytest.mark.parametrize("available,unavailable", [("0", "14"), ("3", "11"), ("14", "0")])
def test_available_zero_does_not_remove_holding_or_prove_protection(available, unavailable):
    item = _holding(available=available).items[0]
    context = item.holding_context
    assert item.action == "HOLD" and item.paper_quantity_reference == "14"
    assert context.quantity_evidence_status == "VERIFIED"
    assert context.held_quantity == "14" and context.available_quantity == available
    assert context.broker_unavailable_quantity == unavailable
    assert context.observed_at == NOW
    assert context.protection_status == context.reservation_reason == "UNKNOWN"


@pytest.mark.parametrize("available", [None, "bad", "NaN", "Infinity", "-1", "15", True])
def test_missing_or_invalid_availability_stays_unknown_not_zero(available):
    context = _holding(available=available).items[0].holding_context
    assert context.quantity_evidence_status == "UNVERIFIED"
    assert context.held_quantity is None and context.available_quantity is None
    assert context.broker_unavailable_quantity is None
    assert context.protection_status == "UNKNOWN"


def test_stale_position_checkpoint_cannot_supply_current_quantities_or_entry_urgency():
    item = _holding(checkpoint_age=timedelta(minutes=11)).items[0]
    assert item.action == "WATCH" and item.evidence_status == "UNVERIFIED"
    assert item.expires_at is None and item.valid_from is None
    assert item.holding_context.quantity_evidence_status == "UNVERIFIED"
    assert item.holding_context.available_quantity is None


def test_failed_refresh_clears_quantity_verification_without_mutating_saved_snapshot():
    snapshot = _holding()
    before = snapshot.as_json_value()
    failed = fail_closed_snapshot(snapshot, reason="CURRENT_EVIDENCE_NOT_VERIFIED")
    assert failed.items[0].action == "WATCH"
    assert failed.items[0].holding_context.quantity_evidence_status == "UNVERIFIED"
    assert failed.items[0].holding_context.available_quantity is None
    assert snapshot.as_json_value() == before


def test_lifecycle_refresh_does_not_refresh_old_available_quantity():
    snapshot = _holding()
    effective = effective_recommendation_snapshot(
        snapshot, now=NOW + timedelta(minutes=11), current_state_verified=True,
    )
    assert effective.items[0].action == "HOLD"
    assert effective.items[0].holding_context.quantity_evidence_status == "UNVERIFIED"
    assert effective.items[0].holding_context.available_quantity is None
    assert snapshot.items[0].holding_context.quantity_evidence_status == "VERIFIED"


def test_legacy_held_artifact_retains_original_fields_without_expiring_the_holding():
    legacy = _holding().as_json_value()
    legacy["items"][0].pop("holding_context")
    legacy["items"][0].update({
        "valid_from": "2026-09-09T18:00:00Z", "expires_at": "2026-09-11T18:00:00Z",
    })
    original = deepcopy(legacy)
    parsed = parse_recommendation_snapshot(legacy)
    assert parsed.items[0].holding_context is None
    assert parsed.items[0].expires_at < NOW
    assert _plan_item_is_current(parsed.items[0], {
        "initial_stop": Decimal("483.25"), "exit_event_id": UUID(int=5),
        "exit_discrepancy_codes": [], "exit_phase": "INITIAL_PROTECTION", "state": "ACTIVE",
    }, now=NOW)
    assert legacy == original


def test_unavailable_quantity_contract_cannot_claim_a_stop_or_bad_accounting():
    context = _holding().items[0].holding_context.model_dump()
    for changes in ({"protection_status": "PROTECTED"}, {"broker_unavailable_quantity": "15"},
                    {"quantity_evidence_status": "UNVERIFIED"}):
        with pytest.raises(ValueError):
            PaperHoldingContext.model_validate({**context, **changes})
