"""ENTRY reconciliation must verify the current atomic-claim request shape."""

from copy import deepcopy

import pytest
import test_paper_execution_persistence as persistence_fixtures

from swing_trading_assistant.persistence.paper_execution import (
    _known_terminal_order_codes,
    _recent_order_request_semantics_match,
    canonical_hash,
)


def _current_entry_row():
    row = persistence_fixtures.PaperExecutionPersistenceContractTest()._known_terminal_order_row()
    row["intent_request_snapshot"].update({
        "known_open_orders_snapshot_hash": "d" * 64,
        "portfolio_commitment_snapshot_hash": "e" * 64,
    })
    _rehash_intent(row)
    return row


def _rehash_intent(row):
    row["intent_request_hash"] = canonical_hash({
        "trade_plan_id": row["trade_plan_id"],
        "purpose": row["purpose"],
        "client_order_id": row["client_order_id"],
        "request_snapshot": row["intent_request_snapshot"],
    })


def test_current_atomic_claim_commitments_are_valid_terminal_order_evidence():
    row = _current_entry_row()
    assert len(row["intent_request_snapshot"]) == 18
    assert _known_terminal_order_codes(row) == ()


@pytest.mark.parametrize("field", [
    "known_open_orders_snapshot_hash", "portfolio_commitment_snapshot_hash",
])
@pytest.mark.parametrize("value", [None, "", "0" * 63, "x" * 64, "A" * 64, "+" + "0" * 63, 1])
def test_current_commitment_fields_remain_strict_even_if_request_is_rehashed(field, value):
    row = _current_entry_row()
    row["intent_request_snapshot"][field] = value
    _rehash_intent(row)
    codes = _known_terminal_order_codes(row)
    assert "RECENT_ORDER_INTENT_CORRUPT" not in codes
    assert "RECENT_ORDER_REQUEST_SEMANTIC_MISMATCH" in codes


def test_current_shape_rejects_omitted_commitments_and_unrecognized_extras():
    original = _current_entry_row()
    for removed in (
        ("known_open_orders_snapshot_hash",),
        ("portfolio_commitment_snapshot_hash",),
        ("known_open_orders_snapshot_hash", "portfolio_commitment_snapshot_hash"),
    ):
        row = deepcopy(original)
        for field in removed:
            del row["intent_request_snapshot"][field]
        _rehash_intent(row)
        assert "RECENT_ORDER_REQUEST_SEMANTIC_MISMATCH" in _known_terminal_order_codes(row)
    row = deepcopy(original)
    row["intent_request_snapshot"]["unrecognized_authority"] = True
    _rehash_intent(row)
    assert "RECENT_ORDER_REQUEST_SEMANTIC_MISMATCH" in _known_terminal_order_codes(row)


@pytest.mark.parametrize("field,value", [
    ("quantity", "3"), ("limit_price", "101"), ("side", "sell"),
    ("order_type", "market"), ("time_in_force", "gtc"), ("stop_price", "90"),
])
def test_commitment_shape_fix_does_not_relax_order_semantics(field, value):
    row = _current_entry_row()
    raw = dict(row["raw_snapshot"])
    raw[field] = value
    assert not _recent_order_request_semantics_match(row, raw, row["client_order_id"])
