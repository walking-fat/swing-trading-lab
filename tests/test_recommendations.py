from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from swing_trading_assistant.recommendations import (
    RecommendationContractError,
    RecommendationSnapshot,
    canonical_positions_hash,
    effective_recommendation_snapshot,
    parse_recommendation_snapshot,
    recommendation_snapshot_is_current,
)


def _snapshot() -> RecommendationSnapshot:
    return parse_recommendation_snapshot(
        {
            "schema_version": "owner-recommendations-v1",
            "generated_at": "2042-01-03T14:00:00Z",
            "valid_until": "2042-01-03T14:10:00Z",
            "checkpoint_id": str(uuid.UUID(int=1)),
            "checkpoint_observed_at": "2042-01-03T14:00:00Z",
            "checkpoint_actual_positions_hash": canonical_positions_hash({}),
            "evidence_status": "VERIFIED",
            "evidence_reasons": [],
            "open_paper_positions": 0,
            "nonterminal_current_session_plans": 1,
            "capacity_skipped_setups": 0,
            "ranking_rule": "SELL_THEN_BUY_THEN_HOLD_THEN_WATCH;STRATEGY_PRIORITY;SYMBOL",
            "real_account_execution": "MANUAL_ONLY",
            "real_account_sizing": "REFERENCE_ONLY",
            "items": [
                {
                    "rank": 1,
                    "action": "BUY",
                    "evidence_status": "VERIFIED",
                    "evidence_reasons": [],
                    "symbol": "AAA",
                    "rationale": "Conditional manual buy only; no real order is sent.",
                    "paper_quantity_reference": "10",
                    "average_entry": None,
                    "entry_trigger": "100",
                    "maximum_entry": "102",
                    "initial_stop": "95",
                    "valid_from": "2042-01-03T14:00:00Z",
                    "expires_at": "2042-01-06T20:00:00Z",
                    "plan_id": str(uuid.UUID(int=2)),
                    "exit_event_id": None,
                }
            ],
        }
    )


class _Result:
    def __init__(self, *, one: dict[str, object] | None = None,
                 rows: list[dict[str, object]] | None = None) -> None:
        self.one = one
        self.rows = rows or []

    def mappings(self) -> _Result:
        return self

    def one_or_none(self) -> dict[str, object] | None:
        return self.one

    def all(self) -> list[dict[str, object]]:
        return self.rows


class _Session:
    def __init__(
        self,
        *,
        actual_positions: dict[str, str] | None = None,
        plan_state: str = "PUBLISHED_NO_SUBMISSION",
        valid_from: datetime | None = None,
    ) -> None:
        now = datetime(2042, 1, 3, 14, 55, tzinfo=UTC)
        self.results = iter(
            (
                _Result(
                    one={
                        "id": uuid.UUID(int=99),
                        "status": "CLEAR",
                        "broker": "ALPACA_PAPER",
                        "broker_observed_at": now,
                        "actual_positions": actual_positions or {},
                        "position_snapshot_complete": True,
                        "position_snapshot_broker": "ALPACA_PAPER",
                        "position_snapshot_observed_at": now,
                    }
                ),
                _Result(
                    rows=[
                        {
                            "id": uuid.UUID(int=2),
                            "state": plan_state,
                            "quantity": 10,
                            "entry_trigger": 100,
                            "maximum_entry": 102,
                            "initial_stop": 95,
                            "valid_from": valid_from
                            or datetime(2042, 1, 3, 14, tzinfo=UTC),
                            "expires_at": datetime(2042, 1, 6, 20, tzinfo=UTC),
                            "has_entry_intent": plan_state != "PUBLISHED_NO_SUBMISSION",
                            "exit_event_id": None,
                            "exit_phase": None,
                            "exit_discrepancy_codes": None,
                        }
                    ]
                ),
            )
        )
        self.execute_count = 0

    def execute(self, *_: object, **__: object) -> _Result:
        self.execute_count += 1
        return next(self.results)


def test_newer_equivalent_checkpoint_keeps_expired_snapshot_actionable() -> None:
    snapshot = _snapshot()
    now = datetime(2042, 1, 3, 15, tzinfo=UTC)
    session = _Session()

    verified = recommendation_snapshot_is_current(
        session, snapshot, now=now  # type: ignore[arg-type]
    )
    effective = effective_recommendation_snapshot(
        snapshot, now=now, current_state_verified=verified  # type: ignore[arg-type]
    )

    assert verified is True
    assert effective.items[0].action == "BUY"
    assert effective.items[0].action_scope == "PAPER_REFERENCE"
    assert effective.items[0].real_account_action == "NOT_ASSESSED"
    assert effective.real_account_positions_verified is False
    assert effective.checkpoint_id == uuid.UUID(int=1)
    assert session.execute_count == 2


@pytest.mark.parametrize("field,value", [
    ("action_scope", "REAL_ACCOUNT"), ("real_account_action", "BUY"),
])
def test_paper_snapshot_cannot_grant_real_account_advice(field: str, value: str) -> None:
    snapshot = _snapshot().as_json_value()
    snapshot["items"][0][field] = value
    with pytest.raises(RecommendationContractError):
        parse_recommendation_snapshot(snapshot)


def test_paper_checkpoint_cannot_claim_real_holdings_verified() -> None:
    snapshot = _snapshot().as_json_value()
    snapshot["real_account_positions_verified"] = True
    with pytest.raises(RecommendationContractError):
        parse_recommendation_snapshot(snapshot)


def test_changed_position_or_lifecycle_downgrades_actionable_snapshot() -> None:
    snapshot = _snapshot()
    now = datetime(2042, 1, 3, 15, tzinfo=UTC)
    changed_position = _Session(actual_positions={str(uuid.UUID(int=55)): "1"})
    changed_lifecycle = _Session(plan_state="ACTIVE")

    for session in (changed_position, changed_lifecycle):
        verified = recommendation_snapshot_is_current(
            session, snapshot, now=now  # type: ignore[arg-type]
        )
        effective = effective_recommendation_snapshot(
            snapshot, now=now, current_state_verified=verified  # type: ignore[arg-type]
        )
        assert verified is False
        assert effective.items[0].action == "WATCH"
        assert effective.items[0].evidence_status == "UNVERIFIED"


def test_expired_or_missing_current_evidence_is_non_actionable() -> None:
    snapshot = _snapshot()
    now = datetime(2042, 1, 3, 15, tzinfo=UTC)

    expired = effective_recommendation_snapshot(
        snapshot, now=now, current_state_verified=None  # type: ignore[arg-type]
    )
    missing = effective_recommendation_snapshot(
        snapshot, now=now, current_state_verified=False  # type: ignore[arg-type]
    )

    assert expired.items[0].action == "WATCH"
    assert "SNAPSHOT_VALIDITY_EXPIRED" in expired.items[0].evidence_reasons
    assert parse_recommendation_snapshot(expired.as_json_value()) == expired
    assert missing.items[0].action == "WATCH"
    assert "CURRENT_EVIDENCE_NOT_VERIFIED" in missing.items[0].evidence_reasons


def test_snapshot_contract_rejects_buy_before_plan_activation_window() -> None:
    value = _snapshot().model_dump(mode="json")
    value["items"][0]["valid_from"] = "2042-01-03T14:00:01Z"

    with pytest.raises(
        RecommendationContractError,
        match="Owner recommendation snapshot is invalid",
    ):
        parse_recommendation_snapshot(value)


def test_fresh_checkpoint_revalidates_future_plan_as_watch_without_upgrading_it() -> None:
    valid_from = datetime(2042, 1, 3, 16, tzinfo=UTC)
    value = _snapshot().model_dump(mode="json")
    value["items"][0].update(
        {
            "action": "WATCH",
            "valid_from": valid_from.isoformat(),
            "rationale": "Plan has not reached its activation window.",
        }
    )
    snapshot = parse_recommendation_snapshot(value)
    now = datetime(2042, 1, 3, 15, tzinfo=UTC)
    session = _Session(valid_from=valid_from)

    verified = recommendation_snapshot_is_current(
        session, snapshot, now=now  # type: ignore[arg-type]
    )
    effective = effective_recommendation_snapshot(
        snapshot, now=now, current_state_verified=verified
    )

    assert verified is True
    assert effective.items[0].action == "WATCH"
    assert effective.items[0].evidence_status == "VERIFIED"


def test_expired_watch_only_snapshot_cannot_be_refreshed_by_checkpoint_alone() -> None:
    value = _snapshot().model_dump(mode="json")
    value.update(
        {
            "open_paper_positions": 0,
            "nonterminal_current_session_plans": 0,
            "capacity_skipped_setups": 1,
        }
    )
    value["items"] = [
        {
            "rank": 1,
            "action": "WATCH",
            "evidence_status": "VERIFIED",
            "evidence_reasons": [],
            "symbol": "AAA",
            "rationale": "Capacity-skipped Paper setup for observation only.",
            "paper_quantity_reference": None,
            "average_entry": None,
            "entry_trigger": "100",
            "maximum_entry": "102",
            "initial_stop": "95",
            "valid_from": "2042-01-03T14:00:00Z",
            "expires_at": "2042-01-06T20:00:00Z",
            "plan_id": None,
            "exit_event_id": None,
        }
    ]
    snapshot = parse_recommendation_snapshot(value)
    now = datetime(2042, 1, 3, 15, tzinfo=UTC)
    session = _Session()

    verified = recommendation_snapshot_is_current(session, snapshot, now=now)  # type: ignore[arg-type]
    effective = effective_recommendation_snapshot(
        snapshot, now=now, current_state_verified=verified
    )

    assert verified is False
    assert effective.evidence_status == "UNVERIFIED"
    assert effective.items[0].action == "WATCH"
    assert session.execute_count == 1


def test_expired_mixed_snapshot_cannot_refresh_stale_watch_item() -> None:
    value = _snapshot().model_dump(mode="json")
    value["capacity_skipped_setups"] = 1
    value["items"].append(
        {
            "rank": 2,
            "action": "WATCH",
            "evidence_status": "VERIFIED",
            "evidence_reasons": [],
            "symbol": "BBB",
            "rationale": "Capacity-skipped Paper setup for observation only.",
            "paper_quantity_reference": None,
            "average_entry": None,
            "entry_trigger": "50",
            "maximum_entry": "51",
            "initial_stop": "47",
            "valid_from": "2042-01-03T14:00:00Z",
            "expires_at": "2042-01-06T20:00:00Z",
            "plan_id": None,
            "exit_event_id": None,
        }
    )
    snapshot = parse_recommendation_snapshot(value)
    session = _Session()

    verified = recommendation_snapshot_is_current(
        session, snapshot, now=datetime(2042, 1, 3, 15, tzinfo=UTC)  # type: ignore[arg-type]
    )

    assert verified is False
    assert session.execute_count == 1


def test_position_hash_canonicalizes_uuid_keys_and_rejects_normalized_collisions() -> None:
    position_id = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    assert canonical_positions_hash({str(position_id).upper(): "1.00"}) == (
        canonical_positions_hash({str(position_id): "1"})
    )
    with pytest.raises(RecommendationContractError):
        canonical_positions_hash(
            {str(position_id): "1", str(position_id).upper(): "1"}
        )
