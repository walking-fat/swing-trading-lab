"""Bounded, read-only operator views over durable strategy evidence."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.recommendations import (
    RecommendationContractError,
    effective_recommendation_snapshot,
    parse_recommendation_snapshot,
    recommendation_snapshot_is_current,
)
from swing_trading_assistant.strategy.champion_v1.identity import CODE_HASH, STRATEGY_ID
from swing_trading_assistant.strategy.champion_v1.models import (
    PARAMETER_SCHEMA_VERSION,
    TrendPullbackParameters,
)

_ACTIVATION_ACTIONS = frozenset({"BASELINE", "EXPERIMENTAL", "PROMOTED", "FROZEN", "ROLLED_BACK"})
_ASSESSMENT_STATUSES = frozenset(
    {"INSUFFICIENT", "HEALTHY", "DEGRADED", "INVARIANT_FAILED"}
)
_RUNTIME_METRIC_FIELDS = (
    "policy_version",
    "minimum_closed_trades",
    "closed_trades",
    "average_realized_r",
    "maximum_drawdown_r",
    "maximum_consecutive_losses",
    "incomplete_executed_trades",
)
# Optional Paper autopilot rollback context (strategy/paper_autopilot.py).
_AUTOPILOT_METRIC_FIELDS = ("autopilot_policy_version", "base_average_realized_r")
# W-36 B (`paper-runtime-pause-v2` only): window and envelope facts an assessment
# may carry in addition. The review accepts them and does not expose them.
# `guard_window_start` is not listed: it has its own path (W-37) under every policy.
_PAUSE_V2_POLICY_VERSION = "paper-runtime-pause-v2"
_PAUSE_V2_OPTIONAL_METRIC_FIELDS = frozenset({
    "guard_window_signal_session",
    "average_below_base_rule",
    "base_closed_trades",
    "window_closed_trades",
    "average_r_gap_to_base",
    "average_below_base_level_reached",
    "equity_drawdown_anchor",
    "equity_drawdown_since_anchor",
    "equity_drawdown_limit",
})
_MAX_REASON_CODES = 12
_MAX_REASON_CODE_LENGTH = 128
# Optional W-28 guard window start (strategy/promotion.py `_assess_promoted_release`),
# present after an owner re-activation: the window the runtime numbers cover.
_GUARD_WINDOW_METRIC_FIELD = "guard_window_start"
_MAX_GUARD_WINDOW_START_LENGTH = 64
_SUPPRESSED_RECOMMENDATION_SUMMARY = (
    "Recommendation evidence is stale or unverified. No current BUY, HOLD, or SELL "
    "action is available; review WATCH items and wait for fresh reconciliation."
)


class StrategyReviewError(RuntimeError):
    """Raised when persisted review evidence violates its safety contract."""


class RecommendationReviewError(RuntimeError):
    """Raised when a persisted owner recommendation artifact is malformed."""


class PostgresStrategyReviewRepository:
    """Read the latest Paper authority and its latest bounded runtime assessment."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def latest(self) -> dict[str, object] | None:
        with self._factory() as session:
            row = (
                session.execute(
                    text(
                        """
                        WITH latest_activation AS (
                          SELECT *
                          FROM paper_strategy_activation_events
                          ORDER BY occurred_at DESC, id DESC
                          LIMIT 1
                        )
                        SELECT activation.action, activation.reason_codes,
                               activation.paper_authority,
                               activation.live_authority,
                               activation.occurred_at,
                               strategy.strategy_id, strategy.version,
                               strategy.parameter_hash, strategy.code_hash,
                               parameters.schema_version, parameters.family,
                               parameters.parameter_hash AS stored_parameter_hash,
                               parameters.parameters,
                               assessment.status AS assessment_status,
                               assessment.reason_codes AS assessment_reason_codes,
                               assessment.metrics AS assessment_metrics,
                               assessment.evidence_cutoff,
                               assessment.complete AS assessment_complete,
                               assessment.paper_authority AS assessment_paper_authority,
                               assessment.live_authority AS assessment_live_authority,
                               assessment.created_at AS assessment_created_at
                        FROM latest_activation activation
                        JOIN strategy_versions strategy
                          ON strategy.id = activation.strategy_version_id
                        JOIN strategy_parameter_sets parameters
                          ON parameters.strategy_version_id = strategy.id
                        LEFT JOIN LATERAL (
                          SELECT runtime.status, runtime.reason_codes,
                                 runtime.metrics, runtime.evidence_cutoff,
                                 runtime.complete, runtime.paper_authority,
                                 runtime.live_authority, runtime.created_at
                          FROM paper_strategy_runtime_assessments runtime
                          WHERE runtime.activation_event_id = activation.id
                          ORDER BY runtime.created_at DESC, runtime.id DESC
                          LIMIT 1
                        ) assessment ON true
                        """
                    )
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return None
        return _strategy_review(dict(row))


class PostgresRecommendationReviewRepository:
    """Read only the latest bounded owner artifact from immutable advisor evidence."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def latest(self) -> dict[str, object] | None:
        with self._factory() as session:
            row = (
                session.execute(
                    text(
                        """
                        SELECT signal_session, as_of, strategy_id, strategy_version,
                               model, prompt_version, input_tokens, output_tokens,
                               created_at,
                               report -> 'owner_recommendations' AS artifact,
                               report -> 'sample_sufficient_for_strategy_change'
                                 AS sample_sufficient_for_strategy_change,
                               report ->> 'executive_summary' AS executive_summary
                        FROM advisor_reports
                        WHERE report ? 'owner_recommendations'
                        ORDER BY signal_session DESC, created_at DESC
                        LIMIT 1
                        """
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None
            now = datetime.now(UTC)
            return _recommendation_review(dict(row), session=session, now=now)


def latest_strategy_review(settings: Settings) -> dict[str, object] | None:
    """Build one local API response without provider or execution capabilities."""

    return PostgresStrategyReviewRepository(build_session_factory(settings)).latest()


def latest_recommendation_review(settings: Settings) -> dict[str, object] | None:
    """Return persisted advice metadata without candidate dumps or execution authority."""

    return PostgresRecommendationReviewRepository(build_session_factory(settings)).latest()


def _strategy_review(row: Mapping[str, Any]) -> dict[str, object]:
    action = _required_string(row, "action")
    if action not in _ACTIVATION_ACTIONS:
        raise StrategyReviewError("Strategy activation action is invalid.")
    paper_authority = _required_bool(row, "paper_authority")
    live_authority = _required_bool(row, "live_authority")
    if live_authority:
        raise StrategyReviewError("Paper strategy unexpectedly grants Live authority.")
    if (action == "FROZEN") == paper_authority:
        raise StrategyReviewError("Paper strategy authority is inconsistent.")

    raw_parameters = row.get("parameters")
    if not isinstance(raw_parameters, dict):
        raise StrategyReviewError("Strategy parameters are unavailable.")
    try:
        parameters = TrendPullbackParameters.from_mapping(raw_parameters)
    except ValueError as error:
        raise StrategyReviewError("Strategy parameters are invalid.") from error
    if (
        _required_string(row, "schema_version") != PARAMETER_SCHEMA_VERSION
        or _required_string(row, "family") != "trend_pullback_v1"
        or _required_string(row, "strategy_id") != STRATEGY_ID
        or _required_string(row, "code_hash") != CODE_HASH
        or _required_string(row, "parameter_hash")
        != _required_string(row, "stored_parameter_hash")
        or _required_string(row, "parameter_hash") != parameters.parameter_hash
    ):
        raise StrategyReviewError("Strategy identity is inconsistent.")

    reason_codes, reasons_truncated = _bounded_reason_codes(row.get("reason_codes"))
    result: dict[str, object] = {
        "schema_version": "paper-strategy-review-v1",
        "strategy_id": _required_string(row, "strategy_id"),
        "version": _required_string(row, "version"),
        "parameter_hash": _required_string(row, "parameter_hash"),
        "code_hash": _required_string(row, "code_hash"),
        "parameters": parameters.as_json_value(),
        "activation": {
            "action": action,
            "paper_authority": paper_authority,
            "live_authority": False,
            "reason_codes": list(reason_codes),
            "reason_codes_truncated": reasons_truncated,
            "occurred_at": _utc_timestamp(row.get("occurred_at")),
        },
        "runtime_assessment": None,
    }
    if row.get("assessment_status") is not None:
        result["runtime_assessment"] = _runtime_assessment(row)
    return result


def _runtime_assessment(row: Mapping[str, Any]) -> dict[str, object]:
    status = _required_string(row, "assessment_status")
    if status not in _ASSESSMENT_STATUSES:
        raise StrategyReviewError("Strategy runtime assessment status is invalid.")
    if not _required_bool(row, "assessment_complete"):
        raise StrategyReviewError("Strategy runtime assessment is incomplete.")
    if _required_bool(row, "assessment_live_authority"):
        raise StrategyReviewError("Strategy assessment unexpectedly grants Live authority.")
    assessment_paper_authority = _required_bool(row, "assessment_paper_authority")
    expected_paper_authority = status in {"INSUFFICIENT", "HEALTHY"}
    if assessment_paper_authority != expected_paper_authority:
        raise StrategyReviewError("Strategy runtime assessment authority is inconsistent.")
    metrics = row.get("assessment_metrics")
    keys = set(metrics) if isinstance(metrics, dict) else set()
    if isinstance(metrics, dict) and metrics.get("policy_version") == _PAUSE_V2_POLICY_VERSION:
        keys -= _PAUSE_V2_OPTIONAL_METRIC_FIELDS
    if not isinstance(metrics, dict) or keys not in (
        set(_RUNTIME_METRIC_FIELDS),
        set(_RUNTIME_METRIC_FIELDS) | set(_AUTOPILOT_METRIC_FIELDS),
        set(_RUNTIME_METRIC_FIELDS) | {_GUARD_WINDOW_METRIC_FIELD},
        set(_RUNTIME_METRIC_FIELDS)
        | set(_AUTOPILOT_METRIC_FIELDS)
        | {_GUARD_WINDOW_METRIC_FIELD},
    ):
        raise StrategyReviewError("Strategy runtime metrics are unavailable.")
    bounded_metrics: dict[str, object] = {}
    for field in (
        *_RUNTIME_METRIC_FIELDS, _GUARD_WINDOW_METRIC_FIELD, *_AUTOPILOT_METRIC_FIELDS
    ):
        if field in metrics:
            bounded_metrics[field] = _metric_value(field, metrics[field])
    reasons, reasons_truncated = _bounded_reason_codes(
        row.get("assessment_reason_codes")
    )
    return {
        "status": status,
        "reason_codes": list(reasons),
        "reason_codes_truncated": reasons_truncated,
        "metrics": bounded_metrics,
        "evidence_cutoff": _utc_timestamp(row.get("evidence_cutoff")),
        "assessed_at": _utc_timestamp(row.get("assessment_created_at")),
        "paper_authority_at_assessment": assessment_paper_authority,
        "live_authority_at_assessment": False,
    }


def _recommendation_review(
    row: Mapping[str, Any],
    *,
    session: Session,
    now: datetime,
) -> dict[str, object]:
    raw_artifact = row.get("artifact")
    try:
        snapshot = parse_recommendation_snapshot(raw_artifact)
    except RecommendationContractError as error:
        raise RecommendationReviewError("Owner recommendation snapshot is invalid.") from error
    current_state_verified = recommendation_snapshot_is_current(
        session, snapshot, now=now
    )
    effective = effective_recommendation_snapshot(
        snapshot,
        now=now,
        current_state_verified=current_state_verified,
    )
    sample_sufficient = row.get("sample_sufficient_for_strategy_change")
    if not isinstance(sample_sufficient, bool):
        raise RecommendationReviewError("Advisor evidence gate is invalid.")
    input_tokens = _nonnegative_integer(row, "input_tokens")
    output_tokens = _nonnegative_integer(row, "output_tokens")
    summary = _bounded_recommendation_string(
        row.get("executive_summary"), "executive_summary", 1_500
    )
    if effective.evidence_status == "UNVERIFIED":
        summary = _SUPPRESSED_RECOMMENDATION_SUMMARY
    return {
        "schema_version": "owner-recommendation-review-v1",
        "signal_session": _date_text(row.get("signal_session")),
        "as_of": _recommendation_timestamp(row.get("as_of")),
        "strategy": {
            "strategy_id": _bounded_recommendation_string(
                row.get("strategy_id"), "strategy_id", 64
            ),
            "version": _bounded_recommendation_string(
                row.get("strategy_version"), "strategy_version", 32
            ),
        },
        "execution_authority": False,
        "artifact": effective.as_json_value(),
        "current_evaluation": {
            "evaluated_at": _recommendation_timestamp(now),
            "current_state_verified": current_state_verified,
            "effective_evidence_status": effective.evidence_status,
        },
        "analysis": {
            "summary": summary,
            "sample_sufficient_for_strategy_change": sample_sufficient,
            "model": _bounded_recommendation_string(row.get("model"), "model", 64),
            "prompt_version": _bounded_recommendation_string(
                row.get("prompt_version"), "prompt_version", 48
            ),
            "generated_at": _recommendation_timestamp(row.get("created_at")),
            "token_usage": {"input": input_tokens, "output": output_tokens},
        },
    }


def _bounded_recommendation_string(value: object, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise RecommendationReviewError(f"Owner recommendation {field} is invalid.")
    return value


def _recommendation_timestamp(value: object) -> str:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise RecommendationReviewError("Advisor timestamp is invalid.")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _date_text(value: object) -> str:
    if not isinstance(value, date) or isinstance(value, datetime):
        raise RecommendationReviewError("Recommendation signal session is invalid.")
    rendered = value.isoformat()
    if len(rendered) != 10:
        raise RecommendationReviewError("Recommendation signal session is invalid.")
    return rendered


def _nonnegative_integer(row: Mapping[str, Any], key: str) -> int:
    value = row.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise RecommendationReviewError(f"Advisor {key} is invalid.")
    return value


def _metric_value(field: str, value: object) -> object:
    if field == _GUARD_WINDOW_METRIC_FIELD:
        return _guard_window_start(value)
    if field in {"policy_version", "autopilot_policy_version"}:
        if isinstance(value, str) and 0 < len(value) <= 64:
            return value
        raise StrategyReviewError("Strategy runtime policy version is invalid.")
    if field in {
        "minimum_closed_trades",
        "closed_trades",
        "maximum_consecutive_losses",
        "incomplete_executed_trades",
    }:
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        raise StrategyReviewError("Strategy runtime count metric is invalid.")
    if value is None and field in {"average_realized_r", "base_average_realized_r"}:
        return value
    if isinstance(value, str) and 0 < len(value) <= 64:
        try:
            numeric = Decimal(value)
        except InvalidOperation as error:
            raise StrategyReviewError("Strategy runtime decimal metric is invalid.") from error
        if numeric.is_finite():
            return value
    raise StrategyReviewError("Strategy runtime decimal metric is invalid.")


def _guard_window_start(value: object) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= _MAX_GUARD_WINDOW_START_LENGTH:
        raise StrategyReviewError("Strategy runtime guard window start is invalid.")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise StrategyReviewError("Strategy runtime guard window start is invalid.") from error
    if "T" not in value or parsed.tzinfo is None or parsed.utcoffset() is None:
        raise StrategyReviewError("Strategy runtime guard window start is invalid.")
    return _utc_timestamp(parsed)


def _bounded_reason_codes(value: object) -> tuple[tuple[str, ...], bool]:
    if not isinstance(value, list) or any(
        not isinstance(item, str) or len(item) > _MAX_REASON_CODE_LENGTH
        for item in value
    ):
        raise StrategyReviewError("Strategy reason codes are invalid.")
    return tuple(value[:_MAX_REASON_CODES]), len(value) > _MAX_REASON_CODES


def _required_string(row: Mapping[str, Any], key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value:
        raise StrategyReviewError(f"Required strategy field {key} is invalid.")
    return value


def _required_bool(row: Mapping[str, Any], key: str) -> bool:
    value = row.get(key)
    if not isinstance(value, bool):
        raise StrategyReviewError(f"Required strategy field {key} is invalid.")
    return value


def _utc_timestamp(value: object) -> str:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise StrategyReviewError("Strategy timestamp is invalid.")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
