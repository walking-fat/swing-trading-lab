"""Recent broker lists use submission time even when an old order fills today."""

from datetime import timedelta

import pytest
from test_paper_execution_persistence import NOW, PaperExecutionPersistenceContractTest

from swing_trading_assistant.persistence.paper_execution import (
    _known_terminal_recent_orders_from_rows,
    canonical_hash,
)

AFTER = NOW - timedelta(days=7)


def _row(submitted):
    row = PaperExecutionPersistenceContractTest()._known_terminal_order_row()
    row["raw_snapshot"]["submitted_at"] = submitted
    row["content_hash"] = canonical_hash({
        "intent_id": row["order_intent_id"],
        "broker_order_id": row["broker_order_id"], "snapshot": row["raw_snapshot"],
    })
    return row


def _snapshot(row):
    return _known_terminal_recent_orders_from_rows(
        portfolio_id=row["portfolio_id"], observed_after=AFTER,
        observed_through=NOW, limit=500, rows=[row],
    )


@pytest.mark.parametrize("submitted,included", [
    (AFTER - timedelta(days=3), False),
    (AFTER, False),
    (AFTER + timedelta(microseconds=1), True),
    (NOW, True),
])
def test_submission_window_is_exclusive_after_with_recent_fill(submitted, included):
    row = _row(submitted.isoformat())
    result = _snapshot(row)
    assert result.complete, result.discrepancy_codes
    assert result.client_order_ids == ((row["client_order_id"],) if included else ())
    assert len(result.identities) == int(included)


@pytest.mark.parametrize("submitted", [
    None, "", "bad", 123, NOW.replace(tzinfo=None).isoformat(),
    (NOW + timedelta(microseconds=1)).isoformat(),
])
def test_unprovable_submission_time_stays_blocked(submitted):
    result = _snapshot(_row(submitted))
    assert not result.complete
    assert result.discrepancy_codes == ("RECENT_ORDER_SUBMISSION_TIME_INVALID",)
    assert not result.identities


@pytest.mark.parametrize("submitted", [AFTER - timedelta(days=3), NOW])
@pytest.mark.parametrize("mutation", ["hash", "request", "outcome"])
def test_out_of_window_does_not_hide_corrupt_or_mismatched_lineage(submitted, mutation):
    row = _row(submitted.isoformat())
    if mutation == "hash":
        row["content_hash"] = "0" * 64
    elif mutation == "request":
        row["intent_request_snapshot"]["quantity"] = 300
    else:
        row["latest_attempt_event"] = "SENT"
    result = _snapshot(row)
    assert not result.complete
    assert not result.identities


def test_excluded_order_proof_is_still_committed_to_snapshot_hash():
    row = _row((AFTER - timedelta(days=3)).isoformat())
    first = _snapshot(row)
    row["raw_snapshot"]["submitted_at"] = (AFTER - timedelta(days=2)).isoformat()
    row["content_hash"] = canonical_hash({
        "intent_id": row["order_intent_id"],
        "broker_order_id": row["broker_order_id"], "snapshot": row["raw_snapshot"],
    })
    second = _snapshot(row)
    assert first.complete and second.complete
    assert first.client_order_ids == second.client_order_ids == ()
    assert first.snapshot_hash != second.snapshot_hash
