from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from swing_trading_assistant.api import app
from swing_trading_assistant.recommendations import parse_recommendation_snapshot
from swing_trading_assistant.review import (
    PostgresRecommendationReviewRepository,
    PostgresStrategyReviewRepository,
    RecommendationReviewError,
    StrategyReviewError,
)
from swing_trading_assistant.strategy.champion_v1.identity import CODE_HASH, PARAMETER_HASH
from swing_trading_assistant.strategy.champion_v1.models import DEFAULT_PARAMETERS

NOW = datetime(2026, 9, 4, 16, 0, tzinfo=UTC)


class _MappedResult:
    def __init__(self, row: dict[str, object] | None) -> None:
        self._row = row

    def mappings(self) -> _MappedResult:
        return self

    def one_or_none(self) -> dict[str, object] | None:
        return self._row


class _Session:
    def __init__(self, row: dict[str, object] | None) -> None:
        self._row = row
        self.statement = ""

    def __enter__(self) -> _Session:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def execute(self, statement: object) -> _MappedResult:
        self.statement = str(statement)
        return _MappedResult(self._row)


class _Factory:
    def __init__(self, session: _Session) -> None:
        self._session = session

    def __call__(self) -> _Session:
        return self._session


def _row() -> dict[str, object]:
    return {
        "action": "PROMOTED",
        "reason_codes": ["QUALIFIED_CHALLENGER_PROMOTED"],
        "paper_authority": True,
        "live_authority": False,
        "occurred_at": NOW,
        "strategy_id": "champion_trend_pullback",
        "version": "paper-abcdef",
        "parameter_hash": PARAMETER_HASH,
        "code_hash": CODE_HASH,
        "schema_version": "trend-pullback-parameters-v1",
        "family": "trend_pullback_v1",
        "stored_parameter_hash": PARAMETER_HASH,
        "parameters": DEFAULT_PARAMETERS.as_json_value(),
        "assessment_status": "INSUFFICIENT",
        "assessment_reason_codes": ["PROMOTED_RUNTIME_SAMPLE_INSUFFICIENT"],
        "assessment_metrics": {
            "policy_version": "paper-runtime-rollback-v1",
            "minimum_closed_trades": 8,
            "closed_trades": 2,
            "average_realized_r": "0.40",
            "maximum_drawdown_r": "0.25",
            "maximum_consecutive_losses": 1,
            "incomplete_executed_trades": 0,
        },
        "evidence_cutoff": NOW,
        "assessment_complete": True,
        "assessment_paper_authority": True,
        "assessment_live_authority": False,
        "assessment_created_at": NOW,
    }


def _autopilot_row(*, guard_window_start: str | None = None) -> dict[str, object]:
    """A row shaped like `_assess_promoted_release` plus `_apply_autopilot_rollback`.

    With `guard_window_start`, it is the shape after an owner re-activation
    (W-28): the window start is `datetime.astimezone(UTC).isoformat()`.
    """
    row = _row()
    row["action"] = "EXPERIMENTAL"
    metrics = row["assessment_metrics"]
    assert isinstance(metrics, dict)
    if guard_window_start is not None:
        metrics["guard_window_start"] = guard_window_start
    metrics["autopilot_policy_version"] = "paper-auto-promotion-v2"
    metrics["base_average_realized_r"] = "0.12"
    return row


def _recommendation_row() -> dict[str, object]:
    return {
        "signal_session": NOW.date(),
        "as_of": NOW,
        "strategy_id": "champion_trend_pullback",
        "strategy_version": "1.3.0",
        "model": "gpt-5.6-terra",
        "prompt_version": "daily-paper-evidence-v9",
        "input_tokens": 8000,
        "output_tokens": 1200,
        "created_at": NOW,
        "sample_sufficient_for_strategy_change": False,
        "executive_summary": "One conditional Paper-derived action is available.",
        "artifact": {
            "schema_version": "owner-recommendations-v1",
            "generated_at": "2026-09-04T16:00:00Z",
            "valid_until": "2026-09-04T16:10:00Z",
            "checkpoint_id": "00000000-0000-0000-0000-000000000001",
            "checkpoint_observed_at": "2026-09-04T16:00:00Z",
            "checkpoint_actual_positions_hash": "a" * 64,
            "evidence_status": "VERIFIED",
            "evidence_reasons": [],
            "open_paper_positions": 0,
            "nonterminal_current_session_plans": 1,
            "capacity_skipped_setups": 0,
            "ranking_rule": (
                "SELL_THEN_BUY_THEN_HOLD_THEN_WATCH;STRATEGY_PRIORITY;SYMBOL"
            ),
            "real_account_execution": "MANUAL_ONLY",
            "real_account_sizing": "REFERENCE_ONLY",
            "items": [
                {
                    "rank": 1,
                    "action": "BUY",
                    "evidence_status": "VERIFIED",
                    "evidence_reasons": [],
                    "symbol": "AMZN",
                    "rationale": "Conditional manual buy; no real order is sent.",
                    "paper_quantity_reference": "19",
                    "average_entry": None,
                    "entry_trigger": "259.51",
                    "maximum_entry": "262.88",
                    "initial_stop": "250.24",
                    "valid_from": "2026-09-04T16:00:00Z",
                    "expires_at": "2026-09-08T19:45:00Z",
                    "plan_id": "00000000-0000-0000-0000-000000000002",
                    "exit_event_id": None,
                }
            ],
        },
    }


def test_strategy_review_is_bounded_read_only_and_paper_only() -> None:
    session = _Session(_row())
    review = PostgresStrategyReviewRepository(_Factory(session)).latest()  # type: ignore[arg-type]

    assert review is not None
    assert review["schema_version"] == "paper-strategy-review-v1"
    assert review["activation"] == {
        "action": "PROMOTED",
        "paper_authority": True,
        "live_authority": False,
        "reason_codes": ["QUALIFIED_CHALLENGER_PROMOTED"],
        "reason_codes_truncated": False,
        "occurred_at": "2026-09-04T16:00:00Z",
    }
    assessment = review["runtime_assessment"]
    assert isinstance(assessment, dict)
    assert assessment["status"] == "INSUFFICIENT"
    assert set(assessment["metrics"]) == {
        "policy_version",
        "minimum_closed_trades",
        "closed_trades",
        "average_realized_r",
        "maximum_drawdown_r",
        "maximum_consecutive_losses",
        "incomplete_executed_trades",
    }
    assert "paper_strategy_runtime_assessments" in session.statement
    assert all(word not in session.statement.upper() for word in ("INSERT", "UPDATE", "DELETE"))


def test_strategy_review_rejects_live_authority_or_corrupt_identity() -> None:
    live = _row()
    live["live_authority"] = True
    with pytest.raises(StrategyReviewError, match="Live authority"):
        PostgresStrategyReviewRepository(_Factory(_Session(live))).latest()  # type: ignore[arg-type]

    corrupt = _row()
    corrupt["stored_parameter_hash"] = "f" * 64
    with pytest.raises(StrategyReviewError, match="identity"):
        PostgresStrategyReviewRepository(_Factory(_Session(corrupt))).latest()  # type: ignore[arg-type]

    incomplete_metrics = _row()
    metrics = incomplete_metrics["assessment_metrics"]
    assert isinstance(metrics, dict)
    metrics.pop("closed_trades")
    with pytest.raises(StrategyReviewError, match="metrics"):
        PostgresStrategyReviewRepository(
            _Factory(_Session(incomplete_metrics))  # type: ignore[arg-type]
        ).latest()

    unknown_metrics = _row()
    metrics = unknown_metrics["assessment_metrics"]
    assert isinstance(metrics, dict)
    metrics["unbounded_internal_detail"] = {"must": "not leak"}
    with pytest.raises(StrategyReviewError, match="metrics"):
        PostgresStrategyReviewRepository(
            _Factory(_Session(unknown_metrics))  # type: ignore[arg-type]
        ).latest()

    inconsistent_assessment = _row()
    inconsistent_assessment["assessment_status"] = "DEGRADED"
    with pytest.raises(StrategyReviewError, match="authority"):
        PostgresStrategyReviewRepository(
            _Factory(_Session(inconsistent_assessment))  # type: ignore[arg-type]
        ).latest()


def test_strategy_review_bounds_reason_codes() -> None:
    row = _row()
    row["reason_codes"] = [f"REASON_{index}" for index in range(20)]
    review = PostgresStrategyReviewRepository(_Factory(_Session(row))).latest()  # type: ignore[arg-type]
    assert review is not None
    activation = review["activation"]
    assert isinstance(activation, dict)
    assert len(activation["reason_codes"]) == 12
    assert activation["reason_codes_truncated"] is True


def test_strategy_review_api_has_sanitized_available_empty_and_invalid_states() -> None:
    client = TestClient(app)
    strategy_value = PostgresStrategyReviewRepository(
        _Factory(_Session(_row()))  # type: ignore[arg-type]
    ).latest()
    assert strategy_value is not None
    with patch(
        "swing_trading_assistant.api.latest_strategy_review",
        return_value=strategy_value,
    ):
        available = client.get("/review/strategy")
    assert available.status_code == 200
    assert available.json()["status"] == "available"
    assert available.json()["paper_strategy"]["schema_version"] == (
        "paper-strategy-review-v1"
    )

    with patch("swing_trading_assistant.api.latest_strategy_review", return_value=None):
        missing = client.get("/review/strategy")
    assert missing.status_code == 404
    assert missing.json() == {"status": "not_available"}

    with patch(
        "swing_trading_assistant.api.latest_strategy_review",
        side_effect=StrategyReviewError("secret database detail"),
    ):
        invalid = client.get("/review/strategy")
    assert invalid.status_code == 503
    assert invalid.json() == {
        "status": "unavailable",
        "reason": "strategy_state_invalid",
    }
    assert "secret" not in invalid.text

    with patch(
        "swing_trading_assistant.api.latest_strategy_review",
        side_effect=SQLAlchemyError("secret connection detail"),
    ):
        unavailable = client.get("/review/strategy")
    assert unavailable.status_code == 503
    assert unavailable.json() == {
        "status": "unavailable",
        "reason": "strategy_state_unavailable",
    }
    assert "secret" not in unavailable.text


def test_strategy_review_api_accepts_autopilot_metrics() -> None:
    # Cause 2: the response view must accept the two autopilot fields the
    # review passes through for every non-degraded PROMOTED/EXPERIMENTAL row.
    row = _autopilot_row()
    metrics = row["assessment_metrics"]
    assert isinstance(metrics, dict)
    metrics["base_average_realized_r"] = None
    strategy_value = PostgresStrategyReviewRepository(
        _Factory(_Session(row))  # type: ignore[arg-type]
    ).latest()
    assert strategy_value is not None
    with patch(
        "swing_trading_assistant.api.latest_strategy_review",
        return_value=strategy_value,
    ):
        response = TestClient(app).get("/review/strategy")
    assert response.status_code == 200
    body_metrics = response.json()["paper_strategy"]["runtime_assessment"]["metrics"]
    assert body_metrics["autopilot_policy_version"] == "paper-auto-promotion-v2"
    assert body_metrics["base_average_realized_r"] is None
    assert "guard_window_start" not in body_metrics


def test_strategy_review_api_reads_metrics_after_owner_reactivation() -> None:
    # Cause 1: since W-28 an assessment after an owner re-activation also
    # carries `guard_window_start`; the review must read it, not answer 503.
    row = _autopilot_row(guard_window_start="2026-11-26T17:05:03.123456+00:00")
    strategy_value = PostgresStrategyReviewRepository(
        _Factory(_Session(row))  # type: ignore[arg-type]
    ).latest()
    assert strategy_value is not None
    assessment = strategy_value["runtime_assessment"]
    assert isinstance(assessment, dict)
    assert assessment["metrics"] == {
        "policy_version": "paper-runtime-rollback-v1",
        "minimum_closed_trades": 8,
        "closed_trades": 2,
        "average_realized_r": "0.40",
        "maximum_drawdown_r": "0.25",
        "maximum_consecutive_losses": 1,
        "incomplete_executed_trades": 0,
        "guard_window_start": "2026-11-26T17:05:03.123456Z",
        "autopilot_policy_version": "paper-auto-promotion-v2",
        "base_average_realized_r": "0.12",
    }
    with patch(
        "swing_trading_assistant.api.latest_strategy_review",
        return_value=strategy_value,
    ):
        response = TestClient(app).get("/review/strategy")
    assert response.status_code == 200
    assert response.json()["paper_strategy"]["runtime_assessment"]["metrics"][
        "guard_window_start"
    ] == "2026-11-26T17:05:03.123456Z"

    # A window without the autopilot fields (DEGRADED/INVARIANT_FAILED rows skip
    # the autopilot step) is read too.
    degraded = _row()
    degraded["assessment_status"] = "DEGRADED"
    degraded["assessment_paper_authority"] = False
    degraded_metrics = degraded["assessment_metrics"]
    assert isinstance(degraded_metrics, dict)
    degraded_metrics["guard_window_start"] = "2026-11-26T17:05:03+00:00"
    degraded_value = PostgresStrategyReviewRepository(
        _Factory(_Session(degraded))  # type: ignore[arg-type]
    ).latest()
    assert degraded_value is not None
    with patch(
        "swing_trading_assistant.api.latest_strategy_review",
        return_value=degraded_value,
    ):
        degraded_response = TestClient(app).get("/review/strategy")
    assert degraded_response.status_code == 200
    assert degraded_response.json()["paper_strategy"]["runtime_assessment"]["metrics"][
        "guard_window_start"
    ] == "2026-11-26T17:05:03Z"


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        1_764_176_703,
        "2026-11-26T17:05:03",  # naive: no timezone
        "2026-11-26",  # a date is not a timestamp
        "not-a-timestamp",
        "2026-11-26T17:05:03+00:00" + " " * 64,  # unbounded
        ["2026-11-26T17:05:03+00:00"],
    ],
)
def test_strategy_review_rejects_invalid_guard_window_start(value: object) -> None:
    row = _autopilot_row(guard_window_start="2026-11-26T17:05:03+00:00")
    metrics = row["assessment_metrics"]
    assert isinstance(metrics, dict)
    metrics["guard_window_start"] = value
    with pytest.raises(StrategyReviewError, match="window"):
        PostgresStrategyReviewRepository(_Factory(_Session(row))).latest()  # type: ignore[arg-type]


def test_strategy_review_still_rejects_unknown_metric_keys_with_window() -> None:
    for build in (
        lambda: _autopilot_row(guard_window_start="2026-11-26T17:05:03+00:00"),
        _autopilot_row,
        _row,
    ):
        row = build()
        metrics = row["assessment_metrics"]
        assert isinstance(metrics, dict)
        metrics["guard_window_signal_session"] = "2026-11-27"
        with pytest.raises(StrategyReviewError, match="metrics"):
            PostgresStrategyReviewRepository(
                _Factory(_Session(row))  # type: ignore[arg-type]
            ).latest()
    # Half the autopilot pair is not an accepted shape either.
    partial = _autopilot_row(guard_window_start="2026-11-26T17:05:03+00:00")
    partial_metrics = partial["assessment_metrics"]
    assert isinstance(partial_metrics, dict)
    partial_metrics.pop("base_average_realized_r")
    with pytest.raises(StrategyReviewError, match="metrics"):
        PostgresStrategyReviewRepository(_Factory(_Session(partial))).latest()  # type: ignore[arg-type]


def test_recommendation_review_is_bounded_persisted_and_advice_only() -> None:
    session = _Session(_recommendation_row())
    with patch(
        "swing_trading_assistant.review.recommendation_snapshot_is_current",
        return_value=True,
    ):
        review = PostgresRecommendationReviewRepository(_Factory(session)).latest()  # type: ignore[arg-type]

    assert review is not None
    assert review["schema_version"] == "owner-recommendation-review-v1"
    assert review["execution_authority"] is False
    assert review["artifact"] == parse_recommendation_snapshot(
        _recommendation_row()["artifact"]
    ).as_json_value()
    current = review["current_evaluation"]
    assert isinstance(current, dict)
    assert current["current_state_verified"] is True
    assert current["effective_evidence_status"] == "VERIFIED"
    assert review["analysis"] == {
        "summary": "One conditional Paper-derived action is available.",
        "sample_sufficient_for_strategy_change": False,
        "model": "gpt-5.6-terra",
        "prompt_version": "daily-paper-evidence-v9",
        "generated_at": "2026-09-04T16:00:00Z",
        "token_usage": {"input": 8000, "output": 1200},
    }
    assert "advisor_reports" in session.statement
    assert "candidate" not in session.statement.lower()
    assert all(word not in session.statement.upper() for word in ("INSERT", "UPDATE", "DELETE"))


def test_recommendation_review_rejects_corrupt_or_unbounded_artifacts() -> None:
    invalid_action = deepcopy(_recommendation_row())
    artifact = invalid_action["artifact"]
    assert isinstance(artifact, dict)
    recommendations = artifact["items"]
    assert isinstance(recommendations, list)
    item = recommendations[0]
    assert isinstance(item, dict)
    item["action"] = "SUBMIT_ORDER"
    with pytest.raises(RecommendationReviewError, match="snapshot is invalid"):
        PostgresRecommendationReviewRepository(
            _Factory(_Session(invalid_action))  # type: ignore[arg-type]
        ).latest()

    oversized = _recommendation_row()
    artifact = oversized["artifact"]
    assert isinstance(artifact, dict)
    first = artifact["items"]
    assert isinstance(first, list)
    artifact["items"] = [deepcopy(first[0]) for _ in range(129)]
    with pytest.raises(RecommendationReviewError, match="snapshot is invalid"):
        PostgresRecommendationReviewRepository(
            _Factory(_Session(oversized))  # type: ignore[arg-type]
        ).latest()


def test_recommendation_review_fails_closed_when_current_state_changed() -> None:
    original = _recommendation_row()["artifact"]
    assert isinstance(original, dict)
    with patch(
        "swing_trading_assistant.review.recommendation_snapshot_is_current",
        return_value=False,
    ):
        review = PostgresRecommendationReviewRepository(
            _Factory(_Session(_recommendation_row()))  # type: ignore[arg-type]
        ).latest()

    assert review is not None
    effective = review["artifact"]
    assert isinstance(effective, dict)
    assert effective["generated_at"] == original["generated_at"]
    assert effective["checkpoint_id"] == original["checkpoint_id"]
    assert effective["evidence_status"] == "UNVERIFIED"
    assert "CURRENT_EVIDENCE_NOT_VERIFIED" in effective["evidence_reasons"]
    items = effective["items"]
    assert isinstance(items, list)
    assert items[0]["action"] == "WATCH"
    assert items[0]["evidence_status"] == "UNVERIFIED"
    current = review["current_evaluation"]
    assert isinstance(current, dict)
    assert current["current_state_verified"] is False
    analysis = review["analysis"]
    assert isinstance(analysis, dict)
    assert analysis["summary"] == (
        "Recommendation evidence is stale or unverified. No current BUY, HOLD, or "
        "SELL action is available; review WATCH items and wait for fresh reconciliation."
    )
    assert "conditional Paper-derived action" not in str(analysis["summary"])

    unverified_action = _recommendation_row()
    artifact = unverified_action["artifact"]
    assert isinstance(artifact, dict)
    artifact["evidence_status"] = "UNVERIFIED"
    artifact["evidence_reasons"] = ["BROKER_CHECKPOINT_STALE"]
    with pytest.raises(RecommendationReviewError, match="snapshot is invalid"):
        PostgresRecommendationReviewRepository(
            _Factory(_Session(unverified_action))  # type: ignore[arg-type]
        ).latest()

    bad_count = _recommendation_row()
    artifact = bad_count["artifact"]
    assert isinstance(artifact, dict)
    artifact["nonterminal_current_session_plans"] = 0
    with pytest.raises(RecommendationReviewError, match="snapshot is invalid"):
        PostgresRecommendationReviewRepository(
            _Factory(_Session(bad_count))  # type: ignore[arg-type]
        ).latest()


def test_recommendation_review_suppresses_ai_action_text_for_unverified_snapshot() -> None:
    row = _recommendation_row()
    row["executive_summary"] = "BUY AMZN now based on stale generation-time evidence."
    artifact = row["artifact"]
    assert isinstance(artifact, dict)
    artifact["evidence_status"] = "UNVERIFIED"
    artifact["evidence_reasons"] = ["BROKER_CHECKPOINT_STALE"]
    items = artifact["items"]
    assert isinstance(items, list)
    item = items[0]
    assert isinstance(item, dict)
    item["action"] = "WATCH"
    item["evidence_status"] = "UNVERIFIED"
    item["evidence_reasons"] = ["BROKER_CHECKPOINT_STALE"]
    with patch(
        "swing_trading_assistant.review.recommendation_snapshot_is_current",
        return_value=True,
    ):
        review = PostgresRecommendationReviewRepository(
            _Factory(_Session(row))  # type: ignore[arg-type]
        ).latest()

    assert review is not None
    analysis = review["analysis"]
    assert isinstance(analysis, dict)
    assert "BUY AMZN" not in str(analysis["summary"])
    assert "stale or unverified" in str(analysis["summary"])


def test_recommendation_review_api_sanitizes_missing_invalid_and_database_states() -> None:
    client = TestClient(app)
    with patch(
        "swing_trading_assistant.review.recommendation_snapshot_is_current",
        return_value=True,
    ):
        available_value = PostgresRecommendationReviewRepository(
            _Factory(_Session(_recommendation_row()))  # type: ignore[arg-type]
        ).latest()
    assert available_value is not None
    with patch(
        "swing_trading_assistant.api.latest_recommendation_review",
        return_value=available_value,
    ):
        available = client.get("/review/recommendations")
    assert available.status_code == 200
    assert available.json() == {
        "status": "available",
        "recommendations": available_value,
        "signal_opportunities_url": "/review/opportunities",
    }

    with patch(
        "swing_trading_assistant.api.latest_recommendation_review", return_value=None
    ):
        missing = client.get("/review/recommendations")
    assert missing.status_code == 404
    assert missing.json() == {"status": "not_available"}

    with patch(
        "swing_trading_assistant.api.latest_recommendation_review",
        side_effect=RecommendationReviewError("secret malformed payload"),
    ):
        invalid = client.get("/review/recommendations")
    assert invalid.status_code == 503
    assert invalid.json() == {
        "status": "unavailable",
        "reason": "recommendation_state_invalid",
    }
    assert "secret" not in invalid.text

    with patch(
        "swing_trading_assistant.api.latest_recommendation_review",
        side_effect=SQLAlchemyError("secret connection detail"),
    ):
        unavailable = client.get("/review/recommendations")
    assert unavailable.status_code == 503
    assert unavailable.json() == {
        "status": "unavailable",
        "reason": "recommendation_state_unavailable",
    }
    assert "secret" not in unavailable.text
