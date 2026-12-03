"""Minimal private API surface for health, readiness, and bounded review views."""

from typing import Literal

from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import SQLAlchemyError

from swing_trading_assistant.advisor import latest_advisor_report
from swing_trading_assistant.config import Settings
from swing_trading_assistant.opportunities import (
    OpportunityError,
    OpportunitySnapshot,
    latest_signal_opportunities,
)
from swing_trading_assistant.readiness import check_database, provider_configuration
from swing_trading_assistant.recommendations import RecommendationSnapshot
from swing_trading_assistant.review import (
    RecommendationReviewError,
    StrategyReviewError,
    latest_recommendation_review,
    latest_strategy_review,
)

app = FastAPI(title="Swing Trading Assistant", version="0.1.0")
settings = Settings.from_env()


class _StrictView(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RuntimeMetricsView(_StrictView):
    policy_version: str
    minimum_closed_trades: int
    closed_trades: int
    average_realized_r: str | None
    maximum_drawdown_r: str
    maximum_consecutive_losses: int
    incomplete_executed_trades: int
    # Optional; review.py passes each through only when the assessment has it.
    guard_window_start: str | None = None
    autopilot_policy_version: str | None = None
    base_average_realized_r: str | None = None


class RuntimeAssessmentView(_StrictView):
    status: Literal["INSUFFICIENT", "HEALTHY", "DEGRADED", "INVARIANT_FAILED"]
    reason_codes: list[str]
    reason_codes_truncated: bool
    metrics: RuntimeMetricsView
    evidence_cutoff: str
    assessed_at: str
    paper_authority_at_assessment: bool
    live_authority_at_assessment: Literal[False]


class StrategyActivationView(_StrictView):
    action: Literal["BASELINE", "EXPERIMENTAL", "PROMOTED", "FROZEN", "ROLLED_BACK"]
    paper_authority: bool
    live_authority: Literal[False]
    reason_codes: list[str]
    reason_codes_truncated: bool
    occurred_at: str


class PaperStrategyView(_StrictView):
    schema_version: Literal["paper-strategy-review-v1"]
    strategy_id: str
    version: str
    parameter_hash: str
    code_hash: str
    parameters: dict[str, object]
    activation: StrategyActivationView
    runtime_assessment: RuntimeAssessmentView | None


class StrategyIdentityView(_StrictView):
    strategy_id: str
    version: str


class TokenUsageView(_StrictView):
    input: int
    output: int


class RecommendationAnalysisView(_StrictView):
    summary: str
    sample_sufficient_for_strategy_change: bool
    model: str
    prompt_version: str
    generated_at: str
    token_usage: TokenUsageView


class RecommendationCurrentEvaluationView(_StrictView):
    evaluated_at: str
    current_state_verified: bool
    effective_evidence_status: Literal["VERIFIED", "UNVERIFIED"]


class RecommendationReviewView(_StrictView):
    schema_version: Literal["owner-recommendation-review-v1"]
    signal_session: str
    as_of: str
    strategy: StrategyIdentityView
    execution_authority: Literal[False]
    artifact: RecommendationSnapshot
    current_evaluation: RecommendationCurrentEvaluationView
    analysis: RecommendationAnalysisView


class StrategyReviewAvailable(_StrictView):
    status: Literal["available"]
    paper_strategy: PaperStrategyView


class RecommendationReviewAvailable(_StrictView):
    status: Literal["available"]
    recommendations: RecommendationReviewView
    signal_opportunities_url: Literal["/review/opportunities"] = "/review/opportunities"


class OpportunityReviewAvailable(_StrictView):
    status: Literal["available"]
    opportunities: OpportunitySnapshot


class ReviewNotAvailable(_StrictView):
    status: Literal["not_available"]


class ReviewUnavailable(_StrictView):
    status: Literal["unavailable"]
    reason: Literal[
        "strategy_state_invalid",
        "strategy_state_unavailable",
        "recommendation_state_invalid",
        "recommendation_state_unavailable",
        "opportunity_state_invalid",
        "opportunity_state_unavailable",
    ]


StrategyReviewResponse = StrategyReviewAvailable | ReviewNotAvailable | ReviewUnavailable
RecommendationReviewResponse = (
    RecommendationReviewAvailable | ReviewNotAvailable | ReviewUnavailable
)
OpportunityReviewResponse = OpportunityReviewAvailable | ReviewNotAvailable | ReviewUnavailable


@app.get("/health/live")
def live() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/ready", response_model=None)
def ready() -> JSONResponse:
    database = check_database(settings)
    body = {
        "status": "ready" if database.status == "ready" else "not_ready",
        "environment": settings.app_env,
        "database": {"status": database.status, "revision": database.revision},
        "providers": provider_configuration(settings),
        "provider_connectivity_enabled": settings.provider_connectivity_enabled,
        "paper_order_submission_enabled": settings.paper_order_submission_enabled,
        "live_execution_enabled": settings.live_execution_enabled,
    }
    return JSONResponse(body, status_code=200 if database.status == "ready" else 503)


@app.get("/advisor/latest", response_model=None)
def advisor_latest() -> JSONResponse:
    report = latest_advisor_report(settings)
    if report is None:
        return JSONResponse({"status": "not_available"}, status_code=404)
    return JSONResponse({"status": "available", "advisor_report": report})


# exclude_unset: an optional metric the assessment does not carry stays absent,
# not null, so the body is exactly the bounded review (absent != null for
# base_average_realized_r).
@app.get(
    "/review/strategy",
    response_model=StrategyReviewResponse,
    response_model_exclude_unset=True,
)
def strategy_review(response: Response) -> StrategyReviewResponse:
    """Return bounded Paper strategy evidence; never an execution capability."""

    try:
        review = latest_strategy_review(settings)
    except StrategyReviewError:
        response.status_code = 503
        return ReviewUnavailable(
            status="unavailable", reason="strategy_state_invalid"
        )
    except SQLAlchemyError:
        response.status_code = 503
        return ReviewUnavailable(
            status="unavailable", reason="strategy_state_unavailable"
        )
    if review is None:
        response.status_code = 404
        return ReviewNotAvailable(status="not_available")
    return StrategyReviewAvailable.model_validate(
        {"status": "available", "paper_strategy": review}
    )


@app.get("/review/recommendations", response_model=RecommendationReviewResponse)
def recommendation_review(response: Response) -> RecommendationReviewResponse:
    """Return bounded, persisted owner advice without real-order authority."""

    try:
        review = latest_recommendation_review(settings)
    except RecommendationReviewError:
        response.status_code = 503
        return ReviewUnavailable(
            status="unavailable", reason="recommendation_state_invalid"
        )
    except SQLAlchemyError:
        response.status_code = 503
        return ReviewUnavailable(
            status="unavailable", reason="recommendation_state_unavailable"
        )
    if review is None:
        response.status_code = 404
        return ReviewNotAvailable(status="not_available")
    return RecommendationReviewAvailable.model_validate(
        {"status": "available", "recommendations": review}
    )


@app.get("/review/opportunities", response_model=OpportunityReviewResponse)
def opportunity_review(response: Response) -> OpportunityReviewResponse:
    """Signal-derived research windows, without account, fill or AI-report prerequisites."""
    try:
        snapshot = latest_signal_opportunities(settings)
    except OpportunityError:
        response.status_code = 503
        return ReviewUnavailable(status="unavailable", reason="opportunity_state_invalid")
    except SQLAlchemyError:
        response.status_code = 503
        return ReviewUnavailable(status="unavailable", reason="opportunity_state_unavailable")
    if snapshot is None:
        response.status_code = 404
        return ReviewNotAvailable(status="not_available")
    if snapshot.status == "UNVERIFIED":
        response.status_code = 503
    return OpportunityReviewAvailable(status="available", opportunities=snapshot)
